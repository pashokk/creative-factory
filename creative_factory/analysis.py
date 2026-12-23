"""AI suggestions: look at the footage and propose the cut, crop, hook, voiceover and music.

Frames are sampled from the video and sent to a vision model with a forced tool call, so the
answer is structured. The result is only a suggestion: the UI fills the form and the user can
edit it. Providers, first configured wins:

- agentcore: the team's creative-factory-planner agent (bidmachine/pulse-ai-helper), Claude through
  AWS Bedrock, no Anthropic key. Needs PLANNER_RUNTIME_ARN and AWS credentials that may invoke it.
- openai (OPENAI_API_KEY) and anthropic (ANTHROPIC_API_KEY): direct calls, standard library HTTP.

ANALYSIS_PROVIDER=agentcore|openai|anthropic forces one.
"""

import base64
import glob
import json
import os
import subprocess
import urllib.error
import urllib.request
from typing import Callable, Optional

from .pipeline import ENDCARD_S, MAX_TOTAL_S, MIN_TOTAL_S

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
OPENAI_URL = "https://api.openai.com/v1/chat/completions"
DEFAULT_MODELS = {"anthropic": "claude-sonnet-5-5", "openai": "gpt-4o"}
KEY_VARS = {"openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}
ORDER = ("agentcore", "openai", "anthropic")
MAX_FRAMES = 20  # the planner agent (Bedrock) takes at most 20 images per call
WORDS_PER_SECOND = 2.5
MIN_GAMEPLAY_S = MIN_TOTAL_S - ENDCARD_S
MAX_GAMEPLAY_S = MAX_TOTAL_S - ENDCARD_S

TOOL = {
    "name": "propose_edit",
    "description": "Propose how to cut the footage into a video ad and what to say in it.",
    "input_schema": {
        "type": "object",
        "required": ["trim_start", "trim_len", "crop_top_pct", "crop_bottom_pct", "hook", "lines",
                     "music_prompt", "rationale"],
        "properties": {
            "trim_start": {"type": "number", "description": "Second of the source footage where the ad starts."},
            "trim_len": {"type": "number", "description": "Gameplay length in seconds, before the end card."},
            "crop_top_pct": {"type": "number", "description": "Percent of the frame height to cut from the top (phone status bar, notifications)."},
            "crop_bottom_pct": {"type": "number", "description": "Percent to cut from the bottom (recorder watermark, navigation bar)."},
            "hook": {"type": "string", "description": "On-screen hook for the first 3.5 s: at most 6 words, one line break allowed."},
            "lines": {
                "type": "array",
                "items": {"type": "object", "required": ["at", "text"],
                          "properties": {"at": {"type": "number", "description": "Second in the FINAL video when the line starts."},
                                         "text": {"type": "string"}}},
            },
            "music_prompt": {"type": "string"},
            "rationale": {"type": "string", "description": "Explain the cut and copy. Include requested SHOT and INTRO lines exactly as specified in the brief."},
        },
    },
}


PLANNER_LIMIT = ("Bedrock planner reached its output limit. Try another director. "
                 "Admin: check MAX_TOKENS on the AWS planner runtime.")


class AnalysisError(RuntimeError):
    pass


def sample_frames(video: str, out_dir: str, duration_s: float) -> list[tuple[float, str]]:
    """Frames spread over the whole footage, as [(second, jpeg path)]."""
    os.makedirs(out_dir, exist_ok=True)
    every = max(2.0, duration_s / MAX_FRAMES)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", video, "-vf", f"fps=1/{every},scale=360:-2",
                    "-q:v", "6", os.path.join(out_dir, "f%03d.jpg")], check=True, capture_output=True)
    paths = sorted(glob.glob(os.path.join(out_dir, "f*.jpg")))
    return [(round(i * every, 1), p) for i, p in enumerate(paths)]


def _configured(prov: str) -> bool:
    if prov == "agentcore":
        return bool(os.environ.get("PLANNER_RUNTIME_ARN", "").strip())
    return bool(os.environ.get(KEY_VARS[prov], "").strip())


def provider() -> Optional[str]:
    """Which provider is configured, or None."""
    forced = os.environ.get("ANALYSIS_PROVIDER", "").lower()
    if forced in ORDER:
        return forced if _configured(forced) else None
    return next((p for p in ORDER if _configured(p)), None)


def _model(prov: str) -> str:
    return os.environ.get("ANALYSIS_MODEL") or DEFAULT_MODELS[prov]


