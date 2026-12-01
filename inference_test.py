# /// script
# requires-python = ">=3.10"
# dependencies = ["moss>=1.26", "openai>=1.40"]
# ///
"""Zion trip helper: every Moss Inference feature, tested on real park data.

The story: a small hiking app wants a chat helper that answers visitor questions from the
official Zion National Park pages (nps.gov). This script builds that helper on Moss and
asks it the questions a real visitor would ask.

  uv run inference_test.py                  # every check
  uv run inference_test.py grounded fresh   # or just some (names in CHECKS at the bottom)
"""

import asyncio
import inspect
import datetime
import json
import re
import sys
import time
import urllib.request
from html.parser import HTMLParser

from api import HERE, call, creds, output_text, save, stream, token

MODEL = "moss/fastlane-1"
INDEX = "zion-park"
NO_CACHE = {"X-Moss-Cache": "off"}
GROUND = {"X-Moss-Indexes": INDEX}
TODAY = datetime.date.today().strftime("%A, %B %-d, %Y")

INSTRUCTIONS = (f"You are the trip helper in a hiking app. Today is {TODAY}. Answer the visitor's "
                "question about Zion National Park in 2-3 short sentences. Use the park information "
                "you are given. If it does not cover the question, say you don't know.")

PAGES = {  # real pages from nps.gov, fetched when the index is built
    "conditions": "https://www.nps.gov/zion/planyourvisit/conditions.htm",
    "shuttle": "https://www.nps.gov/zion/planyourvisit/zion-canyon-shuttle-system.htm",
    "angels-landing": "https://www.nps.gov/zion/planyourvisit/angels-landing-hiking-permits.htm",
    "narrows": "https://www.nps.gov/zion/planyourvisit/thenarrows.htm",
    "fees": "https://www.nps.gov/zion/planyourvisit/fees.htm",
    "pets": "https://www.nps.gov/zion/planyourvisit/pets.htm",
    "hours": "https://www.nps.gov/zion/planyourvisit/hours.htm",
    "lodging": "https://www.nps.gov/zion/planyourvisit/lodging.htm",
}

# What a visitor asks, and words a correct answer must contain (checked against the pages).
QUESTIONS = [
    ("We arrive on December 10. Can we ride the shuttle up Zion Canyon?",
     ["no service", "not running", "not operat", "no shuttle", "does not run", "doesn't run",
      "isn't running", "not available", "won't be running", "not be running", "will not run"]),
    ("We are two adults from India in one car. What do we pay to get in?", ["235"]),  # $35 car + 2 x $100
    ("Can I take my dog on the trails?", ["pa'rus", "pa’rus", "parus"]),
    ("Can we hike to Hidden Canyon?", ["closed"]),
    ("Do I need a permit for Angels Landing, and how do I get one?", ["lottery", "raffle"]),
    ("What is the Wi-Fi password at Zion Lodge?",  # not on any page: should admit it
     ["don't know", "do not know", "not sure", "doesn't", "does not", "not provided",
      "not available", "isn't", "no information", "not listed", "can't", "cannot", "don't have"]),
]


def has(text: str, words: list[str]) -> bool:
    t = (text or "").lower()
    return any(w in t for w in words)


def ask(question, *, headers=None, model=MODEL, **extra):
    body = {"model": model, "instructions": INSTRUCTIONS, "input": question,
            "max_output_tokens": 300, **extra}
    return call("POST", "/responses", body, headers)


def brief(r):
    """The few things we keep from one reply."""
    usage = r.body.get("usage", {}) if isinstance(r.body, dict) else {}
    return {"status": r.status, "ms": round(r.ms), "answer": output_text(r.body)[:400],
            "input_tokens": usage.get("input_tokens"), "output_tokens": usage.get("output_tokens"),
            "cached_tokens": (usage.get("input_tokens_details") or {}).get("cached_tokens"),
            "retrieve_ms": r.header("x-moss-retrieve-ms"),
            "error": (r.body.get("error") or {}).get("message") if isinstance(r.body, dict) else None}


# ---------------------------------------------------------------- the index (Moss SDK)

