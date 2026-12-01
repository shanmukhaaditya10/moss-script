"""Tiny shared helper: load keys, call the Moss API, time it, save results.

Standard library only. Used by inference_test.py and tasks_test.py.
"""

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

BASE = "https://inference.moss.dev/v1"
HERE = Path(__file__).parent


def load_env() -> None:
    """Read MOSS_PROJECT_ID / MOSS_PROJECT_KEY from .env (this folder or the parent)."""
    for env in (HERE / ".env", HERE.parent / ".env"):
        if env.exists():
            for line in env.read_text().splitlines():
                if "=" in line and not line.strip().startswith("#"):
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())


def creds() -> tuple[str, str]:
    load_env()
    pid, key = os.environ.get("MOSS_PROJECT_ID"), os.environ.get("MOSS_PROJECT_KEY")
    if not pid or not key:
        raise SystemExit("Missing MOSS_PROJECT_ID / MOSS_PROJECT_KEY in .env")
    return pid, key


def token() -> str:
    return ":".join(creds())


@dataclass
class Result:
    status: int
    body: dict | str
    headers: dict
    ms: float

    def header(self, name: str):
        return {k.lower(): v for k, v in self.headers.items()}.get(name.lower())


def call(method: str, path: str, body: dict | None = None,
         headers: dict | None = None, auth: str | None = None, timeout: int = 200) -> Result:
    """One HTTP call. Never raises on 4xx/5xx: returns the status instead."""
    h = {"Authorization": f"Bearer {auth or token()}", "Content-Type": "application/json"}
    h.update(headers or {})
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method, headers=h)

    start = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, raw, resp_headers = r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        status, raw, resp_headers = e.code, e.read(), dict(e.headers)
    ms = (time.perf_counter() - start) * 1000

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        parsed = raw.decode(errors="replace")
    return Result(status, parsed, resp_headers, ms)


def download(path: str) -> bytes:
    """GET a file (e.g. a task screenshot) as raw bytes."""
    req = urllib.request.Request(BASE + path, headers={"Authorization": f"Bearer {token()}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def stream(path: str, body: dict, headers: dict | None = None) -> dict:
    """Streaming call to /responses or /chat/completions.

    Returns time to first word, total time, the text, every event type seen, and the
    last usage block (so we can see what a streamed reply cost)."""
    h = {"Authorization": f"Bearer {token()}", "Content-Type": "application/json"}
    h.update(headers or {})
    req = urllib.request.Request(BASE + path, method="POST", headers=h,
                                 data=json.dumps({**body, "stream": True}).encode())
    start, first, text, kinds, usage, steps = time.perf_counter(), None, "", [], None, []
    with urllib.request.urlopen(req, timeout=200) as r:
        resp_headers = dict(r.headers)
        for line in r:  # server-sent events: lines like  data: {...}
            line = line.decode().strip()
            if not line.startswith("data:") or line == "data: [DONE]":
                continue
            ev = json.loads(line[5:])
            kind = ev.get("type") or ("moss_tool_step" if ev.get("moss_tool_step") else "chunk")
            if kind not in kinds:
                kinds.append(kind)
            delta = ev.get("delta") if kind == "response.output_text.delta" else None
            if kind == "chunk":  # chat completions chunk
                delta = ((ev.get("choices") or [{}])[0].get("delta") or {}).get("content")
            if ev.get("moss_tool_step"):
                steps.append(ev["moss_tool_step"].get("type"))
            if delta:
                first = first or time.perf_counter()
                text += delta
            usage = ev.get("usage") or (ev.get("response") or {}).get("usage") or usage
    end = time.perf_counter()
    lower = {k.lower(): v for k, v in resp_headers.items()}
    return {"first_word_ms": round((first - start) * 1000) if first else None,
            "total_ms": round((end - start) * 1000), "text": text, "events": kinds,
            "tool_steps": steps, "usage": usage, "retrieve_ms": lower.get("x-moss-retrieve-ms")}


def output_text(resp: dict) -> str:
    """Pull the reply text out of a /responses result."""
    if not isinstance(resp, dict):
        return str(resp)
    if resp.get("output_text"):
        return resp["output_text"]
    return "".join(c.get("text", "") for item in resp.get("output", [])
                   for c in (item.get("content") or []) if isinstance(c, dict))


def save(name: str, data) -> Path:
    """Merge results into results/<name>.json (one file per script)."""
    out = HERE / "results" / f"{name}.json"
    out.parent.mkdir(exist_ok=True)
    old = json.loads(out.read_text()) if out.exists() else {}
    out.write_text(json.dumps({**old, **data}, indent=2, default=str))
    return out
