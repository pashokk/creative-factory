"""Magnific intro generation. Only a confirmed quote can submit a paid request."""
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing, contextmanager
from pathlib import Path

from fastapi import HTTPException

from . import qa

VIDEOS = {"grok-imagine-video-1-5": "Grok Imagine 1.5", "google-veo3_1-fast": "Veo 3.1 Fast",
          "bytedance-seedance-pro-2.0": "Seedance 2.0", "kling-30": "Kling 3.0"}
IMAGES = {"imagen-nano-banana-2": "Nano Banana Pro", "imagen-nano-banana-2-flash": "Nano Banana 2",
          "gpt-2": "GPT 2"}
GUARD = " Keep surfaces blank. No letters, numbers, captions, logos, watermarks or UI."


def endpoint(model):
    if model in IMAGES:
        return "/images/generate/" + model
    if model in VIDEOS:
        return "/videos/generate/" + model
    raise HTTPException(400, "Unknown intro model.")


def unpack(row):
    data = json.loads(row["payload"])
    return data.pop("_model", "kling-30"), data

LOCK = threading.Lock()


def enabled(user):
    allowed = {x.strip().lower() for x in os.getenv("MAGNIFIC_USERS", "").split(",") if x.strip()}
    return bool(os.getenv("MAGNIFIC_API_KEY")) and (not allowed or user.lower() in allowed)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def request(path, body=None):
    req = urllib.request.Request("https://api.magnific.com/v2" + path,
                                 data=json.dumps(body).encode() if body else None,
                                 headers={"Content-Type": "application/json",
                                          "x-magnific-api-key": os.environ["MAGNIFIC_API_KEY"]})
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=25) as response:
            return json.load(response)
    except urllib.error.HTTPError as e:
        if e.code in (403, 404, 422) and "dry_run" in path:
            raise HTTPException(422, "Model or settings unavailable for this API key. Try another model or resolution. No credits spent.") from None
        raise HTTPException(502, f"Magnific returned {e.code}. Check API permissions, balance and model access.") from None
    except (OSError, ValueError):
        raise HTTPException(502, "Magnific did not return a valid response.") from None


def price(payload, model):
    result = request(endpoint(model) + "?dry_run=true", payload)
    # Magnific v2 dry runs: images return one price, videos a batch total.
    field = "data" if model in IMAGES else "meta"
    quote = result.get(field) if isinstance(result, dict) else None
    credits = None
    if isinstance(quote, dict) and quote.get("certainty", "exact") == "exact":
        credits = quote.get("credits")
    if type(credits) not in (float, int) or not 0 <= credits <= 100000:
        raise HTTPException(502, "Magnific did not confirm an exact price. Try another model. No generation submitted.")
    return credits


def download(url, dest):
    # Only accept provider-owned HTTPS media URLs returned by the status endpoint.
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or not (parsed.hostname or "").endswith((".cdnpk.net", ".magnific.com", ".freepik.com")):
        raise ValueError("Unexpected media URL")
    with urllib.request.build_opener(NoRedirect).open(url, timeout=45) as src, dest.open("wb") as dst:
        while chunk := src.read(1024 * 1024):
            if dst.tell() + len(chunk) > 80_000_000:
                raise ValueError("Intro exceeds 80 MB")
            dst.write(chunk)
    if dest.suffix == ".png":
        from PIL import Image
        with Image.open(dest) as im:
            if im.width * im.height > 24000000 or abs(im.width / im.height - 9/16) > .02:
                raise ValueError("Expected a portrait frame")
            rgb = im.convert("RGB")
        rgb.save(dest, format="PNG")
        return
    info = qa.probe(str(dest))
    if not 3.99 <= info.duration_s <= 4.5 or info.width * 16 != info.height * 9:
        raise ValueError("Expected a four-second portrait clip")