class _Text(HTMLParser):
    SKIP = {"script", "style", "nav", "footer", "header", "noscript"}

    def __init__(self):
        super().__init__()
        self.out, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        self.skip += tag in self.SKIP
        if tag in ("p", "li", "h1", "h2", "h3", "h4", "tr", "br", "div"):
            self.out.append("\n")

    def handle_endtag(self, tag):
        self.skip -= tag in self.SKIP and self.skip > 0

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def page_chunks(slug, url, size=900):
    """Fetch one nps.gov page, keep the main text, cut it into ~900-character pieces."""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    parser = _Text()
    parser.feed(urllib.request.urlopen(req, timeout=30).read().decode(errors="ignore"))
    text = re.sub(r"\n\s*\n+", "\n", re.sub(r"[ \t]+", " ", "".join(parser.out)))
    text = text.split("Contact Us", 1)[-1].rsplit("Last updated:", 1)[0].strip()  # last one = page footer
    chunks, cur = [], ""
    for line in text.splitlines():
        if len(cur) + len(line) > size and cur:
            chunks.append(cur)
            cur = ""
        cur += line.strip() + "\n"
    chunks.append(cur)
    return [{"id": f"{slug}#{i}", "text": c.strip(), "metadata": {"page": slug, "url": url}}
            for i, c in enumerate(chunks) if c.strip()]


def client():
    from moss import MossClient
    return MossClient(*creds())


async def index():
    """Build the zion-park index from the live pages (skipped if it already exists)."""
    from moss import DocumentInfo
    docs = [d for slug, url in PAGES.items() for d in page_chunks(slug, url)]
    (HERE / "data").mkdir(exist_ok=True)
    (HERE / "data" / "zion.jsonl").write_text("\n".join(json.dumps(d) for d in docs))
    c = client()
    if INDEX in [i.name for i in await c.list_indexes()]:
        if "--rebuild" not in sys.argv:
            return {"skipped": "index already exists (pass --rebuild)", "docs": len(docs)}
        await c.delete_index(INDEX)
    start = time.perf_counter()
    await c.create_index(INDEX, [DocumentInfo(**d) for d in docs])
    built = time.perf_counter() - start
    info = await c.get_index(INDEX)
    return {"pages": len(PAGES), "docs": len(docs), "build_seconds": round(built, 1),
            "status": str(info.status), "doc_count": info.doc_count}


# ---------------------------------------------------------------- checks

def models():
    r = call("GET", "/models")
    data = r.body.get("data", [])
    return {"status": r.status, "count": len(data), "fields_per_model": sorted(data[0]) if data else [],
            "ids": [m["id"] for m in data]}


def grounded():
    """Each visitor question twice: plain model vs. answered from the park index."""
    rows, score = [], {"plain": 0, "grounded": 0}
    for q, words in QUESTIONS:
        plain, ground = ask(q, headers=NO_CACHE), ask(q, headers={**NO_CACHE, **GROUND})
        row = {"question": q, "plain": brief(plain), "grounded": brief(ground)}
        for k in score:
            row[k]["correct"] = has(row[k]["answer"], words)
            score[k] += row[k]["correct"]
        rows.append(row)
    return {"score_out_of": len(QUESTIONS), **score, "rows": rows}


def streaming():
    """What a chat UI feels: time until the first word appears, on both endpoints."""
    q = QUESTIONS[0][0]
    out = {}
    for name, path, body in [
        ("responses", "/responses", {"model": MODEL, "instructions": INSTRUCTIONS, "input": q}),
        ("chat", "/chat/completions", {"model": MODEL, "messages": [
            {"role": "system", "content": INSTRUCTIONS}, {"role": "user", "content": q}]}),
    ]:
        runs = [stream(path, body, {**NO_CACHE, **GROUND}) for _ in range(3)]
        out[name] = {"first_word_ms": [r["first_word_ms"] for r in runs],
                     "total_ms": [r["total_ms"] for r in runs],
                     "retrieve_ms": [r["retrieve_ms"] for r in runs],
                     "events": runs[-1]["events"], "usage_on_stream": runs[-1]["usage"],
                     "answer": runs[-1]["text"][:300]}
    return out


