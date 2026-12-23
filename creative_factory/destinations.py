"""Resolve Drive destinations from the game, never from a client-supplied path."""
import re
from . import naming


def folders(drive, game_id):
    game = drive.children(game_id, folders_only=True)
    roots = [("", game)]
    for year in reversed(game):
        if re.fullmatch(r"20\d\d", year["name"]):
            roots.append((year["name"] + " / ", drive.children(year["id"], folders_only=True)))
    out = []
    for path, children in roots:
        for root in children:
            if root["name"].casefold() != "creatives":
                continue
            items = drive.children(root["id"], folders_only=True)
            groups = [(path, items)]
            for sub in items:
                if sub["name"].casefold() in ("video", "videos"):
                    groups.append((path + sub["name"] + " / ", drive.children(sub["id"], folders_only=True)))
            for label, group in groups:
                for f in reversed(group):
                    match = naming.FOLDER_RE.match(f["name"])
                    if match and int(match["id"]):
                        out.append(dict(id=f["id"], name=f["name"], label=label+f["name"],
                                        prefix=match["prefix"], number=int(match["id"])))
    return out


def next_version(drive, folder):
    versions = [int(m[1]) for f in drive.children(folder)
                if (m := re.search(r"(?:^|_)v(\d+)(?=[_. -]|$)", f["name"], re.I))]
    return max(versions, default=0) + 1


def resolve(drive, game_id, folder):
    item = next((f for f in folders(drive, game_id) if f["id"] == folder), None)
    if not item:
        raise ValueError("This concept is no longer in the selected game's Creatives folders.")
    return dict(item, next_version=next_version(drive, folder))
