#!/usr/bin/env python3
"""Run with python3 -m unittest discover -p 'test_cross_artifacts.py'."""
import importlib.util
import json
from pathlib import Path
import platform
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile

spec = importlib.util.spec_from_file_location("assembler", Path(__file__).with_name("assemble-cross-dotnet.py"))
assembler = importlib.util.module_from_spec(spec)
spec.loader.exec_module(assembler)
bundle_spec = importlib.util.spec_from_file_location("bundler", Path(__file__).with_name("bundle-macos-cross.py"))
bundler = importlib.util.module_from_spec(bundle_spec)
bundle_spec.loader.exec_module(bundler)


# Per host: a minimal executable header and a versioned dependency with its symlink.
HOST_FIXTURES = {
    "osx-arm64": (struct.pack("<II", 0xFEEDFACF, 0x0100000C), "libtest.1.dylib", "libtest.dylib"),
    # ELF64, little-endian, version 1, ET_EXEC, EM_AARCH64.
    "linux-arm64": (b"\x7fELF\x02\x01\x01" + bytes(9) + struct.pack("<HH", 2, 0xB7),
                    "libc++.so.1", "libc++.so"),
}


class CrossArtifacts(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64", "requires native macOS ARM64")
    def test_transitive_dylibs_work_after_relocation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            original = root / "original"
            library = original / "lib"
            binary = original / "bin"
            library.mkdir(parents=True)
            binary.mkdir()
            (original / "answer.c").write_text("int answer(void) { return 42; }\n")
            (original / "middle.c").write_text("extern int answer(void); int middle(void) { return answer(); }\n")
            (original / "main.c").write_text("extern int middle(void); int main(void) { return middle() == 42 ? 0 : 1; }\n")
            subprocess.run(["clang", "-dynamiclib", str(original / "answer.c"),
                            "-Wl,-install_name,@rpath/libanswer.dylib", "-o", str(library / "libanswer.dylib")], check=True)
            subprocess.run(["clang", "-dynamiclib", str(original / "middle.c"), f"-L{library}", "-lanswer",
                            "-Wl,-install_name,@rpath/libmiddle.dylib", "-o", str(library / "libmiddle.dylib")], check=True)
            subprocess.run(["clang", str(original / "main.c"), f"-L{library}", "-lmiddle",
                            "-Wl,-rpath,@executable_path/../lib", "-o", str(binary / "smoke")], check=True)
            destination = root / "cross"
            bundler.bundle(binary / "smoke", destination)
            original.rename(root / "moved-original")
            subprocess.run(["env", "-u", "DYLD_LIBRARY_PATH", "-u", "DYLD_FALLBACK_LIBRARY_PATH",
                            str(destination / "smoke")], check=True)
            self.assertTrue((destination / "libanswer.dylib").is_file())
            self.assertTrue((destination / "libmiddle.dylib").is_file())

    def test_variants_preserve_payload_and_replace_all_cross_files(self):
        for host_rid in assembler.HOSTS:
            with self.subTest(host=host_rid):
                self.check_variants(host_rid)

    def check_variants(self, host_rid):
        header, library, link = HOST_FIXTURES[host_rid]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for index, (name, variant, threads) in enumerate(assembler.VARIANTS):
                with self.subTest(variant=name):
                    compiler = root / variant / "cross"
                    compiler.mkdir(parents=True, exist_ok=True)
                    manifest = {"runtime_sha": ("a" if variant != "jit-mt" else "b") * 40,
                                "wasm_enable_threads": threads,
                                "mono_thread_suspend": "coop" if threads else "preemptive",
                                "host_rid": host_rid}
                    (compiler / "build.json").write_text(json.dumps(manifest))
                    executable = compiler / "mono-aot-cross"
                    executable.write_bytes(header + variant.encode())
                    executable.chmod(0o755)
                    (compiler / library).write_bytes(b"dependency")
                    if not (compiler / link).is_symlink():
                        (compiler / link).symlink_to(library)
                    runtime = {"runtime_sha": manifest["runtime_sha"],
                               "wasm_enable_threads": threads}
                    payload = {"runtime-build.json": json.dumps(runtime).encode(),
                               "runtimes/browser-wasm/native/dotnet.native.wasm": bytes([index]),
                               "tasks/net10.0/WasmAppBuilder.dll": b"patched-task",
                               "tasks/net472/System.Memory.dll": b"companion"}
                    source = root / name
                    with zipfile.ZipFile(source, "w") as archive:
                        for path, data in payload.items():
                            archive.writestr(path, data)
                        archive.writestr("cross/mono-aot-cross", b"linux-elf")
                        archive.writestr("cross/nested/libold.so", b"linux-dependency")
                    destination = root / "output" / name
                    assembler.assemble(source, compiler, destination, threads, host_rid)
                    with zipfile.ZipFile(destination) as archive:
                        for path, data in payload.items():
                            self.assertEqual(archive.read(path), data)
                        self.assertEqual(archive.read("cross/mono-aot-cross"), executable.read_bytes())
                        self.assertEqual(archive.getinfo("cross/mono-aot-cross").external_attr >> 16 & 0o777, 0o755)
                        self.assertTrue(stat.S_ISLNK(archive.getinfo(f"cross/{link}").external_attr >> 16))
                        self.assertEqual(archive.read(f"cross/{link}"), library.encode())
                        # Nothing of the replaced cross/ survives.
                        self.assertNotIn("cross/nested/libold.so", archive.namelist())
                        self.assertEqual({path for path in archive.namelist()
                                          if path.startswith("cross/") and not path.endswith("/")},
                                         {f"cross/{path.name}" for path in compiler.iterdir()})
                    # A compiler built for the other host is rejected.
                    other = next(rid for rid in assembler.HOSTS if rid != host_rid)
                    with self.assertRaisesRegex(ValueError, "host_rid"):
                        assembler.assemble(source, compiler, destination, threads, other)
                    runtime["runtime_sha"] = "c" * 40
                    with zipfile.ZipFile(source, "w") as archive:
                        archive.writestr("runtime-build.json", json.dumps(runtime))
                    with self.assertRaisesRegex(ValueError, "runtime_sha"):
                        assembler.assemble(source, compiler, destination, threads, host_rid)


if __name__ == "__main__":
    unittest.main()
