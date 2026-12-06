"""LLM routing, classification, summaries, tags and pricing."""
import fcntl
import functools
import json
import os
import re
import requests
import secrets
import threading
import time
import traceback

from pathlib import Path
from .core import (AUDIO_EXT, LLM_API_KEY, LLM_BASE_URL, LLM_EFFORT, LLM_MODEL, STATE, VIDEO_EXT, VIDEO_FOLDERS, finishing_touch, kv_get, kv_set, log_usage, q, update)


# ---------------------------------------------------------------- analysis with an LLM (DeepSeek, OpenAI-compatible API)

LIBRARIES = ["Movies", "TV", "Music", "Videos", "Downloads"]
SUMMARY_LANG = os.environ.get("SUMMARY_LANG", "Simplified Chinese")

# Step 1: a cheap call on the name + metadata only. It files the item and decides whether the
# content is worth transcribing and summarising (talks, tutorials...) or is already described
# well enough by what it is (a film, an episode, a music video...).
CLASSIFY_FIELDS = {
    "title": "the media's own full title, in its original language, used as the file name: keep it as published and only "
             "remove site names, upload IDs and emoji noise; never shorten it to a code or rewrite/summarize it",
    "creator": "who made or performs it: channel/uploader, director, artist or main performer; null if unknown",
    "library": " | ".join(LIBRARIES),
    "folder": " | ".join(VIDEO_FOLDERS),
    "year": "integer or null",
    "show": "the series it is from (also for that series' trailers, OP/ED and other extras), or null",
    "season": "integer or null",
    "episode": "integer, or null when it isn't an episode itself (a trailer, PV, preview, OP/ED, behind-the-scenes...)",
    "artist": "string or null",
    "album": "string or null",
    "language": "language of the media",
    "brief": "1-2 sentences on what this is, from the metadata and what you know about it",
    "tags": "3-8 short strings describing the content (topic, genre, people, place); always give some",
    "needs_transcript": "true only if what is said matters and the metadata doesn't already tell it "
                        "(talks, tutorials, news, interviews, vlogs, documentaries); "
                        "false for movies, TV episodes, music, music videos, short clips, gaming/sports footage",
    "learning_map_needed": "boolean or null: true for structured reusable knowledge (courses, tutorials, mechanisms, "
                           "substantive interviews, historical explanations, instructional gaming); false for pure "
                           "entertainment, gameplay, performance, brief news or unstructured chat; null if uncertain",
    "learning_map_confidence": "high | medium | low; use low when metadata cannot establish the video's learning value",
    "learning_map_reason": "one short sentence in Chinese explaining its knowledge structure or why a map is unnecessary",
}
CLASSIFY_SYSTEM = """You file downloaded media into a Plex library.
Libraries:
- Movies: feature films (needs title + year).
- TV: episodes of a TV series (needs show, season, episode).
- Music: audio-only music (artist, album).
- Videos: everything else that is a video (online videos, clips, talks, music videos...). Pick the best folder.
- Downloads: not media at all (software, documents, archives).
`folder` is only used for Videos; set it to "Other" otherwise.
Write `brief` and `tags` in {lang}.
When a tag means the same as one already in the library (listed in the request), use that exact spelling.
Write `brief` first, then make `tags` match it: what kind of content the brief says this is (an adult video, a talk,
a music video, a tutorial...) must also be a tag, in the library's spelling, since the library is browsed and filtered
by tags. Check the tags against the brief before replying.
Describe adult content plainly and factually like any other content; don't leave fields empty because of it.
Decide learning-map value from substance, not its folder or duration alone. A gaming tutorial or news explanation
can have reusable structure; a title containing 'tutorial' does not prove it. Prefer at least three related,
explainable ideas, mechanisms, comparisons or steps. Preserve uncertainty for later subtitle review.
Reply with one JSON object with exactly these keys:
{fields}"""

# Step 2, only when step 1 says so: summarise the transcript.
SUMMARY_FIELDS = {
    "summary": "2-4 sentences: what it is about and what is said",
    "key_points": "3-6 short strings",
    "tags": "3-6 short tags for what is actually discussed: topics, people, places, events",
}
# With timed subtitles one call also splits the video into chapters and says where each key point is made: the page
# shows them as one list (key points under the chapter they fall in), so two calls picked two sets of moments
CHAPTER_FIELDS = {
    "chapters": "4-12 chapters covering the whole video in order: [{\"t\": <seconds, taken from a block's time>, "
                "\"title\": \"short Chinese title, at most 16 characters, naming the topic, not 第一部分\"}]",
    "point_times": "for each key point, in the same order: the time (seconds) where it is said or argued most "
                   "directly, or null",
}
SUMMARY_SYSTEM = """You summarise a video for its owner from its transcript.
When speaker labels are present, distinguish each speaker's views; never infer real names or attribute
unknown/overlapping lines to a confirmed speaker.
Write in {lang}, even when the video is in another language.
Reply with one JSON object with exactly these keys:
{fields}"""


