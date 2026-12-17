#!/bin/bash
# CI only: build the pinned llama-server for the XOA-HL appliance (AlmaLinux 9).
# One portable binary set; the CPU backend picks AVX, AVX2 or AVX-512 code at load time.
set -euo pipefail
PIN=/repo/SOURCES/slm/llama-cpp.json
OUT=${OUT:-/out/llama}
dnf -qy install git cmake gcc-toolset-13-gcc-c++ python3 xz >/dev/null
source /opt/rh/gcc-toolset-13/enable
repo=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["repository"])' "$PIN")
tag=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["tag"])' "$PIN")
commit=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["commit"])' "$PIN")
git clone -q --depth 1 --branch "$tag" "$repo" /src/llama.cpp
[ "$(git -C /src/llama.cpp rev-parse HEAD)" = "$commit" ] || { echo "tag $tag is not $commit" >&2; exit 1; }
cmake -S /src/llama.cpp -B /src/build -DCMAKE_BUILD_TYPE=Release \
  -DGGML_NATIVE=OFF -DGGML_BACKEND_DL=ON -DGGML_CPU_ALL_VARIANTS=ON -DBUILD_SHARED_LIBS=ON \
  -DLLAMA_CURL=OFF -DLLAMA_OPENSSL=OFF -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF \
  -DLLAMA_BUILD_TOOLS=ON -DLLAMA_BUILD_SERVER=ON -DCMAKE_INSTALL_RPATH='$ORIGIN' -DCMAKE_BUILD_WITH_INSTALL_RPATH=ON >/dev/null
cmake --build /src/build -j"$(nproc)" --target llama-server llama-bench
mkdir -p "$OUT/stage/llama"
cp -a /src/build/bin/llama-server /src/build/bin/llama-bench /src/build/bin/*.so* "$OUT/stage/llama/"
cp /src/llama.cpp/LICENSE "$OUT/stage/llama/LICENSE"
cp "$PIN" "$OUT/stage/llama/llama-cpp.json"
tar -C "$OUT/stage" -cJf "$OUT/xoa-hl-llama-server-$tag.tar.xz" llama
rm -rf "$OUT/stage"
sha256sum "$OUT"/*.tar.xz