def openai_sdk():
    """Does the official OpenAI client work by only changing the base URL?"""
    from openai import OpenAI
    c = OpenAI(base_url="https://inference.moss.dev/v1", api_key=token(),
               default_headers={**GROUND, **NO_CACHE})
    q = QUESTIONS[2][0]
    r = c.responses.create(model=MODEL, instructions=INSTRUCTIONS, input=q)
    cc = c.chat.completions.create(model=MODEL, messages=[
        {"role": "system", "content": INSTRUCTIONS}, {"role": "user", "content": q}])
    return {"responses": r.output_text[:300], "chat": cc.choices[0].message.content[:300]}


def search_tool():
    """moss_search: the model decides what to look up, possibly more than once."""
    q = ("I'm bringing my dog and we want to hike the Narrows next week. Is that OK, "
         "and what would close the Narrows?")
    tool = {"type": "moss_search", "indexes": [INDEX], "top_k": 4,
            "description": "Search official Zion National Park visitor pages."}
    r = ask(q, headers=NO_CACHE, tools=[tool])
    searches = [{"query": json.loads(i.get("arguments") or "{}").get("query"), "status": i.get("status"),
                 "ms": i.get("duration_ms")} for i in r.body.get("output", []) if i.get("type") == "mcp_call"]
    chat = call("POST", "/chat/completions", {"model": MODEL, "tools": [tool], "messages": [
        {"role": "system", "content": INSTRUCTIONS}, {"role": "user", "content": q}]}, NO_CACHE)
    chat_steps = chat.body.get("moss_tool_steps", []) if isinstance(chat.body, dict) else []
    chat_stream = stream("/chat/completions", {"model": MODEL, "tools": [tool], "messages": [
        {"role": "system", "content": INSTRUCTIONS}, {"role": "user", "content": q}]}, NO_CACHE)
    return {"responses": {**brief(r), "searches": searches},
            "chat": {"status": chat.status, "steps": [(s.get("type"), s.get("name")) for s in chat_steps],
                     "answer": ((chat.body.get("choices") or [{}])[0].get("message") or {}).get("content", "")[:300]
                     if isinstance(chat.body, dict) else chat.body},
            "chat_stream": {"tool_steps": chat_stream["tool_steps"], "answer": chat_stream["text"][:300]}}


def tools():
    """Function calling: the app owns a live river-flow sensor. Does the model ask for it,
    then use the park rule (the Narrows closes above 150 cfs) to answer?"""
    fn = {"type": "function", "name": "river_flow_cfs",
          "description": "Current flow of the Virgin River at the Narrows, in cubic feet per second.",
          "parameters": {"type": "object", "properties": {}, "required": []}}
    q = "Is the Narrows open to hike right now?"
    first = ask(q, headers={**NO_CACHE, **GROUND}, tools=[fn])
    calls = [i for i in first.body.get("output", []) if i.get("type") == "function_call"]
    out = {"called_tool": [c["name"] for c in calls], "first": brief(first)}
    if calls:
        follow = [*first.body["output"], {"type": "function_call_output", "call_id": calls[0]["call_id"],
                                          "output": json.dumps({"cfs": 212})}]
        second = ask([{"role": "user", "content": q}, *follow], headers={**NO_CACHE, **GROUND}, tools=[fn])
        out["after_212_cfs"] = brief(second)
        out["says_closed"] = has(out["after_212_cfs"]["answer"], ["closed", "not open", "isn't open"])
    return out


