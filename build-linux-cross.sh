#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 3 || ( "$2" != true && "$2" != false ) ]]; then
  echo "usage: $0 <runtime-root> <pthread:true|false> <output-directory>" >&2
  exit 1
fi
if [[ "$(uname -s)" != Linux || "$(uname -m)" != aarch64 ]]; then
  echo "error: this build requires native Linux ARM64" >&2
  exit 1
fi

RUNTIME_ROOT="$(cd "$1" && pwd)"
THREADS="$2"
mkdir -p "$3"
# Physical path: ldd reports $ORIGIN-resolved libraries under the real directory.
OUTPUT_DIR="$(cd "$3" && pwd -P)"
BUNDLE="$OUTPUT_DIR/cross"
if [[ -e "$BUNDLE" ]]; then
  echo "error: output already exists: $BUNDLE" >&2
  exit 1
fi

# In mono.aotcross, TargetOS/Architecture describe the compiler HOST.
# Restrict the target list: the default also builds Android/WASI targets.
(cd "$RUNTIME_ROOT" && ./build.sh -os linux -arch arm64 -s mono.aotcross -c Release \
  /p:BuildMonoAOTCrossCompilerOnly=true /p:MonoCrossAOTTargetOS=browser \
  /p:WasmEnableThreads="$THREADS" -nodeReuse:false)

# This is the target build's output, before monoaotcross.proj copies it into
# artifacts/bin/mono/linux.arm64.Release/cross/linux-arm64/browser-wasm/.
CROSS_OUT="$RUNTIME_ROOT/artifacts/bin/mono/browser.wasm.Release/cross/browser-wasm"
SUSPEND=preemptive
if [[ "$THREADS" == true ]]; then SUSPEND=coop; fi
grep -qx "GC_SUSPEND:STRING=$SUSPEND" \
  "$RUNTIME_ROOT/artifacts/obj/mono/browser.wasm.Release/cross/CMakeCache.txt"

if [[ ! -x "$CROSS_OUT/mono-aot-cross" ]]; then
  echo "error: mono-aot-cross not built at: $CROSS_OUT/mono-aot-cross" >&2
  exit 1
fi

# Same bundle layout as the x64 zip (build-dotnet.sh): the compiler plus the
# LLVM package's libc++, which it finds through its $ORIGIN RUNPATH.
mkdir -p "$BUNDLE"
cp -a "$CROSS_OUT/mono-aot-cross" "$BUNDLE/"
for lib in libc++.so.1 libc++abi.so.1; do
  if [[ -e "$CROSS_OUT/$lib" ]]; then
    cp -aL "$CROSS_OUT/$lib" "$BUNDLE/"
  fi
done

for elf in "$BUNDLE"/mono-aot-cross "$BUNDLE"/*.so*; do
  [[ -e "$elf" ]] || continue
  if ! readelf -h "$elf" | grep -q 'Machine:[[:space:]]*AArch64'; then
    echo "error: expected an AArch64 ELF: $elf" >&2
    readelf -h "$elf" >&2
    exit 1
  fi
done

# Every libc++ the compiler needs must come from the bundle, never the system.
DYNAMIC="$(readelf -d "$BUNDLE/mono-aot-cross")"
echo "$DYNAMIC"
NEEDED_CXX="$(sed -n 's/.*(NEEDED).*\[\(libc++[^]]*\)\]/\1/p' <<<"$DYNAMIC")"
if [[ -n "$NEEDED_CXX" ]]; then
  if ! grep -E '\((RUNPATH|RPATH)\)' <<<"$DYNAMIC" | grep -qF '$ORIGIN'; then
    echo "error: mono-aot-cross needs libc++ but has no \$ORIGIN RUNPATH" >&2
    exit 1
  fi
fi
LDD="$(env -u LD_LIBRARY_PATH ldd "$BUNDLE/mono-aot-cross")"
echo "$LDD"
if grep -q 'not found' <<<"$LDD"; then
  echo "error: unresolved dependencies after relocation" >&2
  exit 1
fi
for lib in $NEEDED_CXX; do
  if ! grep -qF "$lib => $BUNDLE/$lib" <<<"$LDD"; then
    echo "error: $lib does not resolve from the bundle ($BUNDLE)" >&2
    exit 1
  fi
done

# Browser AOT runs --aot=llvmonly. Mono's CMake drops LLVM with only a warning (e.g. under clang < 21 on .NET 11),
# which would otherwise surface as "--llvm not enabled in this runtime" in every consumer's publish.
VERSION_INFO="$(env -u LD_LIBRARY_PATH "$BUNDLE/mono-aot-cross" --version)"
echo "$VERSION_INFO"
if ! grep -qE '^[[:space:]]*LLVM:[[:space:]]+yes\(' <<<"$VERSION_INFO"; then
  echo "error: mono-aot-cross was built without LLVM support" >&2
  exit 1
fi

python3 - "$RUNTIME_ROOT" "$THREADS" "$BUNDLE/build.json" <<'PY'
import json
from pathlib import Path
import subprocess
import sys

root, threads, destination = sys.argv[1:]
threads = threads == "true"
manifest = {
    "runtime_sha": subprocess.check_output(["git", "-C", root, "rev-parse", "HEAD"], text=True).strip(),
    "wasm_enable_threads": threads,
    "mono_thread_suspend": "coop" if threads else "preemptive",
    "host_rid": "linux-arm64",
}
Path(destination).write_text(json.dumps(manifest, indent=2) + "\n")
PY

# Exercise the relocated package, without loader search-path overrides.
env -u LD_LIBRARY_PATH \
  "$BUNDLE/mono-aot-cross" --print-icall-table > "$OUTPUT_DIR/icall-table.json"
python3 - "$OUTPUT_DIR/icall-table.json" <<'PY'
import json
import sys
with open(sys.argv[1]) as stream:
    assert json.load(stream), "empty icall table"
PY