class Intros:
    def __init__(self, root):
        self.root = Path(root) / "intros"

    @contextmanager
    def db(self):
        self.root.mkdir(exist_ok=True, parents=True)
        with closing(sqlite3.connect(self.root / "jobs.sqlite", timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("""CREATE TABLE IF NOT EXISTS clips (
                id TEXT PRIMARY KEY, owner TEXT, game TEXT, payload TEXT, credits REAL,
                created REAL, status TEXT, remote TEXT, drive_id TEXT)""")
            yield db

    def quote(self, user, game, prompt, resolution, model="kling-30", frame=None):
        if not isinstance(model, str) or model not in (*VIDEOS, *IMAGES) or (frame and not isinstance(frame, str)):
            raise HTTPException(400, "Invalid model or frame.")
        if resolution not in ("720p", "1080p") or not 1 <= len(prompt.strip()) <= 2400:
            raise HTTPException(400, "Choose 720p or 1080p and enter up to 2400 characters.")
        payload = dict(prompt=prompt.strip() + GUARD, aspect_ratio="9:16")
        if model in VIDEOS:
            payload.update(resolution=resolution, duration=4)
            if model != "grok-imagine-video-1-5":
                payload["with_sound_effects"] = False
        if frame:
            source = self.get(user, frame)
            if (model not in VIDEOS or source["game"] != game or source["status"] != "ready"
                    or unpack(source)[0] not in IMAGES):
                raise HTTPException(400, "Choose a ready opening frame for this game.")
            payload["references"] = [{"type": "start_frame", "creation_id": source["remote"]}]
        credits = price(payload, model)
        key = secrets.token_hex(16)
        # Remove stale local previews on later use. Drive copies are never purged here.
        with LOCK, self.db() as db:
            cutoff = time.time() - 3*86400
            for stale in db.execute("SELECT id,payload FROM clips WHERE status='ready' AND created < ?", (cutoff,)):
                self.path(stale).unlink(missing_ok=True)
            db.execute("UPDATE clips SET status='expired' WHERE status='ready' AND created < ?", (cutoff,))
            db.execute("DELETE FROM clips WHERE status='quoted' AND created < ?", (time.time()-600,))
            db.execute("INSERT INTO clips VALUES(?,?,?,?,?,?,'quoted',NULL,NULL)",
                       (key, user, game, json.dumps(dict(payload, _model=model)), credits, time.time()))
        return dict(id=key, credits=credits, model=model, image=model in IMAGES)

    def get(self, user, key):
        with self.db() as db:
            row = db.execute("SELECT * FROM clips WHERE id=? AND owner=?", (key, user)).fetchone()
        if not row:
            raise HTTPException(404, "Intro not found")
        if row["status"] == "submitting" and time.time() - row["created"] > 600:
            return dict(row, status="unknown")
        return dict(row)

    def update(self, key, status, remote=None, drive_id=None):
        with self.db() as db:
            db.execute("UPDATE clips SET status=?, remote=coalesce(?, remote), drive_id=coalesce(?, drive_id) WHERE id=?",
                       (status, remote, drive_id, key))

    def submit(self, user, key):
        row = self.get(user, key)
        if row["status"] != "quoted":
            return self.summary(row)
        model, payload = unpack(row)
        if time.time()-row["created"] > 300 or price(payload, model) != row["credits"]:
            raise HTTPException(409, "Price changed or expired. Get a new quote.")
        # Commit this claim before the outbound POST. Never retry an ambiguous charge.
        with self.db() as db:
            changed = db.execute("UPDATE clips SET status='submitting' WHERE id=? AND status='quoted'", (key,))
            if not changed.rowcount:
                raise HTTPException(409, "Already submitted. Check status.")
        try:
            data = request(endpoint(model), payload)["data"]
            if isinstance(data, list):
                data, = data
            remote = data["creation_id"]
            if not re.fullmatch(r"[A-Za-z0-9_-]+", remote):
                raise ValueError
            self.update(key, "processing", remote=remote)
        except Exception:
            self.update(key, "unknown")
            raise HTTPException(502, "Submission uncertain. Check Magnific history before spending again.") from None
        return self.summary(self.get(user, key))

    @staticmethod
    def summary(row):
        model, _ = unpack(row)
        return dict(model=model, image=model in IMAGES) | {k: row[k] for k in ("id", "status", "drive_id", "game")}

    def path(self, row):
        return self.root / (row["id"] + (".png" if unpack(row)[0] in IMAGES else ".mp4"))

    def poll(self, user, key):
        row = self.get(user, key)
        if row["status"] != "processing":
            return self.summary(row)
        data = request("/creations/" + row["remote"])["data"]
        with LOCK:
            row = self.get(user, key)
            if row["status"] == "processing":
                if data["status"] in ("failed", "cancelled", "canceled", "rejected"):
                    self.update(key, "failed")
                elif data["status"] == "completed":
                    path = self.path(row)
                    try:
                        download(data["url"], path)
                    except Exception:
                        path.unlink(missing_ok=True)
                        raise HTTPException(502, "Could not verify the finished media. Check status again or open Magnific history.") from None
                    self.update(key, "ready")
        return self.summary(self.get(user, key))

    def approve(self, user, key, upload):
        with LOCK:
            row = self.get(user, key)
            if row["status"] == "saved":
                return self.summary(row)
            if row["status"] != "ready" or unpack(row)[0] in IMAGES:
                raise HTTPException(409, "Preview the finished clip first.")
            path = self.path(row)
            file_id = upload(row["game"], str(path), "AI-intro-" + key[:12] + ".mp4")
            self.update(key, "saved", drive_id=file_id)
            path.unlink(missing_ok=True)
        return self.summary(self.get(user, key))