# DeepSeek's list prices, CNY per 1M tokens at peak: (input from cache, input not from cache, output incl. reasoning).
# Off-peak is half; peak is 01:00-04:00 and 06:00-10:00 UTC on weekdays (Chinese public holidays are off-peak all
# day; not known here, so those days are priced as peak). https://api-docs.deepseek.com/quick_start/pricing, 2026-10.
# LLM_PRICE="hit,miss,output" overrides. The DeepSeek balance (record_balance) shows what was really charged.
LLM_PRICES = {"deepseek-flash": (0.04, 2.0, 8.0), "deepseek-v4-pro": (0.30, 9.0, 27.0)}


def llm_cost(model, hit, miss, out, when):
    try:
        price = tuple(float(x) for x in os.environ["LLM_PRICE"].split(","))
    except (KeyError, ValueError):
        price = LLM_PRICES.get(model) or LLM_PRICES.get(LLM_MODEL)
    if not price:
        return None
    t = time.gmtime(when)
    if not (t.tm_wday < 5 and (1 <= t.tm_hour < 4 or 6 <= t.tm_hour < 10)):
        price = tuple(p / 2 for p in price)
    return round((hit * price[0] + miss * price[1] + out * price[2]) / 1e6, 6)


def record_balance():
    """DeepSeek account balance (free to ask), so 资源使用 can show what was really charged, not only list prices."""
    if not LLM_API_KEY or "deepseek" not in LLM_BASE_URL:
        return
    r = requests.get(f"{LLM_BASE_URL}/user/balance", headers={"Authorization": f"Bearer {LLM_API_KEY}"}, timeout=20)
    info = next((b for b in r.json().get("balance_infos", []) if float(b.get("total_balance") or 0) > 0),
                (r.json().get("balance_infos") or [None])[0])
    if info:
        last = q("SELECT total FROM balance ORDER BY ts DESC LIMIT 1", one=True)
        total = float(info["total_balance"])
        if not last or abs(last["total"] - total) > 1e-9 or time.time() - kv_get("balance_logged", 0) > 6 * 3600:
            q("INSERT INTO balance (ts, currency, total) VALUES (?,?,?)", (time.time(), info["currency"], total))
            kv_set("balance_logged", time.time())


# ---- Codex, then Antigravity for supported tasks, then DeepSeek.
# Keep the old enable/wait environment settings as fallbacks for existing installs.
CODEX_VIA_MAC = os.environ.get("CODEX_VIA_MAC", os.environ.get("CLAUDE_VIA_MAC", "1")) != "0"
CODEX_URGENT = {"search", "ask", "live-curator", "learning-plan", "live-copy"}
CODEX_CLAIM_WAIT = int(os.environ.get("CODEX_CLAIM_WAIT", os.environ.get("CLAUDE_CLAIM_WAIT", "90")))
CODEX_RUN_WAIT = 360  # the Mac CLI times out after 300 seconds
ANTIGRAVITY_MODELS = {
    "chapters": "gemini-4-hydrogen-medium",
    "summarize": "gemini-4-hydrogen-medium",
    "learning_map": "gemini-4-neon-medium",
    "learning_map_review": "gemini-4-neon-medium",
}


def codex_ready():
    """A Codex claim loop on the Mac asked for work lately and isn't paused (limits used up)."""
    if not CODEX_VIA_MAC:
        return False
    return any({"llm", "codex"}.issubset(json.loads(r["caps"])) and not r["paused"]
               for r in q("SELECT caps, paused FROM workers WHERE seen > ?", (time.time() - 300,)))


def codex_json(system, user, fields, purpose, job_id, usage, think):
    return mac_json(system, user, fields, purpose, job_id, usage, think)


def antigravity_ready():
    return any("llm_antigravity" in json.loads(r["caps"]) and not r["paused"]
               for r in q("SELECT caps, paused FROM workers WHERE seen > ?", (time.time() - 90,)))


