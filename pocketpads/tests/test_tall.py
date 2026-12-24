"""The tall layout for squarer screens (4:3, as on the TrimUI Brick Pro): which screens get it, that BEAT fits,
that a touch lands on what is drawn, and that a wide screen is left alone.
Runs the whole app without a screen or sound, in a copy."""
import os
import shutil
import sys
import tempfile

src = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(__file__), ".."))
app = os.path.join(tempfile.mkdtemp(), "app")
shutil.copytree(src, app, ignore=shutil.ignore_patterns("projects", "state.json", "samples", "_vendor", "*.log"))
os.environ.update(SDL_VIDEODRIVER="dummy", PP_NOAUDIO="1", PP_NOMIDI="1", PP_WINDOW="1024x768", PP_SCRIPT=os.devnull,
                  PP_UI="handheld", PP_TOUCH="0")
sys.path.insert(0, app)
import pygame, main
a = main.App(); e = a.eng
def size(w, h):
    a.screen = pygame.Surface((w, h)); a.display = pygame.display.set_mode((w, h)); a.W, a.H = w, h; a.lay_out()
def tap(lx, ly, f=1): a.touch_down(f, a.ox + lx * a.u, a.oy + ly * a.u); a.touch_up(f)

# which screens are tall, and that the page always fits on them
for (w, h), tall in (((1280, 720), False), ((1024, 768), True), ((640, 480), True), ((720, 480), True), ((720, 720), True)):
    size(w, h)
    assert a.tall == tall, (w, h)
    assert a.oy >= 0 and a.oy + a.LH * a.u <= h + 0.01, (w, h)
    if not tall:
        assert a.LH == 360 and a.dlg_dy == 0 and a.grid_geom() == (96, 46, 33.5, 17.8)
    for a.page in range(len(main.PAGES)):
        for a.beat_name in (False, True):
            a.frame = []; a.draw()
a.beat_name = False

size(1024, 768)
gx, gy, cw, rh = a.grid_geom()
assert rh > 23 and gy + 16 * rh <= a.LH - main.TALL_HELP + 0.01 and gx + 16 * cw <= 640
# names, and the help lines, stay inside their space
wide = lambda s, font: a.fonts[font].size(s)[0] / a.u     # noqa: E731
for p in e.pads:
    assert 8 + wide("%02d %s" % (64, p.name[:8]), "m") <= gx - 14, p.name
a.page = main.PAGES.index("BEAT")
for a.beat_name in (False, True):
    for a.sel in (0, 7, 8, 15):
        a.frame = []; a.draw()
        for (x, y, w, h), ops in a.areas:
            for op in ops:
                if op[0] == a._text and y >= a.LH - main.TALL_HELP:
                    assert wide(op[1], op[4]) <= 628, op[1]
a.beat_name = False

# BEAT by touch: the first and last row and step, and the names
pat = e.patterns[e.cur_pat]
for r, s in ((0, 0), (3, 5), (15, 15)):
    pat["steps"][r][s] = 0
    tap(gx + cw * s + 10, gy + rh * r + 8)
    assert (a.sel, a.cur_step) == (r, s) and pat["steps"][r][s], (a.sel, a.cur_step)
tap(40, gy + rh * 9 + 8); assert a.sel == 9 and a.beat_name
# a dialog is drawn in the middle, and answers there
done = []
a.confirm = ("SURE?", lambda: done.append(1)); tap(320, 170 + a.dlg_dy); assert done == [1]
for w, h in ((1024, 768), (720, 480)):
    size(w, h)
    end = a.LH - 30                                 # where the button help starts
    # PLAY: the corner pads
    tap(6 + 20, 15); assert main.PAGES[a.page] == "PLAY"
    pw, ph, px = a.play_geom(); assert 34 + 4 * ph <= end + 4 and 8 + 4 * pw <= px
    for (c, r), pad in (((0, 3), 0), ((3, 0), 15), ((1, 2), 5)):
        for dx, dy in ((2, 2), (pw - 6, ph - 6)):
            tap(8 + c * pw + dx, 34 + r * ph + dy); assert a.sel == pad, (pad, a.sel)
    # SONG: every slot of the chain, and the rows
    a.page = main.PAGES.index("SONG"); e.song = [0] * main.SONG_SLOTS
    ys, rh, line = a.song_geom(); assert 92 + 4 * line <= ys["COPY PATTERN"] and ys["LENGTH"] + rh <= end
    for i in (0, 15, 16, main.SONG_SLOTS - 1):
        a.song_row = 0; tap(20 + (i % 16) * 37.6 + 5, 92 + (i // 16) * line + 5); assert a.song_cur == i
    tap(40, ys["LENGTH"] + 5); assert a.SONG_ROWS[a.song_row] == "LENGTH"
    e.song = []
    # SOUND, FX, PROJ: the first and last row shown
    a.page = main.PAGES.index("SOUND"); _, y0, pitch, shown = a.sound_geom(); assert y0 + pitch * shown <= end and shown >= 10
    a.sound_row = 1; tap(40, y0 + pitch * (shown - 1) + 3); assert a.sound_row == shown
    a.sound_row = 5; tap(40, y0 + 3); assert a.sound_row == 1
    a.page = main.PAGES.index("FX")
    for i, name in enumerate(a.FX_ROWS):
        y, pitch = a.fx_y(i, name); tap(40, y + pitch / 2); assert a.fx_row == i and y + pitch <= end
    a.page = main.PAGES.index("PROJ"); pitch, shown = a.proj_geom(); assert 34 + pitch * shown <= end
    a.proj_row = 0; tap(40, 34 + pitch * (shown - 1) + 3); assert a.proj_row == shown - 1
    # a list fills the height; its last row answers, and beside it closes it
    n = a.list_rows(); assert 66 + n * 20 <= 317 + a.ex - 8
    a.picker = {"title": "T", "items": [("item %d" % i, i) for i in range(40)], "idx": 0}
    a.draw(); tap(300, 66 + (n - 1) * 20 + 8); assert a.picker["idx"] == n - 1
    tap(20, 200); assert not a.picker
    # every stick label stays off the dial and in its panel, whatever effect is chosen
    a.page = main.PAGES.index("FX")
    for name in a.STICK_FX:
        a.stick_fx = {k: name for k in a.stick_fx}; a.frame = []; a.draw()
        for (x, y, _, _), ops in a.areas:
            for op in ops:
                if op[0] == a._text and op[1] in a.STICK_FX[name] and op[2] > 300 and op[6] != "c":
                    assert wide(op[1], op[4]) <= 46, (op[1], op[4])
print("ALL TALL OK")
