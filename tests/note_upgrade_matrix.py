"""Rehearse upgrade, rollback and re-upgrade against the same disposable SQLite data.

The previous server source comes from the specified Git ref. The current source
is read in place without touching its worktree or any running service.
"""

import argparse
import base64
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

PHOTO = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO97ZuoAAAAASUVORK5CYII=")
USER, PASSWORD = "upgrade-smoke", "fixture-only"
KEY = "d9d441e7-baf1-4f1d-a6b1-bdcb83268f98"
LEGACY, MODERN, ROLLBACK = "before update", "created once during update", "after rollback"


def phase(step):
    from werkzeug.security import generate_password_hash
    sys.path.insert(0, os.getcwd())
    from shiguang import core, web

    core.init_db()
    web.setup_app()
    core.app.config.update(SECRET_KEY="disposable-upgrade-fixture", TESTING=True)
    if os.environ.get("SHIGUANG_NOTES_ISOLATED_RELEASE") == "1":
        baseline_file = Path(os.environ["STATE_DIR"]) / "notes-schema-before.json"
        schema = {
            "version": core.q("PRAGMA user_version", one=True)[0],
            "subs": [r["name"] for r in core.q("PRAGMA table_info(subs)")],
        }
        if step == "old":
            baseline_file.write_text(json.dumps(schema))
        else:
            assert schema == json.loads(baseline_file.read_text()), "the isolated note release moved unrelated schema"
    if step == "old":
        core.q("INSERT INTO users(name,pw,admin,created) VALUES(?,?,0,?)",
               (USER, generate_password_hash(PASSWORD), time.time()))
    client = core.app.test_client()
    response = client.post("/api/login", json={"name": USER, "password": PASSWORD})
    assert response.status_code == 200, response.get_json()
    features = client.get("/api/jobs?metadata=1&compact=1").json["features"]
    modern = step in {"new", "again"}
    assert bool(features.get("note_idempotency")) == modern

    def add(text, path="/api/notes", key=None):
        return client.post(path, data={"text": text, "media": (io.BytesIO(PHOTO), "page.png")},
                           headers={"Idempotency-Key": key} if key else {})

    def checks(expect, forbidden=False):
        notes = client.get("/api/notes").json["notes"]
        assert sorted(n["text"] for n in notes) == sorted(expect)
        for note in notes:
            assert len(note["media"]) == 1
            assert client.get(f"/notefile/{note['id']}/0").data == PHOTO
        if forbidden:
            assert add("unexpected fallback write", "/api/notes/submit", KEY).status_code == 404
            assert len(client.get("/api/notes").json["notes"]) == len(notes)

    if step == "old":
        assert add(LEGACY).status_code == 200
        checks([LEGACY], forbidden=True)
    elif step == "new":
        checks([LEGACY])
        first = add(MODERN, "/api/notes/submit", KEY).json["note"]
        second = add(MODERN, "/api/notes/submit", KEY).json["note"]
        assert first["id"] == second["id"]
        checks([LEGACY, MODERN])
    elif step == "rollback":
        checks([LEGACY, MODERN], forbidden=True)
        assert add(ROLLBACK).status_code == 200
        checks([LEGACY, MODERN, ROLLBACK])
    else:
        checks([LEGACY, MODERN, ROLLBACK])
        assert add(MODERN, "/api/notes/submit", KEY).status_code == 200
        checks([LEGACY, MODERN, ROLLBACK])
    print(f"PASS {step}: legacy clients keep working, photo bytes intact, no duplicate receipt", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--old-ref", default="HEAD")
    parser.add_argument("--isolated-release", action="store_true",
                        help="Assert the numbered schema and subscription table stay unchanged")
    parser.add_argument("--phase", choices=["old", "new", "rollback", "again"])
    args = parser.parse_args()
    if args.phase:
        return phase(args.phase)

    current = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix="shiguang-notes-upgrade-") as directory:
        root = Path(directory)
        old_root, data = root / "previous", root / "data"
        old_root.mkdir()
        data.mkdir()
        archive = subprocess.check_output(["git", "archive", args.old_ref], cwd=current)
        subprocess.run(["tar", "-xf", "-", "-C", str(old_root)], input=archive, check=True)
        env = dict(os.environ, MEDIA_ROOT=str(data), STATE_DIR=str(data), DB_PATH=str(data / "smoke.db"),
                   GRABBER_PASSWORD="", LLM_API_KEY="", TELEGRAM_BOT_TOKEN="", PYTHONDONTWRITEBYTECODE="1")
        if args.isolated_release:
            env["SHIGUANG_NOTES_ISOLATED_RELEASE"] = "1"
        for step, where in [("old", old_root), ("new", current), ("rollback", old_root), ("again", current)]:
            subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), "--phase", step],
                           cwd=where, env=env, check=True)


if __name__ == "__main__":
    main()
