"""A draft of one ad while it is being made: the packshots with preview, edit, undo and approval.

Adapted from the packshot half of the standalone package's `job.py`. The wizard keeps the angles in the
browser; the packshots live here, on the server, so the approval gate cannot be skipped by a client:

- one *shared* packshot (key 0) is inherited by every angle; an angle stores only its own overrides;
- any change to what an angle would render clears that angle's approval (approvals are tied to a hash of
  the resolved spec, so even an undo or a change to the shared defaults cannot leave a stale approval);
- an angle can be approved only after its preview for every selected ratio was served for the current spec;
- the render takes the packshots from here (`final_specs`), and only when every angle is approved.
"""

import hashlib
import json
import os
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

from . import angles as angles_mod
from . import packshot

SHARED = 0
KEEP_S = 3 * 24 * 3600


class DraftError(Exception):
    pass


def _hash(spec: dict) -> str:
    return hashlib.sha1(json.dumps(spec, sort_keys=True).encode()).hexdigest()[:12]


class Draft:
    def __init__(self, path: Path, data: dict, lock: threading.RLock):
        self.path, self.d, self.lock = path, data, lock

    # ---- persistence -----------------------------------------------------------
    def _refresh(self) -> None:
        """Re-read the file under the lock, so two requests on one draft never overwrite each other."""
        self.d = json.loads((self.path / "draft.json").read_text())

    def save(self) -> None:
        tmp = self.path / "draft.json.tmp"
        tmp.write_text(json.dumps(self.d, indent=1, ensure_ascii=False))
        os.replace(tmp, self.path / "draft.json")

    @property
    def id(self) -> str:
        return self.d["id"]

    # ---- configuration ---------------------------------------------------------
    def versions(self) -> list[int]:
        return list(range(1, self.d["angle_count"] + 1))

    def _check_version(self, version: int, allow_shared: bool = True) -> None:
        if not (allow_shared and version == SHARED) and version not in self.versions():
            raise DraftError(f"no angle v{version}")

    def configure(self, angle_count: Optional[int] = None, ratios: Optional[list] = None) -> None:
        """Change the number of angles (1-3) and/or the ratios; what no longer exists is dropped."""
        with self.lock:
            if (self.path / "draft.json").exists():
                self._refresh()
            if angle_count is not None:
                if not 1 <= angle_count <= angles_mod.MAX_ANGLES:
                    raise DraftError(f"an ad has 1-{angles_mod.MAX_ANGLES} angles")
                self.d["angle_count"] = angle_count
                live = {str(v) for v in self.versions()} | {str(SHARED)}
                for key in ("overrides", "history", "approved", "previewed"):
                    self.d[key] = {k: v for k, v in self.d[key].items() if k in live}
            if ratios is not None:
                bad = [r for r in ratios if r not in packshot.RATIOS]
                if bad or not ratios:
                    raise DraftError(f"ratios must be among {sorted(packshot.RATIOS)}")
                self.d["ratios"] = list(ratios)
            self.save()

    # ---- packshot specs ----------------------------------------------------------
    def spec_for(self, version: int) -> dict:
        """The resolved packshot of an angle: shared defaults plus its own overrides (0 = the shared one)."""
        self._check_version(version)
        merged = {**self.d["shared"], **(self.d["overrides"].get(str(version)) or {} if version != SHARED else {})}
        return packshot.validate(merged)

    def overrides_for(self, version: int) -> dict:
        self._check_version(version, allow_shared=False)
        return dict(self.d["overrides"].get(str(version)) or {})

    def edit(self, version: int, changes: dict) -> dict:
        """Change the shared packshot (version 0) or one angle's overrides. In an angle, a value of null
        removes the override, so the field follows the shared one again. Clears approvals it affects."""
        with self.lock:
            self._refresh()
            self._check_version(version)
            key = str(version)
            old = self.d["shared"] if version == SHARED else dict(self.d["overrides"].get(key) or {})
            new = dict(old)
            for k, v in changes.items():
                if k not in packshot.FIELDS:
                    raise DraftError(f"unknown packshot field: {k}")
                if v is None and version != SHARED:
                    new.pop(k, None)
                else:
                    new[k] = v
            if version == SHARED:
                new = packshot.validate(new)
            else:
                packshot.validate({**self.d["shared"], **new})  # raises on bad values
            self.d["history"].setdefault(key, []).append(old)
            self._set(version, new)
            self.save()
            return self.spec_for(version)

    def _set(self, version: int, value: dict) -> None:
        if version == SHARED:
            self.d["shared"] = value
        else:
            self.d["overrides"][str(version)] = value

    def undo(self, version: int) -> dict:
        with self.lock:
            self._refresh()
            self._check_version(version)
            hist = self.d["history"].get(str(version)) or []
            if not hist:
                raise DraftError("nothing to undo")
            self._set(version, hist.pop())
            self.save()
            return self.spec_for(version)

    def can_undo(self, version: int) -> bool:
        return bool(self.d["history"].get(str(version)))

    # ---- preview and approval ------------------------------------------------------
    def spec_hash(self, version: int) -> str:
        return _hash({"spec": self.spec_for(version), "ratios": self.d["ratios"]})

    def preview_path(self, version: int, ratio: str) -> Path:
        out = self.path / "previews"
        out.mkdir(exist_ok=True)
        return out / f"v{version}_{ratio}_{_hash(self.spec_for(version))}.png"

    def mark_previewed(self, version: int, ratio: str) -> None:
        """Record that the preview of this exact spec was shown for this ratio."""
        with self.lock:
            self._refresh()
            self._check_version(version, allow_shared=False)
            h = self.spec_hash(version)
            seen = self.d["previewed"].get(str(version)) or {}
            if seen.get("hash") != h:
                seen = {"hash": h, "ratios": []}
            if ratio not in seen["ratios"]:
                seen["ratios"].append(ratio)
            self.d["previewed"][str(version)] = seen
            self.save()

    def approve(self, version: int) -> None:
        with self.lock:
            self._refresh()
            self._check_version(version, allow_shared=False)
            seen = self.d["previewed"].get(str(version)) or {}
            if seen.get("hash") != self.spec_hash(version) or set(self.d["ratios"]) - set(seen.get("ratios", [])):
                raise DraftError(f"look at the current preview of v{version} in every size first; approve what you have seen")
            self.d["approved"][str(version)] = self.spec_hash(version)
            self.save()

    def is_approved(self, version: int) -> bool:
        return self.d["approved"].get(str(version)) == self.spec_hash(version)

    def approved_versions(self) -> list[int]:
        return [v for v in self.versions() if self.is_approved(v)]

    def unapproved(self) -> list[int]:
        return [v for v in self.versions() if not self.is_approved(v)]

    def final_specs(self) -> dict:
        """{"1": spec, ...} for the render; refuses unless every angle's packshot is approved."""
        pending = self.unapproved()
        if pending:
            raise DraftError("packshot not approved for: " + ", ".join(f"v{v}" for v in pending))
        return {str(v): self.spec_for(v) for v in self.versions()}

    def summary(self) -> dict:
        return {"id": self.id, "angle_count": self.d["angle_count"], "ratios": self.d["ratios"],
                "shared": self.d["shared"],
                "angles": [{"version": v, "overrides": self.overrides_for(v), "spec": self.spec_for(v),
                            "approved": self.is_approved(v), "can_undo": self.can_undo(v)} for v in self.versions()],
                "shared_can_undo": self.can_undo(SHARED)}