def _parts(frames: list[tuple[float, str]], game: str, brief: str, duration_s: float, lang: str) -> list[tuple[str, str]]:
    """The prompt as ("text", str) and ("image", base64 jpeg) parts, shared by all providers."""
    parts: list[tuple[str, str]] = [("text", (
        f"Game: {game}\nFootage length: {duration_s:.1f} s\nLanguage of voiceover and hook: {lang}\n"
        f"Brief from the user: {brief.strip() or '(none)'}\n\n"
        "Below are frames from a screen recording of gameplay, each labelled with its second in the source footage."))]
    for t, path in frames:
        with open(path, "rb") as f:
            parts += [("text", f"Source second {t}:"), ("image", base64.standard_b64encode(f.read()).decode())]
    parts.append(("text", (
        "Propose a mobile video ad built from this footage by calling propose_edit.\n"
        f"- Gameplay length {MIN_GAMEPLAY_S:g}-{MAX_GAMEPLAY_S:g} s (a {ENDCARD_S:g} s end card with the logo is added), "
        "inside the footage. Start where something engaging is already happening; skip menus, loading and idle time; "
        "end on a satisfying moment (a solved level, a reward).\n"
        "- Crop only what must be hidden: the phone status bar, notification shade, recorder watermark. Usually "
        "top 3-5 %, bottom 0-6 %. Do not cut into the game's own interface.\n"
        "- Hook: a curiosity or challenge question in at most 6 words that fits what the viewer sees first.\n"
        "- Voiceover: plan 6-12 short connected lines across the entire gameplay, about two words per second "
        "of gameplay in total. Start at 0.3 seconds relative to the selected cut. Aim for 0.4-1s gaps. "
        "End the last call to action just before the packshot. Follow the action and avoid repetition.\n"
        "- Say only what the frames show. No invented features, ratings, prices or claims such as 'free'.\n"
        "- Music: one sentence describing an instrumental bed that fits the game, no vocals.")))
    return parts


