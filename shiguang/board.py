"""The task board: publishing, claiming with leases, the Pi's own workers."""
import contextlib
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import traceback

from pathlib import Path
from .migrations import once
from . import core
from .core import (ENTRY, VIDEO_EXT, _write, bell_mark, bell_wait, job_dict, kv_set, mem_available_mb, q, ring)


IDLE_WORK = os.environ.get("IDLE_WORK", "1") != "0"
# The Mac mini as a compute worker (mac_worker.py): it asks for work over the LAN with this token
COMPUTE_TOKEN = os.environ.get("COMPUTE_TOKEN", "").strip()


# ---- the task board
#
# Everything slow is a task on one board: the `tasks` table, here on the Pi because it's always on. Anyone may
# publish: the Pi when something happens (a download finished, a note was added), a finished task (transcribe ->
# save_subs -> summarize), the Mac (`task publish ...`). Anyone may claim what it can do, through the same steps:
#     claim (what I can do) -> heartbeat (progress; keeps the lease) -> done (result) | fail (retry or give up)
# Claimers: the Pi's own workers (a light one for library writes and AI calls, a heavy one for CPU work in idle
# time) and the Mac mini (mac/mac_worker.py, over HTTP). A lease that isn't renewed runs out and the task goes back
# on the board: a Mac that sleeps or a process that dies only means someone picks the task up later.
# Only the Pi changes the library (files, database): what the Mac works out comes back as a result, and a Pi task
# writes it.

# Every kind of task is declared once, with @task on the function that does it on the Pi:
#   label    how 资源使用 names it
#   pool     which of the Pi's own workers takes it: "light" (library writes, ~no CPU), "ai" (LLM calls; a long
#            translation), "ai-quick" (LLM calls that mustn't wait behind one), "cpu" (heavy, idle time only)
#   prefer   while a worker with this trait ("gpu": the Mac) is around, the Pi leaves the kind to it (unless the task
#            has waited PREFER_WAIT)
#   remote   a remote worker (the Mac, scripts) may publish it
#   then     what's published when it's done (whoever did it): a kind (its result is written by that Pi task), or a
#            function (task, result)
# A worker claims by listing the kinds it can do (plus "gpu" if it has one). "save_*" kinds write what a worker
# worked out into the library, so only the Pi does them.
TASK_KINDS = {}
WORKER_FRESH = 300
PREFER_WAIT = 3 * 86400  # e.g. a Mac that claims but never finishes
LEASE = 300  # seconds a claim lasts without a heartbeat
PREFER_WAIT_PAUSED = 4 * 3600  # a worker paused (a game) longer than this stops counting as around
# "now": CPU work someone is waiting for (a note just made): done right away, not only in idle time
# ("mac": kinds only the Mac does, e.g. asking Codex; no Pi worker takes them)
PI_WORKERS = {"light": "pi", "ai": "pi-ai", "ai-quick": "pi-ai-2", "cpu": "pi-cpu", "now": "pi-now",
              "publish": "pi-publish", "live-io": "pi-live-io", "live-search": "pi-live-search", "steward": "pi-steward", "goals": "pi-goals"}
_execution = threading.local()


@contextlib.contextmanager
def inference_budget(seconds):
    previous = getattr(_execution, 'inference_deadline', None)
    end = time.monotonic() + seconds
    _execution.inference_deadline = min(previous, end) if previous is not None else end
    try:
        yield
    finally:
        _execution.inference_deadline = previous


def inference_remaining():
    end = getattr(_execution, 'inference_deadline', None)
    if end is None:
        return None
    remaining = end - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('interactive inference budget exhausted')
    return remaining


class LostLease(Exception):
    """This local attempt no longer owns the task; its results must not be committed."""


def _check_claim(conn):
    claim = getattr(_execution, "claim", None)
    if claim and not conn.execute(
            "SELECT 1 FROM tasks WHERE id=? AND worker=? AND attempts=? "
            "AND json_extract(payload,'$._claim_token') IS ? AND state='running' AND lease_until>?",
            (*claim, time.time())).fetchone():
        raise LostLease("task was reclaimed or its lease expired")


@contextlib.contextmanager
def mutation(durable=False):
    """Fence a local task's write against another process reclaiming its lease."""
    with core.db_lock:
        previous = core.DB.execute('PRAGMA synchronous').fetchone()[0] if durable else None
        if durable:
            core.DB.execute('PRAGMA synchronous=FULL')
        try:
            core.DB.execute("BEGIN IMMEDIATE")
            _check_claim(core.DB)
            yield core.DB
            core.DB.commit()
        except BaseException:
            core.DB.rollback()
            raise
        finally:
            if durable:
                core.DB.execute(f'PRAGMA synchronous={previous}')


def guarded_q(sql, args=(), one=False):
    if not getattr(_execution, "claim", None):
        return q(sql, args, one)
    with mutation() as conn:
        rows = conn.execute(sql, args).fetchall()
    return (rows[0] if rows else None) if one else rows


def _guarded_write(sql, args=()):
    if not getattr(_execution, "claim", None):
        return _write(sql, args)
    with mutation() as conn:
        return conn.execute(sql, args).rowcount


def task(kind, label, pool, prefer=None, remote=False, then=None, prefer_wait=PREFER_WAIT):
    def register(run):
        if core.LIVE_ARCHIVE_ONLY and kind.startswith('live_'):
            return run
        TASK_KINDS[kind] = {"label": label, "pool": pool, "prefer": prefer, "remote": remote, "then": then, "run": run,
                            "prefer_wait": prefer_wait}
        return run
    return register


