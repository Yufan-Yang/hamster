"""自修复: an error the Pi runs into (a task that fails for good, a page request that crashes) becomes an incident;
the Mac's Codex reads it with the code, works out why, and fixes it (mac_worker.py, heal). A code fix goes live
by itself when the smoke test passes (deploy.sh: tests on a copy of the database, rolls back if the Pi doesn't come
back up); the tasks that failed are then tried again.

The same error over and over is one incident (counted), and healed once: again only if it comes back after a fix
(at most HEAL_TRIES times). At most HEAL_PER_DAY are sent to the Mac a day."""
import json
import hashlib
import os
import re
import threading
import time
from pathlib import Path

from flask import g, has_request_context

from . import board, core
from .core import DB_PATH, _write, q

HEAL = os.environ.get("HEAL", "1") != "0"
HEAL_PER_DAY = int(os.environ.get("HEAL_PER_DAY", "6"))
HEAL_TRIES = 2
# not bugs to heal: AI requests fall back to DeepSeek on purpose, only a Mac signs shortcuts, and healing itself
SKIP_KINDS = {"llm", "llm_antigravity", "llm_qwen4", "shortcut", "heal", "repair_agent"}
AGENT_KINDS = {'download_stall', 'collection_queue', 'release_acceptance'}

def signature(kind, error, trace, context=None):
    """The same bug however often it happens: the kind, the error without its numbers and paths, where it was raised."""
    where = re.findall(r'File "[^"]*/(shiguang/[^"]+|grabber\.py)", line \d+, in (\w+)', trace or "")
    text = re.sub(r"/[^\s'\"]+", "/…", str(error))
    text = re.sub(r"\d+", "N", text)[:200]
    sig = f"{kind}|{text}|{'/'.join(where[-1]) if where else ''}"
    if kind == 'crawl' and isinstance(context, dict):
        # Never merge one owner's private source into another owner's incident,
        # or overwrite a different task's retry target with its latest failure.
        scope = [context.get('owner'), context.get('url_key'), context.get('crawl_id')]
        sig += '|' + hashlib.sha256(json.dumps(scope, ensure_ascii=False).encode()).hexdigest()[:24]
    elif kind in AGENT_KINDS and isinstance(context, dict):
        scope = [context.get('owner'), context.get('job'), context.get('collection'), context.get('revision')]
        sig += '|' + hashlib.sha256(json.dumps(scope).encode()).hexdigest()[:24]
    elif kind != 'web' and isinstance(context,dict) and context.get('owner'):
        sig += '|' + hashlib.sha256(str(context['owner']).encode()).hexdigest()[:24]
    return sig


def report(kind, label, error, trace="", context=None, task_id=None, title=""):
    """Something went wrong for good: keep it as an incident and, when it's new (or back after a fix), send it to the
    Mac to heal. Never raises (it's called while handling another error)."""
    try:
        if not HEAL or kind in SKIP_KINDS or str(error).startswith("network:"):
            return
        sig, now = signature(kind, error, trace, context), time.time()
        row = q("SELECT * FROM incidents WHERE sig=?", (sig,), one=True)
        if row:
            tasks = json.loads(row["tasks"] or "[]")
            if task_id and task_id not in tasks:
                tasks = (tasks + [task_id])[-50:]
            # A crawler exhausts its post-fix retries in about 12 seconds. Its
            # per-page report marker suppresses later reports, so deferring this
            # recurrence for 60 seconds would leave a failed page fixed forever.
            back = (row["state"] == "fixed" and row["healed"]
                    and (kind == 'crawl' or now > row["healed"] + 60))
            back = back or (kind == 'download_stall' and row['state'] == 'resolved')
            _write("UPDATE incidents SET count=count+1, last=?, tasks=?, error=?, trace=?, context=?, state=? WHERE id=?",
                   (now, json.dumps(tasks), str(error)[:2000], (trace or "")[-8000:],
                    json.dumps(context or {}, ensure_ascii=False, default=str)[:6000],
                    "back" if back else row["state"], row["id"]))
            if back or row["state"] == "new":  # (new: the day's allowance was used up when it first happened)
                send(row["id"])
            return
        _write("INSERT OR IGNORE INTO incidents (sig, kind, label, title, error, trace, context, tasks, first, last) "
               "VALUES (?,?,?,?,?,?,?,?,?,?)",
               (sig, kind, label, title[:80], str(error)[:2000], (trace or "")[-8000:],
                json.dumps(context or {}, ensure_ascii=False, default=str)[:6000],
                json.dumps([task_id] if task_id else []), now, now))
        row = q("SELECT id FROM incidents WHERE sig=?", (sig,), one=True)
        if row:
            send(row["id"])
    except Exception:
        import traceback
        traceback.print_exc()


