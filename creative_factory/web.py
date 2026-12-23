"""Web UI and JSON API. Run with: uvicorn creative_factory.web:app --host 0.0.0.0 --port 8000"""

import datetime
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
from dataclasses import MISSING, asdict, fields

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from starlette.background import BackgroundTask
from starlette.middleware.sessions import SessionMiddleware

from . import destinations, magnific, analysis, angles as angles_mod, elevenlabs, naming, packshot, qa
from .auth import AuthError, GoogleAuth
from .drive import FOLDER, Drive
from .draft import SHARED, DraftError, DraftStore
from .jobs import JobStore, Worker
from .pipeline import JobSpec, run_job, validate
from .registry import Registry

DRIVE_ROOT_ID = os.environ.get("DRIVE_ROOT_ID", "0AFIgRksacladUk9PVA")
DATA_DIR = os.environ.get("DATA_DIR", "data")
STATIC = os.path.join(os.path.dirname(__file__), "static")
MAX_UPLOAD_MB = 600
KINDS = {"logo": "logo__", "endcard_bg": "endcard_bg__", "footage": "", "other": ""}

auth = GoogleAuth.from_env()
DEV_USER = os.environ.get("DEV_USER")  # local development only: skips Google sign-in
if auth is None and not DEV_USER:
    raise RuntimeError("Set GOOGLE_OAUTH_CLIENT_ID/GOOGLE_OAUTH_CLIENT_SECRET/BASE_URL "
                       "(or DEV_USER for local development only)")
if auth is not None and DEV_USER:
    raise RuntimeError("DEV_USER must not be set together with Google sign-in")

drive = Drive(DRIVE_ROOT_ID)
registry = Registry(os.path.join(DATA_DIR, "registry.json"), scan=drive.scan_games)
store = JobStore(os.path.join(DATA_DIR, "jobs.json"))
drafts = DraftStore(os.path.join(DATA_DIR, "drafts"))


def _handler(spec: dict, work: str, say) -> dict:
    known = {f.name for f in fields(JobSpec)}
    return run_job(JobSpec(**{k: v for k, v in spec.items() if k in known}), drive, registry, work, say)


worker = Worker(store, _handler, os.path.join(DATA_DIR, "work"))

app = FastAPI(title="Creative Factory", docs_url=None, redoc_url=None)
app.add_middleware(SessionMiddleware, secret_key=os.environ.get("SESSION_SECRET") or secrets.token_hex(32),
                   https_only=os.environ.get("BASE_URL", "").startswith("https://"), same_site="lax",
                   max_age=12 * 3600)


def current_user(request: Request) -> str:
    user = DEV_USER or request.session.get("user")
    if not user:
        raise HTTPException(401, "sign in required")
    return user


# -- sign-in --------------------------------------------------------------
@app.get("/login")
def login(request: Request):
    if auth is None:
        return RedirectResponse("/")
    url, state = auth.login_url()
    request.session["state"] = state
    return RedirectResponse(url)


@app.get("/auth/callback")
def callback(request: Request, code: str = "", state: str = ""):
    expected = request.session.pop("state", None)
    if not code or not expected or not secrets.compare_digest(state, expected):
        return Response("Sign-in failed (bad state). Go back and try again.", status_code=400)
    try:
        request.session["user"] = auth.email_for_code(code)
    except AuthError as e:
        return Response(str(e), status_code=403)
    return RedirectResponse("/")


@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/")


@app.get("/api/me")
def me(request: Request):
    user = DEV_USER or request.session.get("user")
    if not user:
        return JSONResponse({"user": None}, status_code=401)
    return {"user": user}


# -- games and assets -------------------------------------------------------
_cache: dict = {}
_cache_lock = threading.Lock()


def cached(key: str, ttl: float, fn):
    with _cache_lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
    value = fn()
    with _cache_lock:
        _cache[key] = (time.time(), value)
    return value


def _year() -> str:
    return str(datetime.date.today().year)


