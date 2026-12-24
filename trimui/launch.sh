#!/bin/sh
# PocketPads on TrimUI's own system: started from the Apps screen.
# The app brings Python with it; the picture and the sound go through the system's own SDL2, which knows this screen.
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR" || exit 1
LIB=/tmp/pocketpads-lib
SDL=/usr/trimui/lib/libSDL2-2.0.so.0
mkdir -p "$LIB" "$DIR/data"
ln -sf "$SDL" "$LIB/@SDL_NAME@"         # the name pygame looks for
ln -sf "$SDL" "$LIB/libSDL2-2.0.so.0"
export LD_LIBRARY_PATH="$LIB:/usr/trimui/lib:$LD_LIBRARY_PATH"
export PYTHONPATH="$DIR/packages" PYTHONNOUSERSITE=1
export PP_DATA="$DIR/data" PP_UI=handheld PP_SAMPLES_HINT="PocketPads/data/samples/"
export ALSA_CONFIG_PATH="$DIR/asound.conf" PP_ALSA_DIRECT=pocketpads      # see asound.conf
chmod +x "$DIR/python/bin/python3.11" 2>/dev/null
echo 1 > /tmp/stay_awake                # the system must not go to sleep while a beat plays
"$DIR/python/bin/python3.11" "$DIR/app/main.py" > "$DIR/data/launch.log" 2>&1
rm -f /tmp/stay_awake