def mac_json(system, user, fields, purpose, job_id, usage, think, *, model=None):
    """Request one engine over the Mac queue, independently of the other engine's worker and quota."""
    from . import board
    local = model == 'qwen4'
    kind = 'llm_qwen4' if local else "llm_antigravity" if model else "llm"
    engine = 'qwen4' if local else "antigravity" if model else "codex"
    label = 'Qwen4' if local else "Antigravity" if model else "Codex"
    if local:
        from .qwen import ready
        claim_wait, run_wait = 12, 155
    elif model:
        ready = antigravity_ready
        claim_wait, run_wait = 35, 85 if model == ANTIGRAVITY_MODELS["chapters"] else 265
    else:
        ready = codex_ready
        claim_wait, run_wait = CODEX_CLAIM_WAIT, CODEX_RUN_WAIT
    remaining_budget = getattr(board, 'inference_remaining', lambda: None)
    remaining = remaining_budget()
    if remaining is not None:
        claim_wait, run_wait = min(claim_wait, 1), min(run_wait, remaining)
    activity = usage.get('_route_activity')

    def failure(code, message, **metadata):
        usage['fallback_reason'] = f'{label} {message}'
        if activity is not None:
            activity.update(fallback_code=f'{engine}_{code}' if model else code, **metadata)
        return None

    now = time.time()
    q("DELETE FROM tasks WHERE kind=? AND state != 'running' AND created < ?", (kind, now - 3600))
    payload = {"system": system, "user": user, "fields": list(fields), "purpose": purpose, "title": purpose,
               "effort": "medium" if think else "low"}
    if model:
        payload["model"] = model
    tid = board.publish(kind, f"{kind}:{purpose}:{secrets.token_hex(6)}",
                        90 if purpose in CODEX_URGENT else 60 if purpose == "classify" else 50, payload=payload)
    # Interactive requests already have queue priority. Let a busy Codex worker
    # finish its current turn instead of paying for a fallback after 20 seconds.
    run_started = None
    try:
        checked = now
        while True:
            remaining_budget()
            row = q("SELECT state, result, error, progress FROM tasks WHERE id=?", (tid,), one=True)
            if not row:
                return failure('task_missing', 'task disappeared')
            if row["state"] == "done":
                res = json.loads(row["result"] or "{}")
                out = res.get("out")
                if res.get("engine") != engine or not isinstance(out, dict) or model and res.get("model") != model:
                    return failure('invalid_result', 'returned an invalid result')
                if activity is not None:
                    meta = res.get('_activity') or {}
                    activity.update(engine=engine, model=res.get('model'), retries=meta.get('retries', 0),
                                    run_seconds=meta.get('run_seconds', res.get('seconds')))
                usage["calls"] = usage.get("calls", 0) + 1
                usage["tokens"] = usage.get("tokens", 0) + int(res.get("tokens_in") or 0) + int(res.get("tokens_out") or 0)
                usage[engine] = usage.get(engine, 0) + 1
                log_usage(engine, purpose, job_id, amount=1, tokens_in=int(res.get("tokens_in") or 0),
                          tokens_out=int(res.get("tokens_out") or 0), seconds=float(res.get("seconds") or 0),
                          cache_hit=int(res.get("cache_read") or 0))
                # Models sometimes write "null" as text where the prompt allows null ("show": "null")
                return {k: None if isinstance(out.get(k), str) and out[k].strip().lower() in ("null", "none") else out.get(k)
                        for k in fields}
            if row["state"] == "failed":
                if model:
                    code = row['error'] if local and row['error'] in ('resource_busy', 'context_limit', 'run_timeout') else \
                        'invalid_result' if row['error'] == 'invalid_result' else 'execution_failed'
                    return failure(code, 'task failed')
                usage['fallback_reason'] = 'Codex task failed: ' + str(row['error'] or '')[:200]
                if activity is not None:
                    # New workers send typed, bounded metadata. Old workers remain
                    # unclassified; raw error strings are never copied or guessed as quota.
                    try:
                        meta = (json.loads(row['progress'] or '{}') or {}).get('ai_activity') or {}
                    except (ValueError, TypeError):
                        meta = {}
                    code = meta.get('failure_code')
                    if code not in {'quota_exhausted', 'transient_failure', 'invalid_result', 'execution_failed', 'worker_unavailable'}:
                        code = 'execution_failed'
                    activity.update(engine='codex', model=meta.get('model'), retries=meta.get('retries'),
                                    run_seconds=meta.get('run_seconds'),
                                    fallback_code=code)
                return None
            if row["state"] == "running" and run_started is None:
                run_started = time.time()
                if activity is not None:
                    activity.update(engine=engine, queue_seconds=run_started - now)
            late = time.time() - now
            if row["state"] == "queued" and (late > claim_wait or (time.time() - checked > 15 and not ready())):
                if board._write("UPDATE tasks SET state='failed', error='not taken in time' WHERE id=? AND state='queued'", (tid,)):
                    return failure('queue_timeout', f'queue wait ended after {int(late)}s', queue_seconds=late)
                continue  # taken just now
            if run_started is not None and time.time() - run_started > run_wait:
                if board._write("UPDATE tasks SET state='failed', error='took too long' WHERE id=? AND state IN ('queued','running')", (tid,)):
                    return failure('run_timeout', f'execution exceeded {run_wait}s', run_seconds=time.time() - run_started)
                continue  # completed while the deadline was being checked
            if time.time() - checked > 15:
                checked = time.time()
            left = remaining_budget()
            time.sleep(min(2, left) if left is not None else 2)
    finally:
        q("DELETE FROM tasks WHERE id=?", (tid,))