def _assets_folder(game_id: str, create: bool, sub: str = "") -> str | None:
    parent = game_id
    for name in (_year(), "Assets", *([sub] if sub else [])):
        if create:
            parent = drive.ensure_folder(parent, name)
        else:
            found = drive.find_child(parent, name, folder=True)
            if not found:
                return None
            parent = found["id"]
    return parent


def _asset(f: dict) -> dict:
    name = f["name"]
    role = "logo" if name.startswith("logo__") else "endcard_bg" if name.startswith("endcard_bg__") else None
    return {"id": f["id"], "name": name, "size": int(f.get("size") or 0), "mime": f["mimeType"], "role": role}


@app.get("/api/games")
def games(user: str = Depends(current_user)):
    folders = cached("games", 120, lambda: drive.children(DRIVE_ROOT_ID, folders_only=True))
    return [{"id": f["id"], "name": f["name"]} for f in folders]


@app.post("/api/games")
def create_game(name: str = Form(...), user: str = Depends(current_user)):
    name = name.strip()
    if not re.fullmatch(r"[^/\\]{2,80}", name):
        raise HTTPException(400, "game name must be 2-80 characters without slashes")
    if drive.find_child(DRIVE_ROOT_ID, name, folder=True):
        raise HTTPException(409, "a game with this name already exists")
    gid = drive.ensure_folder(DRIVE_ROOT_ID, name)
    for sub in ("ASO", "Assets", "Creatives/Videos", "Creatives/Static"):
        drive.ensure_path(gid, _year(), *sub.split("/"))
    _cache.pop("games", None)
    return {"id": gid, "name": name}


def checked_game(game_id, user):
    for g in games(user):
        if g["id"] == game_id:
            return g["name"]
    raise HTTPException(400, "Select a game from Drive.")


@app.get("/api/games/{game_id}/concepts")
def concepts(game_id: str, folder: str = "", user: str = Depends(current_user)):
    checked_game(game_id, user)
    try:
        if folder:
            return destinations.resolve(drive, game_id, folder)
        return destinations.folders(drive, game_id)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/prefix")
def prefix_preview(game: str, manual: str = "", user: str = Depends(current_user), number: int | None = None):
    try:
        manual_prefix = naming.validate_manual_prefix(manual) if manual else None
        prefix, cid = registry.peek(game, manual_prefix, number)
    except ValueError as e:
        return {"needs_manual": True, "suggestion": naming.suggest_prefix(game), "message": str(e)}
    return {"needs_manual": False, "prefix": prefix, "date": datetime.date.today().strftime("%d.%m.%y"), "next_id": f"{prefix}{cid:03d}"}


@app.get("/api/games/{game_id}/assets")
def list_assets(game_id: str, user: str = Depends(current_user)):
    assets = _assets_folder(game_id, create=False)
    footage = _assets_folder(game_id, create=False, sub="Footage")
    return {"assets": [_asset(f) for f in drive.children(assets) if f["mimeType"] != FOLDER] if assets else [],
            "footage": [_asset(f) for f in drive.children(footage) if f["mimeType"] != FOLDER] if footage else []}


@app.post("/api/games/{game_id}/assets")
async def upload_asset(game_id: str, kind: str = Form(...), file: UploadFile = File(...),
                       user: str = Depends(current_user)):
    if kind not in KINDS:
        raise HTTPException(400, "kind must be logo, endcard_bg, footage or other")
    name = re.sub(r"[^\w .()\-\[\]]", "_", os.path.basename(file.filename or "upload"))
    ext = os.path.splitext(name)[1].lower()
    allowed = {".mp4", ".mov"} if kind == "footage" else {".png", ".jpg", ".jpeg", ".webp"} if kind != "other" else None
    if allowed and ext not in allowed:
        raise HTTPException(400, f"{kind} must be one of {', '.join(sorted(allowed))}")
    with tempfile.NamedTemporaryFile(delete=False) as tmp:
        size = 0
        while chunk := await file.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_UPLOAD_MB * 1024 * 1024:
                os.unlink(tmp.name)
                raise HTTPException(413, f"file is over {MAX_UPLOAD_MB} MB")
            tmp.write(chunk)
    try:
        parent = _assets_folder(game_id, create=True, sub="Footage" if kind == "footage" else "")
        uploaded = drive.upload(tmp.name, parent, KINDS[kind] + name)
    finally:
        os.unlink(tmp.name)
    return {"id": uploaded["id"], "name": uploaded["name"]}


