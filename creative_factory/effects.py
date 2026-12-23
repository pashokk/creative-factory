"""Basic video edits described as data and compiled to one ffmpeg filter graph.

An edit list is plain JSON, so a person, a script or an agent can write and change it:

    [{"type": "border_glow", "start": 3.2, "end": 4.6, "color": "#ff1e1e"},
     {"type": "sign", "start": 3.4, "end": 4.6, "text": "FAIL"},
     {"type": "text_tile", "start": 8, "end": 11, "text": "Can you solve it?"}]

Times are seconds on the output timeline. Every edit is an overlay with its own start
and end, so edits never change the video length.
"""

import re
import subprocess
from pathlib import Path
from typing import Optional

FONT_BOLD = "/usr/share/fonts/opentype/inter/Inter-Black.otf"
FONT_FALLBACK = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
KINDS = ("zoom", "border_glow", "sign", "text_tile")


def _font() -> str:
    return FONT_BOLD if Path(FONT_BOLD).exists() else FONT_FALLBACK


def _hex(color: str) -> tuple[int, int, int]:
    if not _COLOR.match(color):
        raise ValueError(f"color must look like #rrggbb, got {color!r}")
    return int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)


def _text(s: str) -> str:
    """Escape for a single-quoted drawtext value."""
    if len(s) > 60 or "\n" in s:
        raise ValueError("on-screen text is one line, up to 60 characters")
    s = s.replace("'", "\u2019")  # a straight quote cannot be escaped inside a quoted filter value
    return re.sub(r"([\\:%])", r"\\\1", s)


def _window(e: dict) -> tuple[float, float]:
    start, end = float(e["start"]), float(e["end"])
    if not 0 <= start < end:
        raise ValueError(f"bad time window {start}-{end}")
    return start, end