def llm_json(system, user, fields, max_tokens, usage, purpose="", job_id=None, think=True, *, validate=None):
    """One request with a JSON answer: Codex, Antigravity for eligible calls, then DeepSeek.
    max_tokens includes the model's reasoning tokens; only tokens actually used are billed.
    think=False: no reasoning at all, for mechanical work (translating lines, matching tags) where it only costs:
    thinking took ~5,000 of the ~6,000 output tokens of a 60-line subtitle batch."""
    activity, logger = None, None
    previous = usage.get('_route_activity')
    try:
        from . import ai_activity as logger
        activity = logger.begin(purpose, job_id)
        usage['_route_activity'] = activity
    except Exception:
        pass  # Observability is optional; it must never choose a different route.
    try:
        system = system.format(lang=SUMMARY_LANG, fields=json.dumps(fields, ensure_ascii=False, indent=1))
        if codex_ready():
            try:
                out = codex_json(system, user, fields, purpose, job_id, usage, think)
                if out is not None:
                    if validate is None or validate(out):
                        if activity is not None:
                            activity['status'] = 'done'
                        return out
                    usage['fallback_reason'] = 'Codex result did not pass validation'
                    if activity is not None:
                        activity['fallback_code'] = 'invalid_result'
            except Exception as exc:
                usage['fallback_reason'] = 'Codex routing error: ' + type(exc).__name__
                if activity is not None:
                    activity['fallback_code'] = 'routing_error'
                traceback.print_exc()
        else:
            usage['fallback_reason'] = 'Codex disabled' if not CODEX_VIA_MAC else 'No active unpaused Codex worker'
            if activity is not None:
                activity['fallback_code'] = 'disabled' if not CODEX_VIA_MAC else 'worker_unavailable'
        if activity is not None and not activity.get('fallback_code'):
            activity['fallback_code'] = 'no_answer'
        model = ANTIGRAVITY_MODELS.get(purpose) if validate is not None else None
        if model:
            try:
                if antigravity_ready():
                    print(f"AI fallback purpose={purpose}: {usage.get('fallback_reason', 'Codex did not answer')} -> {model}", flush=True)
                    out = mac_json(system, user, fields, purpose, job_id, usage, think, model=model)
                    if out is not None and validate(out):
                        if activity is not None:
                            activity['status'] = 'done'
                        return out
                    if out is not None:
                        usage['fallback_reason'] = 'Antigravity result did not pass validation'
                        if activity is not None:
                            activity['fallback_code'] = 'antigravity_invalid_result'
            except Exception:
                usage['fallback_reason'] = 'Antigravity routing error'
                if activity is not None:
                    activity['fallback_code'] = 'antigravity_routing_error'
                traceback.print_exc()
        if validate is not None and purpose in ('summarize', 'chapters'):
            try:
                from .qwen import attempt
                out = attempt(system, user, fields, purpose, job_id, usage, validate)
                if out is not None:
                    if activity is not None:
                        activity['status'] = 'done'
                    return out
            except Exception:
                usage['fallback_reason'] = 'Qwen4 routing error'
                if activity is not None:
                    activity['fallback_code'] = 'qwen4_routing_error'
                traceback.print_exc()
        print(f"AI fallback purpose={purpose}: {usage.get('fallback_reason', 'Codex did not answer')} -> DeepSeek", flush=True)
        out = deepseek_json(system, user, fields, max_tokens, usage, purpose, job_id, think)
        if validate is not None and not validate(out):
            raise ValueError("DeepSeek result did not pass validation")
        if activity is not None:
            activity['status'] = 'done'
        return out
    finally:
        if previous is None:
            usage.pop('_route_activity', None)
        else:
            usage['_route_activity'] = previous
        if activity is not None:
            try:
                logger.finish(activity)
            except Exception:
                pass


def deepseek_json(system, user, fields, max_tokens, usage, purpose, job_id, think):
    from . import board
    remaining = board.inference_remaining()
    if not LLM_API_KEY:
        raise RuntimeError("No DeepSeek key configured")
    thinking = ({"reasoning_effort": LLM_EFFORT} if LLM_EFFORT else {}) if think else \
        ({"thinking": {"type": "disabled"}} if "deepseek" in LLM_BASE_URL else {})
    activity = usage.get('_route_activity')
    started = time.monotonic()
    if activity is not None:
        activity.update(engine='deepseek' if 'deepseek' in LLM_BASE_URL else 'api', model=LLM_MODEL,
                        run_seconds=None,
                        retries=0 if activity.get('retries') is None and activity.get('fallback_code') in ('disabled', 'worker_unavailable') else activity.get('retries'))
    try:
        r = requests.post(f"{LLM_BASE_URL}/chat/completions", timeout=min(180, remaining) if remaining is not None else 180,
                          headers={"Authorization": f"Bearer {LLM_API_KEY}"},
                          json={"model": LLM_MODEL, "max_tokens": max_tokens, **thinking,
                                "response_format": {"type": "json_object"},
                                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]})
    finally:
        if activity is not None:
            activity['run_seconds'] = time.monotonic() - started
    if r.status_code != 200:
        raise RuntimeError(f"{r.status_code} {r.text[:200]}")
    body = r.json()
    if activity is not None:
        activity.update(model=body.get('model') or LLM_MODEL, run_seconds=time.monotonic() - started)
    u = body.get("usage") or {}
    usage["calls"] = usage.get("calls", 0) + 1
    usage["tokens"] = usage.get("tokens", 0) + (u.get("total_tokens") or 0)
    hit = u.get("prompt_cache_hit_tokens") or 0
    miss = u.get("prompt_cache_miss_tokens", (u.get("prompt_tokens") or 0) - hit)
    cost = llm_cost(body.get("model") or LLM_MODEL, hit, miss, u.get("completion_tokens") or 0, time.time())
    if cost is not None:
        usage["cost"] = round(usage.get("cost", 0) + cost, 6)
    log_usage("llm", purpose, job_id, amount=1, tokens_in=u.get("prompt_tokens") or 0,
              tokens_out=u.get("completion_tokens") or 0, cost=cost, cache_hit=hit)
    content = body["choices"][0]["message"].get("content") or ""
    if not content.strip():
        # Happens when reasoning uses up max_tokens or the JSON mode returns nothing
        raise RuntimeError(f"empty reply (finish_reason={body['choices'][0].get('finish_reason')})")
    out = json.loads(content)
    return {k: out.get(k) for k in fields}  # the API only promises valid JSON, not this shape