def send(iid):
    """On the board for the Mac, within the day's allowance (else it waits as 'new': the next day's first errors
    pick it up again, or 重新诊断 on the page)."""
    row = q("SELECT * FROM incidents WHERE id=?", (iid,), one=True)
    if not row or row["tries"] >= HEAL_TRIES or row['kind'] == 'collection_queue' and row['count'] < 2:
        return
    sent = q("SELECT COUNT(*) n FROM tasks WHERE kind IN ('heal','repair_agent') AND created > ?", (time.time() - 86400,), one=True)["n"]
    if sent >= HEAL_PER_DAY:
        return
    if not _write("UPDATE incidents SET tries=tries+1, state='healing' "
                  "WHERE id=? AND tries=? AND state IN ('new','back')", (iid, row["tries"])):
        return
    try:
        delay = time.time() + 300 if row['kind'] == 'download_stall' else None
        board.publish("repair_agent" if row['kind'] in AGENT_KINDS else "heal",
                      f"incident:{iid}", 40, force=True, not_before=delay, payload={
            "incident": iid, "title": f"{row['label']}：{row['error'][:40]}", "kind": row["kind"], "label": row["label"],
            "error": row["error"], "trace": row["trace"], "context": json.loads(row["context"] or "{}"),
            "count": row["count"], "about": row["title"], "before": row["summary"] if row["state"] == "back" else ""})
    except Exception:
        _write("UPDATE incidents SET tries=tries-1, state=? WHERE id=? AND tries=? AND state='healing'",
               (row["state"], iid, row["tries"] + 1))
        raise


def download_stall(job_id, observed, *, recovered=False):
    error = '下载阶段持续无进展'
    context = {'job': job_id, 'phase': observed[0], 'progress': observed[1]}
    try:
        if not recovered:
            report('download_stall', '下载停滞', error, context=context)
            return
        sig = signature('download_stall', error, '', context)
        _write("UPDATE incidents SET state='resolved',diagnosis=?,healed=? WHERE sig=? AND state!='resolved'",
               ('下载已恢复进展。', time.time(), sig))
        _write("UPDATE tasks SET state='done',updated=? WHERE kind='repair_agent' AND state='queued' "
               "AND target=(SELECT 'incident:'||id FROM incidents WHERE sig=?)", (time.time(), sig))
    except Exception:
        import traceback
        traceback.print_exc()


def collect_release_failures(directory):
    unreadable = False
    for receipt in directory.iterdir() if directory.is_dir() else ():
        match = re.fullmatch(r'([a-f0-9]{40})\.[a-zA-Z0-9]+', receipt.name)
        if not match or receipt.is_symlink() or not receipt.is_file():
            continue
        try:
            with receipt.open() as stream:
                fields = stream.read(100).split()
            if len(fields) != 2 or fields[0] != match[1] or fields[1] not in (
                    'staging', 'promotion', 'health_checks'):
                continue
            context = {'revision': fields[0], 'phase': fields[1]}
            error = f'发布验收失败（{fields[1]}）'
            sig = signature('release_acceptance', error, '', context)
            report('release_acceptance', '发布验收', error, context=context)
            if q('SELECT 1 FROM incidents WHERE sig=?', (sig,), one=True):
                receipt.unlink(missing_ok=True)
        except FileNotFoundError:
            continue
        except PermissionError:
            unreadable = True
    # Surface old ownership problems without starving later receipts.
    if unreadable:
        raise PermissionError('release receipt access denied')


def release_failure_loop():
    while True:
        try:
            collect_release_failures(Path('/opt/grabber-release-incidents'))
        except OSError as exc:
            print(f'release_failure_inbox error={type(exc).__name__}', flush=True)
        time.sleep(60)


def task_failed(tid, error, trace="", expected=False, failed_row=None):
    """A task failed for good (board.fail_task). `expected`: its target is gone or doesn't fit (not a bug)."""
    if expected:
        return
    row = failed_row if failed_row is not None else q("SELECT * FROM tasks WHERE id=?", (tid,), one=True)
    if not row:
        return
    payload = json.loads(row["payload"] or "{}")
    parent = q("SELECT kind, result FROM tasks WHERE id=?", (row["parent"],), one=True) if row["parent"] else None
    context = {"task": {"id": tid, "kind": row["kind"], "target": row["target"], "worker": row["worker"],
                        "attempts": row["attempts"], "payload": json.dumps(payload, ensure_ascii=False)[:1500]}}
    job = payload.get('job') if type(payload.get('job')) is int else None
    source = q('SELECT owner FROM jobs WHERE id=?',(job,),one=True) if job else None
    context.update(owner=source['owner'] if source else payload.get('owner'),job=job)
    if parent:
        context["parent"] = {"kind": parent["kind"], "result": (parent["result"] or "")[:1500]}
    report(row["kind"], board.TASK_KINDS.get(row["kind"], {}).get("label", row["kind"]), error, trace, context, tid,
           payload.get("title") or "")


