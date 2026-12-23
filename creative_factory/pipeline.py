"""Render pipeline: Drive inputs -> hook, voiceover, music, end card -> 9:16 and 4:5 ads -> QA -> Drive.

Everything a job needs is a Drive file id, so the service holds no state between
jobs beyond the registry cache. Steps report progress through a callback.
"""

import math
import os
from pathlib import Path
import re
import subprocess
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Callable, Optional

from PIL import Image, ImageDraw, ImageFont

from . import angles as angles_mod
from . import destinations, effects, elevenlabs, naming, packshot, qa, sizing, subtitles
from .drive import Drive
from .registry import Registry

FONT = "/usr/share/fonts/opentype/inter/Inter-Bold.otf"
if not os.path.isfile(FONT):
    FONT = packshot.FONT_FALLBACK
ENDCARD_S = packshot.DURATION_S  # the end card and the packshot are both 5 s
VIDEO_FOLDERS = ("Videos", "Video")
FPS = 30
INTRO_S = 4
PRESET = "medium"  # x264 preset of the final files; tests use a faster one
RATIOS = {"9x16": (1080, 1920), "4x5": (1080, 1350), "16x9": (1920, 1080)}
MIN_TOTAL_S, MAX_TOTAL_S = 30, 58  # never 60 s; one second of slack under the 59 s limit
Progress = Callable[[str], None]


@dataclass
class JobSpec:
    game_folder_id: str
    game: str
    concept: str
    footage_id: str
    logo_id: str
    endcard_bg_id: Optional[str] = None
    manual_prefix: Optional[str] = None
    lang: str = "EN"
    trim_start: float = 0.0
    trim_len: float = 40.0
    crop_top_pct: float = 4.0
    crop_bottom_pct: float = 0.0
    hook: str = ""
    lines: list = field(default_factory=list)  # [{"start": seconds, "text": str}]
    voice_id: str = ""
    music_prompt: str = ""
    ratios: list = field(default_factory=lambda: ["9x16", "4x5"])
    subtitles: str = "pop"  # off | pop | clean
    limit_mb: float = sizing.DEFAULT_LIMIT_MB
    # Angles (see angles.py). No `angles` = the single creative described by the fields above (angle 1,
    # old end card). With angles, each carries its own hook, voiceover, cut, effects, ...; fields it leaves
    # out come from the top-level ones, and the end card is the approved packshot of that angle.
    intro_voice: str = ""
    soft_launch: bool = False
    destination_id: str = ""
    manual_id: Optional[int] = None
    first_version: Optional[int] = None
    dense_voice: bool = False
    angle_count: int = 1  # the wizard sends 3 by default; a stored old job has no angles, so it counts as 1
    angles: list = field(default_factory=list)
    packshots: dict = field(default_factory=dict)  # {"1": packshot spec, ...}, filled in by the server from an approved draft