def build_request(frames: list[tuple[float, str]], game: str, brief: str, duration_s: float,
                  lang: str = "EN", prov: str = "anthropic") -> dict:
    parts = _parts(frames, game, brief, duration_s, lang)
    if prov == "openai":
        content = [{"type": "text", "text": v} if k == "text" else
                   {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + v}} for k, v in parts]
        return {"model": _model(prov), "max_completion_tokens": 1500,
                "tools": [{"type": "function", "function": {
                    "name": TOOL["name"], "description": TOOL["description"], "parameters": TOOL["input_schema"]}}],
                "tool_choice": {"type": "function", "function": {"name": TOOL["name"]}},
                "messages": [{"role": "user", "content": content}]}
    content = [{"type": "text", "text": v} if k == "text" else
               {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": v}} for k, v in parts]
    return {"model": _model(prov), "max_tokens": 1500, "tools": [TOOL],
            "tool_choice": {"type": "tool", "name": TOOL["name"]},
            "messages": [{"role": "user", "content": content}]}


def planner_payload(frames: list[tuple[float, str]], game: str, brief: str, duration_s: float, lang: str) -> dict:
    """The creative-factory-planner `plan` request (contract: pulse-ai-helper/bots/creative-factory-planner)."""
    out = []
    for t, path in frames:
        with open(path, "rb") as f:
            out.append({"t": t, "mediaType": "image/jpeg", "base64": base64.standard_b64encode(f.read()).decode()})
    return {"mode": "plan", "game": game, "brief": brief.strip(), "lang": lang, "durationS": round(duration_s, 1),
            "frames": out}


def parse_planner_reply(raw: str) -> dict:
    """The agent's final answer as {"state", "text", "plan"}; raises AnalysisError on a stream error.

    The runtime answers either one JSON object or a server-sent-event stream (start, log, finish)."""
    events = []
    for line in raw.splitlines():
        if line.startswith("data:"):
            try:
                events.append(json.loads(line[5:].strip()))
            except ValueError:
                continue
    if not events:
        try:
            whole = json.loads(raw)
        except ValueError:
            raise AnalysisError("the planner returned something unreadable; try again") from None
        events = [whole if "type" in whole else {"type": "finish", **whole}] if isinstance(whole, dict) else []
    for event in events:
        if isinstance(event, dict) and event.get("type") == "error":
            if "MaxTokensReachedException" in str(event):
                raise AnalysisError(PLANNER_LIMIT)
            raise AnalysisError(f"planner error: {event.get('error') or event.get('error_type') or 'unknown'}")
    finish = next((e for e in reversed(events) if isinstance(e, dict) and e.get("type") == "finish"), None)
    output = (finish or {}).get("output")
    if not isinstance(output, str):
        raise AnalysisError("the planner returned no answer; try again")
    lines = output.splitlines()
    state = next((l.split(":", 1)[1].strip() for l in lines if l.startswith("STATE:")), "")
    plan = None
    if "```json" in output:
        try:
            plan = json.loads(output.split("```json", 1)[1].split("```", 1)[0])
        except ValueError:
            plan = None
    prose = "\n".join(l for l in lines if not l.startswith(("KIND:", "STATE:"))).split("```", 1)[0].strip()
    return {"state": state, "text": prose, "plan": plan}


def _imds_credentials() -> Optional[dict]:
    """Credentials read straight from the metadata endpoint, or None when none is configured.

    boto3 reads them itself, but it chokes on an expiry such as 0001-01-01T00:00:00Z (a Go zero time, sent
    by endpoints with no real expiry): "date value out of range". This reads the same JSON and ignores the
    expiry, so the call still works; every call asks again, which costs one local request.
    """
    base = os.environ.get("AWS_EC2_METADATA_SERVICE_ENDPOINT", "").strip().rstrip("/")
    if not base:
        return None
    try:
        timeout = float(os.environ.get("AWS_METADATA_SERVICE_TIMEOUT") or 5)
    except ValueError:
        timeout = 5.0

    def call(path: str, method: str = "GET", headers: Optional[dict] = None) -> str:
        req = urllib.request.Request(base + path, method=method, headers=headers or {})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read().decode()

    headers: dict = {}
    try:  # IMDSv2 token; an endpoint without one answers the plain requests
        headers = {"X-aws-ec2-metadata-token": call("/latest/api/token", "PUT",
                                                    {"X-aws-ec2-metadata-token-ttl-seconds": "300"})}
    except (urllib.error.URLError, OSError, ValueError):
        pass
    try:
        role = call("/latest/meta-data/iam/security-credentials/", headers=headers).split()[0]
        data = json.loads(call(f"/latest/meta-data/iam/security-credentials/{role}", headers=headers))
    except (urllib.error.URLError, OSError, ValueError, IndexError) as e:
        raise AnalysisError(f"could not read AWS credentials from the metadata endpoint: {e}") from None
    if not isinstance(data, dict):
        raise AnalysisError("the metadata endpoint did not return a credentials object")
    fields = {str(k).lower(): v for k, v in data.items()}  # field names only, never values, go to the log
    print(f"[analysis] metadata credentials for role {role}: fields={sorted(data)}, Expiration={data.get('Expiration')!r}",
          flush=True)
    key, secret = fields.get("accesskeyid"), fields.get("secretaccesskey")
    token = fields.get("token") or fields.get("sessiontoken") or None
    if not key or not secret:
        raise AnalysisError(f"the metadata endpoint's credentials lack AccessKeyId or SecretAccessKey (fields: {sorted(data)})")
    if str(key).startswith("ASIA") and not token:  # temporary keys are useless without their session token
        raise AnalysisError(f"the metadata endpoint returned temporary keys without a session token (fields: {sorted(data)})")
    return {"aws_access_key_id": key, "aws_secret_access_key": secret, "aws_session_token": token}


def _agentcore(payload: dict) -> str:
    import uuid

    import boto3
    from botocore.config import Config
    from botocore.exceptions import BotoCoreError, ClientError

    config = Config(connect_timeout=10, read_timeout=360, retries={"total_max_attempts": 2, "mode": "standard"})
    region = os.environ.get("AWS_REGION") or "us-east-1"

    def invoke(**creds):
        client = boto3.client("bedrock-agentcore", region_name=region, config=config, **creds)
        return client.invoke_agent_runtime(
            agentRuntimeArn=os.environ["PLANNER_RUNTIME_ARN"].strip(),
            runtimeSessionId=f"creative-factory-{uuid.uuid4().hex}",  # AgentCore wants at least 33 characters
            payload=json.dumps(payload, separators=(",", ":")).encode())

    try:
        try:
            response = invoke()
        except (OverflowError, ValueError) as e:  # boto3 could not read the credentials' expiry (see above)
            creds = _imds_credentials()
            if creds is None:
                raise AnalysisError(f"AWS credentials could not be read: {e}") from None
            response = invoke(**creds)
        raw = response["response"].read()
    except ClientError as e:
        err = e.response.get("Error", {})
        if "MaxTokensReachedException" in str(err):
            raise AnalysisError(PLANNER_LIMIT) from None
        raise AnalysisError(f"AgentCore {err.get('Code', 'error')}: {err.get('Message', e)}") from None
    except BotoCoreError as e:
        raise AnalysisError(f"AgentCore: {e}") from None
    return raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)


def _planner_raw(plan: dict) -> dict:
    """EditPlan (camelCase, from the agent) in the shape normalize() takes."""
    return {"trim_start": plan["trimStart"], "trim_len": plan["trimLen"], "crop_top_pct": plan["cropTopPct"],
            "crop_bottom_pct": plan["cropBottomPct"], "hook": plan["hook"], "lines": plan["lines"],
            "music_prompt": plan.get("musicPrompt", ""), "rationale": plan.get("rationale", "")}


def _post(payload: dict, key: str, prov: str = "anthropic") -> dict:
    url = OPENAI_URL if prov == "openai" else ANTHROPIC_URL
    headers = {"content-type": "application/json"}
    headers.update({"authorization": "Bearer " + key} if prov == "openai"
                   else {"x-api-key": key, "anthropic-version": "2023-06-01"})
    workspace = os.getenv("ANTHROPIC_WORKSPACE_ID", "").strip()
    if prov == "anthropic" and workspace:
        headers["anthropic-workspace-id"] = workspace
    try:
        with urllib.request.urlopen(urllib.request.Request(url, json.dumps(payload).encode(), headers), timeout=180) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        error = {}
        try:
            error = json.loads(e.read())["error"]
            detail = error.get("message") if isinstance(error, dict) else str(error)
        except Exception:
            detail = e.reason
        if prov == "anthropic" and e.code == 400 and "anthropic-workspace-id" in str(detail).lower():
            detail = "Set ANTHROPIC_WORKSPACE_ID in Coolify or use a workspace-scoped Claude key, then redeploy."
        if prov == "openai" and e.code == 429 and (
            (isinstance(error, dict) and error.get("code") == "insufficient_quota")
            or "no credits remaining" in str(detail).lower()
        ):
            detail = "API quota exhausted. Check OpenAI API billing and project limits or choose another director."
        raise AnalysisError(f"{'OpenAI' if prov == 'openai' else 'Claude'} API {e.code}: {detail}") from None


def _proposal(response: dict, prov: str) -> Optional[dict]:
    if prov == "openai":
        for call in (response.get("choices") or [{}])[0].get("message", {}).get("tool_calls") or []:
            if call.get("function", {}).get("name") == TOOL["name"]:
                try:
                    return json.loads(call["function"]["arguments"])
                except ValueError:
                    return None
        return None
    for block in response.get("content", []):
        if block.get("type") == "tool_use" and block.get("name") == TOOL["name"]:
            return block["input"]
    return None


def normalize(raw: dict, duration_s: float) -> dict:
    """Clamp the model's answer to what the pipeline accepts."""
    if duration_s < MIN_GAMEPLAY_S:
        raise AnalysisError(f"footage is {duration_s:.0f}s; at least {MIN_GAMEPLAY_S:g}s of gameplay is needed")
    length = min(max(float(raw["trim_len"]), MIN_GAMEPLAY_S), MAX_GAMEPLAY_S, duration_s)
    start = min(max(float(raw["trim_start"]), 0.0), duration_s - length)
    lines = sorted(({"start": round(min(max(float(l["at"]), 0.0), length + ENDCARD_S - 1.0), 1), "text": str(l["text"]).strip()}
                    for l in raw.get("lines", []) if str(l.get("text", "")).strip()), key=lambda l: l["start"])
    return {
        "trim_start": round(start, 1), "trim_len": round(length, 1),
        "crop_top_pct": round(min(max(float(raw["crop_top_pct"]), 0.0), 15.0), 1),
        "crop_bottom_pct": round(min(max(float(raw["crop_bottom_pct"]), 0.0), 15.0), 1),
        "hook": str(raw["hook"]).strip(), "lines": lines,
        "music_prompt": str(raw.get("music_prompt", "")).strip(), "rationale": str(raw.get("rationale", "")).strip(),
    }


def suggest(video: str, work: str, game: str, brief: str, duration_s: float, lang: str = "EN",
            post: Optional[Callable[[dict, str], dict]] = None, prov: Optional[str] = None) -> dict:
    prov = prov or provider()
    if prov is None and post is None:
        raise AnalysisError("AI suggestions are not configured (PLANNER_RUNTIME_ARN, OPENAI_API_KEY or ANTHROPIC_API_KEY)")
    prov = prov or "anthropic"
    frames = sample_frames(video, os.path.join(work, "frames"), duration_s)
    if prov == "agentcore":
        payload = planner_payload(frames, game, brief, duration_s, lang)
        reply = parse_planner_reply(post(payload, "")["raw"] if post else _agentcore(payload))
        if reply["state"] != "Ready" or not isinstance(reply["plan"], dict):
            if "MaxTokensReachedException" in reply["text"]:
                raise AnalysisError(PLANNER_LIMIT)
            raise AnalysisError(reply["text"] or "the planner could not make a proposal; try again")
        try:
            return normalize(_planner_raw(reply["plan"]), duration_s)
        except KeyError as e:
            raise AnalysisError(f"the planner's proposal is missing {e}; try again") from None
    key = os.environ.get(KEY_VARS.get(prov, ""), "").strip()
    payload = build_request(frames, game, brief, duration_s, lang, prov)
    response = post(payload, key) if post else _post(payload, key, prov)
    raw = _proposal(response, prov)
    if raw is None:
        raise AnalysisError("the model did not return a proposal; try again")
    return normalize(raw, duration_s)
