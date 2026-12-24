# PocketPads on TrimUI's own system (Brick Pro)

PocketPads as an app on the handheld's own Apps screen. Nothing is flashed, and no other system is needed.

**Beta.** Tried on one TrimUI Brick Pro (TG4040) with stock firmware 1.1.1, running from the handheld's internal
storage. Starting it from an SD card uses the same folder layout, but has not been tried yet. Other TrimUI models with the stock
system have not been tried either: [say what happens](https://github.com/prone/pocketpads/issues) if you do.

## Install

1. Download `PocketPads-0.5-trimui-brick-pro.zip` from the [releases page](https://github.com/prone/pocketpads/releases/tag/v0.5) and unzip it.
2. Copy the whole `PocketPads` folder into the `Apps` folder on the handheld's SD card (make `Apps` if it is not there),
   so that the card has `Apps/PocketPads/launch.sh`.
3. Put the card back and open the Apps screen. If PocketPads is not there, restart the handheld.

SELECT + START quits.

**Bluetooth controllers:** switch Bluetooth on in the TrimUI settings before you open PocketPads. There is nothing to pair:
it finds the controller by itself.

**Your own sounds** go in `Apps/PocketPads/data/samples/`. Projects are in `Apps/PocketPads/data/projects/`.

**Updating:** keep the `data` folder: it holds your projects and sounds. Copy it somewhere safe first, because some computers
replace a folder instead of adding to it.

## What has been checked

| | |
|---|---|
| Screen | All six pages have a layout for its 4:3 screen |
| Sound through the speaker | Clean, no dropouts |
| Bluetooth controller | An M-Vave SMC-PAD Pocket's pads |
| Not checked yet | Recording from the microphone, stick effects, USB controllers, sleep and wake |
| Not expected to work | Bluetooth headphones and speakers: the sound goes straight to the built-in sound chip |

If something goes wrong, `data/pocketpads.log` and `data/launch.log` say what happened. Please attach them to a report.

## How it works

`build.sh` makes the folder in `.build/PocketPads`, and `build.sh zip` packs it. It adds Python, pygame, NumPy and jeepney, since the system has no Python.

- The picture and the sound go through the system's own SDL2 (`launch.sh`), which knows this screen.
- `asound.conf` sends the sound straight to the sound chip. The system's shared mixer takes 43 ms of sound at a time, which left gaps.
- `pocketpads/sysbus.py` talks to the system's Bluetooth service.