def validate(spec: JobSpec) -> list[str]:
    problems = []
    if (spec.destination_id or spec.manual_id is not None or spec.first_version is not None) and not spec.angles:
        problems.append("Destination options require angles")
    if spec.manual_id is not None and (type(spec.manual_id) is not int or not 1 <= spec.manual_id <= 999):
        problems.append("Invalid creative ID")
    if spec.destination_id and (spec.manual_prefix or spec.manual_id is not None):
        problems.append("Existing folders keep their original prefix and ID")
    if spec.first_version is not None and (type(spec.first_version) is not int or not 1 <= spec.first_version <= 100 - max(1,len(spec.angles))):
        problems.append("Choose versions within v1–v99")
    for name in ("game_folder_id", "game", "concept", "footage_id", "logo_id"):
        if not getattr(spec, name):
            problems.append(f"{name} is required")
    resolved = angles_mod.resolve(spec)
    if spec.angles and spec.angle_count != len(spec.angles):
        problems.append(f"angle_count is {spec.angle_count} but {len(spec.angles)} angles were given")
    if spec.soft_launch:
        if not spec.angles:
            problems.append("Soft launch requires angles and approved packshots")
        if type(spec.limit_mb) not in (int, float) or not 20 <= spec.limit_mb <= 30:
            problems.append("Choose a limit from 20 to 30 MB")
        for a in resolved:
            if not isinstance(a.intro_voice, str) or len(a.intro_voice) > 160:
                problems.append("Intro voiceover must be at most 160 characters")
            if not a.intro_id and not a.hook.strip():
                problems.append(f"v{a.version}: add hook text or a four-second clip")
            if not isinstance(a.intro_id, str):
                return ["Invalid intro file ID"]
            if a.intro_id and not re.fullmatch(r"[a-zA-Z0-9_-]+", a.intro_id):
                problems.append("Invalid intro file ID")
            if not spec.dense_voice and any(type(line.get("start")) not in (int, float) or not 0 <= line["start"] < a.trim_len
                   for line in a.lines):
                problems.append(f"v{a.version}: start voice lines within gameplay")
        problems += angles_mod.validate(resolved, ENDCARD_S, MIN_TOTAL_S, 59, intro_s=INTRO_S)
    else:
        problems += angles_mod.validate(resolved, ENDCARD_S, MIN_TOTAL_S, MAX_TOTAL_S)
    if spec.angles:
        missing = [str(a.version) for a in resolved if str(a.version) not in spec.packshots]
        if missing:
            problems.append(f"no approved packshot for angle {', '.join(missing)}")
        else:
            for key, ps in spec.packshots.items():
                try:
                    packshot.validate(ps)
                except ValueError as e:
                    problems.append(f"packshot v{key}: {e}")
    if not spec.ratios or any(r not in RATIOS for r in spec.ratios):
        problems.append(f"ratios must be among {sorted(RATIOS)}")
    if spec.subtitles not in subtitles.STYLES:
        problems.append(f"subtitles must be one of {', '.join(subtitles.STYLES)}")
    if not re.fullmatch(r"[A-Z]{2}", spec.lang):
        problems.append("language must be two capital letters, e.g. EN")
    return problems


def _run(*cmd: str) -> None:
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode:
        raise RuntimeError(f"{cmd[0]} failed: {p.stderr.strip()[-600:]}")


def _fit(w: int, h: int) -> str:
    """Filter graph: input 0 fitted inside w x h over its own blurred, cropped copy."""
    return (f"[0:v]split[a][b];[a]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},"
            f"gblur=sigma=40[bg];[b]scale={w}:{h}:force_original_aspect_ratio=decrease[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1")