def pi_worker(pool):
    """(name, kinds it takes) of one of the Pi's own workers. The "ai" worker also takes the quick AI kinds."""
    pools = {pool, "ai-quick"} if pool == "ai" else {pool}
    return PI_WORKERS[pool], [k for k, v in TASK_KINDS.items() if v["pool"] in pools]


def task_payload(kind, target):
    """What a task needs to know about its target, filled in by the Pi (a publisher only names the target)."""
    n = re.fullmatch(r"note:(\d+)", target)
    if n:
        row = q("SELECT text, media FROM notes WHERE id=?", (int(n.group(1)),), one=True)
        if not row:
            raise ValueError(f"no note {n.group(1)}")
        return {"note": int(n.group(1)), "title": (row["text"] or "随记")[:30],
                "files": [{"file": m["file"], "kind": m["kind"]} for m in json.loads(row["media"]) if m.get("todo")]}
    b = re.fullmatch(r"book:(\d+)", target)
    if b:
        row = q("SELECT title FROM books WHERE id=?", (int(b.group(1)),), one=True)
        if not row:
            raise ValueError(f"no book {b.group(1)}")
        return {"book": int(b.group(1)), "title": row["title"] or "电子书"}
    d = re.fullmatch(r"(?:digest|notes-recap):(.+):(\d{4}-\d\d-\d\d):(\d{4}-\d\d-\d\d)", target)
    if d:
        return {"owner": d.group(1), "start": d.group(2), "end": d.group(3), "title": f"{d.group(2)} ~ {d.group(3)}"}
    m = re.fullmatch(r"job:(\d+)(?::(\d+))?", target)
    if not m:
        raise ValueError(f"unknown target {target}")
    row = q("SELECT * FROM jobs WHERE id=?", (int(m.group(1)),), one=True)
    if not row or (row["status"] != "done" and not (kind == "explain_failure" and row["status"] == "failed")):
        raise ValueError(f"no finished job {m.group(1)}")
    a = json.loads(row["analysis"] or "{}")
    out = {"job": row["id"], "title": a.get("title") or row["title"]}
    if m.group(2) is not None:
        media = library.playable(job_dict(row))
        n = int(m.group(2))
        if n >= len(media):
            raise ValueError(f"job {row['id']} has no file {n}")
        out.update(part=n, duration=library.duration_of(media[n]["path"]) or 0, language=whisper_lang(a.get("language")))
        if kind == 'transcribe':
            from .speech import stamp
            out.update(speech_stamp=stamp(media[n]['path']), speech_context={
                'title': out['title'], 'creator': a.get('creator'), 'tags': a.get('tags') or []})
    return out


def publish(kind, target, priority=0, parent=None, by="pi", force=False, not_before=None, payload=None):
    """Put a task on the board; one per kind and target (publishing it again is a no-op unless `force`, which runs
    a finished one again). Returns its id. `payload`: what the worker needs, when it isn't worked out from the target
    (a request to Codex carries its whole prompt)."""
    if kind not in TASK_KINDS:
        raise ValueError(f"unknown kind {kind}")
    data = dict(payload if payload is not None else task_payload(kind, target))
    data.pop("_prefer_since", None)  # scheduling belongs to this run, not the caller or a parent task
    payload = json.dumps(data, ensure_ascii=False)
    now = time.time()
    _guarded_write("INSERT OR IGNORE INTO tasks (kind, target, priority, payload, parent, published_by, not_before, created, "
           "updated) VALUES (?,?,?,?,?,?,?,?,?)", (kind, target, priority, payload, parent, by, not_before, now, now))
    row = q("SELECT id, state FROM tasks WHERE kind=? AND target=?", (kind, target), one=True)
    if force and row["state"] in ("done", "failed"):
        # Preserve the original creation date. A deliberate rerun gets one new
        # preference window; retries, heartbeats and lease recovery do not.
        if TASK_KINDS[kind].get("prefer"):
            payload = json.dumps({**data, "_prefer_since": now}, ensure_ascii=False)
        _guarded_write("UPDATE tasks SET state='queued', priority=?, payload=?, parent=?, published_by=?, result=NULL, "
               "progress=NULL, error='', attempts=0, worker=NULL, lease_until=NULL, not_before=?, updated=? "
               "WHERE id=? AND state IN ('done','failed')", (priority, payload, parent, by, not_before, now, row["id"]))
    ring("tasks")
    return row["id"]


def publish_job_work(jid, priority, force=False):
    """A finished download's slow work: subtitles where there are none (speech-to-text, except songs), indexing the
    subtitle files it came with, the cover."""
    row = q("SELECT * FROM jobs WHERE id=?", (jid,), one=True)
    if not row or row["status"] != "done" or row["ref"]:
        return
    a = json.loads(row["analysis"] or "{}")
    music = a.get("library") == "Music" or a.get("folder") == "Music Videos"  # speech-to-text can't do songs
    for n, m in enumerate(library.playable(job_dict(row))):
        if m["subs"]:
            publish("index_subs", f"job:{jid}:{n}", priority, force=force)
        elif not music:
            publish("transcribe", f"job:{jid}:{n}", priority, force=force)
        if Path(m["path"]).suffix.lower() in VIDEO_EXT:
            publish("frames", f"job:{jid}:{n}", priority - 1, force=force)
    if row["thumb"] and Path(row["thumb"]).exists():
        publish("cover", f"job:{jid}", priority, force=force)
    from . import learning_map
    learning_map.schedule(jid, priority=priority - 5)
    from . import playback_cache
    playback_cache.schedule(jid, priority=priority - 1)


