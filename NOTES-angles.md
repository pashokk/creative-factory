# Notes: bringing angles and an editable packshot into the web app

Written before any code change on branch `claude/angles-packshot`.

## What the upload did
Commit 952459d ("Add files via upload") adds only `creative-factory-main.zip` (40 KB, a second repo:
`creative-factory/creative_factory/{angles,effects,packshot,job,assemble,footage,cli,web}.py` plus its own
`naming/qa/sizing/elevenlabs.py` and tests). It was **not unpacked into the tree and nothing was overwritten**:
`git show --stat 952459d` lists one file. `creative_factory/` still holds the app's own files. The zip's
`web.py`, `naming.py`, `qa.py`, `sizing.py`, `elevenlabs.py` are older/different copies of app files and are
**not** taken over; the new logic goes into new filenames (`angles.py`, `effects.py`, `packshot.py`,
`draft.py`), adapted to the app.

## File tree (app)
```
creative_factory/  naming sizing qa registry drive pipeline jobs auth web analysis subtitles elevenlabs  static/index.html
tests/             one test module per module, 86 tests (python3 -m unittest discover -s tests -t .)
Dockerfile, requirements.txt, .env.example, README.md, CLAUDE.md
```

## How the UI talks to the backend
`static/index.html` is a single-file vanilla-JS wizard (steps Game, Assets, Creative, Render) plus a Jobs tab.
State is in memory in the browser (`state`) and the DOM inputs. `web.py` (FastAPI) exposes:
`/api/games`, `/api/prefix`, `/api/games/{id}/assets` (list/upload), `/api/files/{id}/image`, `/api/voices`,
`/api/config`, `/api/analyze` (+poll; AI suggestion), `POST /api/jobs` (whole `JobSpec` as JSON),
`GET /api/jobs[/{id}]` (polled for progress). No server-side wizard state exists before the render starts.

## Single-creative data model
`pipeline.JobSpec` (dataclass): game, concept, footage_id, logo_id, endcard_bg_id, manual_prefix, lang,
trim_start/trim_len, crop_top_pct/crop_bottom_pct, hook, lines `[{start,text}]`, voice_id, music_prompt, ratios,
subtitles, limit_mb. Stored verbatim as `spec` in `jobs.json` (`jobs.JobStore`); the worker thread runs
`pipeline.run_job` one job at a time.

## What the render path does (`pipeline.run_job`)
validate -> `registry.reserve` (prefix + id) -> download footage/logo/bg from Drive -> end card frames
(logo, two-tone title, arrow, 5 s) -> `build_audio` (ElevenLabs line by line with word timings, music, mix) ->
optional ASS subtitles -> `render_master` (crop, blurred 9:16 fit, hook drawtext, concat with end card frames,
captions, audio) -> Drive folder `Game/year/Creatives[/Videos]/XY[id]_Concept_(date)` -> per ratio:
9x16 = master, 4x5/16x9 = `resize` (blurred-border fit of the whole master) -> `qa.run_checks` -> upload.
Always version `_v1`. Total length = gameplay + 5 s end card, must be 30-58 s.

## Gaps between the package and the app (decisions)
- The package keeps state in a job directory created up front with prefix/id; the app reserves the id when the
  render starts and has no server state before. -> a small server-side *draft* (packshot specs, history, approvals)
  adapted from `job.py`, so the approval gate is enforced on the server.
- Package packshot = 3 s drawtext clip; app end card = 5 s with logo and optional background image. -> the new
  packshot is rendered with Pillow (same PNG for preview and final), 5 s, keeps logo and end card background.
- Package assemble renders its own CLI footage layout and audio chain. -> not used; the app's `build_audio`
  and subtitles stay, the per-angle render reuses them.
- The old single-creative spec (no `angles`) keeps rendering through the unchanged legacy path (old end card).