@app.get("/api/files/{file_id}/image")
def image(file_id: str, user: str = Depends(current_user)):
    meta = drive.metadata(file_id, "id,mimeType,size")
    if not meta["mimeType"].startswith("image/") or int(meta.get("size") or 0) > 15_000_000:
        raise HTTPException(404, "not a previewable image")
    with tempfile.TemporaryDirectory() as d:
        path = drive.download(file_id, os.path.join(d, "img"))
        with open(path, "rb") as f:
            return Response(f.read(), media_type=meta["mimeType"], headers={"Cache-Control": "private, max-age=300"})


# -- voices and jobs ------------------------------------------------------------
@app.get("/api/voices")
def voices(user: str = Depends(current_user)):
    return cached("voices", 3600, elevenlabs.voices)


@app.post("/api/jobs")
def create_job(spec: dict, user: str = Depends(current_user)):
    spec = dict(spec)
    draft_id = spec.pop("draft_id", None)
    known = {f.name for f in fields(JobSpec)}
    unknown = set(spec) - known
    if unknown:
        raise HTTPException(400, f"unknown fields: {sorted(unknown)}")
    required = [f.name for f in fields(JobSpec) if f.default is MISSING and f.default_factory is MISSING]
    missing = [name for name in required if not spec.get(name)]
    if missing:
        raise HTTPException(400, f"missing: {', '.join(missing)}")
    if spec.get("angles"):
        # packshots come only from an approved draft; whatever the client sends is ignored, never trusted
        if not draft_id:
            raise HTTPException(400, "angles need a draft_id: preview and approve the packshots first")
        try:
            draft = drafts.get(str(draft_id))
            spec["angle_count"] = len(spec["angles"])
            if draft.d["angle_count"] != spec["angle_count"]:
                raise DraftError(f"the packshots were prepared for {draft.d['angle_count']} angles, the ad has "
                                 f"{spec['angle_count']}; open the packshot step again")
            if sorted(draft.d["ratios"]) != sorted(spec.get("ratios") or []):
                raise DraftError("the sizes changed after the packshots were approved; open the packshot step again")
            spec["packshots"] = draft.final_specs()
            for a, v in zip(spec["angles"], draft.versions()):
                a["packshot"] = draft.overrides_for(v) or None
        except DraftError as e:
            raise HTTPException(400, str(e))
    elif spec.get("packshots"):
        raise HTTPException(400, "packshots are only accepted with angles")
    if spec.get("destination_id") or spec.get("manual_id") is not None or spec.get("manual_prefix"):
        if checked_game(spec["game_folder_id"], user) != spec["game"]:
            raise HTTPException(400, "Game and Drive folder do not match.")
    parsed = JobSpec(**spec)
    problems = validate(parsed)
    if problems:
        raise HTTPException(400, "; ".join(problems))
    return worker.submit(user, asdict(parsed))


@app.get("/api/jobs")
def list_jobs(user: str = Depends(current_user)):
    return [{k: j[k] for k in ("id", "user", "status", "created", "finished", "error")}
            | {"game": j["spec"].get("game"), "concept": j["spec"].get("concept"),
                "angles": len(j["spec"].get("angles") or []) or 1} for j in store.recent()]


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str, user: str = Depends(current_user)):
    job = store.get(job_id)
    if not job:
        raise HTTPException(404, "no such job")
    return job