_seen_written = {}


def seen_worker(name, caps, task=None, paused=None):
    # at most once a minute unless something changed: three workers asking every few seconds wore the SD card
    state = (json.dumps(sorted(caps)), task, paused)
    last = _seen_written.get(name)
    if last and last[0] == state and time.time() - last[1] < 60:
        return
    seen = time.time()
    q("INSERT INTO workers (name, caps, seen, task, paused) VALUES (?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET "
      "caps=excluded.caps, seen=excluded.seen, task=excluded.task, paused=excluded.paused",
      (name, json.dumps(sorted(caps)), seen, task, paused))
    _seen_written[name] = (state, seen)
    if last is None and name == PI_WORKERS['cpu']:
        print(f'worker_startup phase=cpu_first_heartbeat seen={seen:.3f}', flush=True)


def task_dict(row):
    payload = json.loads(row["payload"])
    payload.pop("_prefer_since", None)
    return {"id": row["id"], "kind": row["kind"], "target": row["target"], "priority": row["priority"],
            "claim_token": payload.pop("_claim_token", None),
            "payload": payload, "progress": json.loads(row["progress"] or "null"), "attempt": row["attempts"]}


def claim_task(worker, caps):
    """The most urgent task this worker can do, now leased to it; None if there's nothing."""
    caps, now = set(caps), time.time()
    seen_worker(worker, caps)
    # leases that ran out: back on the board (keeping any progress); looked for first, so a quiet board isn't written
    if q("SELECT 1 FROM tasks WHERE state='running' AND lease_until < ? LIMIT 1", (now,), one=True):
        _write("UPDATE tasks SET state='queued', worker=NULL, lease_until=NULL WHERE state='running' AND lease_until < ?", (now,))
    kinds = [k for k in TASK_KINDS if k in caps]
    # Older Mac workers also advertise "llm", but may answer with Claude. During a rolling
    # upgrade only Codex workers may take these requests; local tasks and shortcuts are unaffected.
    if "codex" not in caps and "llm" in kinds:
        kinds.remove("llm")
    if not kinds:
        return None
    alive = {c for r in q("SELECT caps FROM workers WHERE seen > ? AND name != ?", (now - WORKER_FRESH, worker))
             for c in json.loads(r["caps"])}
    # leave a preferred worker's tasks to it while it's around (unless they've waited long enough)
    waived = [k for k in kinds if TASK_KINDS[k].get("prefer") and TASK_KINDS[k]["prefer"] not in caps
              and TASK_KINDS[k]["prefer"] in alive]
    marks = ",".join("?" * len(kinds))
    cond = f"state='queued' AND kind IN ({marks}) AND COALESCE(not_before, 0) <= ?"
    args = [*kinds, now]
    if worker in PI_WORKERS.values():
        from . import resource_budget
        if resource_budget.defer_nonurgent('media-task'):
            cond += " AND NOT (kind IN ('index_subs','frames','cover') AND priority<50)"
    for k in waived:  # until it has waited that kind's prefer_wait
        cond += " AND NOT (kind = ? AND COALESCE(json_extract(payload,'$._prefer_since'), created) > ?)"
        args += [k, now - TASK_KINDS[k]["prefer_wait"]]
    for _ in range(5):  # another worker may take the same row first: try the next one
        row = q(f"SELECT * FROM tasks WHERE {cond} ORDER BY priority DESC, id DESC LIMIT 1", args, one=True)
        if not row:
            return None
        token = secrets.token_hex(16)
        # The previous run may have finished and been force-published between
        # selection and claim. Re-evaluate eligibility if that row changed.
        if _write("UPDATE tasks SET state='running', worker=?, lease_until=?, attempts=attempts+1, updated=?, "
                  "payload=json_set(payload,'$._claim_token',?) WHERE id=? AND state='queued' AND updated IS ?",
                  (worker, now + LEASE, now, token, row["id"], row["updated"])):
            seen_worker(worker, caps, row["id"])
            return task_dict(row) | {"lease": LEASE, "attempt": row["attempts"] + 1, "claim_token": token}
    return None


def heartbeat_task(tid, worker, progress=None, attempt=None, claim_token=None):
    """Still on it (and how far): the lease is renewed. False if the task isn't this worker's any more."""
    seen_worker(worker, json.loads((q("SELECT caps FROM workers WHERE name=?", (worker,), one=True) or {"caps": "[]"})["caps"]), tid)
    if isinstance(progress, str):
        progress = {"phase": progress}
    condition = " AND attempts=?" if attempt is not None else ""
    if claim_token is not None:
        condition += " AND json_extract(payload,'$._claim_token')=?"
    return bool(_write("UPDATE tasks SET lease_until=?, progress=COALESCE(?, progress), updated=? "
                       "WHERE id=? AND worker=? AND state='running'" + condition,
                       (time.time() + LEASE, None if progress is None else json.dumps(progress, ensure_ascii=False),
                        time.time(), tid, worker, *((attempt,) if attempt is not None else ()),
                        *((claim_token,) if claim_token is not None else ()))))


