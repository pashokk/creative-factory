"""Prefix and id registry: a JSON cache of what Drive already holds.

The cache maps prefix -> game and prefix -> used creative ids. It is rebuilt
from a Drive scan about once a week; new prefixes and ids are recorded
immediately, under an exclusive file lock, so two tasks starting at once never
get the same id.

The scan is injected (a callable returning {game name: file and folder names}) so this
module has no Drive dependency.
"""

import fcntl
import json
import os
import time
from contextlib import contextmanager
from typing import Callable, Iterable, Mapping, Optional

from . import naming

SCAN_MAX_AGE_S = 7 * 24 * 3600

Scan = Callable[[], Mapping[str, Iterable[str]]]


class Registry:
    def __init__(
        self,
        path: str,
        scan: Optional[Scan] = None,
        max_age_s: float = SCAN_MAX_AGE_S,
        clock: Callable[[], float] = time.time,
    ):
        self.path = path
        self.scan = scan
        self.max_age_s = max_age_s
        self.clock = clock

    @contextmanager
    def _locked(self):
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        with open(self.path + ".lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _load(self) -> dict:
        try:
            with open(self.path) as f:
                return json.load(f)
        except FileNotFoundError:
            return {"scanned_at": None, "prefixes": {}, "ids": {}}

    def _save(self, state: dict) -> None:
        tmp = f"{self.path}.{os.getpid()}.tmp"
        with open(tmp, "w") as f:
            json.dump(state, f, indent=1, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    def _stale(self, state: dict) -> bool:
        at = state["scanned_at"]
        return at is None or self.clock() - at > self.max_age_s

    def _needs_scan(self, state, game, requested):
        # Refresh pre-fix caches once for LG, including caches younger than a week.
        lg = naming.PREFIX_OVERRIDES.get(naming.normalize_game(game)) == "LG"
        return self.scan is not None and (
            requested is not None or self._stale(state) or (lg and not state.get("lg_reconciled"))
        )

    def _merge_scan(self, state: dict) -> None:
        games = self.scan()
        for prefix, game in naming.build_prefix_map(games).items():
            state["prefixes"].setdefault(prefix, game)
        for filenames in games.values():
            for filename in filenames:
                found = naming.prefix_and_id(filename)
                if found:
                    ids = state["ids"].setdefault(found[0], [])
                    if found[1] not in ids:
                        ids.append(found[1])
        state["lg_reconciled"] = True
        state["scanned_at"] = self.clock()

    def refresh(self, force: bool = False) -> None:
        """Rescan Drive if the cache is stale (or force). Keeps local reservations."""
        if self.scan is None:
            return
        with self._locked():
            state = self._load()
            if force or self._stale(state):
                self._merge_scan(state)
                self._save(state)

    def reserve(self, game: str, manual_prefix: Optional[str] = None, requested=None) -> tuple[str, int]:
        """Atomically pick the prefix and the next id for a game and record both."""
        with self._locked():
            state = self._load()
            if self._needs_scan(state, game, requested):
                self._merge_scan(state)
            prefix = naming.assign_prefix(game, state["prefixes"], manual_prefix)
            ids = state["ids"].setdefault(prefix, [])
            creative_id = self.choose(ids, requested)
            state["prefixes"].setdefault(prefix, naming.normalize_game(game))
            ids.append(creative_id)
            self._save(state)
            return prefix, creative_id

    def peek(self, game: str, manual_prefix: Optional[str] = None, requested=None) -> tuple[str, int]:
        """What reserve() would return right now, without recording anything."""
        with self._locked():
            state = self._load()
            if self._needs_scan(state, game, requested):
                self._merge_scan(state)
                self._save(state)
            prefix = naming.assign_prefix(game, state["prefixes"], manual_prefix)
            return prefix, self.choose(state["ids"].get(prefix, []), requested)

    @staticmethod
    def choose(ids, requested):
        if requested is None:
            return naming.next_id(ids)
        if type(requested) is not int or not 1 <= requested <= 999:
            raise ValueError("Choose an ID from 001 to 999.")
        if requested in ids:
            raise ValueError("ID already used. Select the existing folder to add variations.")
        return requested