@app.get("/api/jobs/{job_id}/files/{file_id}")
def download_job_file(job_id: str, file_id: str, user: str = Depends(current_user)):
    """Download one rendered file through the service account; only files a job of this service produced."""
    job = store.get(job_id)
    entry = next((f for f in ((job or {}).get("result") or {}).get("files", []) if f.get("id") == file_id), None)
    if not entry:
        raise HTTPException(404, "no such file in this job")
    tmp = tempfile.mkdtemp()
    path = drive.download(file_id, os.path.join(tmp, entry["name"]))
    return FileResponse(path, media_type="video/mp4", filename=entry["name"],
                        background=BackgroundTask(shutil.rmtree, tmp, ignore_errors=True))


# -- packshot drafts: preview, edit, undo, approve (the render only takes approved packshots) --------------
PREVIEW_SIZE = {"9x16": (540, 960), "4x5": (540, 675), "16x9": (960, 540)}
_FILE_ID = re.compile(r"^[\w-]{10,100}$")
_asset_lock = threading.Lock()


def _draft(draft_id: str):
    try:
        return drafts.get(draft_id)
    except DraftError as e:
        raise HTTPException(404, str(e))


def _local_image(file_id: str | None) -> str | None:
    """Path of a Drive image in the local cache (downloaded once), or None for no image."""
    if not file_id:
        return None
    if not _FILE_ID.match(file_id):
        raise HTTPException(400, "bad file id")
    path = os.path.join(DATA_DIR, "cache", file_id)
    with _asset_lock:
        if not os.path.exists(path):
            meta = drive.metadata(file_id, "id,mimeType,size")
            if not meta["mimeType"].startswith("image/") or int(meta.get("size") or 0) > 15_000_000:
                raise HTTPException(400, "the icon and the background must be images under 15 MB")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            drive.download(file_id, path + ".part")
            os.replace(path + ".part", path)
    return path


def _changes(body: dict) -> dict:
    changes = body.get("changes")
    if not isinstance(changes, dict) or not changes:
        raise HTTPException(400, "changes must be an object like {\"cta\": \"INSTALL\"}")
    return changes


@app.post("/api/drafts")
def create_draft(body: dict, user: str = Depends(current_user)):
    try:
        draft = drafts.create(str(body.get("game", ""))[:80], body.get("ratios") or ["9x16", "4x5", "16x9"],
                              int(body.get("angle_count", angles_mod.DEFAULT_ANGLE_COUNT)), body.get("shared") or {})
    except (DraftError, ValueError, TypeError) as e:
        raise HTTPException(400, str(e))
    return draft.summary()


@app.get("/api/drafts/{draft_id}")
def get_draft(draft_id: str, user: str = Depends(current_user)):
    return _draft(draft_id).summary()


@app.put("/api/drafts/{draft_id}/config")
def configure_draft(draft_id: str, body: dict, user: str = Depends(current_user)):
    draft = _draft(draft_id)
    try:
        draft.configure(int(body["angle_count"]) if "angle_count" in body else None, body.get("ratios"))
    except (DraftError, ValueError, TypeError) as e:
        raise HTTPException(400, str(e))
    return draft.summary()


@app.post("/api/drafts/{draft_id}/packshots/{version}")
def edit_packshot(draft_id: str, version: int, body: dict, user: str = Depends(current_user)):
    """Change the shared packshot (version 0) or one angle's own settings; null on an angle follows the shared one."""
    draft = _draft(draft_id)
    changes = _changes(body)
    _local_image(changes.get("icon")), _local_image(changes.get("bg_image"))  # fail now, not in the preview
    try:
        draft.edit(version, changes)
    except (DraftError, ValueError) as e:
        raise HTTPException(400, str(e))
    return draft.summary()


@app.post("/api/drafts/{draft_id}/packshots/{version}/undo")
def undo_packshot(draft_id: str, version: int, user: str = Depends(current_user)):
    draft = _draft(draft_id)
    try:
        draft.undo(version)
    except DraftError as e:
        raise HTTPException(400, str(e))
    return draft.summary()