def as_int(v):
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def heuristic_analysis(name, meta, guess):
    """Used when there is no API key or the API call fails."""
    a = {"title": meta.get("title") or name, "summary": (meta.get("description") or "").strip()[:400],
         "key_points": [], "tags": meta.get("tags") or [], "language": "", "library": "Videos", "folder": "Other",
         "year": None, "show": None, "season": None, "episode": None, "artist": None, "album": None,
         "needs_transcript": False}
    creator = meta.get("uploader") or meta.get("channel") or meta.get("artist")
    if creator:
        a["creator"] = str(creator)
        a["tags"] = [str(creator)] + [t for t in a["tags"] if t != creator]
    if guess:
        if guess.get("type") == "episode" and guess.get("episode"):
            a.update(library="TV", show=str(guess.get("title")), season=guess.get("season") or 1,
                     episode=guess["episode"] if isinstance(guess["episode"], int) else guess["episode"][0])
        elif guess.get("type") == "movie" and meta.get("source") in ("torrent", "file"):
            a.update(library="Movies", title=str(guess.get("title")), year=guess.get("year"))
    if meta.get("source") == "ytdlp":
        a["folder"] = "Music Videos" if (meta.get("track") or "Music" in (meta.get("categories") or [])) else "Other"
    return a


def required_classification_tags(a):
    """A narrow safety net for an explicit adult-film classification, not title keywords.

    Teachers, actors' names, and videos discussing the industry do not establish this category.
    Keep its existing library spelling: privacy filters depend on that tag.
    """
    brief = str(a.get("brief") or "")
    first = re.split(r"[。！？\n]", brief, maxsplit=1)[0]
    if re.search(r"纪录|新闻|科普|讲解|讨论|分析|非成人|不是|并非|documentary|news|discuss|analysis|\bnot\b", first, re.I):
        return []
    return ["成人视频"] if re.search(r"成人(?:剧情)?(?:影片|视频|电影)|\badult (?:film|video|movie)\b", first, re.I) else []


def validate_classification_tags(a):
    if not isinstance(a, dict):
        raise ValueError("Classification must be a JSON object")
    tags = a.get("tags")
    if not isinstance(tags, list) or any(not isinstance(t, str) or not t.strip() for t in tags):
        raise ValueError("tags must be an array of nonempty strings")
    if not 3 <= len(set(t.strip() for t in tags)) <= 8:
        raise ValueError("tags must contain 3-8 distinct factual tags, including the content category, not only a person")
    missing = [t for t in required_classification_tags(a) if t not in tags]
    if missing:
        raise ValueError("brief identifies the content category but tags omit: " + ", ".join(missing))


def classify(job_id, name, meta, guess):
    if not LLM_API_KEY:
        return heuristic_analysis(name, meta, guess)
    update(job_id, stage="classifying")
    meta = {k: v for k, v in meta.items() if v}
    if len(meta.get("description") or "") > 1500:  # the start of a description is enough to classify
        meta["description"] = meta["description"][:1500] + " …[cut]"
    # The tag list first: it's the same from one video to the next, and DeepSeek charges 1/50 for input it has seen
    # (a request's opening that matches an earlier one); what differs per video comes after it
    known = library_tags()[:200]
    parts = ["Tags already in the library: " + "、".join(known)] if known else []
    parts += [f"Name: {name}", "Metadata:\n" + json.dumps(meta, ensure_ascii=False, indent=1)]
    if guess:
        parts.append("Filename parser guess:\n" + json.dumps({k: str(v) for k, v in guess.items()}, ensure_ascii=False))
    usage, correction, candidate = {}, "", None
    for attempt in range(2):
        try:
            candidate = llm_json(CLASSIFY_SYSTEM, "\n\n".join(parts) + correction, CLASSIFY_FIELDS, 4000, usage, "classify", job_id)
            validate_classification_tags(candidate)
            a = candidate
            break
        except Exception as e:
            correction = "\n\nPrevious classification was invalid: " + str(e)[:300] + ". Return a corrected complete JSON object."
            if attempt:
                if not isinstance(candidate, dict):
                    a = heuristic_analysis(name, meta, guess)
                    a["note"] = f"AI classification failed: {e}"
                    return a
                # Keep the useful classification, but don't silently claim its tags passed validation.
                a = {**heuristic_analysis(name, meta, guess), **candidate}
                a.setdefault("brief", a.get("summary") or "")
                a["note"] = f"AI tags need review after retry: {e}"
    a["title"] = str(a["title"] or meta.get("title") or name)
    a["tags"] = [x.strip() for x in a["tags"] if isinstance(x, str) and x.strip()] if isinstance(a["tags"], list) else []
    if not a["tags"]:  # the model left them out: fall back to the site's own tags
        a["tags"] = [str(t) for t in (meta.get("tags") or [])][:6]
    a["tags"] = list(dict.fromkeys(a["tags"] + required_classification_tags(a)))
    a["creator"] = str(a.get("creator") or meta.get("uploader") or meta.get("channel") or meta.get("artist") or "").strip() or None
    if a["creator"] and a["creator"] not in a["tags"]:
        a["tags"].insert(0, a["creator"])  # the creator is always a tag, so you can browse/search by it
    a["library"] = a["library"] if a["library"] in LIBRARIES else "Videos"
    a["folder"] = a["folder"] if a["folder"] in VIDEO_FOLDERS else "Other"
    for k in ("year", "season", "episode"):
        a[k] = as_int(a[k])
    a["needs_transcript"] = a["needs_transcript"] is True or str(a["needs_transcript"]).lower() == "true"
    if type(a.get('learning_map_needed')) is not bool or a.get('learning_map_confidence') not in ('high', 'medium'):
        a['learning_map_needed'] = None
    a['learning_map_reason'] = str(a.get('learning_map_reason') or '')[:160]
    if a['learning_map_needed'] is True and a['library'] == 'Videos' and a['folder'] != 'Music Videos':
        a['needs_transcript'] = True
    a["summary"], a["key_points"] = str(a.pop("brief") or ""), []
    a["usage"] = usage
    return a


