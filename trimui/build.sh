#!/bin/bash
# Build PocketPads for TrimUI's own system (tried on the Brick Pro): trimui/.build/PocketPads, a folder for Apps/.
# Everything downloaded is checked against a fixed checksum. No links in the result: SD cards cannot hold them.
set -euo pipefail
cd "$(dirname "$0")"
B=.build; DL=$B/downloads; OUT=$B/PocketPads
mkdir -p "$DL"
PY=cpython-3.11.18+20261215-aarch64-unknown-linux-gnu-install_only_stripped.tar.gz
get() {     # file, checksum, address
  [ -f "$DL/$1" ] || curl -fsSL -o "$DL/$1" "$3"
  echo "$2  $DL/$1" | shasum -a 256 -c - >/dev/null || { echo "wrong checksum: $1" >&2; exit 1; }
}
get "$PY" d7724ebe89a9e37ebd1e973f618c691dc434dd588994b41847215689a2e3bba0 \
  "https://github.com/astral-sh/python-build-standalone/releases/download/20261215/${PY/+/%2B}"
wheel() {   # name, version, file, checksum
  if [ ! -f "$DL/$3" ]; then
    url=$(curl -fsSL "https://pypi.org/pypi/$1/$2/json" | python3 -c "
import json, sys
print([u['url'] for u in json.load(sys.stdin)['urls'] if u['filename'] == sys.argv[1]][0])" "$3")
    curl -fsSL -o "$DL/$3" "$url"
  fi
  get "$3" "$4" ""
}
PG=pygame-2.6.1-cp311-cp311-manylinux_2_17_aarch64.manylinux2014_aarch64.whl
NP=numpy-1.26.4-cp311-cp311-manylinux_2_17_aarch64.manylinux2014_aarch64.whl
wheel pygame 2.6.1 "$PG" c31dbdb5d0217f32764797d21c2752e258e5fb7e895326538d82b5f75a0cd856
wheel numpy 1.26.4 "$NP" 7ab55401287bfec946ced39700c053796e7cc0e3acbef09993a9ad2adba6ca6e

JP=jeepney-0.9.0-py3-none-any.whl          # Bluetooth controllers: talks to the system's Bluetooth service
wheel jeepney 0.9.0 "$JP" 97e5714520c16fc0a45695e5365a2e11b81ea79bba796e26f9f1d178cb182683

rm -rf "$OUT"
mkdir -p "$OUT/packages" "$OUT/app"
tar xzf "$DL/$PY" -C "$OUT"
unzip -q "$DL/$PG" -d "$OUT/packages"
unzip -q "$DL/$NP" -d "$OUT/packages"
unzip -q "$DL/$JP" -d "$OUT/packages"
# leave out what the app never uses
cd "$OUT"
rm -rf python/include python/share python/lib/pkgconfig python/lib/libpython* python/lib/libt* python/lib/tcl* python/lib/tk* \
  python/lib/itcl* python/lib/thread*
( cd python/lib/python3.11 && rm -rf site-packages ensurepip idlelib tkinter turtledemo lib2to3 pydoc_data test config-* lib-dynload/_tkinter* )
( cd packages && rm -rf pygame/docs pygame/examples pygame/tests numpy/f2py numpy/distutils numpy/core/include numpy/core/lib bin )
rm -rf packages/pygame-2.6.1.data packages/numpy/random/lib
find packages python -type d \( -name tests -o -name __pycache__ \) -prune -exec rm -rf {} +
find python/bin ! -name python3.11 -type f -delete
find . -type l -delete
SDL=$(cd packages/pygame.libs && ls libSDL2-2-*)
rm "packages/pygame.libs/$SDL"          # the system's own is used instead (see launch.sh)
cd - >/dev/null
cp ../pocketpads/*.py "$OUT/app/"
mkdir "$OUT/app/art" && cp ../pocketpads/art/*.png "$OUT/app/art/"

cp config.json asound.conf icon.png THIRD_PARTY.txt ../LICENSE "$OUT/"
sed "s/@SDL_NAME@/$SDL/" launch.sh > "$OUT/launch.sh"
chmod +x "$OUT/launch.sh" "$OUT/python/bin/python3.11"
du -sh "$OUT"
if [ "${1:-}" = zip ]; then
  V=$(sed -n 's/^VERSION = "\(.*\)"/\1/p' ../pocketpads/main.py)
  rm -f "$B"/*.zip
  ( cd "$B" && zip -qrX "PocketPads-$V-trimui-brick-pro.zip" PocketPads -x "*.DS_Store" )
  ls -lh "$B"/*.zip
fi
