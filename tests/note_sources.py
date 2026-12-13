"""Exercise source notes on a disposable copy of the real Flask API.

Run without arguments for API assertions. Use --serve for a loopback fixture
that can be shared by the iPad simulator and tests/note_sources_browser.py.
"""

import argparse
import base64
import concurrent.futures
import gzip
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from unittest.mock import patch

from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server

OWNER = "user:capture"
BOOK = 10
PDF = 11
FILM = 20
PRIVATE = 21
ELSEWHERE = 22
LEGACY_PHOTO = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO97ZuoAAAAASUVORK5CYII=")


def pdf_bytes():
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>"]
    objects += [b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 420] /Resources << >> >>"] * 2
    buf, offsets = io.BytesIO(), []
    buf.write(b"%PDF-1.4\n")
    for index, content in enumerate(objects, start=1):
        offsets.append(buf.tell())
        buf.write(f"{index} 0 obj\n".encode() + content + b"\nendobj\n")
    start = buf.tell()
    buf.write(f"xref\n0 {len(objects)+1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        buf.write(f"{offset:010} 00000 n \n".encode())
    buf.write(f"trailer\n<< /Size {len(objects)+1} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n".encode())
    return buf.getvalue()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serve", type=int)
    parser.add_argument("--frame-card", type=Path, help="Optional still image for the sample film's second part")
    args = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix="shiguang-capture-tests-") as path:
        root = Path(path)
        os.environ.update(MEDIA_ROOT=str(root), STATE_DIR=str(root), DB_PATH=str(root / "qa.sqlite"),
                          GRABBER_PASSWORD="", COMPUTE_TOKEN="capture-tests-only", LLM_API_KEY="")
        from shiguang import core, migrations, web

        if args.serve:
            core.init_db()
        else:
            with patch.object(migrations, "_note_sources", lambda db: None):
                core.init_db()
            previous_version = core.q("PRAGMA user_version", one=True)[0]
            assert "capture_id" not in migrations.cols(core.DB, "notes")
            core.NOTES_DIR.mkdir(exist_ok=True)
            (core.NOTES_DIR / "legacy-photo.png").write_bytes(LEGACY_PHOTO)
            core.q("INSERT INTO notes(id,owner,text,media,created,updated) VALUES(1,?,?,?,?,?)",
                   (OWNER, "旧版带图随记", json.dumps([{"kind": "image", "file": "legacy-photo.png"}]), 71, 71))
            migrations.run(core.DB)
            migrations.run(core.DB)
            assert core.q("PRAGMA user_version", one=True)[0] == previous_version == migrations.STEPS[-1][0]
        web.setup_app()
        core.app.config.update(SECRET_KEY="fixture-only", TESTING=True)
        core.BOOKS_DIR.mkdir(exist_ok=True)
        now = time.time()
        sessions = {}
        for account, device in (("capture", "f"*32), ("other", "e"*32)):
            core.q("INSERT INTO users(name,pw,admin,created) VALUES(?,?,0,?)",
                   (account, generate_password_hash("fixture-only"), now))
            core.q("INSERT INTO devices(id,user,ip,seen) VALUES(?,?,?,?)", (device, account, "127.0.0.1", now))
            signed = core.app.session_interface.get_signing_serializer(core.app).dumps({"user": account})
            sessions[account] = (device, signed)
        flow = {"id": BOOK, "v": 1, "view": "flow", "toc": [], "chapters": [
            {"t": "第一章 · 岸边", "h": "<p>第一章验收正文。</p>", "n": 8},
            {"t": "第二章 · 灯塔", "h": "<p>抵达灯塔，记录回程的潮汐。</p>", "n": 13}]}
        paged = {"id": PDF, "v": 1, "view": "pdf", "toc": [], "pages": 2, "sizes": [[300, 420], [300, 420]]}
        for ident, title, fmt, view, owner, pack in (
            (BOOK, "航海样本", "epub", "flow", OWNER, flow),
            (PDF, "观测图册", "pdf", "pdf", OWNER, paged),
            (12, "他人的书", "epub", "flow", "user:other", {**flow, "id": 12}),
        ):
            core.q("INSERT INTO books(id,owner,title,fmt,view,status,file,created,updated,chapters,version) "
                   "VALUES(?,?,?,?,?,'ready',?,?,?,?,1)", (ident, owner, title, fmt, view, f"{ident}.{fmt}", now, now, 2))
            (core.BOOKS_DIR / f"{ident}.pack.json.gz").write_bytes(gzip.compress(json.dumps(pack).encode()))
        (core.BOOKS_DIR / f"{PDF}.pdf").write_bytes(pdf_bytes())

        media = root / "a-part-one.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=160x90:r=12",
                        "-t", "12", "-pix_fmt", "yuv420p", "-c:v", "libx264", "-movflags", "+faststart", "-y", str(media)],
                       check=True, timeout=45)
        second = root / "b-part-two.mp4"
        if args.frame_card:
            subprocess.run(["ffmpeg", "-v", "error", "-loop", "1", "-framerate", "12", "-i", str(args.frame_card),
                            "-t", "28", "-pix_fmt", "yuv420p", "-c:v", "libx264", "-movflags", "+faststart", "-y", str(second)],
                           check=True, timeout=45)
        else:
            shutil.copyfile(media, second)
        for ident, title, owner in ((FILM, "潮汐样片", OWNER), (PRIVATE, "受保护样片", OWNER),
                                    (ELSEWHERE, "他人的影片", "user:other")):
            core.q("INSERT INTO jobs(id,key,url,owner,title,status,analysis,files,created) VALUES(?,?,?,?,?,'done',?,?,?)",
                   (ident, f"capture:{ident}", f"https://example.test/{ident}", owner, title,
                    json.dumps({"title": title, "library": "Movies"}), json.dumps([str(media), str(second)]), now))
        web.privacy_set(OWNER, [], [PRIVATE])
        core.q("INSERT INTO watch(owner,job_id,part,pos,dur,done,updated) VALUES(?,?,?,?,?,0,?)",
               (OWNER, FILM, 1, 5.25, 12, now))

        if args.serve:
            state = {"offline": False, "media": 0, "capture": 0, "ordinary": 0, "lose_ack": False}
            gate = threading.Lock()

            def fixture_response(start_response, status, body):
                data = json.dumps(body).encode()
                start_response(status, [("Content-Type", "application/json"), ("Content-Length", str(len(data))),
                                        ("Cache-Control", "no-store")])
                return [data]

            def app(environ, start_response):
                path = environ.get("PATH_INFO", "")
                if path in ("/fixture/hide-film", "/fixture/show-film"):
                    web.privacy_set(OWNER, [], [PRIVATE, FILM] if path.endswith("hide-film") else [PRIVATE])
                    return fixture_response(start_response, "200 OK", {"ok": True})
                with gate:
                    if path in ("/fixture/off", "/fixture/on", "/fixture/status", "/fixture/lose-note-ack"):
                        if path in ("/fixture/off", "/fixture/on"):
                            state["offline"] = path == "/fixture/off"
                        if path == "/fixture/lose-note-ack":
                            state["lose_ack"] = True
                        snapshot = state.copy()
                    else:
                        snapshot = None
                        lose_ack = False
                        if path.startswith("/play/"):
                            state["media"] += 1
                        if path == "/api/notes/capture":
                            state["capture"] += 1
                        if path == "/api/notes/submit":
                            state["ordinary"] += 1
                            if state["lose_ack"] and not state["offline"]:
                                state["lose_ack"] = False
                                lose_ack = True
                        offline = state["offline"]
                if snapshot is not None:
                    return fixture_response(start_response, "200 OK", snapshot)
                if offline:
                    return fixture_response(start_response, "503 Service Unavailable", {"error": "isolated fixture offline"})
                device, signed = sessions["capture"]
                environ["HTTP_COOKIE"] = f"{web.DEVICE_COOKIE}={device}; session={signed}"
                if lose_ack:
                    captured_response = []
                    def stage_response(*args):
                        captured_response.append(args)
                    response = core.app(environ, stage_response)
                    try:
                        body = list(response)
                    finally:
                        response.close()
                    if captured_response[-1][0].startswith("200 "):
                        return fixture_response(start_response, "503 Service Unavailable", {"error": "测试：保存成功后回执丢失"})
                    start_response(*captured_response[-1])
                    return body
                return core.app(environ, start_response)
            server = make_server("127.0.0.1", args.serve, app, threaded=True)
            print(f"Capture fixture ready on 127.0.0.1:{args.serve}", flush=True)
            server.serve_forever()
            return

        old = sqlite3.connect(":memory:")
        old.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, owner TEXT, text TEXT)")
        old.execute("INSERT INTO notes VALUES(1,'local','old note')")
        # Numbered migrations also expect the base tables from this schema version.
        for table in ('jobs', 'subs', 'watch'):
            old.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
        old.execute("PRAGMA user_version=40")
        migrations.run(old)
        assert old.execute("SELECT text, capture_id, source_position FROM notes").fetchone() == ("old note", None, None)

        def client(who="capture"):
            conn = core.app.test_client()
            device, signed = sessions[who]
            conn.set_cookie(web.DEVICE_COOKIE, device)
            conn.set_cookie("session", signed)
            return conn

        def post(source, *, token=None, who="capture", storage_owner=OWNER):
            return client(who).post("/api/notes/capture", headers={"X-Storage-Owner": storage_owner},
                                    json={"capture_id": token or str(uuid.uuid4()), "text": "fixture annotation", "source": source})

        book = {"kind": "book", "id": BOOK, "version": 1, "chapter": 1, "fraction": 0.4, "title": "不采用客户端标题"}
        pdf = {"kind": "book", "id": PDF, "version": 1, "page": 1}
        film = {"kind": "film", "id": FILM, "part": 1, "seconds": 3.45}
        plain = client().post("/api/notes", data={"text": "旧版普通随记"}).json["note"]
        assert "source" not in plain
        features = client().get("/api/jobs?metadata=1&compact=1").json["features"]
        assert features["note_sources"] and features["note_idempotency"]
        preserved = next(note for note in client().get("/api/notes").json["notes"] if note["id"] == 1)
        assert preserved["text"] == "旧版带图随记" and preserved["created"] == 71 and len(preserved["media"]) == 1
        assert client().get("/notefile/1/0").data == LEGACY_PHOTO

        def ordinary(key, who="capture", title="重试带图随记"):
            return client(who).post("/api/notes/submit", headers={"Idempotency-Key": key},
                                    data={"text": title, "media": (io.BytesIO(LEGACY_PHOTO), "page.png")})
        assert client().post("/api/notes/submit", data={"text": "提交须带编号"}).status_code == 400
        ordinary_key = str(uuid.uuid4())
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            photo_replies = list(pool.map(lambda _: ordinary(ordinary_key), range(4)))
        assert {r.status_code for r in photo_replies} == {200}
        ordinary_ids = {r.json["note"]["id"] for r in photo_replies}
        assert len(ordinary_ids) == 1
        ordinary_id = ordinary_ids.pop()
        assert len(list(core.NOTES_DIR.glob(f"{ordinary_id}-*"))) == 1
        assert client().get(f"/notefile/{ordinary_id}/0").data == LEGACY_PHOTO
        assert ordinary(ordinary_key, "other").json["note"]["id"] != ordinary_id
        failed_key = str(uuid.uuid4())
        with patch.object(Path, "replace", side_effect=OSError("fixture rename failure")):
            try:
                ordinary(failed_key, title="磁盘故障验收")
            except OSError:
                pass
            else:
                raise AssertionError("the write was expected to fail")
        assert not core.q("SELECT id FROM notes WHERE capture_id=?", ("ordinary:" + failed_key,))
        assert not list(core.NOTES_DIR.glob(".note-upload-*"))
        assert ordinary(failed_key, title="磁盘故障验收").status_code == 200
        token = str(uuid.uuid4())
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            retries = list(pool.map(lambda _: post(book, token=token), range(4)))
        assert {r.status_code for r in retries} == {200}
        ids = {r.json["note"]["id"] for r in retries}
        assert len(ids) == 1
        note_id = ids.pop()
        stored = retries[0].json["note"]["source"]
        assert stored == {**book, "title": "航海样本"}, stored
        assert client().get(f"/api/notes/{note_id}/source").json == {"source": stored}
        assert client().get(f"/api/notes/{note_id}/source").headers["Cache-Control"] == "private, no-store"
        assert client("other").get(f"/api/notes/{note_id}/source").status_code == 404
        assert post(book, who="other").status_code == 409
        assert post({**book, "id": 12}).status_code == 404
        assert post({**book, "chapter": 200}).status_code == 404
        assert post({**book, "chapter": True}).status_code == 400
        assert post({**book, "page": 0}).status_code == 400
        posted_pdf = post(pdf)
        assert posted_pdf.status_code == 200 and posted_pdf.json["note"]["source"]["page"] == 1
        assert post({**pdf, "page": 2}).status_code == 404
        assert post({**film, "id": PRIVATE}).status_code == 404
        assert post({**film, "id": ELSEWHERE}).status_code == 404
        assert post({**film, "part": 2}).status_code == 404
        assert post({**film, "seconds": 999}).status_code == 404
        saved_film = post(film).json["note"]
        assert saved_film["source"]["seconds"] == 3.45
        web.privacy_set(OWNER, [], [FILM, PRIVATE])
        assert client().get(f"/api/notes/{saved_film['id']}/source").status_code == 404
        current = {n["id"]: n for n in client().get("/api/notes").json["notes"]}
        assert "source" not in current[saved_film["id"]] and "source" in current[note_id]
        core.q("UPDATE books SET version=2 WHERE id=?", (BOOK,))
        assert post(book).status_code == 404
        assert client().get(f"/api/notes/{note_id}/source").status_code == 404
        assert post(book, token=token).json["note"]["id"] == note_id
        print("PASS additive migration, idempotent concurrent retry, legacy notes, source positions, account and privacy checks")


if __name__ == "__main__":
    main()
