"""Isometric bust (head + shoulders) drawn from a raw Minecraft skin, no render service.

The renders we used (mc-heads, crafatar, visage) all fail in their own way from a
datacenter IP and most of them answer with the default skin instead of an error.
The skin itself always comes from Mojang, so we draw the bust ourselves.

Each texel becomes a parallelogram in an isometric view: the front of the player
on the right plane, their right side on the left plane, the top on top. Drawn back
to front, so later boxes cover earlier ones.
"""
import math
from io import BytesIO

from PIL import Image, ImageDraw

SIZE = 240          # output is SIZE x SIZE, like the old crop_bust
SS = 4              # supersampling, then downscale for clean edges
YAW, PITCH = 45, 25   # degrees, fitted pixel by pixel to the mc-heads busts MineWave used (4-nov)
CY, SY = math.cos(math.radians(YAW)), math.sin(math.radians(YAW))
CP, SP = math.cos(math.radians(PITCH)), math.sin(math.radians(PITCH))
HEAD_PX = 145      # on-screen width of the head, like the old mc-heads busts
TOP_PX = 40
DX = 0             # horizontal nudge, pixels
SHADE = {"top": 1.0, "front": 0.92, "side": 0.78}


def _project(a, d, h, k, ox, oy):
    # a: along the front (left->right as seen), d: depth backwards, h: height up
    return (ox + (a * CY - d * SY) * k, oy + (-(a * SY + d * CY) * SP - h * CP) * k)


def _face(draw, skin, rect, plane, origin, k, ox, oy, shade, grow=0.0, center=None):
    x0, y0, w, hgt = rect
    a0, d0, h0, A, D, H = origin  # box origin and size in model units
    for j in range(hgt):
        for i in range(w):
            r, g, b, al = skin.getpixel((x0 + i, y0 + j))
            if al < 128:
                continue
            if plane == "front":   # d = d0, u -> +a, v -> -h
                quad = [(a0 + i, d0, h0 + H - j), (a0 + i + 1, d0, h0 + H - j),
                        (a0 + i + 1, d0, h0 + H - j - 1), (a0 + i, d0, h0 + H - j - 1)]
            elif plane == "side":  # a = a0, u -> towards the front (-d), v -> -h
                quad = [(a0, d0 + D - i, h0 + H - j), (a0, d0 + D - i - 1, h0 + H - j),
                        (a0, d0 + D - i - 1, h0 + H - j - 1), (a0, d0 + D - i, h0 + H - j - 1)]
            else:                  # top: h = h0 + H, u -> +a, v -> towards the front
                quad = [(a0 + i, d0 + D - j, h0 + H), (a0 + i + 1, d0 + D - j, h0 + H),
                        (a0 + i + 1, d0 + D - j - 1, h0 + H), (a0 + i, d0 + D - j - 1, h0 + H)]
            if grow and center:
                cx, cy, cz = center
                quad = [(cx + (p[0] - cx) * grow, cy + (p[1] - cy) * grow, cz + (p[2] - cz) * grow)
                        for p in quad]
            pts = [_project(p[0], p[1], p[2], k, ox, oy) for p in quad]
            col = (int(r * shade), int(g * shade), int(b * shade), 255)
            draw.polygon(pts, fill=col, outline=col)


def _box(draw, skin, box, uv, k, ox, oy, faces=("top", "side", "front"), grow=0.0):
    """uv: (u, v, W, D, H) in the standard skin layout of a box."""
    u, v, W, D, H = uv
    a0, d0, h0 = box
    rects = {"top": (u + D, v, W, D), "side": (u, v + D, D, H), "front": (u + D, v + D, W, H)}
    center = (a0 + W / 2, d0 + D / 2, h0 + H / 2)
    for f in faces:
        _face(draw, skin, rects[f], f, (a0, d0, h0, W, D, H), k, ox, oy, SHADE[f],
              grow=grow, center=center)


def render_bust(skin_png: bytes, slim: bool = False) -> Image.Image:
    skin = Image.open(BytesIO(skin_png)).convert("RGBA")
    legacy = skin.height == 32
    if legacy:  # 64x32: no second layers, left limbs mirror the right ones
        full = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        full.paste(skin, (0, 0))
        full.paste(skin.crop((40, 16, 56, 32)), (32, 48))
        skin = full
    aw = 3 if slim else 4
    k = HEAD_PX / (8 * (CY + SY)) * SS   # on screen the head is 8*(cos+sin yaw) units wide
    big = SIZE * SS
    canvas = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    # head spans x from 4*CY-8*SY to 12*CY around ox: centre it; top vertex (12, 8, 32) at TOP_PX
    ox = big / 2 - (16 * CY - 8 * SY) / 2 * k + DX * SS
    oy = TOP_PX * SS + ((12 * SY + 8 * CY) * SP + 32 * CP) * k
    # body parts (a, d, h): torso a 4..12, depth 2..6, h 12..24; head a 4..12, d 0..8, h 24..32
    _box(draw, skin, (12, 2, 12), (32, 48, aw, 4, 12), k, ox, oy, faces=("top", "front"))          # left arm
    if not legacy:
        _box(draw, skin, (12, 2, 12), (48, 48, aw, 4, 12), k, ox, oy, faces=("top", "front"), grow=1.06)
    _box(draw, skin, (4, 2, 12), (16, 16, 8, 4, 12), k, ox, oy, faces=("top", "front"))             # torso
    if not legacy:
        _box(draw, skin, (4, 2, 12), (16, 32, 8, 4, 12), k, ox, oy, faces=("top", "front"), grow=1.06)
    _box(draw, skin, (4 - aw, 2, 12), (40, 16, aw, 4, 12), k, ox, oy)                               # right arm
    if not legacy:
        _box(draw, skin, (4 - aw, 2, 12), (40, 32, aw, 4, 12), k, ox, oy, grow=1.06)
    _box(draw, skin, (4, 0, 24), (0, 0, 8, 8, 8), k, ox, oy)                                         # head
    _box(draw, skin, (4, 0, 24), (32, 0, 8, 8, 8), k, ox, oy, grow=1.125)                            # hat
    return canvas.resize((SIZE, SIZE), Image.LANCZOS)