def _border_glow(e: dict, i: int, w: int, h: int, fps: int) -> tuple[str, str]:
    """Soft coloured vignette that fades in and out, optionally pulsing.

    The glow is smooth, so it is computed at a quarter of the size and scaled up (geq is slow per pixel)."""
    start, end = _window(e)
    r, g, b = _hex(e.get("color", "#ff1e1e"))
    sw, sh = max(8, w // 4), max(8, h // 4)
    depth = max(2, int(min(sw, sh) * float(e.get("width", 0.14))))
    strength = float(e.get("strength", 0.6))
    fade = min(float(e.get("fade", 0.25)), (end - start) / 2)
    pulse = f"(0.82+0.18*sin(2*PI*{float(e.get('pulse_hz', 2.5))}*T))" if e.get("pulse", True) else "1"
    dur = end - start
    # T inside geq is the time on the source, which starts at 0 and is shifted to `start`.
    env = f"clip(min(T/{fade},({dur}-T)/{fade}),0,1)"
    edge = f"clip(1-min(min(X,{sw}-X),min(Y,{sh}-Y))/{depth},0,1)"
    alpha = f"255*{strength}*pow({edge},1.8)*{env}*{pulse}"
    chain = (
        f"color=c=black:s={sw}x{sh}:r={fps}:d={dur},format=rgba,"
        f"geq=r={r}:g={g}:b={b}:a='{alpha}',scale={w}:{h},setpts=PTS+{start}/TB[g{i}]"
    )
    return chain, f"overlay=eof_action=pass:format=auto"


def _sign(e: dict, i: int, w: int, h: int, fps: int) -> tuple[str, str]:
    """Road-sign style badge (octagon like STOP, or circle) with text, popping in."""
    start, end = _window(e)
    r, g, b = _hex(e.get("color", "#d7191f"))
    size = int(min(w, h) * min(.43,float(e.get("size", 0.5)))) // 2 * 2
    text = _text(e.get("text", "FAIL"))
    shape = e.get("shape", "octagon")
    if shape not in ("octagon", "circle"):
        raise ValueError("sign shape is octagon or circle")
    c = size / 2
    # normalised distance from centre, 1.0 at the shape edge
    dx, dy = f"abs(X-{c})/{c}", f"abs(Y-{c})/{c}"
    if shape == "octagon":
        d = f"max(max({dx},{dy}),({dx}+{dy})/1.4142)"
    else:
        d = f"hypot({dx},{dy})"
    ring_in, ring_out = 0.84, 1.0
    cover = f"clip(({ring_out}-{d})*{c}*0.7,0,1)"  # anti-aliased outer edge
    white = f"if(gt({d},{ring_in}),255,0)"
    fs = int(size * (0.30 if len(e.get("text", "FAIL")) <= 5 else 0.20))
    fs = min(fs, int(size*.78/max(1,len(e.get("text","FAIL")))))
    pop = f"{size}*(1+0.3*exp(-9*t))"
    fade = min(0.15, (end - start) / 2)
    chain = (
        f"color=c=black:s={size}x{size}:r={fps}:d={end - start},format=rgba,"
        f"geq=r='if(gt({white},0),255,{r})':g='if(gt({white},0),255,{g})':b='if(gt({white},0),255,{b})':a='255*{cover}',"
        f"drawtext=fontfile={_font()}:text='{text}':fontcolor=white:fontsize={fs}:"
        f"x=(w-text_w)/2:y=(h-text_h)/2,"
        f"fade=t=in:st=0:d={fade}:alpha=1,fade=t=out:st={end - start - fade}:d={fade}:alpha=1,"
        f"scale=w='{pop}':h='{pop}':eval=frame,setpts=PTS+{start}/TB[g{i}]"
    )
    y = max(.35, min(.45, float(e.get("y", .4))))
    return chain, f"overlay=x=(W-w)/2:y=H*{y}-h/2:eof_action=pass:format=auto"


def _text_tile(e: dict, i: int, w: int, h: int, fps: int) -> tuple[str, str]:
    """Caption tile: a rounded-feel dark band with text, at top, middle or bottom."""
    start, end = _window(e)
    text = _text(e["text"])
    pos = {"top": 0.23, "middle": 0.39, "bottom": 0.48}[e.get("position", "bottom")]
    fs = int(min(w, h) * float(e.get("size", 0.07)))
    fs = min(fs, int(h * .055), int(w * .65 / max(1,len(e["text"]))))
    pad = int(fs * 0.5)
    bg_r, bg_g, bg_b = _hex(e.get("bg", "#000000"))
    opacity = float(e.get("opacity", 0.7))
    fade = min(0.2, (end - start) / 2)
    th = fs + pad * 2
    chain = (
        f"color=c=0x{bg_r:02x}{bg_g:02x}{bg_b:02x}@{opacity}:s={w}x{th}:r={fps}:d={end - start},format=rgba,"
        f"drawtext=fontfile={_font()}:text='{text}':fontcolor={e.get('color', '#ffffff')}:fontsize={fs}:"
        f"x=w*.433-text_w/2:y=(h-text_h)/2,"
        f"fade=t=in:st=0:d={fade}:alpha=1,fade=t=out:st={end - start - fade}:d={fade}:alpha=1,"
        f"setpts=PTS+{start}/TB[g{i}]"
    )
    return chain, f"overlay=x=0:y=H*{pos}-h/2:eof_action=pass:format=auto"


def _zoom(e, i, w, h, fps):
    start, end = _window(e)
    scale, x, y = (float(e.get(k, d)) for k, d in (("scale", 1.18), ("x", .5), ("y", .5)))
    if not (1 <= scale <= 1.5 and 0 <= x <= 1 and 0 <= y <= 1 and end <= 60):
        raise ValueError("Zoom needs 1–1.5× magnification and normalized coordinates")
    # One output per input frame. Ease back to full view at both boundaries.
    z = f"1+{scale-1}*pow(sin(PI*clip((on/{fps}-{start})/{end-start},0,1)),2)"
    return (f"zoompan=z='{z}':x='(iw-iw/zoom)*{x}':y='(ih-ih/zoom)*{y}':"
            f"d=1:s={w}x{h}:fps={fps},setsar=1", None)


_BUILDERS = {"zoom": _zoom, "border_glow": _border_glow, "sign": _sign, "text_tile": _text_tile}


def validate(edits: list[dict], max_end: float | None = None) -> list[dict]:
    """Check an edit list (types, colours, text, time windows); returns it unchanged."""
    if not isinstance(edits, list):
        raise ValueError("effects must be a list")
    for e in edits:
        if not isinstance(e, dict) or e.get("type") not in _BUILDERS:
            raise ValueError(f"unknown effect {e.get('type') if isinstance(e, dict) else e!r}; known: {', '.join(KINDS)}")
        _BUILDERS[e["type"]](e, 0, 1080, 1920, 30)  # raises ValueError on bad times, colours, text or shape
        if max_end is not None and float(e["end"]) > max_end + 1e-6:
            raise ValueError(f"{e['type']} ends at {float(e['end']):g}s, after the gameplay ({max_end:g}s)")
    return edits


def graph(edits: list[dict], src: str, dst: str, width: int, height: int, fps: int = 30) -> str:
    """Filter graph pieces that overlay every edit on the labelled stream `src`, ending in `dst`.

    With no edits it is just a pass-through. The overlays are generated inside the graph, so no extra inputs."""
    if not edits:
        return f"[{src}]null[{dst}]"
    parts, last = [], src
    for i, e in enumerate(edits):
        kind = e.get("type")
        if kind not in _BUILDERS:
            raise ValueError(f"unknown edit type {kind!r}; known: {', '.join(KINDS)}")
        chain, ov = _BUILDERS[kind](e, i, width, height, fps)
        out = dst if i == len(edits) - 1 else f"fx{i}"
        if ov is None:
            parts.append(f"[{last}]{chain}[{out}]")
            last = out
            continue
        parts.append(chain.replace(f"[g{i}]", f"[fxg{i}]"))
        parts.append(f"[{last}][fxg{i}]{ov}[{out}]")
        last = out
    return ";".join(parts)


def build_filter(edits: list[dict], width: int, height: int, fps: int = 30, pre: str = "") -> str:
    """One filter_complex that applies every edit in order. Input [0:v] is scaled to width x height and fps; output is [vout]."""
    base = f"[0:v]{pre + ',' if pre else ''}scale={width}:{height},fps={fps},setsar=1[base]"
    if not edits:
        return base.replace("[base]", "[vout]")
    return base + ";" + graph(edits, "base", "vout", width, height, fps)


def render(
    src: str,
    dst: str,
    edits: list[dict],
    width: int,
    height: int,
    fps: int = 30,
    start: Optional[float] = None,
    end: Optional[float] = None,
    crf: int = 20,
    pre: str = "",
    audio: bool = True,
) -> None:
    """Apply the edits and write an MP4. Audio is copied from the source unless audio=False.

    `pre` is an ffmpeg filter run before scaling, e.g. a crop that removes the status bar."""
    cmd = ["ffmpeg", "-v", "error", "-y"]
    if start is not None:
        cmd += ["-ss", str(start)]
    if end is not None:
        cmd += ["-to", str(end)]
    cmd += [
        "-i", src,
        "-filter_complex", build_filter(edits, width, height, fps, pre),
        "-map", "[vout]",
        *(["-map", "0:a?", "-c:a", "copy"] if audio else ["-an"]),
        "-r", str(fps),
        "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf), "-pix_fmt", "yuv420p",
        dst,
    ]
    subprocess.run(cmd, check=True)