@app.get("/api/drafts/{draft_id}/preview/{version}/{ratio}.png")
def packshot_preview(draft_id: str, version: int, ratio: str, user: str = Depends(current_user)):
    draft = _draft(draft_id)
    if ratio not in PREVIEW_SIZE or ratio not in draft.d["ratios"]:
        raise HTTPException(404, "no such size in this ad")
    try:
        spec = draft.spec_for(version)
        path = draft.preview_path(version, ratio)
        if not path.exists():
            w, h = PREVIEW_SIZE[ratio]
            packshot.render_preview(spec, str(path), w, h, ratio, _local_image(spec["icon"]), _local_image(spec["bg_image"]))
        draft.mark_previewed(version, ratio)
    except (DraftError, ValueError) as e:
        raise HTTPException(400, str(e))
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "no-store"})


@app.post("/api/drafts/{draft_id}/approve/{version}")
def approve_packshot(draft_id: str, version: int, user: str = Depends(current_user)):
    draft = _draft(draft_id)
    try:
        draft.approve(version)
    except DraftError as e:
        raise HTTPException(400, str(e))
    return draft.summary()


# -- AI suggestions (cut, crop, hook, script) ---------------------------------------
_analyses: dict[str, dict] = {}


def angle_brief(brief: str, index: int, total: int, others: list) -> str:
    """The user's brief plus what makes this angle different from the others already planned."""
    if total < 2:
        return brief
    seen = "".join(f"\n  - angle {o['n']}: hook \"{str(o.get('hook', ''))[:80]}\"; says: "
                   f"\"{' '.join(str(l)[:120] for l in o.get('lines', []))[:300]}\"" for o in others[:2])
    extra = (f"This is angle {index} of {total} for the SAME game: {total} separate ads that will be A/B tested. "
             "Each angle must sell the game differently, with a different viewer emotion or motive, a different "
             "moment or feature of the gameplay, a different hook idea and different voiceover content. "
             "Do not reword another angle." + (f" Angles already planned, do not repeat their idea:{seen}" if seen else ""))
    return (brief.strip() + "\n\n" + extra).strip()


def _run_analysis(task_id: str, game: str, footage_id: str, brief: str, lang: str,
                  total: int = 1, index: int = 1, others: list = (), every: bool = False, director=None) -> None:
    """One suggestion for angle `index` of `total`, or (every=True) one per angle, each steered away from the others."""
    try:
        with tempfile.TemporaryDirectory() as work:
            video = drive.download(footage_id, os.path.join(work, "footage.mp4"))
            duration = qa.probe(video).duration_s
            if not every:
                result = analysis.suggest(video, work, game, angle_brief(brief, index, total, list(others)),
                                          duration, lang, prov=director)
                _analyses[task_id] = {"status": "done", "result": result, "duration": duration}
                return
            results: list[dict] = []
            for n in range(1, total + 1):
                _analyses[task_id] = {"status": "running", "done": n - 1, "of": total}
                done = [{"n": i + 1, "hook": r["hook"], "lines": [l["text"] for l in r["lines"]]}
                        for i, r in enumerate(results)]
                results.append(analysis.suggest(video, os.path.join(work, f"a{n}"), game,
                                                angle_brief(brief, n, total, done), duration, lang, prov=director))
        _analyses[task_id] = {"status": "done", "results": results, "duration": duration}
    except Exception as e:
        _analyses[task_id] = {"status": "failed", "error": str(e) or type(e).__name__}


def directors():
    if os.getenv("ANALYSIS_PROVIDER") or os.getenv("ANALYSIS_MODEL"):
        return [analysis.provider()] if analysis.provider() else []
    return [p for p in analysis.ORDER if analysis._configured(p)]


@app.get("/api/config")
def config(user: str = Depends(current_user)):
    return {"directors": directors(), "videos": magnific.VIDEOS, "images": magnific.IMAGES, "magnific": magnific.enabled(user), "ai": analysis.provider() is not None, "max_angles": angles_mod.MAX_ANGLES,
            "default_angles": angles_mod.DEFAULT_ANGLE_COUNT}


