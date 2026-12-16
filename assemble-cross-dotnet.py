#!/usr/bin/env python3
"""Replace each Linux runtime ZIP's cross/ with the matching native cross-compiler bundle."""
import argparse
import json
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import zipfile


VARIANTS = (
    ("ST-dotnet.zip", "st", False),
    ("dotnet.zip", "mt", True),
    ("dotnet-jit.zip", "jit-mt", True),
)


def is_macos_arm64(header):
    return header[:8] == struct.pack("<II", 0xFEEDFACF, 0x0100000C)


def is_linux_arm64(header):
    # 64-bit little-endian ELF with e_machine EM_AARCH64.
    return (len(header) >= 20 and header[:4] == b"\x7fELF" and header[4] == 2 and header[5] == 1
            and struct.unpack_from("<H", header, 18)[0] == 0xB7)


# Host RID -> (description, executable header check).
HOSTS = {
    "osx-arm64": ("ARM64 Mach-O", is_macos_arm64),
    "linux-arm64": ("AArch64 ELF", is_linux_arm64),
}


def assemble(source, compiler, destination, threads, host_rid):
    with zipfile.ZipFile(source) as archive:
        runtime = json.loads(archive.read("runtime-build.json"))
    cross = json.loads((compiler / "build.json").read_text())
    for key, expected in (("runtime_sha", runtime["runtime_sha"]),
                          ("wasm_enable_threads", threads),
                          ("mono_thread_suspend", "coop" if threads else "preemptive"),
                          ("host_rid", host_rid)):
        if cross[key] != expected:
            raise ValueError(f"{source.name}: compiler {key}={cross[key]!r}, expected {expected!r}")
    if runtime["wasm_enable_threads"] != threads:
        raise ValueError(f"Wrong runtime configuration: {source}")
    executable = compiler / "mono-aot-cross"
    if not executable.is_file() or executable.stat().st_mode & 0o111 == 0:
        raise ValueError(f"Compiler missing or not executable: {executable}")
    description, matches_host = HOSTS[host_rid]
    with executable.open("rb") as stream:
        if not matches_host(stream.read(20)):
            raise ValueError(f"Expected {description} compiler: {executable}")
    # Staging each variant separately also prevents mixing the JIT/non-JIT payloads.
    with tempfile.TemporaryDirectory(prefix=f"fna-{host_rid}-dotnet-") as temporary:
        stage = Path(temporary)
        subprocess.run(["unzip", "-q", str(source.resolve()), "-d", str(stage)], check=True)
        shutil.rmtree(stage / "cross")
        shutil.copytree(compiler, stage / "cross", symlinks=True)
        # zip -y stores symlinks; Unix modes retain the compiler's executable bits.
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.unlink(missing_ok=True)
        subprocess.run(["zip", "-qry", str(destination.resolve()), "."], cwd=stage, check=True)
    with zipfile.ZipFile(destination) as archive:
        if archive.getinfo("cross/mono-aot-cross").external_attr >> 16 & 0o111 == 0:
            raise ValueError(f"ZIP lost executable permissions: {destination}")
    print(f"Created {destination}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifacts", type=Path, help="directory containing the Linux runtime ZIPs")
    parser.add_argument("compilers", type=Path, help="extracted native bundles: st/cross, mt/cross, jit-mt/cross")
    parser.add_argument("output", type=Path)
    parser.add_argument("--host-rid", required=True, choices=sorted(HOSTS))
    args = parser.parse_args()
    for name, compiler, threads in VARIANTS:
        matches = list(args.artifacts.rglob(name))
        if len(matches) != 1:
            raise ValueError(f"Expected one {name} under {args.artifacts}, found {matches}")
        destination = args.output / name.replace(".zip", f"-{args.host_rid}.zip")
        assemble(matches[0], args.compilers / compiler / "cross", destination, threads, args.host_rid)


if __name__ == "__main__":
    main()
