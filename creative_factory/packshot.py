"""Packshot: the end card of an ad, described as data and drawn as one PNG per ratio.

The same PNG is the preview in the UI and the end frame of the final video (so what is approved is what is
rendered): the pipeline holds it for DURATION_S seconds with a short fade-in (FADE_S) after the gameplay.

    spec = {"title": "Word Cipher", "tagline": "Crack the hidden phrase", "cta": "PLAY NOW",
            "cta_color": "#2fb34a", "background": "#101a3a", "text_color": "#ffffff",
            "icon": "<Drive file id of the app icon>", "bg_image": "<Drive file id of a background>"}

`icon` and `bg_image` are Drive file ids (or None); the caller resolves them to local files.
"""

import copy
import re
from typing import Optional

from PIL import Image, ImageDraw, ImageFont

FONT = "/usr/share/fonts/opentype/inter/Inter-Bold.otf"
FONT_FALLBACK = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
DURATION_S = 5.0
FADE_S = 0.4
RATIOS = {"9x16": (1080, 1920), "4x5": (1080, 1350), "16x9": (1920, 1080)}

DEFAULTS = {
    "title": "",
    "tagline": "",
    "cta": "PLAY NOW",
    "cta_color": "#2fb34a",
    "background": "#101a3a",
    "text_color": "#ffffff",
    "icon": None,
    "bg_image": None,
}
FIELDS = tuple(DEFAULTS)
_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
_MAX = {"title": 40, "tagline": 70, "cta": 20}
# vertical positions (fraction of the frame height) and icon size (fraction of width for 9:16, of height otherwise)
# The foreground stays inside the unobstructed band of each Drive mask.
LAYOUT = {
    "9x16": dict(icon=.177, icon_size=.19, by="h", title=.414, tagline=.473, cta=.558),
    "4x5": dict(icon=.175, icon_size=.18, by="h", title=.403, tagline=.464, cta=.552),
    "16x9": dict(icon=.18, icon_size=.195, by="h", title=.428, tagline=.505, cta=.602),
}


def new_spec(**kw) -> dict:
    return validate({**DEFAULTS, **kw})


def validate(spec: dict) -> dict:
    unknown = set(spec) - set(FIELDS)
    if unknown:
        raise ValueError(f"unknown packshot fields: {sorted(unknown)}")
    spec = {**DEFAULTS, **spec}
    for key in ("background", "cta_color", "text_color"):
        if not isinstance(spec[key], str) or not _COLOR.match(spec[key]):
            raise ValueError(f"{key} must look like #rrggbb, got {spec[key]!r}")
    for key, limit in _MAX.items():
        if not isinstance(spec[key], str) or len(spec[key]) > limit or "\n" in spec[key]:
            raise ValueError(f"{key} is one line, up to {limit} characters")
    for key in ("icon", "bg_image"):
        if spec[key] is not None and (not isinstance(spec[key], str) or not spec[key]):
            raise ValueError(f"{key} is a Drive file id or empty")
    return spec


def edit_spec(spec: dict, changes: dict) -> dict:
    """A new spec with the changes applied; the old one is untouched, so edits can be undone."""
    return validate({**copy.deepcopy(spec), **changes})


def _rgb(color: str) -> tuple[int, int, int]:
    return int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)


def _font(size: int) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.truetype(FONT, size)
    except OSError:
        return ImageFont.truetype(FONT_FALLBACK, size)


def _fit_font(draw, text: str, max_w: int, size: int, floor: int):
    font = _font(size)
    while draw.textlength(text, font=font) > max_w and size > floor:
        size -= 2
        font = _font(size)
    return font


def _cover(img: Image.Image, w: int, h: int) -> Image.Image:
    scale = max(w / img.width, h / img.height)
    img = img.resize((max(w, round(img.width * scale)), max(h, round(img.height * scale))), Image.LANCZOS)
    left, top = (img.width - w) // 2, (img.height - h) // 2
    return img.crop((left, top, left + w, top + h))


def render_image(spec: dict, w: int, h: int, ratio: str, icon_path: Optional[str] = None,
                 bg_path: Optional[str] = None) -> Image.Image:
    spec = validate(spec)
    L = LAYOUT[ratio]
    if bg_path:
        img = _cover(Image.open(bg_path).convert("RGB"), w, h)
    else:
        img = Image.new("RGB", (w, h), _rgb(spec["background"]))
    cx = round(w * (.47 if w > h else .433))
    usable = int(w * (.80 if w > h else .71))
    d = ImageDraw.Draw(img)
    if icon_path:
        icon = Image.open(icon_path).convert("RGBA")
        side = min(icon.size)  # supplied logos have a margin around the rounded square
        m = int(side * 0.066)
        icon = icon.crop((m, m, side - m, side - m)) if icon.width == icon.height else icon
        size = int((w if L["by"] == "w" else h) * L["icon_size"])
        icon = icon.resize((size, size), Image.LANCZOS)
        mask = Image.new("L", icon.size, 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, *icon.size], int(size * 0.22), fill=255)
        alpha = Image.composite(icon.getchannel("A"), Image.new("L", icon.size, 0), mask)
        img.paste(icon.convert("RGB"), (cx - size // 2, int(h * L["icon"])), alpha)
    text = _rgb(spec["text_color"])
    if spec["title"]:
        font = _fit_font(d, spec["title"], usable, int(h*.063), 3)
        d.text((cx, h * L["title"]), spec["title"], font=font, fill=text, anchor="mm")
    if spec["tagline"]:
        font = _fit_font(d, spec["tagline"], usable, int(h*.036), 3)
        d.text((cx, h * L["tagline"]), spec["tagline"], font=font, fill=text, anchor="mm")
    if spec["cta"]:
        bh = int(h*.08)
        font = _font(int(bh * 0.44))
        bw = max(int(w * 0.5), int(d.textlength(spec["cta"], font=font)) + bh)
        bw = min(bw, usable)
        font = _fit_font(d, spec["cta"], bw - bh//2, int(bh*.44), 3)
        x0, y0 = cx - bw // 2, int(h * L["cta"] - bh / 2)
        d.rounded_rectangle([x0, y0, x0 + bw, y0 + bh], bh // 2, fill=_rgb(spec["cta_color"]))
        d.text((cx, y0 + bh / 2 - 1), spec["cta"], font=font, fill=(255, 255, 255), anchor="mm")
    return img


def render_preview(spec: dict, dst_png: str, w: int, h: int, ratio: str, icon_path: Optional[str] = None,
                   bg_path: Optional[str] = None) -> None:
    """One frame, the same picture the final clip holds, for review."""
    render_image(spec, w, h, ratio, icon_path, bg_path).save(dst_png)
