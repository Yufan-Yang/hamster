"""Native reading/watching notes with server-validated positions."""

import json
import math
import time
import uuid

from flask import g, jsonify, request

from . import core


def _int(value, minimum=0):
    if type(value) is not int or value < minimum or value > 2**53 - 1:
        raise ValueError("invalid integer position")
    return value


def _float(value, low=0, high=None):
    if (type(value) not in (int, float) or abs(value) > 2**53 - 1 or not math.isfinite(value)
            or value < low or high is not None and value > high):
        raise ValueError("invalid numeric position")
    return value


def parse(source):
    if not isinstance(source, dict):
        raise ValueError("invalid source")
    kind = source.get("kind")
    ref = {"kind": kind, "id": _int(source.get("id"), 1)}
    if kind == "book":
        ref["version"] = _int(source.get("version"), 1)
        ref["fraction"] = _float(source.get("fraction", 0), high=1)
        has_chapter, has_page = "chapter" in source, "page" in source
        if has_chapter == has_page:
            raise ValueError("choose a page or chapter")
        key = "chapter" if has_chapter else "page"
        ref[key] = _int(source[key])
    elif kind == "film":
        ref["part"] = _int(source.get("part"))
        ref["seconds"] = _float(source.get("seconds"))
    else:
        raise ValueError("unknown source kind")
    return ref


def _source_row(kind, ident, owner):
    cache = g.setdefault("note_source_rows", {})
    key = (kind, ident, owner)
    if key not in cache:
        if kind == "book":
            cache[key] = core.q("SELECT title,version,view,chapters FROM books WHERE id=? AND owner=? AND status='ready'",
                                (ident, owner), one=True)
        else:
            from . import web
            cache[key] = None if ident in web.privacy_job_ids() else core.q(
                "SELECT title,analysis,files FROM jobs WHERE id=? AND owner=? AND status='done'", (ident, owner), one=True)
    return cache[key]


def display(ref, owner, *, validate_media=False):
    if owner != g.owner:
        return None
    row = _source_row(ref["kind"], ref["id"], owner)
    if row is None:
        return None
    if ref["kind"] == "book":
        if ref["version"] != row["version"] or ("page" in ref) != (row["view"] == "pdf"):
            return None
        index = ref.get("page", ref.get("chapter"))
        if index >= (row["chapters"] or 0):
            return None
        title = row["title"] or "未命名图书"
    else:
        analysis = json.loads(row["analysis"] or "{}")
        title = analysis.get("title") or row["title"] or "未命名影片"
        if validate_media:
            from . import library
            items = library.playable({"files": json.loads(row["files"] or "[]")})
            if ref["part"] >= len(items):
                return None
            duration = library.duration_of(items[ref["part"]]["path"])
            if duration > 0 and ref["seconds"] > duration:
                return None
    return {**ref, "title": str(title)}


def read(row, *, validate_media=False):
    raw = row["source_position"] if "source_position" in row.keys() else None
    if not raw:
        return None
    try:
        return display(parse(json.loads(raw)), row["owner"], validate_media=validate_media)
    except (TypeError, ValueError, KeyError):
        return None


@core.app.post("/api/notes/capture")
def capture():
    from . import board, notes
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="摘录格式无效"), 400
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip() or len(text.strip()) > 20000:
        return jsonify(error="请输入 1 到 20000 字的摘录内容"), 400
    try:
        capture_id = str(uuid.UUID(payload["capture_id"]))
        ref = parse(payload.get("source"))
    except (AttributeError, KeyError, TypeError, ValueError):
        return jsonify(error="摘录出处无效"), 400
    # A retry after a lost response returns the original, including after its source was hidden.
    existing = core.q("SELECT * FROM notes WHERE owner=? AND capture_id=?", (g.owner, capture_id), one=True)
    if existing:
        return jsonify(note=notes.note_dict(existing))
    if display(ref, g.owner, validate_media=True) is None:
        return jsonify(error="出处已不可用或没有访问权限"), 404
    now = time.time()
    with core.db_lock:
        cursor = core.DB.execute("INSERT INTO notes(owner,text,device,created,updated,capture_id,source_position) "
                                 "VALUES(?,?,?,?,?,?,?) ON CONFLICT(owner,capture_id) DO NOTHING",
                                 (g.owner, text.strip(), g.device_label, now, now, capture_id, json.dumps(ref)))
        created = cursor.rowcount == 1
        core.DB.commit()
    row = core.q("SELECT * FROM notes WHERE owner=? AND capture_id=?", (g.owner, capture_id), one=True)
    if row is None:
        return jsonify(error="这条摘录已被删除"), 409
    if created and core.LLM_API_KEY:
        board.publish("note_ai", f"note:{row['id']}", 30)
    return jsonify(note=notes.note_dict(row))


@core.app.get("/api/notes/<int:nid>/source")
def open_source(nid):
    row = core.q("SELECT * FROM notes WHERE owner=? AND id=?", (g.owner, nid), one=True)
    source = read(row, validate_media=True) if row else None
    response = jsonify(source=source) if source else jsonify(error="出处已不可用或没有访问权限")
    response.headers["Cache-Control"] = "private, no-store"
    return response, 200 if source else 404