def endcard_frames(logo_path: str, title: str, out_dir: str, bg_path: Optional[str] = None,
                   w: int = 1080, h: int = 1920) -> None:
    """Logo, two-tone title and a pulsing down-arrow; no button."""
    os.makedirs(out_dir, exist_ok=True)
    if bg_path:
        bg = Image.open(bg_path).convert("RGB").resize((w, h), Image.LANCZOS)
    else:
        bg = Image.new("RGB", (w, h))
        d = ImageDraw.Draw(bg)
        for y in range(h):
            t = y / h
            d.line([(0, y), (w, y)], fill=(int(235 - 25 * t), int(238 - 20 * t), int(245 - 15 * t)))
    logo = Image.open(logo_path).convert("RGB")
    side = min(logo.size)  # the supplied logo has a margin around the rounded square
    m = int(side * 0.066)
    logo = logo.crop((m, m, side - m, side - m)).resize((560, 560), Image.LANCZOS)
    mask = Image.new("L", logo.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, *logo.size], 125, fill=255)
    bg.paste(logo, ((w - 560) // 2, 470), mask)
    d = ImageDraw.Draw(bg)
    first, _, rest = title.partition(" ")
    size = 122
    font = ImageFont.truetype(FONT, size)
    while d.textlength(title, font=font) > 750 and size > 10:
        size -= 4
        font = ImageFont.truetype(FONT, size)
    if rest:
        a, b = first + " ", rest
    else:
        a, b = title, ""
    wa, wb = d.textlength(a, font=font), d.textlength(b, font=font)
    x = 468 - (wa + wb) / 2
    d.text((x, 1130), a, font=font, fill=(18, 40, 84), anchor="lm")
    if b:
        d.text((x + wa, 1130), b, font=font, fill=(42, 118, 208), anchor="lm")
    for n in range(int(ENDCARD_S * FPS)):
        frame = bg.copy()
        layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        ld = ImageDraw.Draw(layer)
        for i in range(4):
            phase = (n / FPS) / 1.2 - i / 4 * 0.6  # a wave running down the stack
            alpha = 0.25 + 0.75 * max(0.0, math.cos((phase % 1.0) * 2 * math.pi - math.pi)) ** 2
            y = 1560 + i * 72
            col = (120 - i * 25, 170 - i * 25, 235, int(255 * alpha))
            ld.line([(480, y), (540, y + 46), (600, y)], fill=col, width=26, joint="curve")
        frame.paste(layer, (0, 0), layer)
        frame.save(os.path.join(out_dir, f"{n:03d}.png"))


def place_lines(lines: list, durations: list[float], gap: float = 0.3) -> list[float]:
    """Start time per line: as requested, but never before the previous line ends."""
    starts, end = [], 0.0
    for line, dur in zip(lines, durations):
        start = max(float(line["start"]), end + gap if starts else 0.0)
        starts.append(start)
        end = start + dur
    return starts


def dense_starts(durations, begin, end, intro=False):
    """Balance measured pauses, including the tail, without changing voice speed."""
    start = max(begin + .3, durations[0] + .5 if intro else 0)
    speech = durations[int(intro):]
    if not speech:
        raise ValueError("Add gameplay narration or turn off continuous narration.")
    pause = (end - start - sum(speech)) / len(speech)
    if pause < .15:
        raise ValueError("Narration reaches the packshot. Shorten the script or extend gameplay.")
    if pause > 2.5:
        extra = math.ceil((pause - 1) * len(speech) * 2)
        raise ValueError(f"Voiceover too short ({pause:.1f}s gaps). Add about {extra} words, "
                         "shorten gameplay or turn off continuous narration for intentional pauses.")
    times = [.25] if intro else []
    for duration in speech:
        times.append(start)
        start += duration + pause
    return times


def _duration(path: str) -> float:
    p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                       capture_output=True, text=True, check=True)
    return float(p.stdout)


def build_audio(spec: JobSpec, work: str, total_s: float, out: str, say: Progress) -> tuple[list[str], list]:
    """Mixes the voiceover (and music); returns (warnings, word timings in final-video seconds)."""
    warnings: list[str] = []
    paths, line_words = [], []
    lines = [dict(line, start=0) for line in spec.lines] if spec.dense_voice else spec.lines
    if spec.soft_launch:
        lines = [dict(line, start=INTRO_S + float(line["start"])) for line in lines]
        if spec.intro_voice.strip():
            lines.insert(0, {"start": 0.25, "text": spec.intro_voice.strip()})
    for i, line in enumerate(lines):
        say(f"Voiceover line {i + 1} of {len(lines)}")
        mp3 = os.path.join(work, f"vo{i}.mp3")
        text = line["text"].strip()
        try:
            words = elevenlabs.speech_with_timestamps(text, spec.voice_id, mp3)
        except (elevenlabs.ElevenLabsError, KeyError, ValueError):
            elevenlabs.speech(text, spec.voice_id, mp3)  # no alignment: captions are estimated
            words = []
        paths.append(mp3)
        line_words.append(words or subtitles.estimate_words(text, _duration(mp3)))
    durations = [_duration(p) for p in paths]
    starts = place_lines(lines, durations)
    if spec.dense_voice and durations:
        intro = bool(spec.soft_launch and spec.intro_voice.strip())
        begin = INTRO_S if spec.soft_launch else 0
        starts = dense_starts(durations, begin, total_s - ENDCARD_S, intro)

    if spec.soft_launch:
        if starts and starts[-1] + _duration(paths[-1]) > total_s - ENDCARD_S:
            raise ValueError("Narration reaches the packshot. Shorten the script or start lines earlier.")
    words_abs = [(w, start + ws, start + we) for start, ws_list in zip(starts, line_words) for w, ws, we in ws_list]
    if starts and starts[-1] + _duration(paths[-1]) > total_s:
        warnings.append("The last voiceover line runs past the end of the video and is cut off.")
    music_path = None
    if spec.music_prompt.strip():
        say("Generating music")
        try:
            music_path = os.path.join(work, "music.mp3")
            elevenlabs.music(spec.music_prompt, total_s, music_path)
        except elevenlabs.ElevenLabsError as e:
            music_path = None
            warnings.append(f"Music skipped, the ad has voiceover only: {e}")
    else:
        warnings.append("No music prompt given, the ad has voiceover only.")
    inputs, filters, labels = [], [], []
    for i, (p, start) in enumerate(zip(paths, starts)):
        inputs += ["-i", p]
        ms = int(start * 1000)
        filters.append(f"[{i}:a]adelay={ms}|{ms},aformat=sample_rates=48000:channel_layouts=stereo[v{i}]")
        labels.append(f"[v{i}]")
    filters.append("".join(labels) + f"amix=inputs={len(paths)}:normalize=0,apad=whole_dur={total_s}[vo]")
    if music_path:
        inputs += ["-i", music_path]
        k = len(paths)
        filters.append(f"[{k}:a]aformat=sample_rates=48000:channel_layouts=stereo,volume=0.25,"
                       f"afade=t=out:st={total_s - 2}:d=2,apad=whole_dur={total_s}[m]")
        filters.append("[vo][m]amix=inputs=2:normalize=0[a]")
    else:
        filters.append("[vo]anull[a]")
    _run("ffmpeg", "-y", *inputs, "-filter_complex", ";".join(filters), "-map", "[a]",
         "-t", str(total_s), "-c:a", "aac", "-b:a", "128k", out)
    return warnings, words_abs


def hook_copy(text, path):
    import textwrap
    lines = textwrap.wrap(text.replace(chr(92)+"n", " "), width=17)
    if not lines or len(lines) > 5:
        raise ValueError("Shorten the hook to five lines")
    Path(path).write_text(chr(10).join(lines), encoding="utf-8")
    size = 76
    while max(ImageFont.truetype(FONT, size).getlength(line) for line in lines) > 726:
        size -= 2
    return size


def _hook_filter(spec: JobSpec, hook_file: str) -> str:
    if not spec.hook.strip():
        return ""
    size = hook_copy(spec.hook, hook_file)
    return (f",drawtext=fontfile={FONT}:textfile={hook_file}:expansion=none:fontsize={size}:fontcolor=white:"
            f"x=468-text_w/2:y=368:box=1:boxcolor=0x173466@0.88:boxborderw=34:enable='lt(t,3.5)'")


def _gameplay_chain(spec: JobSpec, hook: str) -> str:
    """Crop, fps, blurred 9:16 fit and hook on input 0; ends at label [g]."""
    top, bottom = spec.crop_top_pct / 100, spec.crop_bottom_pct / 100
    crop = f"crop=iw:ih*{1 - top - bottom:.4f}:0:ih*{top:.4f}"
    return f"[0:v]{crop},fps={FPS}[c];[c]{_fit(1080, 1920).replace('[0:v]', '', 1)}{hook}[g]"


def render_master(spec: JobSpec, footage: str, frames_dir: str, audio: str, out: str, total_s: float,
                  ass_path: Optional[str] = None) -> None:
    hook = _hook_filter(spec, os.path.join(os.path.dirname(out), "hook.txt"))
    gameplay = _gameplay_chain(spec, hook)
    fc = (f"{gameplay};[1:v]fps={FPS},setsar=1,fade=t=in:d=0.4[p];[g][p]concat=n=2:v=1:a=0[vc]")
    if ass_path:  # captions over the whole master, end card included
        escaped = ass_path.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
        fc += f";[vc]ass='{escaped}'[vout]"
    else:
        fc += ";[vc]null[vout]"
    kbps = sizing.video_bitrate(total_s, spec.limit_mb) // 1000
    _run("ffmpeg", "-y", "-ss", str(spec.trim_start), "-t", str(spec.trim_len), "-i", footage,
         "-framerate", str(FPS), "-i", os.path.join(frames_dir, "%03d.png"), "-i", audio,
         "-filter_complex", fc, "-map", "[vout]", "-map", "2:a", "-c:v", "libx264", "-preset", "medium",
         "-b:v", f"{kbps}k", "-maxrate", f"{kbps}k", "-bufsize", f"{2 * kbps}k", "-pix_fmt", "yuv420p",
         "-c:a", "copy", "-movflags", "+faststart", "-t", str(total_s), out)


def resize(master: str, ratio: str, out: str, limit_mb: float) -> None:
    w, h = RATIOS[ratio]
    kbps = sizing.video_bitrate(qa.probe(master).duration_s, limit_mb) // 1000
    _run("ffmpeg", "-y", "-i", master, "-filter_complex", _fit(w, h) + "[v]", "-map", "[v]", "-map", "0:a",
         "-c:v", "libx264", "-preset", "medium", "-b:v", f"{kbps}k", "-maxrate", f"{kbps}k",
         "-bufsize", f"{2 * kbps}k", "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", out)


def run_job(spec: JobSpec, drive: Drive, registry: Registry, work: str, say: Progress,
            today: Optional[date] = None) -> dict:
    """Returns {"folder_id", "folder_url", "prefix", "creative_id", "files", "warnings"}."""
    problems = validate(spec)
    if problems:
        raise ValueError("; ".join(problems))
    today = today or date.today()
    os.makedirs(work, exist_ok=True)
    if not angles_mod.is_legacy(spec):
        return run_angles_job(spec, drive, registry, work, say, today)

    say("Reserving the creative id")
    prefix, creative_id = registry.reserve(spec.game, spec.manual_prefix)

    say("Downloading footage and assets from Drive")
    footage = drive.download(spec.footage_id, os.path.join(work, "footage.mp4"))
    logo = drive.download(spec.logo_id, os.path.join(work, "logo"))
    bg = drive.download(spec.endcard_bg_id, os.path.join(work, "endcard_bg")) if spec.endcard_bg_id else None
    source = qa.probe(footage)
    if spec.trim_start + spec.trim_len > source.duration_s + 0.1:
        raise ValueError(f"footage is {source.duration_s:.1f}s long; start {spec.trim_start:g}s + "
                         f"length {spec.trim_len:g}s runs past the end")

    total = spec.trim_len + ENDCARD_S
    say("Building the end card")
    frames = os.path.join(work, "endcard")
    endcard_frames(logo, re.sub(r"\s*\(.*\)$", "", spec.game), frames, bg)
    audio = os.path.join(work, "audio.m4a")
    warnings, words = build_audio(spec, work, total, audio, say)
    ass_path = None
    if spec.subtitles != "off" and words:
        ass_path = os.path.join(work, "subs.ass")
        with open(ass_path, "w", encoding="utf-8") as f:
            f.write(subtitles.ass_document(words, spec.subtitles))

    say("Rendering the 9:16 master")
    master = os.path.join(work, "master.mp4")
    render_master(spec, footage, frames, audio, master, total, ass_path)

    say("Creating the Drive folder")
    folder_name = naming.folder_name(prefix, creative_id, spec.concept, today)
    creatives = drive.ensure_path(spec.game_folder_id, str(today.year), "Creatives")
    videos = drive.find_folder_ci(creatives, VIDEO_FOLDERS)  # games set up with Creatives/Videos keep videos there
    folder_id = drive.ensure_folder(videos or creatives, folder_name)

    files = []
    for ratio in spec.ratios:
        say(f"Rendering {ratio.replace('x', ':')}")
        path = master
        if ratio != "9x16":
            path = os.path.join(work, f"out_{ratio}.mp4")
            resize(master, ratio, path, spec.limit_mb)
        info = qa.probe(path)
        name = naming.file_name(prefix, creative_id, 1, ratio, int(info.duration_s), spec.lang)
        final = os.path.join(work, name)
        os.replace(path, final) if path != master else os.link(path, final)
        result = qa.run_checks(name, qa.probe(final), spec.limit_mb)
        say(f"Uploading {name}")
        up = drive.upload(final, folder_id)
        files.append({"name": name, "size": info.size_bytes, "url": up.get("webViewLink"),
                      "qa_ok": result.ok, "qa_problems": result.problems})
    return {"folder_id": folder_id, "folder_name": folder_name, "prefix": prefix, "creative_id": creative_id,
            "files": files, "warnings": warnings}


# -- angles: 1-3 variants of one ad with an approved packshot each ---------------------------------------
def _angle_spec(spec: JobSpec, a: angles_mod.Angle) -> JobSpec:
    """The single-creative spec of one angle, so build_audio and the hook filter work unchanged."""
    return replace(spec, footage_id=a.footage_id or spec.footage_id, voice_id=a.voice_id,
                   music_prompt=a.music_prompt, trim_start=a.trim_start, trim_len=a.trim_len,
                   crop_top_pct=a.crop_top_pct, crop_bottom_pct=a.crop_bottom_pct, hook=a.hook,
                   intro_voice=a.intro_voice, lines=a.lines, angles=[], packshots={})


def render_gameplay(spec: JobSpec, a: angles_mod.Angle, footage: str, out: str) -> None:
    """Silent 9:16 gameplay of one angle: crop, blurred fit, hook, effects. Intermediate, near lossless."""
    hook = "" if spec.soft_launch else _hook_filter(spec, os.path.splitext(out)[0] + "_hook.txt")
    camera = [e for e in a.effects if e["type"] == "zoom"]
    overlays = [e for e in a.effects if e["type"] != "zoom"]
    fc = ";".join([_gameplay_chain(spec, ""), effects.graph(camera, "g", "cam", 1080, 1920, FPS),
                   "[cam]null" + hook + "[titled]", effects.graph(overlays, "titled", "vout", 1080, 1920, FPS)])
    _run("ffmpeg", "-y", "-ss", str(spec.trim_start), "-t", str(spec.trim_len), "-i", footage,
         "-filter_complex", fc, "-map", "[vout]", "-an", "-r", str(FPS), "-c:v", "libx264",
         "-preset", "ultrafast" if PRESET == "ultrafast" else "veryfast", "-crf", "14", "-pix_fmt", "yuv420p", out)


def intro_graph(spec: JobSpec, external: bool, out: str) -> str:
    """Prepend a muted Drive clip or replay the opening move with AI copy."""
    if external:
        src = _fit(1080, 1920).replace("[0:v]", "[3:v]setpts=PTS-STARTPTS,fps=30,")
        # Dissolve into a six-frame hold of the first real frame. Keep game time zero at 4s.
        return (src + f",trim=end_frame={INTRO_S * FPS},settb=1/{FPS},setpts=N,fps=30[intro];"
                f"[0:v]tpad=start=6:start_mode=clone,settb=1/{FPS},setpts=N,fps=30[game];"
                "[intro][game]xfade=transition=fade:duration=0.2:offset=3.8,format=yuv420p[body];")
    path = os.path.splitext(out)[0] + "_intro.txt"
    size = hook_copy(spec.hook, path)
    font = FONT
    return (f"[0:v]split[preview][play];[preview]trim=end_frame={INTRO_S * FPS},"
            "scale=1188:2112,crop=1080:1920:54:96,setsar=1,eq=brightness=-0.12,"
            f"drawtext=fontfile={font}:textfile={path}:expansion=none:fontsize={size}:fontcolor=white:"
            "x=468-text_w/2:y=400+90*max(0\\,1-t*4):box=1:boxcolor=0x102445@0.9:boxborderw=40,"
            "fade=t=out:st=3.85:d=0.15[intro];[intro][play]concat=n=2:v=1:a=0[body];")


def render_ratio(spec: JobSpec, gameplay: str, packshot_png: str, audio: str, ratio: str, out: str,
                 total_s: float, ass_path: Optional[str] = None, intro: Optional[str] = None) -> None:
    """One output file: the gameplay fitted to the ratio, then the packshot picture, captions and audio."""
    w, h = RATIOS[ratio]
    fit = "null" if ratio == "9x16" else _fit(w, h).replace("[0:v]", "", 1)
    fc = (f"[0:v]{fit}[f];[1:v]fps={FPS},setsar=1,fade=t=in:d={packshot.FADE_S}[p];[f][p]concat=n=2:v=1:a=0[vc]")
    if ass_path:
        escaped = ass_path.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
        fc += f";[vc]ass='{escaped}'[vout]"
    else:
        fc += ";[vc]null[vout]"
    if spec.soft_launch:
        fc = intro_graph(spec, bool(intro), out) + fc.replace("[0:v]", "[body]", 1)
    kbps = sizing.video_bitrate(total_s, spec.limit_mb) // 1000
    _run("ffmpeg", "-y", "-i", gameplay, "-loop", "1", "-framerate", str(FPS), "-t", str(packshot.DURATION_S),
         "-i", packshot_png, "-i", audio, *(["-t", str(INTRO_S), "-i", intro] if intro else []), "-filter_complex", fc, "-map", "[vout]", "-map", "2:a",
         "-c:v", "libx264", "-preset", PRESET, "-b:v", f"{kbps}k", "-maxrate", f"{kbps}k",
         "-bufsize", f"{2 * kbps}k", "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart",
         "-t", str(total_s), out)


def run_angles_job(spec: JobSpec, drive: Drive, registry: Registry, work: str, say: Progress,
                   today: Optional[date] = None) -> dict:
    """Every angle in every ratio into one Drive folder: XY{id}_v1.._v3 files. Same result shape as run_job,
    with `version`, `ratio` and `angle` added to each file."""
    today = today or date.today()
    angs = angles_mod.resolve(spec)
    ids = {spec.footage_id, *(a.footage_id for a in angs if a.footage_id)}
    if spec.soft_launch:
        ids.update(a.intro_id for a in angs if a.intro_id)
    ids |= {i for ps in spec.packshots.values() for i in (ps.get("icon"), ps.get("bg_image")) if i}

    if not spec.destination_id:
        say("Reserving the creative id")
        prefix, creative_id = registry.reserve(spec.game, spec.manual_prefix, spec.manual_id)

    say("Downloading footage and assets from Drive")
    local = {i: drive.download(i, os.path.join(work, f"asset_{n}")) for n, i in enumerate(sorted(ids))}
    for a in angs:
        if spec.soft_launch and a.intro_id and qa.probe(local[a.intro_id]).duration_s < INTRO_S:
            raise ValueError(f"v{a.version}: intro clip must be at least four seconds")
        duration = qa.probe(local[a.footage_id or spec.footage_id]).duration_s
        if a.trim_start + a.trim_len > duration + 0.1:
            raise ValueError(f"v{a.version}: footage is {duration:.1f}s long; start {a.trim_start:g}s + "
                             f"length {a.trim_len:g}s runs past the end")

    first = spec.first_version or 1
    if spec.destination_id:
        dest = destinations.resolve(drive, spec.game_folder_id, spec.destination_id)
        folder_id, folder_name = dest["id"], dest["name"]
        prefix, creative_id = dest["prefix"], dest["number"]
        if spec.first_version and first < dest["next_version"]:
            raise ValueError("Version already taken. Refresh the selected concept.")
        first = spec.first_version or dest["next_version"]
        if first + len(angs) - 1 > 99:
            raise ValueError("This batch exceeds v99. Choose fewer angles or a new concept.")
    else:
        say("Creating the Drive folder")
        folder_name = naming.folder_name(prefix, creative_id, spec.concept, today)
        creatives = drive.ensure_path(spec.game_folder_id, str(today.year), "Creatives")
        videos = drive.find_folder_ci(creatives, VIDEO_FOLDERS)
        folder_id = drive.ensure_folder(videos or creatives, folder_name)

    files, warnings = [], []
    for a in angs:
        version = first + a.version - 1
        tag = f"v{version}"
        adir = os.path.join(work, tag)
        os.makedirs(adir, exist_ok=True)
        sub = _angle_spec(spec, a)
        total = a.trim_len + ENDCARD_S + (INTRO_S if spec.soft_launch else 0)
        warns, words = build_audio(sub, adir, total, os.path.join(adir, "audio.m4a"), lambda t, tag=tag: say(f"{tag}: {t}"))
        warnings += [f"{tag} ({a.name}): {w}" for w in warns]
        say(f"{tag}: rendering the gameplay")
        gameplay = os.path.join(adir, "gameplay.mp4")
        render_gameplay(sub, a, local[sub.footage_id], gameplay)
        ps = spec.packshots[str(a.version)]
        for ratio in spec.ratios:
            say(f"{tag}: rendering {ratio.replace('x', ':')}")
            w, h = RATIOS[ratio]
            png = os.path.join(adir, f"packshot_{ratio}.png")
            packshot.render_preview(ps, png, w, h, ratio, local.get(ps.get("icon")), local.get(ps.get("bg_image")))
            ass = None
            if spec.subtitles != "off" and words:
                ass = os.path.join(adir, f"subs_{ratio}.ass")
                with open(ass, "w", encoding="utf-8") as f:
                    f.write(subtitles.ass_document(words, spec.subtitles, w, h))
            tmp = os.path.join(adir, f"out_{ratio}.mp4")
            budget = spec.limit_mb
            for attempt in range(3):
                render_ratio(replace(sub, limit_mb=budget), gameplay, png, os.path.join(adir, "audio.m4a"),
                             ratio, tmp, total, ass, local.get(a.intro_id) if spec.soft_launch else None)
                info = qa.probe(tmp)
                if not spec.soft_launch or info.size_bytes <= spec.limit_mb * sizing.MB:
                    break
                budget *= 0.94 * spec.limit_mb * sizing.MB / info.size_bytes
            if spec.soft_launch and abs(info.duration_s - total) > 0.1:
                raise ValueError(f"{tag}: unexpected duration for {ratio}")
            name = naming.file_name(prefix, creative_id, version, ratio, int(info.duration_s), spec.lang)
            final = os.path.join(work, name)
            os.replace(tmp, final)
            result = qa.run_checks(name, qa.probe(final), spec.limit_mb)
            if spec.soft_launch and not result.ok:
                raise ValueError(f"{name} failed QA: {result.problems}")
            say(f"Uploading {name}")
            if spec.destination_id and drive.find_child(folder_id, name):
                raise ValueError(f"Already uploaded: {name}. Refresh the concept before rendering again.")
            up = drive.upload(final, folder_id)
            files.append({"name": name, "size": info.size_bytes, "url": up.get("webViewLink"), "id": up.get("id"), "version": version,
                          "ratio": ratio, "angle": a.name, "qa_ok": result.ok, "qa_problems": result.problems})
            os.unlink(final)
    return {"folder_id": folder_id, "folder_name": folder_name, "prefix": prefix, "creative_id": creative_id,
            "files": files, "warnings": warnings, "angles": [{"version": first + a.version - 1, "name": a.name} for a in angs]}