def complete_task(tid, worker, result, attempt=None, claim_token=None):
    """Persist completion and its follow-up together; retry the follow-up without redoing compute."""
    followup = None
    now = time.time()
    with core.db_lock:
        try:
            core.DB.execute("BEGIN IMMEDIATE")
            task = core.DB.execute("SELECT * FROM tasks WHERE id=? AND worker=? AND state='running'",
                                   (tid, worker)).fetchone()
            if (not task or (attempt is not None and task["attempts"] != attempt)
                    or (claim_token is not None and json.loads(task["payload"]).get("_claim_token") != claim_token)):
                core.DB.rollback()
                return False
            core.DB.execute("UPDATE tasks SET state='done',result=?,lease_until=NULL,updated=? WHERE id=?",
                            (json.dumps(result, ensure_ascii=False), now, tid))
            if TASK_KINDS.get(task["kind"], {}).get("then"):
                payload = {**json.loads(task["payload"]), "_completed_task": tid, "_completed_at": now}
                cur = core.DB.execute(
                    "INSERT INTO tasks(kind,target,priority,payload,parent,published_by,created,updated) "
                    "VALUES('task_followup',?,?,?,?,?,?,?)",
                    (f"followup:{tid}:{secrets.token_hex(8)}", task["priority"],
                     json.dumps(payload, ensure_ascii=False), tid, "pi", now, now))
                followup = cur.lastrowid
            core.DB.commit()
        except BaseException:
            core.DB.rollback()
            raise
    if followup:
        # Preserve the immediate result handling expected by remote workers, while leaving a durable retry.
        followup_worker = f"followup:{followup}"
        if _write("UPDATE tasks SET state='running',worker=?,attempts=attempts+1,lease_until=?,updated=?, "
                  "payload=json_set(payload,'$._claim_token',?) WHERE id=? AND state='queued'",
                  (followup_worker, now + LEASE, now, secrets.token_hex(16), followup)):
            row = q("SELECT * FROM tasks WHERE id=?", (followup,), one=True)
            run_claimed(task_dict(row), followup_worker)
        ring("tasks")
    return True


@task("task_followup", "保存任务结果 / 后续步骤", "light")
def run_followup(task, beat):
    p = task["payload"]
    parent = q("SELECT * FROM tasks WHERE id=?", (p["_completed_task"],), one=True)
    if not parent or parent["state"] != "done" or parent["updated"] != p["_completed_at"]:
        return {"skipped": "source task was removed or rerun"}
    result = json.loads(parent["result"] or "null")
    if result is None or (isinstance(result, dict) and result.get("saved")):
        return {"skipped": "result already consumed"}
    then = TASK_KINDS.get(parent["kind"], {}).get("then")
    if isinstance(then, str):
        publish(then, parent["target"], parent["priority"], parent=parent["id"], force=True)
    elif then:
        then(parent, result)
    return {"source": parent["id"]}


def fail_task(tid, worker, error, retry=True, trace="", expected=False, attempt=None, claim_token=None):
    """retry: try again later (after 1, 4, 9... minutes; at most 5 times); else it stays failed, and unless it was
    `expected` (the target is gone...) it goes to 自修复 (heal.py) with its traceback."""
    row = q("SELECT * FROM tasks WHERE id=? AND worker=? AND state='running'", (tid, worker), one=True)
    if (not row or (attempt is not None and row["attempts"] != attempt)
            or (claim_token is not None and json.loads(row["payload"]).get("_claim_token") != claim_token)):
        return False
    # A lease may be reclaimed between the read and this write. Only fail the attempt we read.
    token = json.loads(row["payload"]).get("_claim_token")
    claim = (tid, worker, row["attempts"], token)
    if retry and row["attempts"] < 5:
        if not _write("UPDATE tasks SET state='queued', worker=NULL, lease_until=NULL, error=?, not_before=?, updated=? "
                      "WHERE id=? AND worker=? AND state='running' AND attempts=? AND json_extract(payload,'$._claim_token') IS ?",
                      (str(error)[:1000], time.time() + 60 * row["attempts"] ** 2, time.time(), *claim)):
            return False
    else:
        if not _write("UPDATE tasks SET state='failed', worker=NULL, lease_until=NULL, error=?, updated=? "
                      "WHERE id=? AND worker=? AND state='running' AND attempts=? AND json_extract(payload,'$._claim_token') IS ?",
                      (str(error)[:1000], time.time(), *claim)):
            return False
        if row['kind'] == 'live_render':
            payload = json.loads(row['payload'])
            q("UPDATE live_clips SET state='failed', error=?, updated=? WHERE id=? AND version=? AND state IN ('queued','rendering')",
              (str(error)[:800], time.time(), payload.get('clip'), payload.get('version')))
        if row['kind'] in ('live_reference', 'live_transcribe'):
            payload = json.loads(row['payload'])
            if payload.get('reference'):
                q("UPDATE live_references SET state='failed',error=?,updated=? WHERE id=?",
                  (str(error)[:800], time.time(), payload['reference']))
        from . import heal
        previous = getattr(_execution,'claim',None)
        try:
            # This exact attempt was atomically failed above. Its incident is a new operation,
            # so publishing the healer must not require the now-finished lease to stay running.
            if previous == claim:
                _execution.claim = None
            heal.task_failed(tid, error, trace, expected, failed_row=dict(row))
        finally:
            _execution.claim = previous
    return True


def release_task(tid, worker, attempt=None, claim_token=None):
    """Paused for other work (not a failure): back on the board with its progress, the try not counted."""
    ring("tasks")
    condition = " AND attempts=?" if attempt is not None else ""
    if claim_token is not None:
        condition += " AND json_extract(payload,'$._claim_token')=?"
    return bool(_write("UPDATE tasks SET state='queued', worker=NULL, lease_until=NULL, attempts=MAX(attempts-1, 0), updated=? "
                       "WHERE id=? AND worker=? AND state='running'" + condition,
                       (time.time(), tid, worker, *((attempt,) if attempt is not None else ()),
                        *((claim_token,) if claim_token is not None else ()))))