def library_tags():
    """Every tag in use, most used first."""
    counts = {}
    for r in q("SELECT analysis FROM jobs WHERE status='done'"):
        for t in json.loads(r["analysis"] or "{}").get("tags") or []:
            counts[t] = counts.get(t, 0) + 1
    return sorted(counts, key=lambda t: -counts[t])


MERGE_SYSTEM = """You tidy the tags of a media library. Find tags that mean the same thing: synonyms, near-synonyms,
translations of each other, different spellings, case or plural variants (e.g. "TED演讲" / "TED Talk" / "TED Talks",
"音乐视频" / "MV" / "官方MV"). Do not merge tags that are merely related (e.g. "心理学" and "拖延症" stay separate).
For each group pick one canonical tag, preferring the {lang} form and the one already used most.
Reply with one JSON object: {{"merge": {{"<tag to replace>": "<canonical tag>", ...}}}} listing only tags that change."""

tag_lock = threading.Lock()


def merge_tags():
    """Fold synonym tags together across the whole library (the 合并标签 button; ~20k tokens, so not automatic)."""
    if not LLM_API_KEY:
        return {}
    with tag_lock:
        tags = library_tags()
        if len(tags) < 2:
            return {}
        out = llm_json(MERGE_SYSTEM, "Tags (most used first):\n" + "\n".join(tags), {"merge": "object"}, 32000, {}, "tags")  # room for the model's reasoning over the whole tag list
        mapping = {k: v for k, v in (out.get("merge") or {}).items()
                   if isinstance(k, str) and isinstance(v, str) and k != v and k in tags and v.strip()}
        # follow chains (a -> b -> c) so everything lands on the final canonical tag
        for k in list(mapping):
            seen = {k}
            while mapping[k] in mapping and mapping[k] not in seen:
                seen.add(mapping[k])
                mapping[k] = mapping[mapping[k]]
        if not mapping:
            kv_set("tags_merged", tags)
            return {}
        apply_tag_mapping(mapping)
        kv_set("tags_merged", library_tags())
    return mapping


def apply_tag_mapping(mapping):
    """Rename tags across the library (and in Plex); a search for an old name finds the new one."""
    if not mapping:
        return
    changed = []
    for r in q("SELECT id, analysis, files FROM jobs WHERE status='done'"):
        a = json.loads(r["analysis"] or "{}")
        old = a.get("tags") or []
        new = list(dict.fromkeys(mapping.get(t, t) for t in old))
        if new != old:
            a["tags"] = new
            update(r["id"], analysis=a)
            vids = [f for f in json.loads(r["files"] or "[]") if Path(f).suffix.lower() in VIDEO_EXT | AUDIO_EXT]
            changed += [(vids[0], a)] if vids else []
    aliases = kv_get("tag_aliases", {})
    aliases.update(mapping)
    kv_set("tag_aliases", aliases)
    if changed:
        finishing_touch(library.plex_set_metadata, changed)


MATCH_SYSTEM = """You keep a media library's tags tidy. For each NEW tag, say which EXISTING tag means exactly the same
thing (a synonym, translation, abbreviation, other spelling, case or plural variant, e.g. "LLM" = "大语言模型",
"TED Talks" = "TED演讲", "川普" = "特朗普"), or null if none does. Merely related tags are not the same ("伊朗" is not
"中东", "深度学习" is not "机器学习"); names of different people are never the same.
Reply with one JSON object: {{"same": {{"<new tag>": "<existing tag or null>", ...}}}}"""


def tag_key(t):
    """What's left of a tag once case, width, traditional characters, spaces, punctuation and a plural -s are gone."""
    import unicodedata
    try:
        from opencc import OpenCC
        t = OpenCC("t2s").convert(t)
    except Exception:
        pass
    k = re.sub(r"[\s\W_]+", "", unicodedata.normalize("NFKC", t).casefold())
    return k[:-1] if re.fullmatch(r"[a-z]{4,}s", k) else k