def request_failed(method, path, exc, trace):
    """A page / API request crashed (500)."""
    report("web", "页面请求", f"{type(exc).__name__}: {exc}", trace, {"request": f"{method} {path}"}, title=path)


def db_files_gone():
    """The database files this process has open that were deleted under it. That happens when something else opens
    grabber.db where SQLite's locks don't reach (through the /mnt/media mergerfs view, from another machine): it thinks
    it is alone and, closing, removes the -wal/-shm the services still write to. Everything they write then lands in
    a deleted file, and new connections see an older database (2026-10-09)."""
    out = []
    try:
        for fd in os.listdir("/proc/self/fd"):
            try:
                link = os.readlink(f"/proc/self/fd/{fd}")
            except OSError:
                continue
            if link.startswith(str(DB_PATH)) and link.endswith(" (deleted)"):
                out.append(link)
    except OSError:  # no /proc (not Linux)
        pass
    return out


def db_watch(name):
    """Checks once a minute that the database files are still the ones on disk; reports it once if not (an incident
    the healer can't miss: it isn't a bug in the code and the disk is fine)."""
    def loop():
        while True:
            time.sleep(60)
            gone = db_files_gone()
            if gone:
                report("db", "数据库", f"数据库文件在 {name} 进程运行时被删除了：{', '.join(gone)}", "",
                       {"process": name, "pid": os.getpid(), "deleted": gone,
                        "meaning": "another program opened grabber.db where SQLite's locks don't reach and removed the "
                                   "WAL on closing; do NOT restart the services before saving /proc/<pid>/fd copies "
                                   "of the WAL (see HEALING.md)"})
                return
    threading.Thread(target=loop, daemon=True).start()


@board.task("heal", "自修复", "mac", remote=True)
def pi_heal(task, beat):
    """Only the Mac heals (Codex with the code next to it); no Pi worker takes these."""
    raise ValueError("only the Mac heals")


def heal_done(task, result):
    """What the Mac found (and did): kept with the incident; after a fix (or when it says so) the tasks that failed
    are tried again."""
    iid = json.loads(task["payload"])["incident"]
    state = result.get("state") or "diagnosed"
    verification = result.get("verification") or {}
    review = result.get('review') if isinstance(result.get('review'),dict) else {}
    verified = (verification.get("status") == "passed"
                and review.get('approved') is True
                and bool(review.get('evidence'))
                and bool(re.fullmatch(r"[a-f0-9]{40}", str(verification.get("revision") or "")))
                and bool(result.get("commit"))
                and verification["revision"].startswith(str(result["commit"]))
                and {"source_hashes", "page", "task_api", "fresh_pi_cpu"}.issubset(verification.get("checks") or []))
    diagnosis = str(result.get("diagnosis") or "")[:3500]
    if state == "fixed" and not verified:
        state = "diagnosed"
        diagnosis += "（缺少独立审查或有效的上线验收记录，未标为已修复，也未自动重试。）"
    _write("UPDATE incidents SET state=?, diagnosis=?, summary=?, commit_id=?, healed=? WHERE id=?",
           (state, diagnosis,
            str(result.get("summary") or "")[:1000], str(result.get("commit") or ""), time.time(), iid))
    if result.get("retry") and state == "fixed" and verified:
        row = q("SELECT tasks FROM incidents WHERE id=?", (iid,), one=True)
        ids = [int(i) for i in json.loads(row["tasks"] or "[]")] if row else []
        if ids:
            _write(f"UPDATE tasks SET state='queued', attempts=0, error='', not_before=NULL, worker=NULL, updated=? "
                   f"WHERE state='failed' AND id IN ({','.join('?' * len(ids))})", (time.time(), *ids))
            board.ring("tasks")
        _retry_crawl_incident(iid)