@app.post("/api/analyze")
def analyze(body: dict, user: str = Depends(current_user)):
    if analysis.provider() is None:
        raise HTTPException(400, "AI suggestions are not configured (PLANNER_RUNTIME_ARN, OPENAI_API_KEY or ANTHROPIC_API_KEY)")
    director = body.get("director") or None
    if director and director not in directors():
        raise HTTPException(400, "Director unavailable")
    game, footage_id = str(body.get("game", "")), str(body.get("footage_id", ""))
    if not game or not footage_id:
        raise HTTPException(400, "game and footage_id are required")
    task_id = secrets.token_hex(6)
    _analyses[task_id] = {"status": "running"}
    for old in list(_analyses)[:-50]:  # keep the dict small
        _analyses.pop(old, None)
    try:
        total = min(max(int(body.get("total", 1)), 1), angles_mod.MAX_ANGLES)
        index = min(max(int(body.get("index", 1)), 1), total)
    except (TypeError, ValueError):
        raise HTTPException(400, "total and index are numbers")
    others = [{"n": int(o.get("n", 0)), "hook": str(o.get("hook", ""))[:200], "lines": [str(l)[:200] for l in o.get("lines", [])[:6]]}
              for o in (body.get("others") or [])[:2] if isinstance(o, dict)]
    threading.Thread(target=_run_analysis, daemon=True, args=(
        task_id, game, footage_id, str(body.get("brief", ""))[:2000], str(body.get("lang", "EN"))[:2],
        total, index, others, bool(body.get("every")), director)).start()
    return {"id": task_id}


@app.get("/api/analyze/{task_id}")
def analysis_status(task_id: str, user: str = Depends(current_user)):
    task = _analyses.get(task_id)
    if not task:
        raise HTTPException(404, "no such analysis")
    return task


@app.get("/healthz")
def healthz():
    return {"ok": True}


ICONS = {"favicon.ico": "image/x-icon", "favicon-16.png": "image/png", "favicon-32.png": "image/png",
         "apple-touch-icon.png": "image/png", "icon-192.png": "image/png", "icon-512.png": "image/png"}


@app.get("/favicon.ico")
@app.get("/static/{name}")
def icon(name: str = "favicon.ico"):
    if name not in ICONS:
        raise HTTPException(404, "not found")
    return FileResponse(os.path.join(STATIC, name), media_type=ICONS[name],
                        headers={"Cache-Control": "public, max-age=86400"})


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC, "index.html"))


# A quote is free. Only an explicit submit request can create a paid task.
intros = magnific.Intros(DATA_DIR)


def intro_user(user: str = Depends(current_user)):
    if not magnific.enabled(user):
        raise HTTPException(403, "Magnific is not configured for this account.")
    return user


@app.post("/api/intros/quote")
def quote_intro(body: dict, user: str = Depends(intro_user)):
    game = body.get("game")
    if not any(g["id"] == game for g in games(user)):
        raise HTTPException(400, "Select an existing game.")
    return intros.quote(user, game, str(body.get("prompt", "")), body.get("resolution"),
                        body.get("model", "kling-30"), body.get("frame"))


@app.post("/api/intros/{key}/submit")
def submit_intro(key: str, user: str = Depends(intro_user)):
    return intros.submit(user, key)


@app.post("/api/intros/{key}/refresh")
def refresh_intro(key: str, user: str = Depends(intro_user)):
    return intros.poll(user, key)


@app.get("/api/intros/{key}/preview")
def preview_intro(key: str, user: str = Depends(intro_user)):
    row = intros.get(user, key)
    if row["status"] != "ready" or not intros.path(row).is_file():
        raise HTTPException(404, "Preview unavailable")
    return FileResponse(intros.path(row), media_type="image/png" if intros.path(row).suffix == ".png" else "video/mp4", headers={"Cache-Control": "private, no-store"})


@app.post("/api/intros/{key}/approve")
def approve_intro(key: str, user: str = Depends(intro_user)):
    def upload(game, path, name):
        folder = _assets_folder(game, create=True, sub="Footage")
        existing = drive.find_child(folder, name, folder=False)
        return (existing or drive.upload(path, folder, name))["id"]
    return intros.approve(user, key, upload)