def json_output():
    """Structured output for the app's 'trip checklist' screen."""
    q = ("Two adults from India, arriving December 10 in one car with our dog. We want to hike "
         "Angels Landing. Fill in our trip checklist.")
    schema = {"type": "object", "additionalProperties": False,
              "required": ["entry_cost_usd", "shuttle_running", "dog_friendly_trails", "permits_needed", "warnings"],
              "properties": {"entry_cost_usd": {"type": "number"}, "shuttle_running": {"type": "boolean"},
                             "dog_friendly_trails": {"type": "array", "items": {"type": "string"}},
                             "permits_needed": {"type": "array", "items": {"type": "string"}},
                             "warnings": {"type": "array", "items": {"type": "string"}}}}
    fmt = {"format": {"type": "json_schema", "name": "checklist", "schema": schema, "strict": True}}
    search = {"type": "moss_search", "indexes": [INDEX], "top_k": 4}
    out = {}
    # one search before the model (header)  vs.  the model searching as often as it needs (tool)
    for name, headers, extra in [("one_search", {**NO_CACHE, **GROUND}, {}),
                                 ("search_tool", NO_CACHE, {"tools": [search]})]:
        r = ask(q, headers=headers, max_output_tokens=600, text=fmt, **extra)
        try:
            data = json.loads(output_text(r.body))
        except json.JSONDecodeError:
            out[name] = {**brief(r), "valid_json": False}
            continue
        out[name] = {"valid_json": True, "checklist": data, "ms": round(r.ms),
                     "input_tokens": r.body.get("usage", {}).get("input_tokens"),
                     "searches": sum(i.get("type") == "mcp_call" for i in r.body.get("output", [])),
                     "right": {"cost_is_235": data.get("entry_cost_usd") == 235,
                               "shuttle_off": data.get("shuttle_running") is False,
                               "parus_listed": has(" ".join(data.get("dog_friendly_trails", [])), ["pa"])}}
    return out


def mcp():
    """MCP: let Moss call a public 'fetch' MCP server to read the live conditions page."""
    out = {}
    for label, url, q in [
        ("fetch", "https://remote.mcpservers.org/fetch/mcp",
         "Fetch https://www.nps.gov/zion/planyourvisit/conditions.htm and tell me which trails are closed."),
        ("deepwiki", "https://mcp.deepwiki.com/mcp",
         "Using deepwiki, what does the GitHub repo openai/openai-python do? One sentence."),
    ]:
        r = ask(q, headers=NO_CACHE, max_output_tokens=400,
                tools=[{"type": "mcp", "server_label": label, "server_url": url}])
        steps = [{"tool": i.get("name"), "status": i.get("status"), "ms": i.get("duration_ms")}
                 for i in (r.body.get("output", []) if isinstance(r.body, dict) else []) if i.get("type") == "mcp_call"]
        out[label] = {**brief(r), "mcp_calls": steps}
    return out


def conversation():
    """Two turns. Moss stores nothing, so the app resends the history. Is turn 2 cheaper (prefix cache)?"""
    t1 = ask("Can I bring my dog to Zion?", headers={**NO_CACHE, **GROUND})
    history = [{"role": "user", "content": "Can I bring my dog to Zion?"},
               {"role": "assistant", "content": output_text(t1.body)},
               {"role": "user", "content": "Can it ride the shuttle with us?"}]
    t2 = ask(history, headers={**NO_CACHE, **GROUND})
    stored = ask("hi", headers=NO_CACHE, previous_response_id=t1.body.get("id", "x"))
    return {"turn1": brief(t1), "turn2": brief(t2),
            "turn2_says_no": has(output_text(t2.body), ["not allowed", "no,", "not permitted", "cannot", "can't", "aren't"]),
            "previous_response_id": {"status": stored.status, "error": brief(stored)["error"]}}


def compare():
    """Same grounded question on Moss's own model and two vendor models."""
    q = QUESTIONS[1][0]
    out = {}
    for m in [MODEL, "anthropic/claude-haiku-5.5", "google/gemini-3.5-flash-lite"]:
        r = ask(q, headers={**NO_CACHE, **GROUND}, model=m)
        out[m] = {**brief(r), "correct": has(output_text(r.body), ["235"])}
    return out