def _retry_crawl_incident(iid):
    """Retry only this incident's still-failed pages in a live task generation."""
    changed = 0
    with core.db_lock:
        db = core.DB
        db.execute('BEGIN IMMEDIATE')
        try:
            incident = db.execute("SELECT context FROM incidents WHERE id=? AND kind='crawl' AND state='fixed'", (iid,)).fetchone()
            try:
                context = json.loads(incident['context'] or '{}') if incident else {}
                context = context if isinstance(context, dict) else {}
            except (ValueError, TypeError):
                context = {}
            cid, owner, key = context.get('crawl_id'), context.get('owner'), context.get('url_key')
            if type(cid) is int and isinstance(owner, str) and isinstance(key, str):
                task = db.execute("SELECT generation,status FROM crawls WHERE id=? AND owner=? AND url_key=? "
                                  "AND status IN ('done','failed','limited','running','queued')", (cid, owner, key)).fetchone()
                if task:
                    changed = db.execute("UPDATE crawl_pages SET state='queued',error='',failures=0,retry_at=NULL,heal_reported=0 "
                                         "WHERE crawl_id=? AND generation=? AND state='failed' AND heal_reported=?",
                                         (cid, task['generation'], iid)).rowcount
                    if changed and task['status'] not in ('running', 'queued'):
                        db.execute("UPDATE crawls SET status='queued',error='',current_url='',next_refresh=NULL,updated=? WHERE id=?",
                                   (time.time(), cid))
            db.commit()
        except BaseException:
            db.rollback()
            raise
    if changed:
        board.ring('crawls')
    return changed


board.TASK_KINDS["heal"]["then"] = heal_done


def repair_agent_done(task, result):
    iid = json.loads(task['payload'])['incident']
    verification = result.get('verification') if isinstance(result.get('verification'), dict) else {}
    review = result.get('review') if isinstance(result.get('review'), dict) else {}
    proposal = (result.get('state') == 'proposed' and review.get('approved') is True
                and bool(review.get('evidence')) and verification.get('status') == 'candidate_passed'
                and bool(verification.get('regressions'))
                and all(re.fullmatch(r'[a-f0-9]{40}', str(verification.get(k, ''))) for k in ('base', 'candidate')))
    _write("UPDATE incidents SET state=?,diagnosis=?,summary=?,commit_id=?,healed=? WHERE id=? AND state='healing'",
           ('proposed' if proposal else 'diagnosed', str(result.get('diagnosis') or '')[:3500],
            str(result.get('summary') or '')[:1000], verification['candidate'] if proposal else '', time.time(), iid))


@board.task('repair_agent', '事故诊断与修复提案', 'mac', remote=True, then=repair_agent_done)
def pi_repair_agent(task, beat):
    raise ValueError('only the Mac prepares repair proposals')


def recent(n=8):
    """For 资源使用: the latest incidents and how healing went."""
    out = []
    scope, args = '', []
    if has_request_context():
        from . import web
        owner = getattr(g, 'owner', None)
        scope = "WHERE i.kind!='crawl' OR (CASE WHEN json_valid(i.context) THEN json_extract(i.context,'$.owner') END=? " \
                "AND (? OR EXISTS(SELECT 1 FROM crawl_sources s WHERE s.owner=? AND s.classification='general' " \
                "AND s.url_key=CASE WHEN json_valid(i.context) THEN json_extract(i.context,'$.url_key') END))) "
        args = [owner, bool(owner and web.revealed()), owner]
    for r in q("SELECT i.*, t.state task_state, t.error task_error, t.result task_result FROM incidents i LEFT JOIN tasks t "
               "ON t.id=(SELECT id FROM tasks WHERE kind IN ('heal','repair_agent') AND target='incident:'||i.id "
               "ORDER BY id DESC LIMIT 1) " + scope + "ORDER BY i.last DESC LIMIT ?", (*args, n)):
        if has_request_context() and r['kind'] != 'crawl':
            try:
                context=json.loads(r['context'] or '{}')
                raw=context.get('task',{}).get('payload','{}')
                payload=json.loads(raw) if isinstance(raw,str) else raw
                payload=payload if isinstance(payload,dict) else {}
                owner=context.get('owner') or payload.get('owner')
                job=context.get('job') or payload.get('job')
                source=q('SELECT owner FROM jobs WHERE id=?',(job,),one=True) if type(job) is int else None
                owner=source['owner'] if source else owner
                if owner and owner != g.owner or type(job) is int and job in web.hidden_ids():
                    continue
            except (ValueError,TypeError,AttributeError):
                continue
        state = r["state"]
        if state == "healing" and r["task_state"] == "failed":
            state = "error"
        try:
            result = json.loads(r["task_result"] or "{}")
            result = result if isinstance(result, dict) else {}
        except (TypeError, ValueError):
            result = {}
        out.append({"id": r["id"], "label": r["label"], "title": r["title"], "error": (r["error"] or "")[:200],
                    "count": r["count"], "state": state, "diagnosis": r["diagnosis"], "summary": r["summary"],
                    "evidence": str(result.get("evidence") or "")[:2000],
                    "verification": result.get("verification") if isinstance(result.get("verification"), dict) else {},
                    "commit": r["commit_id"], "last": r["last"], "why": (r["task_error"] or "")[:200] if state == "error" else ""})
    return out