class DraftStore:
    def __init__(self, root: str):
        self.root = Path(root)
        self.lock = threading.RLock()
        self.root.mkdir(parents=True, exist_ok=True)

    def create(self, game: str, ratios: list, angle_count: int = angles_mod.DEFAULT_ANGLE_COUNT,
               shared: Optional[dict] = None) -> Draft:
        self.cleanup()
        did = uuid.uuid4().hex[:12]
        path = self.root / did
        path.mkdir()
        draft = Draft(path, {"id": did, "game": game, "created": time.time(), "ratios": [], "angle_count": 3,
                             "shared": packshot.new_spec(**(shared or {})), "overrides": {}, "history": {},
                             "approved": {}, "previewed": {}}, self.lock)
        draft.configure(angle_count, ratios)
        return draft

    def get(self, draft_id: str) -> Draft:
        if not draft_id.isalnum():
            raise DraftError("no such draft")
        path = self.root / draft_id
        f = path / "draft.json"
        if not f.exists():
            raise DraftError("no such draft (it may have expired; go back one step and forward again)")
        return Draft(path, json.loads(f.read_text()), self.lock)

    def cleanup(self) -> None:
        with self.lock:
            for p in self.root.iterdir():
                if p.is_dir() and time.time() - p.stat().st_mtime > KEEP_S:
                    shutil.rmtree(p, ignore_errors=True)
