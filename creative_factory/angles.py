"""Angles: up to three variants of one ad (`_v1`, `_v2`, `_v3`) that share the creative id and the Drive folder.

Each angle is a different take on the same game (own hook, voiceover, music, cut, crop, effects and,
optionally, packshot overrides). They are plain dicts inside `JobSpec.angles` so they travel as JSON.

Old single-creative specs have no `angles`: `resolve()` maps their top-level fields onto angle 1, so a
job stored before angles existed opens and renders exactly as it did.
"""

from dataclasses import dataclass, field
from typing import Optional

from . import effects, naming

MAX_ANGLES = 3
DEFAULT_ANGLE_COUNT = 3

# Fields an angle may leave out; they then come from the same-named top-level field of the job spec.
INHERITED = ("footage_id", "voice_id", "music_prompt", "trim_start", "trim_len", "crop_top_pct", "crop_bottom_pct")


@dataclass
class Angle:
    version: int = 1
    name: str = ""
    hook: str = ""
    lines: list = field(default_factory=list)  # [{"start": seconds in the final video, "text": str}]
    voice_id: str = ""
    music_prompt: str = ""
    footage_id: str = ""
    trim_start: float = 0.0
    trim_len: float = 40.0
    crop_top_pct: float = 4.0
    crop_bottom_pct: float = 0.0
    effects: list = field(default_factory=list)  # [{"type": border_glow|sign|text_tile, "start": s, "end": s, ...}]
    packshot: Optional[dict] = None  # overrides of the shared packshot (title, tagline, cta, colours, ...)
    intro_id: str = ""  # optional muted Drive clip for soft launches
    intro_voice: str = ""

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


def _top(spec, name):
    return getattr(spec, name) if hasattr(spec, name) else spec.get(name)


def resolve(spec) -> list[Angle]:
    """The angles of a job spec (a JobSpec or its dict), numbered v1..vN, with inherited fields filled in.

    No `angles` means a legacy single creative: its top-level fields are angle 1."""
    raw = _top(spec, "angles") or []
    if not raw:
        raw = [{**{k: _top(spec, k) for k in INHERITED}, "hook": _top(spec, "hook") or "",
                "lines": _top(spec, "lines") or []}]
    known = set(Angle.__dataclass_fields__)
    out = []
    for i, item in enumerate(raw, start=1):
        data = {k: v for k, v in item.items() if k in known}
        for k in INHERITED:
            if data.get(k) in (None, ""):
                data[k] = _top(spec, k)
        data["version"] = i
        data["name"] = (data.get("name") or "").strip() or f"Angle {i}"
        data["effects"] = data.get("effects") or []
        a = Angle(**data)
        a.trim_start, a.trim_len = float(a.trim_start or 0), float(a.trim_len or 0)
        a.crop_top_pct, a.crop_bottom_pct = float(a.crop_top_pct or 0), float(a.crop_bottom_pct or 0)
        out.append(a)
    return out


def is_legacy(spec) -> bool:
    return not (_top(spec, "angles") or [])


def validate(angles: list[Angle], endcard_s: float, min_total: float, max_total: float, intro_s: float = 0) -> list[str]:
    """Problems with the angle list; the single-angle messages match the old single-creative ones."""
    if not 1 <= len(angles) <= MAX_ANGLES:
        return [f"an ad has 1-{MAX_ANGLES} angles, got {len(angles)}"]
    problems = []
    multi = len(angles) > 1
    for a in angles:
        p = f"v{a.version} ({a.name}): " if multi else ""
        if not a.voice_id:
            problems.append(f"{p}voice_id is required")
        total = a.trim_len + endcard_s + intro_s
        if not min_total <= total <= max_total:
            problems.append(f"{p}total length is {total:g}s (gameplay + {intro_s:g}s intro + {endcard_s:g}s end card); it must be "
                            f"{min_total:g}-{max_total:g}s, so gameplay {min_total - endcard_s - intro_s:g}-{max_total - endcard_s - intro_s:g}s")
        if a.trim_start < 0:
            problems.append(f"{p}trim start cannot be negative")
        if not 0 <= a.crop_top_pct + a.crop_bottom_pct < 40:
            problems.append(f"{p}crop percentages must be 0 or more and under 40 in total")
        if not a.lines or any(not str(l.get("text", "")).strip() for l in a.lines):
            problems.append(f"{p}add at least one voiceover line and no empty lines")
        try:
            effects.validate(a.effects, max_end=a.trim_len)
        except (ValueError, KeyError, TypeError) as e:
            problems.append(f"{p}effects: {e}")
    if multi:
        if len({a.name.lower() for a in angles}) != len(angles):
            problems.append("angles need different names")
        keys = {(a.intro_id if intro_s and a.intro_id else a.hook.strip().lower(), " ".join(str(l.get("text", "")).lower() for l in a.lines)) for a in angles}
        if len(keys) != len(angles):
            problems.append("angles must differ: two of them have the same hook and voiceover")
    return problems


def output_names(prefix: str, creative_id: int, angles: list[Angle], ratios: list[str], duration_s: dict,
                 lang: str = "EN") -> dict[tuple[int, str], str]:
    """File names keyed by (version, ratio). All of them go to the same folder.

    `duration_s` maps (version, ratio) to whole seconds, because ffmpeg decides the final length."""
    return {(a.version, r): naming.file_name(prefix, creative_id, a.version, r, duration_s[(a.version, r)], lang)
            for a in angles for r in ratios}