def merge_tags_if_new():
    """After a download: fold its new tags into ones already in the library that mean the same.
    Only the new tags are looked at: same spelling once normalised is merged right here; the rest goes to the
    LLM as one narrow question ("which existing tag is this one?"), a few hundred tokens instead of
    re-reading the whole list pair by pair (which cost ~20k reasoning tokens per download)."""
    try:
        (STATE / "locks").mkdir(parents=True, exist_ok=True)
        with open(STATE / "locks" / "tags.lock", "w") as lock:  # one at a time across job processes
            fcntl.flock(lock, fcntl.LOCK_EX)
            tags = library_tags()
            known = [t for t in tags if t in set(kv_get("tags_merged", []))]
            new = [t for t in tags if t not in set(known)]
            if not new:
                return
            if not known:  # first run: nothing to compare with yet
                kv_set("tags_merged", tags)
                return
            by_key = {}
            for t in known:  # most used first, so the common spelling wins
                by_key.setdefault(tag_key(t), t)
            mapping = {t: by_key[tag_key(t)] for t in new if tag_key(t) in by_key and by_key[tag_key(t)] != t}
            ask = [t for t in new if t not in mapping]
            if ask and LLM_API_KEY:
                out = llm_json(MATCH_SYSTEM, "EXISTING tags (most used first):\n" + "\n".join(known) +
                               "\n\nNEW tags:\n" + "\n".join(ask), {"same": "object"}, 4000, {}, "tags", think=False)
                for t, same in (out.get("same") or {}).items():
                    if t in ask and isinstance(same, str) and same in known and same != t:
                        mapping[t] = same
            apply_tag_mapping(mapping)
            kv_set("tags_merged", list(dict.fromkeys(known + [t for t in new if t not in mapping])))
    except Exception:
        traceback.print_exc()


# Summary and chapters of a video both read all of its subtitles. They send them in exactly the same words and the
# same place (this system prompt, then the subtitles, then the task), so the second call finds that opening in
# DeepSeek's cache and pays 1/50 for it.
TRANSCRIPT_SYSTEM = """You work on one video for its owner, who reads Simplified Chinese. The user message gives the
speaker-labeled lines when available: keep different speakers' positions separate, do not infer identities,
and do not attribute unknown/overlapping speech to a confirmed speaker. The message gives the
video's subtitles first, in blocks that start with their time [h:mm:ss], then the task. Reply with one JSON object,
as the task says."""
TRANSCRIPT_LIMIT = 80_000  # characters: well inside DeepSeek's context window


def timed_transcript(jid, part=0):
    """(text, lines, last line's time) of a video's subtitles, as ~30-second blocks: what summary and chapters send."""
    rows = q("SELECT t, text FROM seg WHERE kind='job' AND ref=? AND part=? AND src='字幕' AND t IS NOT NULL ORDER BY t",
             (jid, part))
    blocks, cur, start = [], [], None

    def stamp(t):
        return f"[{int(t // 3600)}:{int(t % 3600 // 60):02}:{int(t % 60):02}]"
    for r in rows:
        if start is None:
            start = r["t"]
        cur.append(r["text"])
        if r["t"] - start >= 30:
            blocks.append(f"{stamp(start)} {' '.join(cur)}")
            cur, start = [], None
    if cur:
        blocks.append(f"{stamp(start)} {' '.join(cur)}")
    return "SUBTITLES:\n" + "\n".join(blocks)[:TRANSCRIPT_LIMIT], len(rows), (rows[-1]["t"] if rows else 0)


SUMMARY_TASK = """TASK: summarise this video for its owner from the subtitles above.
Its title: {title}
What it was taken to be before the subtitles were read: {brief}
Write in {lang}, even when the video is in another language. Reply with one JSON object with exactly these keys:
{fields}"""


def valid_timed_result(out, transcript, end, *, points_key="point_times", point_count=None):
    """Check usable subtitle anchors and list cardinality before accepting a model's output."""
    anchors = {int(h) * 3600 + int(m) * 60 + int(s)
               for h, m, s in re.findall(r"^\[(\d+):(\d{2}):(\d{2})\]", transcript, re.M)}
    chapters, times = out.get("chapters"), out.get(points_key)
    if not isinstance(chapters, list) or not chapters or not isinstance(times, list):
        return False
    if any(not isinstance(c, dict) or type(c.get("t")) not in (int, float) or c["t"] not in anchors
           or not isinstance(c.get("title"), str) or not c["title"].strip() for c in chapters):
        return False
    if len({c["t"] for c in chapters}) != len(chapters):
        return False
    if point_count is None:
        if not isinstance(out.get("summary"), str) or not out["summary"].strip():
            return False
        for key in ("key_points", "tags"):
            if not isinstance(out.get(key), list) or not out[key] or not all(
                    isinstance(item, str) and item.strip() for item in out[key]):
                return False
        point_count = len(out["key_points"])
    return len(times) == point_count and all(t is None or type(t) in (int, float) and 0 <= t <= end for t in times)


def summarize_timed(job_id, a, transcript, end):
    """The summary from timed_transcript() text (`end`: its last line's time), with the chapters of part 0 and where
    each key point is said in the same call. True when the chapters came back too."""
    update(job_id, stage="summarizing")
    fields = SUMMARY_FIELDS | CHAPTER_FIELDS
    task = SUMMARY_TASK.format(title=a.get("title") or "", brief=a.get("summary") or "", lang=SUMMARY_LANG,
                               fields=json.dumps(fields, ensure_ascii=False, indent=1))
    try:
        out = llm_json(TRANSCRIPT_SYSTEM, f"{transcript}\n\n{task}", fields, 8000, a.setdefault("usage", {}),
                       "summarize", job_id, validate=lambda answer: valid_timed_result(answer, transcript, end))
        apply_summary(a, out)
    except Exception as e:
        a["note"] = f"AI summary failed: {e}"
        return False
    chapters, times = clean_chapters(out.get("chapters"), out.get("point_times"), end)
    if not chapters:
        return False
    a.setdefault("chapters", {})["0"] = chapters
    if len(times) == len(a.get("key_points") or []):
        a["point_times"] = times
    else:
        a.pop("point_times", None)  # (the page then finds them by searching the subtitles)
    return True