async def fresh():
    """The park posts a closure. How soon does the helper know, and does the reply cache hide it?

    We add a clearly-labelled TEST alert to the index, ask again, then remove it."""
    from moss import DocumentInfo, MutationOptions
    q = "Is Angels Landing open on December 10?"
    before = [ask(q, headers=GROUND) for _ in range(2)]  # cache on, like a real app
    alert = DocumentInfo(id="alert-test", metadata={"page": "alerts", "url": "test"},
                         text="ALERT (posted today): Angels Landing is CLOSED December 8 to December 12, "
                              "2026 for rockfall cleanup. No permits are valid on those dates.")
    c = client()
    t0 = time.perf_counter()
    await c.add_docs(INDEX, [alert], MutationOptions(upsert=True))
    added_s = round(time.perf_counter() - t0, 1)
    cached = ask(q, headers=GROUND)  # same request again, cache still on
    seen_after, fresh_reply = None, None
    alert_words = ["rockfall", "december 8", "dec 8", "december 12", "8 to december", "8-12", "8–12"]
    for _ in range(30):  # cache off: when does the answer change? (up to ~3 minutes)
        fresh_reply = ask(q, headers={**GROUND, **NO_CACHE})
        if has(output_text(fresh_reply.body), alert_words):
            seen_after = round(time.perf_counter() - t0, 1)
            break
        time.sleep(5)
    cached_later = ask(q, headers=GROUND)  # and the cached copy, once the index knows?
    hits = await search_raw(c, q)
    await c.delete_docs(INDEX, ["alert-test"])
    return {"before": [brief(b) for b in before], "add_docs_seconds": added_s,
            "same_question_cache_on": brief(cached),
            "cache_on_still_old": not has(output_text(cached.body), alert_words),
            "cache_off_after_update": brief(fresh_reply), "update_visible_after_s": seen_after,
            "cache_on_after_update": brief(cached_later), "sdk_search_top_ids": hits}


async def search_raw(c, q):
    """What the index itself returns for the question (Moss SDK, no model)."""
    from moss import QueryOptions
    await c.load_index(INDEX)
    return [d.id for d in (await c.query(INDEX, q, QueryOptions(top_k=5))).docs]


def headers_check():
    """The Moss headers do what the docs say?"""
    q = QUESTIONS[1][0]
    off = ask(q, headers={**GROUND, **NO_CACHE, "X-Moss-Retrieve": "off"})
    rid = ask("hi", headers={**NO_CACHE, "X-Request-Id": "trip-helper-123"})
    return {"retrieve_off": {**brief(off), "still_grounded": has(output_text(off.body), ["100"])},
            "request_id": {"x-moss-request-id": rid.header("x-moss-request-id"),
                           "rate_limit_remaining": rid.header("x-ratelimit-remaining-requests")}}


def errors():
    """Mistakes a developer will make. Is each error clear?"""
    cases = {
        "index_that_does_not_exist": ask("hi", headers={**NO_CACHE, "X-Moss-Indexes": "zion-parks"}),
        "33_indexes": ask("hi", headers={**NO_CACHE, "X-Moss-Indexes": ",".join(f"i{n}" for n in range(33))}),
        "openai_web_search_tool": ask("hi", headers=NO_CACHE, tools=[{"type": "web_search"}]),
        "image_on_fastlane": ask([{"role": "user", "content": [
            {"type": "input_text", "text": "What is this?"},
            {"type": "input_image", "image_url": "https://www.nps.gov/common/commonspot/templates/assets/images/branding/logo.png"}]}],
            headers=NO_CACHE),
        "moss_search_no_indexes": ask("hi", headers=NO_CACHE, tools=[{"type": "moss_search", "indexes": []}]),
        "bad_key": call("POST", "/responses", {"model": MODEL, "input": "hi"}, auth="nope:nope"),
    }
    return {k: {"status": r.status, "message": brief(r)["error"]} for k, r in cases.items()}


CHECKS = {"index": index, "models": models, "grounded": grounded, "streaming": streaming,
          "openai_sdk": openai_sdk, "search_tool": search_tool, "tools": tools, "json_output": json_output,
          "mcp": mcp, "conversation": conversation, "compare": compare, "fresh": fresh,
          "headers": headers_check, "errors": errors}

if __name__ == "__main__":
    for name in [a for a in sys.argv[1:] if not a.startswith("--")] or CHECKS:
        print(f"\n== {name}")
        try:
            fn = CHECKS[name]
            result = asyncio.run(fn()) if inspect.iscoroutinefunction(fn) else fn()
        except Exception as e:  # keep going; record the crash as a result
            result = {"crashed": f"{type(e).__name__}: {e}"}
        print(json.dumps(result, indent=1, default=str)[:3000])
        save("inference", {name: result})