def task_media(task):
    p = task["payload"]
    if p.get("recording") or p.get("reference"):
        from .live import media_path
        table, key = ("live_recordings", "recording") if p.get("recording") else ("live_references", "reference")
        row = q(f"SELECT path FROM {table} WHERE id=?", (p[key],), one=True)
        if not row:
            raise ValueError("直播素材不存在")
        return media_path(row["path"]), []
    row = q("SELECT * FROM jobs WHERE id=?", (p["job"],), one=True)
    if p.get('_steward_files') is not None:
        if not row or row['files'] != p['_steward_files'] or row['owner'] != p.get('owner') or row['status'] != 'done':
            raise ValueError('media changed since the steward planned it')
    media = library.playable(job_dict(row)) if row else []
    if p.get("part") is None or p["part"] >= len(media):
        raise ValueError("the file is gone")
    path = Path(media[p["part"]]["path"])
    if p.get('_steward_stamp') is not None:
        from . import steward
        if steward._stamp(path) != p['_steward_stamp']:
            raise ValueError('media changed since the steward planned it')
    return path, media[p["part"]]["subs"]


class AlreadySaved(Exception):
    """The parent's result was written into the library by an earlier run of this task (which then failed to
    report back): only its summary is left, and saving it again would wipe what was saved."""


def parent_result(task):
    row = q("SELECT result FROM tasks WHERE id=(SELECT parent FROM tasks WHERE id=?)", (task["id"],), one=True)
    res = json.loads(row["result"] or "{}") if row else {}
    if res.get("saved"):
        raise AlreadySaved()
    return res


def drop_parent_result(task, summary):
    """Once written into the library, the bulky result (vectors, every subtitle line) isn't needed on the board."""
    _guarded_write("UPDATE tasks SET result=? WHERE id=(SELECT parent FROM tasks WHERE id=?)",
           (json.dumps({**summary, "saved": True}, ensure_ascii=False), task["id"]))


# ---- the Pi's own work for each kind

class Paused(Exception):
    pass


def run_claimed(task, worker):
    """Keep local work leased even while a model blocks; fence attempts through completion."""
    attempt = task.get("attempt")
    token = task.get("claim_token")
    if attempt is None:
        row = q("SELECT attempts,payload FROM tasks WHERE id=? AND worker=? AND state='running'", (task["id"], worker), one=True)
        if not row:
            return "lost"
        attempt = row["attempts"]
        token = json.loads(row["payload"]).get("_claim_token")
    previous = getattr(_execution, "claim", None)
    _execution.claim = (task["id"], worker, attempt, token)
    stopped = threading.Event()
    lost = threading.Event()

    def beat(progress=None):
        if lost.is_set() or not heartbeat_task(task["id"], worker, progress, attempt=attempt, claim_token=token):
            lost.set()
            return False
        return True

    def renew():
        while not stopped.wait(max(.05, min(60, LEASE / 3))):
            try:
                if not beat():
                    return
            except Exception:
                traceback.print_exc()

    pulse = threading.Thread(target=renew, daemon=True)
    try:
        with core.db_lock:
            _check_claim(core.DB)
        pulse.start()
        result = TASK_KINDS[task["kind"]]["run"](task, beat)
        with core.db_lock:
            _check_claim(core.DB)
    except LostLease:
        return "lost"
    except Paused:
        release_task(task["id"], worker, attempt=attempt, claim_token=token)
        return "paused"
    except AlreadySaved:
        result = {"skipped": "saved by an earlier run"}
    except ValueError as e:  # the target is gone or doesn't fit: no point trying again
        fail_task(task["id"], worker, e, retry=False, expected=True, attempt=attempt, claim_token=token)
        return "failed"
    except Exception as e:
        traceback.print_exc()
        fail_task(task["id"], worker, e, trace=traceback.format_exc(), attempt=attempt, claim_token=token)
        return "failed"
    finally:
        stopped.set()
        if pulse.ident is not None:
            pulse.join(timeout=1)
        _execution.claim = previous
    return "done" if complete_task(task["id"], worker, result, attempt=attempt, claim_token=token) else "lost"


def box_busy():
    """Something someone is waiting for needs the CPU: a download being processed, a note being transcribed.
    (Plain downloading doesn't count: it's network-bound.)"""
    return bool(q("SELECT 1 FROM jobs WHERE status='processing' LIMIT 1", one=True)
                or q("SELECT 1 FROM tasks WHERE kind='note_media' AND state='running' LIMIT 1", one=True))


def pi_idle():
    return not box_busy() and mem_available_mb() > 500


def light_loop(pool="light"):
    """Worker thread: writing results into the library ("light"), or AI calls ("ai", "ai-quick"); no CPU to speak
    of, so done right away, here."""
    worker = pi_worker(pool)
    while True:
        mark = bell_mark("tasks")
        try:
            claimed = claim_task(*worker)
            if claimed:
                run_claimed(claimed, worker[0])
                continue
        except Exception:
            traceback.print_exc()
        bell_wait("tasks", mark, 60)  # a publish rings; a delayed retry or a lease running out within the minute


def heavy_loop():
    """Worker thread: CPU work (speech-to-text when no Mac is around, covers) when nothing else needs the CPU,
    one task at a time in its own lowest-priority process, which pauses (progress kept) when something comes in."""
    print('worker_startup phase=cpu_warmup delay_seconds=30', flush=True)
    time.sleep(30)
    print('worker_startup phase=cpu_first_scheduler_iteration', flush=True)
    while True:
        mark = bell_mark("tasks")
        try:
            if IDLE_WORK and not box_busy() and mem_available_mb() > 1000:
                claimed = claim_task(*pi_worker("cpu"))
                if claimed:
                    subprocess.run(["nice", "-n", "19", sys.executable, ENTRY, "task", str(claimed["id"]), PI_WORKERS["cpu"]])
                    continue
            else:
                seen_worker(*pi_worker("cpu"))
        except Exception:
            traceback.print_exc()
        bell_wait("tasks", mark, 120)  # a publish or a finished download rings


