# Creative Factory

AI video creatives from gameplay footage: hooks, ElevenLabs voiceover and music, packshot, resizes, delivered to Google Drive in the standard folder structure.

Project plan and decisions: https://appodeal.atlassian.net/wiki/spaces/AP1/pages/7448330294
Naming convention (source of truth): https://appodeal.atlassian.net/wiki/spaces/AP1/pages/6375964682

## Spec

| Rule | Value |
|---|---|
| Ratios | 9:16, 16:9, 4:5 |
| Container | MP4 |
| Duration | 30-59 s, never 60 s or more |
| Size | up to 30 MB; working budget may be raised to 40 MB |
| Audio | AI voiceover and music (ElevenLabs), licensed for commercial ads |

File: `XY{id}_v{n}_{ratio}_{duration}s_{lang}.mp4`, e.g. `BW001_v1_9x16_59s_EN.mp4`.
Folder: `XY[001]_ConceptName_(DD.MM.YY)`.

- `XY` is the first letters of the first two words of the game name (Brain Wash = BW, My Little Spa = ML). Single-word, numeric, non-ASCII or "The ..." names are questionable: the user gives an optional two-letter abbreviation.
- A prefix already used by another game gets a digit (BW, BW1, BW2). Existing games keep their prefix (My Little Spa stays SP).
- The id is a per-game counter starting at 001, always three digits, reserved when the task starts.

## Layout

- `creative_factory/naming.py`: prefix derivation and collision handling, id counter, file and folder names, filename parsing.
- `creative_factory/sizing.py`: bitrate budget that keeps a render under the size limit.
- `creative_factory/qa.py`: QA gate (duration, size, ratio, audio present, name matches the video); `probe()` reads a file with `ffprobe`.
- `creative_factory/drive.py`: Drive API v3 with the service account (list, folders, resumable upload, download, registry scan).
- `creative_factory/pipeline.py`, `elevenlabs.py`: the render job (hook, voiceover, music, end card, 9:16 and 4:5, QA, upload).
- `creative_factory/jobs.py`, `auth.py`, `web.py`, `static/index.html`: job queue, Google sign-in, API and UI.
- `creative_factory/angles.py`, `effects.py`, `packshot.py`, `draft.py`: 1-3 angles per ad (`angles.py`: model, validation, mapping of an old single creative onto angle 1), effects as data compiled to ffmpeg (`effects.py`: `border_glow`, `sign`, `text_tile`), the packshot spec drawn with Pillow (`packshot.py`: one PNG per ratio, used for the preview and for the final frame) and the server-side draft with preview, edit, undo and approval (`draft.py`).
- `creative_factory/registry.py`: JSON cache of used prefixes and ids with a file lock, weekly injected Drive scan, atomic `reserve(game)`.

## Web UI

`creative_factory/web.py` (FastAPI) serves a five-step wizard: game and concept, assets and footage, creative (angles with trim, crop, hook, voiceover lines, voice, music prompt, effects; sizes), packshot, review and render. Everything is stored in Google Drive:

- Game folders are the folders in the Creatives shared drive; assets go to `Game/year/Assets` (logo and end card background are prefixed `logo__` and `endcard_bg__`), footage to `Assets/Footage`.
- Renders go to `Game/year/Creatives/XY[id]_Concept_(DD.MM.YY)/`. The service holds no state between jobs except the registry cache and job history in `DATA_DIR`.
- On the creative step, **AI suggestion** (`analysis.py`; the team's `creative-factory-planner` agent on AWS Bedrock via `PLANNER_RUNTIME_ARN`, or a direct OpenAI or Claude key) samples frames from the footage and proposes the cut (start and length), crop, hook, voiceover lines with timing and a music prompt; everything stays editable. Subtitles are burned in from ElevenLabs word timings (`subtitles.py`): `pop` (uppercase words, the spoken word highlighted, TikTok style), `clean` (sentence captions on a dark box, Instagram style) or off. Sizes: 9:16, 4:5 and 16:9 (resized from the 9:16 master with blurred borders).
- **Angles.** An ad has 1-3 angles (3 by default; the radio buttons on the creative step). They are different takes on the same game, delivered as `XY{id}_v1`, `_v2`, `_v3` in **one** Drive folder with one id. Each angle has its own hook, voiceover lines, voice, music prompt, cut (start, length), crop and optional effects; the subtitle style, language and sizes are shared. **Suggest with AI** fills the angle you are on (steered away from what the other tabs already say); **Suggest all angles** plans each angle in turn, told what the earlier ones cover, so they differ in idea and not only in wording. Effects (`border_glow` soft red screen border, `sign` STOP-style FAIL badge, `text_tile` caption band) have a start and end second on the gameplay.
- **Packshot step.** The 5 s end card is now an editable packshot per angle: title, tagline, button text, button, background and text colors, game icon (the logo from Assets) and background image (the end card background from Assets). Shared defaults are set once and inherited; an angle changes only what it needs ("own · use shared" goes back). Previews per ratio are drawn by the server (`packshot.render_preview`, the same picture that ends the video), with undo. **Approve** is possible only after the previews of every selected size were shown for the current settings; any edit (also to the shared defaults) clears the approval of every angle it changes. The packshots live in a server-side draft (`DATA_DIR/drafts`, kept 3 days) and the render takes them from there, so approval cannot be skipped.
- **Render step.** Blocked until every angle's packshot is approved. Renders each angle in each selected size into the one folder, names files with the normal convention (`_v1`..`_v3`), runs the QA gate per file, uploads to Drive and shows pass/fail, size and a download link per file (the app streams it from Drive; the Drive link also works).
- **Old jobs and the API.** A job spec without `angles` is a single creative (angle 1): it renders through the unchanged single-creative path with the original end card (logo, two-tone title, arrow) and the 9:16 master resized to the other ratios. With `angles` the spec needs `draft_id` (the approved packshots); `packshots` sent by a client are ignored.
- Sign-in is Google OAuth restricted to `ALLOWED_DOMAIN` (default appodeal.com). One render runs at a time.

Deploy on Coolify from this repo with the Dockerfile; set the variables from `.env.example` (including `ELEVENLABS_API_KEY`: outside the Claude sandbox there is no key-injecting proxy) (OAuth redirect URI: `BASE_URL/auth/callback`) and mount a persistent volume at `/data`. Run one replica only.

Local run (no Google sign-in): `DEV_USER=you@appodeal.com DATA_DIR=./data uvicorn creative_factory.web:app --port 8000`.

## Develop

Python 3.11+, `ffmpeg`/`ffprobe`, the Inter font, and `pip install -r requirements.txt`. The core modules (naming, sizing, qa, registry) use only the standard library.

```bash
python3 -m unittest discover -s tests -t .
```

## Not built yet

languages beyond EN, native 16:9 masters for landscape games, per-user job filtering, loudness normalisation and music ducking under the voice (the standalone package had it, the app's audio mix is unchanged), a different footage file per angle in the UI (the data model has `footage_id` per angle).

The ElevenLabs key is a host-scoped network secret for `api.elevenlabs.io` (header `xi-api-key`); code calls the API without a key and the proxy adds it.
