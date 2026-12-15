#!/usr/bin/env bash
# Offline packaging only. Supply a fresh output directory outside this checkout.
set -euo pipefail
cd "$(dirname "$0")/.."
binary=${1:?provide the Linux amd64 release binary}
out=${2:?provide a new absolute staging directory}
test "$#" -eq 2 && [[ "$out" = /* ]] && [[ "$binary" = /* ]] || exit 2
file "$binary" | grep -Eq 'ELF 64-bit.*x86-64' || exit 2
mkdir -m 700 "$out"
install -m 0555 "$binary" "$out/cells-portal"
# A test shell or a local Vite file must not opt a release into lab controls.
VITE_CELLS_PREVIEWS=0 VITE_CELLS_MEMBER=0 VITE_CELLS_INSIGHTS=0 VITE_CELLS_LIFECYCLE=0 VITE_CELLS_POLICY=0 \
  npm run build -- --mode portal --outDir "$out/dist"
test -f "$out/dist/work.html" && test -d "$out/dist/assets" && test ! -e "$out/dist/index.html" || exit 1
chmod -R a=rX "$out/dist"