def now_loop():
    """Worker thread: CPU work someone is waiting for (a note just made), right away, in its own process."""
    worker = pi_worker("now")
    while True:
        mark = bell_mark("tasks")
        try:
            claimed = claim_task(*worker)
            if claimed:
                subprocess.run(["nice", "-n", "15", sys.executable, ENTRY, "task", str(claimed["id"]), worker[0]])
                continue
        except Exception:
            traceback.print_exc()
        bell_wait("tasks", mark, 60)


def run_task_process(tid, worker):
    """`grabber.py task N WORKER`: the process for one task a CPU worker claimed."""
    row = q("SELECT * FROM tasks WHERE id=? AND worker=? AND state='running'", (tid, worker), one=True)
    if row:
        run_claimed(task_dict(row), worker)


_TASK_SOURCES = (
    ('session', 'live_sessions', 'key'), ('source', 'live_sources', 'id'),
    ('reference', 'live_references', 'id'), ('recording', 'live_recordings', 'id'),
    ('clip', 'live_clips', 'id'), ('book', 'books', 'id'), ('note', 'notes', 'id'),
)


def _visible_jobs(jobs, owner, admin):
    from flask import g, has_request_context
    from . import web
    if not all(type(jid) is int and 0 < jid < 2**63 for jid in jobs):
        return False
    if not admin and has_request_context():
        # An anonymous viewer can have thousands of unrelated failures ahead of
        # their own. Resolve ownership once per request, never once per failure.
        if 'board_job_ids' not in g:
            g.board_job_ids = {r['id'] for r in q(
                "SELECT id FROM jobs WHERE owner=? AND status NOT IN ('deleted','cancelled')", (g.owner,)
            )} - web.hidden_ids()
        return g.owner == owner and g.board_job_ids.issuperset(jobs)
    rows = q("SELECT id,owner FROM jobs WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(jobs),))
    return len(rows) == len(set(jobs)) and (admin or all(r['owner'] == owner for r in rows))


def _payload_visible(payload, owner, admin=False, *, follow=True):
    """Authorize against current source rows. A copied owner never overrides a source."""
    if not isinstance(payload, dict) or not owner:
        return False
    assigned = payload.get('owner')
    if assigned and not admin and assigned != owner:
        return False
    scoped = bool(assigned)
    if '_completed_task' in payload:
        tid = payload['_completed_task']
        if not follow or type(tid) is not int or not 0 < tid < 2**63:
            return False
        parent = q('SELECT kind,payload FROM tasks WHERE id=?', (tid,), one=True)
        if not parent or parent['kind'] == 'task_followup' or not _payload_visible(
                json.loads(parent['payload']), owner, admin, follow=False):
            return False
        scoped = True
    jobs = [payload['job']] if payload.get('job') is not None else []
    if payload.get('sources') is not None:  # learning maps can combine several videos
        sources = payload['sources']
        if not isinstance(sources, list) or not all(isinstance(s, list) and s for s in sources):
            return False
        jobs.extend(s[0] for s in sources)
    if payload.get('ids') is not None:  # an explicit media steward selection
        if not isinstance(payload['ids'], list):
            return False
        jobs.extend(payload['ids'])
    if jobs:
        if not _visible_jobs(jobs, owner, admin):
            return False
        scoped = True
    for key, table, column in _TASK_SOURCES:
        value = payload.get(key)
        if value is None:
            continue
        if not isinstance(value, str) and not (type(value) is int and 0 < value < 2**63):
            return False
        row = q(f'SELECT owner FROM {table} WHERE {column}=?', (value,), one=True)
        if not row or not admin and row['owner'] != owner:
            return False
        scoped = True
    return scoped


def retry_allowed(task, owner, admin=False):
    if core.LIVE_ARCHIVE_ONLY and task['kind'].startswith('live_'):
        return False
    # Re-running computation is safe; publishing and arbitrary model requests have separate review flows.
    if task["kind"] == "task_followup":
        payload = json.loads(task["payload"] or "{}")
        if not _payload_visible(payload, owner, admin):
            return False
        parent = q("SELECT * FROM tasks WHERE id=?", (payload.get("_completed_task"),), one=True)
        return bool(parent and parent["kind"] != "task_followup" and retry_allowed(parent, owner, admin))
    if task['kind'] not in {'live_calibrate', 'live_refine', 'live_verify', 'live_style', 'live_reference', 'live_transcribe', 'live_analyze',
                             'live_render', 'live_score', 'live_visual', 'book_import', 'note_media', 'note_ai', 'transcribe', 'chapters', 'frames',
                             'cover', 'index_subs', 'save_subs', 'translate', 'summarize', 'explain_failure', 'digest', 'notes_recap',
                             'steward_scan', 'steward_index'}:
        return False
    return _payload_visible(json.loads(task['payload'] or '{}'), owner, admin)


def _board_incidents(recent, owner):
    # heal.recent already enforces the crawl and job filters. Older task reports
    # may only have an embedded book/note reference, or no reliable attribution.
    visible = []
    contexts = {r['id']: r['context'] for r in q(
        'SELECT id,context FROM incidents WHERE id IN (SELECT value FROM json_each(?))',
        (json.dumps([item['id'] for item in recent]),))}
    for item in recent:
        try:
            context = json.loads(contexts.get(item['id']) or '{}')
            raw = context.get('task', {}).get('payload', {})
            data = json.loads(raw) if isinstance(raw, str) else raw
            if not isinstance(data, dict):
                continue
        except (TypeError, ValueError, AttributeError):
            continue
        if context.get('owner') or context.get('job'):
            if not _payload_visible(context, owner) or (data and not _payload_visible(data, owner)):
                continue
            visible.append(item)
        elif not data or not any(data.get(k) for k in ('job', 'note', 'book', '_completed_task', 'owner')):
            # A system-wide repair status is useful, its logs are not public.
            visible.append({'label': '系统维护', 'state': item['state'], 'last': item['last']})
    return visible


def _failed_tasks(since, full):
    # Sort lightweight IDs once. Read the (sometimes large) payloads in
    # bounded batches until the caller has five visible failures.
    ids = [r['id'] for r in q("SELECT id FROM tasks WHERE state='failed' AND updated>=? "
                              "ORDER BY updated DESC,id DESC LIMIT ?", (since, 5 if full else -1))]
    for i in range(0, len(ids), 64):
        yield from q("SELECT id,kind,payload,error FROM tasks WHERE state='failed' AND updated>=? "
                     "AND id IN (SELECT value FROM json_each(?)) ORDER BY updated DESC,id DESC",
                     (since, json.dumps(ids[i:i+64])))


def board_summary(since=0):
    """The board for 资源使用: per kind how many wait / run now, how many were done / failed since `since`, who's
    working on what."""
    kinds = {k: {"label": v["label"], "queued": 0, "running": 0, "done": 0, "failed": 0, "hours": 0.0}
             for k, v in TASK_KINDS.items()}
    for r in q("SELECT kind, state, COUNT(*) n, SUM(CASE WHEN state IN ('queued','running') "
               "THEN json_extract(payload, '$.duration') ELSE 0 END) secs FROM tasks "
               "WHERE state IN ('queued','running') OR updated >= ? GROUP BY kind, state", (since,)):
        if r["kind"] in kinds:
            kinds[r["kind"]][r["state"]] = r["n"]
            kinds[r["kind"]]["hours"] += (r["secs"] or 0) / 3600
    for k in kinds.values():
        k["hours"] = round(k["hours"], 1)
    from flask import g, has_request_context, request
    from . import heal, web
    browser = has_request_context()
    token = request.headers.get('X-Compute-Token') if browser else None
    full = not browser or g.admin or (request.path == '/api/tasks' and token
                                     and token.isascii() and web.compute_auth() is None)
    running, failed = [], []
    for r in q("SELECT id,kind,payload,worker,CASE WHEN json_valid(progress) THEN json_extract(progress,'$.pct') END AS pct "
               "FROM tasks WHERE state='running' ORDER BY updated DESC"):
        payload = json.loads(r['payload'])
        if full or _payload_visible(payload, g.owner):
            running.append({"id": r["id"], "kind": r["kind"], "label": TASK_KINDS.get(r["kind"], {}).get("label", r["kind"]),
                            "worker": r["worker"], "title": payload.get("title"), "pct": r["pct"]})
    # Apply the five-row cap after authorization so another owner's failures
    # cannot push the viewer's actionable failures off the board.
    for r in _failed_tasks(since, full):
        payload = json.loads(r['payload'])
        if not full and not _payload_visible(payload, g.owner):
            continue
        item = {"id": r["id"], "label": TASK_KINDS.get(r["kind"], {}).get("label", r["kind"]),
                "title": payload.get("title"), "error": (r["error"] or "")[:200]}
        if browser:
            item['retryable'] = retry_allowed(r, g.owner, g.admin)
        failed.append(item)
        if len(failed) == 5:
            break
    running_ids = {task['id'] for task in running}
    workers = [{"name": r["name"], "caps": json.loads(r["caps"]), "seen": r["seen"],
                "online": time.time() - r["seen"] < WORKER_FRESH,
                "task": r["task"] if full or r["task"] in running_ids else None,
                "paused": json.loads(r["paused"])["why"] if r["paused"] else None}
               for r in q("SELECT * FROM workers ORDER BY seen DESC")]
    recent = heal.recent()
    return {"kinds": kinds, "running": running, "failed": failed, "workers": workers, "enabled": IDLE_WORK,
            "busy": box_busy(), "heal": recent if full else _board_incidents(recent, g.owner)}


@once("board_chapters")
def publish_chapters_once():
    """Once: chapters for the videos that have subtitles already (off-peak: half price)."""
    when = llm.offpeak_from()
    for r in q("SELECT DISTINCT ref, part FROM seg WHERE kind='job' AND src='字幕'"):
        try:
            publish("chapters", f"job:{r['ref']}:{r['part']}", 5, not_before=when)
        except ValueError:
            pass


def reindex_old_model():
    """Pictures indexed with another image model than search.CLIP_MODEL (after switching models): index them again.
    Their old vectors stay until the new ones replace them (search only uses the current model's)."""
    for r in q("SELECT DISTINCT kind, ref, part, src FROM vec WHERE model != ?", (search.CLIP_MODEL,)):
        try:
            if r["kind"] == "job" and r["src"] == "封面":
                publish("cover", f"job:{r['ref']}", 3, force=True)
            elif r["kind"] == "job":
                publish("frames", f"job:{r['ref']}:{r['part']}", 2, force=True)
            elif r["kind"] == "note":
                row = q("SELECT media FROM notes WHERE id=?", (r["ref"],), one=True)
                if row:
                    media = [{**m, "todo": True} if m["kind"] in ("image", "video") else m for m in json.loads(row["media"])]
                    q("UPDATE notes SET media=?, pending=1 WHERE id=?", (json.dumps(media, ensure_ascii=False), r["ref"]))
                    publish("note_media", f"note:{r['ref']}", 3, force=True)
        except ValueError:
            pass


def publish_pending_notes():
    """Notes whose attachments the old loop hadn't done yet (before notes were tasks)."""
    for r in q("SELECT id FROM notes WHERE pending=1"):
        try:
            publish("note_media", f"note:{r['id']}", 60)
        except ValueError:
            pass


@once("board_similar")
def publish_similar_once():
    """Once: look for re-uploads and clips among what's already there (after its frames and subtitles are in)."""
    for r in q("SELECT id FROM jobs WHERE status='done' AND ref IS NULL ORDER BY id"):
        try:
            publish("similar", f"job:{r['id']}", 1)
        except ValueError:
            pass


@once("board_translate")
def publish_translations_once():
    """Once: English videos already in the library get Chinese subtitles too."""
    for r in q("SELECT id, backfill FROM jobs WHERE status='done' AND ref IS NULL ORDER BY id"):
        row = q("SELECT * FROM jobs WHERE id=?", (r["id"],), one=True)
        for n, m in enumerate(library.playable(job_dict(row))):
            if m["subs"]:
                fake = {"target": f"job:{r['id']}:{n}", "priority": 9 if r["backfill"] else 29, "id": None}
                tasks.maybe_translate(fake, Path(m["path"]), m["subs"])


@once("board_frames")
def publish_frames_once():
    """Once (boards made before frames were a task): what's on screen in every video there is."""
    for r in q("SELECT id, backfill FROM jobs WHERE status='done' AND ref IS NULL ORDER BY id"):
        row = q("SELECT * FROM jobs WHERE id=?", (r["id"],), one=True)
        for n, m in enumerate(library.playable(job_dict(row))):
            if Path(m["path"]).suffix.lower() in VIDEO_EXT:
                publish("frames", f"job:{r['id']}:{n}", 9 if r["backfill"] else 29)


@once("board_migrated")
def migrate_to_board():
    """Once: the work the old idle loop still had to do becomes tasks (newest videos get the higher ids, so they go
    first); its bookkeeping tables go."""
    states = {r["key"]: r["state"] for r in q("SELECT key, state FROM idle")} if \
        q("SELECT name FROM sqlite_master WHERE name='idle'", one=True) else {}
    for r in q("SELECT id, backfill FROM jobs WHERE status='done' AND ref IS NULL ORDER BY id"):
        row = q("SELECT * FROM jobs WHERE id=?", (r["id"],), one=True)
        a = json.loads(row["analysis"] or "{}")
        music = a.get("library") == "Music" or a.get("folder") == "Music Videos"
        pri = 10 if r["backfill"] else 30
        for n, m in enumerate(library.playable(job_dict(row))):
            if Path(m["path"]).suffix.lower() in VIDEO_EXT:
                publish("frames", f"job:{r['id']}:{n}", pri - 1)
            if m["subs"] and states.get(f"cues:{r['id']}:{n}") != "done" and states.get(f"subs:{r['id']}:{n}") != "done":
                publish("index_subs", f"job:{r['id']}:{n}", pri)
            elif not m["subs"] and not music and states.get(f"subs:{r['id']}:{n}") != "done":
                publish("transcribe", f"job:{r['id']}:{n}", pri)
        if row["thumb"] and Path(row["thumb"]).exists() and states.get(f"cover:{r['id']}") != "done":
            publish("cover", f"job:{r['id']}", pri)
    _write("DROP TABLE IF EXISTS lease")
    kv_set("board_frames", True)  # a fresh migration already published frames below
    _write("DROP TABLE IF EXISTS idle")
    kv_set("idle_now", None)
    kv_set("mac_seen", None)


# ---------------------------------------------------------------- the task board over HTTP (the Mac mini, scripts)
#
# mac/mac_worker.py on the Mac mini claims tasks here (pull: the Pi never has to reach the Mac, and a Mac that's
# asleep or off simply stops asking) and publishes its own. LAN only, with COMPUTE_TOKEN.

WHISPER_LANGS = {"zh": ("中文", "汉语", "普通话", "国语", "chinese", "mandarin", "zh"), "yue": ("粤语", "广东话", "cantonese"),
                 "en": ("英语", "英文", "english", "en"), "ja": ("日语", "日文", "japanese", "ja"),
                 "ko": ("韩语", "韩文", "korean", "ko"), "fr": ("法语", "french"), "de": ("德语", "german"),
                 "es": ("西班牙语", "spanish"), "ru": ("俄语", "russian")}


def whisper_lang(language):
    """The classifier's idea of the language ("中文", "English", "zh-CN"...) as a Whisper code, if it's clearly one.
    Whisper guessing from a few seconds goes wrong on films with little talk (a Japanese film came out as Korean)."""
    text = str(language or "").casefold()
    found = {code for code, names in WHISPER_LANGS.items()
             if any(n == text or n == text.split("-")[0] or ((len(n) > 2 or not n.isascii()) and n in text) for n in names)}
    return found.pop() if len(found) == 1 else None  # several ("中英双语"): let Whisper find out


# The other modules, imported last: they import this one too, and are only used at run time
from . import library, llm, search, tasks  # noqa: E402