def clean_chapters(chapters, times, end):
    """Chapters [{t, title}] in order and key point times from an AI reply, anything outside the video dropped."""
    from opencc import OpenCC
    cc = OpenCC("t2s")  # subtitles in traditional characters gave traditional chapter titles
    chapters = sorted(({"t": float(c["t"]), "title": cc.convert(str(c.get("title") or ""))[:24]} for c in chapters or []
                       if isinstance(c, dict) and isinstance(c.get("t"), (int, float)) and 0 <= c["t"] <= end + 60),
                      key=lambda c: c["t"]) if isinstance(chapters, list) else []
    times = [float(t) if isinstance(t, (int, float)) and 0 <= t <= end + 60 else None
             for t in (times if isinstance(times, list) else [])]
    return chapters, times


def summarize(job_id, a, transcript, transcript_note):
    update(job_id, stage="summarizing")
    if len(transcript) > 60_000:  # stay well inside DeepSeek's context window
        transcript_note = (transcript_note + " ").lstrip() + "[transcript cut at 60k characters]"
        transcript = transcript[:60_000]
    user = (f"Title: {a['title']}\nWhat it is: {a['summary']}\n\n"
            f"Transcript {transcript_note}:\n{transcript}")
    try:
        out = llm_json(SUMMARY_SYSTEM, user, SUMMARY_FIELDS, 8000, a.setdefault("usage", {}), "summarize", job_id)
        apply_summary(a, out)
    except Exception as e:
        a["note"] = f"AI summary failed: {e}"
    return a


def apply_summary(a, out):
    """A summary reply into the analysis: summary, key points, and tags from what's actually said."""
    a["summary"] = str(out["summary"] or a["summary"])
    points = out["key_points"]
    if isinstance(points, str):  # now and then a single string instead of a list
        points = [x.strip(" -•·") for x in re.split(r"[\n；;]+", points)]
    # without the "1. " some replies number them with (the page lists them already)
    a["key_points"] = [re.sub(r"^\s*\d+\s*[.、)）]\s*", "", str(x)) for x in points if str(x).strip()] \
        if isinstance(points, list) else []
    # tags from what's said (the first ones came from the title and description only); the old ones stay
    # first: the creator and the people in it
    new = [str(t).strip() for t in out.get("tags") or [] if str(t).strip()] if isinstance(out.get("tags"), list) else []
    a["tags"] = list(dict.fromkeys((a.get("tags") or []) + new))[:12]


def offpeak_from(when=None):
    """The next moment DeepSeek charges half (see llm_cost); `when` itself if it already does, or when Codex on the
    Mac is there to do the work (no price to wait for)."""
    t = when or time.time()
    if codex_ready():
        return t
    while (lambda g: g.tm_wday < 5 and (1 <= g.tm_hour < 4 or 6 <= g.tm_hour < 10))(time.gmtime(t)):
        t += 900
    return t


# The other modules, imported last: they import this one too, and are only used at run time
from . import library  # noqa: E402


PARSE_SYSTEM = """You turn what someone typed into the search box of their own video library into filters.
Today is {today}. Uploaders they follow: {uploaders}.
Reply with one JSON object: {{"keywords": [...], "visual": ..., "uploader": ..., "since": ..., "until": ...}}
- keywords: 1-4 short words or names (in Chinese unless the query is English) that would be in a title, summary or
  what's said: the topics, people, places. Not filler ("片段", "视频", "讲").
- visual: only when the query says what should be seen on screen (画面里, 镜头, 出现...): a short noun phrase, else null.
- uploader: only when the query names one of the uploaders above: that name exactly, else null.
- since / until: "YYYY-MM-DD" when the query gives a time (上个月, 去年, 9月, 最近一周), resolved against today; else null."""


@functools.lru_cache(maxsize=256)
def parse_query(text, uploaders, today):
    """A natural-language search, as filters. ~300 tokens without thinking (≈¥0.001); cached per query and day."""
    out = llm_json(PARSE_SYSTEM.replace("{today}", today).replace("{uploaders}", uploaders or "（无）"), text,
                   {"keywords": "array", "visual": "string or null", "uploader": "string or null",
                    "since": "string or null", "until": "string or null"}, 400, {}, "search", think=False)
    day = re.compile(r"\d{4}-\d\d-\d\d")
    # some models write "null" / "无" as a string where they mean nothing
    out = {k: None if isinstance(v, str) and v.strip().lower() in ("", "null", "none", "无", "n/a") else v for k, v in out.items()}
    return {"keywords": [str(k).strip() for k in out.get("keywords") or [] if str(k).strip()][:4],
            "visual": str(out["visual"]).strip() if out.get("visual") else None,
            "uploader": str(out["uploader"]).strip() if out.get("uploader") else None,
            "since": out["since"] if isinstance(out.get("since"), str) and day.fullmatch(out["since"]) else None,
            "until": out["until"] if isinstance(out.get("until"), str) and day.fullmatch(out["until"]) else None}
