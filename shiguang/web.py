"""The web page and its API, accounts and privacy, the task board over HTTP."""
import base64
import gzip
import hashlib
import hmac
import html
import http.cookiejar
import ipaddress
import json
import os
import re
import requests
import secrets
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import time
import traceback
import urllib.parse
import zipfile
from io import BytesIO
from functools import lru_cache

from flask import Response
from flask import got_request_exception
from flask import has_app_context
from flask import g
from flask import jsonify
from flask import request
from flask import send_file
from flask import send_from_directory
from flask import session
from pathlib import Path
from werkzeug.security import check_password_hash
from werkzeug.security import generate_password_hash
from .series import page_ids, series_name
from .core import (ADMIN_PASSWORD, AUDIO_EXT, BOOKS_DIR, BOOK_MAX_UPLOAD, CAST_URL, EXTERNAL_PORT, HERE, INCOMPLETE, LLM_API_KEY, MEDIA, NOTES_DIR, NOTE_MAX_UPLOAD, STATE, TG_TOKEN, UA, URL_RE, VIDEO_EXT, app, bell_mark, bell_wait, db_lock, find_urls, job_dict, kv_get, kv_set, q, safe_name, secret_key)


DEVICE_COOKIE = "grabber_device"
NAME_RE = re.compile(r"[\w.\-]{1,32}")
_seen_cache = {}
BILI_QR_LOGINS = {}
BILI_QR_TTL = 180


def ensure_admin():
    """The admin account gets GRABBER_PASSWORD when it's made and whenever that setting changes; a password changed
    on the page stays until then."""
    if not ADMIN_PASSWORD:
        return
    mark = hashlib.sha256(ADMIN_PASSWORD.encode()).hexdigest()
    if kv_get("admin_env_pw") != mark or not q("SELECT 1 FROM users WHERE name='admin'", one=True):
        q("INSERT INTO users (name, pw, admin, created) VALUES ('admin', ?, 1, ?) "
          "ON CONFLICT(name) DO UPDATE SET pw=excluded.pw, admin=1", (generate_password_hash(ADMIN_PASSWORD), time.time()))
        kv_set("admin_env_pw", mark)


def device_label(ua):
    """Short readable name for a browser, e.g. "iPhone · Safari"."""
    ua = ua or ""
    os_name = next((n for k, n in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Macintosh", "Mac"),
                                   ("Windows", "Windows"), ("Linux", "Linux")) if k in ua), "设备")
    browser = next((n for k, n in (("Edg/", "Edge"), ("MicroMessenger", "微信"), ("CriOS", "Chrome"), ("FxiOS", "Firefox"),
                                   ("Firefox/", "Firefox"), ("Chrome/", "Chrome"), ("Safari/", "Safari")) if k in ua), "浏览器")
    return f"{os_name} · {browser}"


def owner_of_device(device_id):
    row = q("SELECT user FROM devices WHERE id=?", (device_id,), one=True)
    return f"user:{row['user']}" if row and row["user"] else device_id


def phone_owner(name):
    """Owner for a job sent by the iOS shortcut from the phone called `name`."""
    row = q("SELECT device FROM phones WHERE name=?", (name,), one=True)
    if not row:
        dev = q("SELECT id FROM devices WHERE ip=? AND seen>? ORDER BY seen DESC LIMIT 1",
                (client_ip(), time.time() - 30 * 86400), one=True)
        if not dev:
            return "shortcut"  # never opened the page on this phone: admin-only
        q("INSERT OR IGNORE INTO phones (name, device, created) VALUES (?,?,?)", (name, dev["id"], time.time()))
        row = q("SELECT device FROM phones WHERE name=?", (name,), one=True)
    return owner_of_device(row["device"])


def shortcut_user(key):
    """The account whose shortcut key this is (the iOS shortcut sends it, so it works from outside too)."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,64}", key):
        return None
    row = q("SELECT name FROM users WHERE shortcut_key=?", (key,), one=True)
    return row["name"] if row else None


def is_admin(name):
    return bool((q("SELECT admin FROM users WHERE name=?", (name,), one=True) or {"admin": 0})["admin"])


def shortcut_key(name, new=False):
    row = q("SELECT shortcut_key FROM users WHERE name=?", (name,), one=True)
    if new or not row["shortcut_key"]:
        q("UPDATE users SET shortcut_key=? WHERE name=?", (secrets.token_urlsafe(18), name))
        row = q("SELECT shortcut_key FROM users WHERE name=?", (name,), one=True)
    return row["shortcut_key"]


# From outside, only these work without logging in (everything else needs an account)
PUBLIC_PATHS = ("/", "/api/login", "/api/jobs", "/api/account", "/sw.js")
login_failures = {}  # ip -> [failed attempts, first failure time]; wrong passwords and wrong shortcut keys


def locked_out(ip):
    fails, since = login_failures.get(ip, (0, time.time()))
    return fails >= 10 and time.time() - since < 15 * 60


def account_locked(name):
    """From outside, an account also locks after 10 wrong passwords in 15 min, whatever the addresses they came
    from (at home it still opens, so this can't lock the owner out of their own page)."""
    return g.external and locked_out("account:" + name)


def note_failure(ip):
    fails, since = login_failures.get(ip, (0, time.time()))
    recent = time.time() - since < 15 * 60
    login_failures[ip] = (fails + 1 if recent else 1, since if recent else time.time())
    time.sleep(1)  # slow down guessing


def is_external():
    return str(request.environ.get("SERVER_PORT")) == str(EXTERNAL_PORT)


def client_ip():
    # Through the tunnel the peer is 127.0.0.1; Caddy on the VPS passes the real address in
    # X-Forwarded-For, which waitress (trusting 127.0.0.1) turns into the remote address
    return request.remote_addr


from . import performance, read_connection, job_stream, storage
performance.install(app)
job_stream.install_routes(app)
from . import transfers
transfers.install_routes(app)
from . import library_query
library_query.install_routes(app)
from . import thumbnail_access
thumbnail_access.install_routes(app)
from . import media_probe_jobs
media_probe_jobs.install_routes(app)
jsonify = performance.timed('serialize')(jsonify)
page_ids = performance.timed('grouping')(page_ids)


@app.before_request
def identify():
    g.external = is_external()
    # Browsers name the page a request comes from in Origin: another site posting here (a page at home making the
    # browser send links or delete things) is refused. The shortcuts and the Mac worker send no Origin.
    origin = request.headers.get("Origin")
    cross_site = (request.method not in ("GET", "HEAD", "OPTIONS") and bool(origin)
                  and urllib.parse.urlsplit(origin).netloc != request.host)
    # The iOS / Android shortcut (not the page): a POST to /api/add with a key, or without cookies. (iOS keeps the
    # cookies a response set, so a shortcut can come with one: those are ignored, and none are set for it.)
    g.shortcut = False
    if request.path == "/api/add" and request.method == "POST":
        body = request.get_json(silent=True) or {}

        def field(k):  # also from a body that isn't valid JSON (see add_post)
            m = re.search(rf'"{k}"\s*:\s*"([^"]{{1,64}})"', request.get_data(as_text=True))
            return str(body.get(k, "")).strip() or (m.group(1) if m else "")
        phone, key = field("device")[:60], field("key")
        g.shortcut = bool(key) or not request.cookies
    if g.shortcut:
        g.device, g.new_device, g.user, g.admin = "", False, None, False
        user = None
        if key:
            if locked_out(client_ip()):
                return Response("尝试次数太多，请 15 分钟后再试", mimetype="text/plain", status=429)
            user = shortcut_user(key)
            if user and g.external and is_admin(user):
                return Response("管理员账号只能在家里用", mimetype="text/plain", status=403)
            if not user:
                note_failure(client_ip())
                return Response("快捷指令密钥不对：在拾光的账号页里复制新的密钥，重新安装快捷指令", mimetype="text/plain", status=403)
        elif cross_site:  # without a key only from home, and never a web page making a browser post here
            return Response("cross-site request", mimetype="text/plain", status=403)
        elif g.external:  # from outside, only a shortcut with its account's key
            got = ", ".join(body) if body else f"{request.content_type or '?'} {request.content_length or 0} B"
            app.logger.warning("shortcut from outside without a key: %s, %s", got, request.headers.get("User-Agent"))
            return Response(f"没收到快捷指令密钥（收到：{got}）。请在账号页重新安装「发送到拾光（外网）」",
                            mimetype="text/plain", status=401)
        g.owner = f"user:{user}" if user else phone_owner(phone) if phone else "shortcut"
        g.device_label = f"📱 {phone}" if phone else "快捷指令"
        return
    if cross_site:
        return jsonify(error="cross-site request"), 403
    if request.path.startswith("/api/compute/"):  # the Mac worker: token, no cookie, not a browser
        g.device, g.new_device, g.user, g.admin, g.owner = "", False, None, False, None
        return
    g.device = request.cookies.get(DEVICE_COOKIE) or ""
    g.new_device = not re.fullmatch(r"[0-9a-f]{32}", g.device)
    if g.new_device:
        g.device = secrets.token_hex(16)
    g.user = session.get("user")
    # The login is a signed cookie, so it is also checked against the devices table: a browser removed from
    # the account (e.g. a lost phone) is logged out on its next request, not only when it logs out itself
    isolated = (read_connection.enabled() and (
        request.method in ('GET','HEAD') and request.path in ('/', '/api/jobs', '/api/jobs/changes')
        or request.method in ('GET','HEAD','POST') and request.path == '/api/library/query'))
    g.admin = False
    if g.user:
        # Resolve account and device together, before opening the library snapshot.
        try:
            with (read_connection.snapshot(seconds=2, pin=False) if isolated else read_connection.live()):
                account = q("SELECT u.admin FROM users u JOIN devices d ON d.user=u.name "
                            "WHERE u.name=? AND d.id=?", (g.user,g.device), one=True)
        except sqlite3.OperationalError as error:
            if not isolated or not any(k in str(error).lower() for k in ('locked','busy','interrupted')):
                raise
            return jsonify(error='账号校验暂时繁忙，请稍后重试'), 503
        if account is None:
            session.clear()
            g.user = None
        else:
            g.admin = bool(account["admin"])
    if g.admin and g.external:  # the admin sees everyone's things: only from home
        session.clear()
        g.user, g.admin = None, False
    g.owner = f"user:{g.user}" if g.user else g.device
    expected_owner = urllib.parse.unquote(request.headers.get('X-Storage-Owner', ''))
    if (expected_owner and expected_owner != g.owner and request.method not in ('GET','HEAD','OPTIONS')
            and request.path not in ('/api/login','/api/register','/api/logout')):
        return jsonify(error='账号已切换，请刷新后重试', owner_changed=True), 409
    if g.external and not g.user:
        # No anonymous device mode on the internet: show the page and the login form, nothing else
        if request.path == "/api/jobs":
            return jsonify(jobs=[], storage_owner=g.owner, login_required=True, external=True, user=None, admin=False,
                           disk={"free": 0, "total": 0}, features={}, privacy={})
        if request.path == "/api/account":
            return jsonify(user=None, devices=[])
        # (a 分享 link is for someone without an account: /s/ and /api/s/ check the link themselves)
        if request.path not in PUBLIC_PATHS and not request.path.startswith(("/static/", "/play/", "/hls/", "/castplay/", "/original/", "/subs/", "/thumb/",
                                                                             "/s/", "/api/s/")):
            return jsonify(error="login required", login_required=True), 401
    g.device_label = device_label(request.headers.get("User-Agent"))
    if request.path.startswith("/api/notes") and request.method == "POST":
        request.max_content_length = NOTE_MAX_UPLOAD
    if request.path.startswith("/api/books") and request.method == "POST":
        request.max_content_length = BOOK_MAX_UPLOAD
    if request.path.startswith(('/play/','/castplay/','/original/','/hls/','/subs/','/thumb/','/frame/')):
        # Cookie-less media processes use explicit source-bound grants. Do not
        # create a new anonymous device row/cookie for every Range request.
        g.new_device=False
        return
    # Remember where each browser was last seen (throttled; the page polls every 2 s)
    key = (g.device, client_ip())
    if time.time() - _seen_cache.get(key, 0) > 600:
        # An existing device can refresh this optional timestamp on the next poll.
        if isolated and g.user:
            if db_lock.locked():
                return
            try:
                with read_connection.media_handle(writer=True) as db:
                    # Device telemetry can wait for the next request, never for
                    # another writer's lease.
                    db.execute('PRAGMA busy_timeout=0')
                    result = db.execute("UPDATE devices SET ip=?,seen=?,label=? WHERE id=? AND user=?",
                                        (key[1], time.time(), g.device_label, g.device, g.user))
                    db.commit()
                    if not result.rowcount:
                        return
            except sqlite3.OperationalError as error:
                if 'locked' in str(error).lower() or 'busy' in str(error).lower():
                    return
                raise
        else:
            q("INSERT INTO devices (id, ip, seen, label) VALUES (?,?,?,?) "
              "ON CONFLICT(id) DO UPDATE SET ip=excluded.ip, seen=excluded.seen, label=excluded.label",
              (g.device, key[1], time.time(), g.device_label))
        _seen_cache[key] = time.time()


@app.after_request
def remember(resp):
    if getattr(g, "new_device", False):
        resp.set_cookie(DEVICE_COOKIE, g.device, max_age=10 * 365 * 86400, httponly=True, samesite="Lax")
    if getattr(g, "external", False):  # only ever sent back over https (outside is https only; home is plain http)
        cookies = [c if "; Secure" in c else c + "; Secure" for c in resp.headers.getlist("Set-Cookie")]
        resp.headers.setlist("Set-Cookie", cookies)
    return compress(resp)


COMPRESSIBLE = {"application/json", "text/html", "text/vtt", "text/plain"}


def compress(resp):
    """The page and its JSON: unchanged ones answer 304 (the page asks for the list every few seconds; the browser
    revalidates by ETag), the rest go gzipped (the list is ~0.5 MB of JSON, a lot through the tunnel from outside)."""
    if (request.method != "GET" or resp.status_code != 200 or resp.direct_passthrough or resp.is_streamed
            or resp.mimetype not in COMPRESSIBLE or "Content-Encoding" in resp.headers):
        return resp
    resp.add_etag()
    resp.headers.setdefault("Cache-Control", "no-cache")
    resp.make_conditional(request)
    if resp.status_code != 200:
        return resp
    resp.vary.add("Accept-Encoding")
    if "gzip" in request.headers.get("Accept-Encoding", "") and resp.content_length and resp.content_length > 1400:
        resp.set_data(gzip.compress(resp.get_data(), 5))
        resp.headers["Content-Encoding"] = "gzip"
    return resp


def scope_sql():
    return ("1", ()) if g.admin else ("owner = ?", (g.owner,))


def visible(jid):
    row = q("SELECT owner FROM jobs WHERE id=?", (jid,), one=True)
    return bool(row) and (g.admin or row["owner"] == g.owner)


def sign_in(name):
    """Log this browser into `name` and move the jobs it added anonymously into the account."""
    session.permanent = True
    session["user"] = name
    q("INSERT INTO devices (id, user, ip, seen) VALUES (?,?,?,?) "
      "ON CONFLICT(id) DO UPDATE SET user=excluded.user", (g.device, name, client_ip(), time.time()))
    q("UPDATE jobs SET owner=? WHERE owner=?", (f"user:{name}", g.device))
    q("UPDATE shares SET owner=? WHERE owner=?", (f"user:{name}", g.device))
    from . import crawl
    from . import sources
    sources.move_owner(g.device, f"user:{name}")
    from . import native_series
    native_series.move_owner(g.device, f"user:{name}")
    crawl.move_owner(g.device, f"user:{name}")
    from . import trash
    trash.move_owner(g.device, f"user:{name}")
    from . import collections, saved_search
    collections.move_owner(g.device, f"user:{name}")
    saved_search.move_owner(g.device, f"user:{name}")
    from . import ai_activity
    ai_activity.move_owner(g.device, f"user:{name}")
    from . import steward
    steward.move_owner(g.device, f"user:{name}")
    q("UPDATE agent_goals SET owner=?,active=0,rev=rev+1 WHERE owner=?", (f"user:{name}", g.device))
    q("UPDATE goal_calls SET owner=? WHERE owner=?", (f"user:{name}", g.device))
    # followed uploaders too; one the account already follows stays once
    for row in q('SELECT old.id old_id,new.id new_id FROM subs old JOIN subs new ON old.key=new.key '
                 'WHERE old.owner=? AND new.owner=?', (g.device, f'user:{name}')):
        q('UPDATE jobs SET source=? WHERE owner=? AND source=?',
          (f"sub:{row['new_id']}", f'user:{name}', f"sub:{row['old_id']}"))
    q("DELETE FROM subs WHERE owner=? AND key IN (SELECT key FROM subs WHERE owner=?)", (g.device, f"user:{name}"))
    q("UPDATE subs SET owner=? WHERE owner=?", (f"user:{name}", g.device))
    q("UPDATE notes SET owner=? WHERE owner=?", (f"user:{name}", g.device))
    q("UPDATE OR IGNORE watch SET owner=? WHERE owner=?", (f"user:{name}", g.device))
    # the books on this browser's shelf and where it was in them
    q("UPDATE books SET owner=? WHERE owner=?", (f"user:{name}", g.device))
    for t in ("book_read", "book_marks", "activity"):
        q(f"UPDATE OR IGNORE {t} SET owner=? WHERE owner=?", (f"user:{name}", g.device))
    # bring this device's privacy settings into the account
    dev, acc = privacy_get(g.device), privacy_get(f"user:{name}")
    privacy_set(f"user:{name}", list(dict.fromkeys(acc["tags"] + dev["tags"])), list(dict.fromkeys(acc["ids"] + dev["ids"])))


# ---------------------------------------------------------------- privacy mode

def privacy_get(owner):
    row = q("SELECT tags, ids FROM privacy WHERE owner=?", (owner,), one=True)
    return {"tags": json.loads(row["tags"]), "ids": json.loads(row["ids"])} if row else {"tags": [], "ids": []}


def privacy_set(owner, tags, ids):
    q("INSERT INTO privacy (owner, tags, ids) VALUES (?,?,?) ON CONFLICT(owner) DO UPDATE SET tags=excluded.tags, ids=excluded.ids",
      (owner, json.dumps(tags, ensure_ascii=False), json.dumps(ids)))


# Privacy unlocks live only in the open page: unlocking returns a token the page keeps in memory and sends
# back as X-Privacy-Token. Reloading the page (or the token expiring) locks everything again.
privacy_tokens = {}  # token -> {"owner", "expires", "reveal"}


def privacy_token():
    tok = privacy_tokens.get(request.headers.get("X-Privacy-Token", ""))
    if tok and tok["owner"] == g.owner and tok["expires"] > time.time():
        return tok
    return None


def revealed():
    tok = privacy_token()
    return bool(tok and tok["reveal"])


def hides_tags(tags, prefs, aliases=None):
    """Whether these tags match the privacy settings. The aliases are
    read once per request: this runs for every video of the library."""
    if aliases is None:
        if not has_app_context():
            aliases = kv_get("tag_aliases", {})
        else:
            if "tag_aliases" not in g:
                g.tag_aliases = kv_get("tag_aliases", {})
            aliases = g.tag_aliases
    hide = {aliases.get(t, t).lower() for t in prefs["tags"]}
    return any(aliases.get(t, t).lower() in hide for t in tags or [])


def source_hidden_ids():
    """Inherited root classifications, cached for the request and independent of user tags."""
    if 'source_hidden_ids' not in g:
        # Import lazily: crawl routes import this module during application startup.
        from .crawl import hidden_source_job_ids
        scope, args = scope_sql()
        owners = {g.owner} | {row['owner'] for row in q(f'SELECT DISTINCT owner FROM jobs WHERE {scope}', args)}
        g.source_hidden_ids = set().union(*(hidden_source_job_ids(owner, reveal=False) for owner in owners))
    return g.source_hidden_ids


def is_hidden(d, prefs):
    return (d.get("id") in prefs.get("ids", [])
            or hides_tags((d.get("analysis") or {}).get("tags"), prefs)
            or (d.get('id') is not None and d['id'] in source_hidden_ids()))


def privacy_job_ids():
    """Actual private videos in this request's scope, independent of the selected mode.

    Manual selections, tag aliases and inherited source classifications all count.
    Callers rechecking live permissions must evict this cache as well as hidden_ids.
    """
    if 'privacy_job_ids' in g:
        return g.privacy_job_ids
    prefs = privacy_get(g.owner)
    inherited = source_hidden_ids()
    if not (prefs["tags"] or prefs["ids"]):
        g.privacy_job_ids = inherited
        return g.privacy_job_ids
    scope, scope_args = scope_sql()
    manual = set(prefs["ids"])
    g.privacy_job_ids = inherited | {r["id"] for r in q(f"SELECT id, owner, json_extract(analysis, '$.tags') tags FROM jobs WHERE {scope}", scope_args)
                    if (r["owner"] == g.owner and r["id"] in manual)
                    or (r["tags"] and hides_tags(json.loads(r["tags"]), prefs))}
    return g.privacy_job_ids


@performance.timed('privacy')
def hidden_ids():
    """IDs excluded by the current mode: public view hides private videos;
    unlocked privacy view contains only this account's private videos.
    """
    if 'hidden_ids' in g:
        return g.hidden_ids
    private = privacy_job_ids()
    if revealed():
        scope, args = scope_sql()
        g.hidden_ids = {row['id'] for row in q(f'SELECT id,owner FROM jobs WHERE {scope}', args)
                        if row['owner'] != g.owner or row['id'] not in private}
    else:
        g.hidden_ids = private
    return g.hidden_ids


def hidden_subs(skip=None):
    """Followed sources excluded by the same public/private split as videos."""
    from .crawl_source import known_adult
    subscriptions = q('SELECT id,owner,platform,url FROM subs WHERE owner=? OR ?', (g.owner, int(g.admin)))
    private = privacy_job_ids()
    private_subs = {row['id'] for row in subscriptions
                    if row['platform'] in channels.ADULT_PLATFORMS or known_adult(row['url'])}
    if private:
        private_subs |= {int(row['source'][4:]) for row in q(
            "SELECT DISTINCT source FROM jobs WHERE source LIKE 'sub:%' AND id IN (SELECT value FROM json_each(?))",
            (json.dumps(sorted(private)),)) if row['source'][4:].isdigit()}
    if revealed():
        return {row['id'] for row in subscriptions if row['owner'] != g.owner or row['id'] not in private_subs}
    # Reports can additionally suppress sources whose archived private content was removed.
    if skip:
        private_subs |= {int(row['source'][4:]) for row in q(
            "SELECT DISTINCT source FROM jobs WHERE source LIKE 'sub:%' AND id IN (SELECT value FROM json_each(?))",
            (json.dumps(sorted(skip)),)) if row['source'][4:].isdigit()}
    return private_subs


def sub_names():
    """Names of the followed uploaders this page may mention (for the AI reading a search or a question)."""
    hide = hidden_subs()
    return "、".join(r["name"] for r in q("SELECT id, name FROM subs WHERE owner=? OR ?", (g.owner, int(g.admin)))
                    if r["id"] not in hide)


@app.post("/api/privacy/unlock")
def privacy_unlock():
    """Open the hidden privacy menu (reached by tapping the avatar three times) with the account password."""
    if not g.user:
        return jsonify(error="先登录账号"), 403
    key = f"privacy:{g.user}"
    fails, since = login_failures.get(key, (0, time.time()))
    if fails >= 5 and time.time() - since < 15 * 60:
        return jsonify(error="尝试次数太多，请 15 分钟后再试"), 429
    row = q("SELECT pw FROM users WHERE name=?", (g.user,), one=True)
    if not row or not check_password_hash(row["pw"], str((request.get_json(silent=True) or {}).get("password", ""))):
        time.sleep(1)
        recent = time.time() - since < 15 * 60
        login_failures[key] = (fails + 1 if recent else 1, since if recent else time.time())
        return jsonify(error="密码不对"), 403
    login_failures.pop(key, None)
    for t in [t for t, v in privacy_tokens.items() if v["expires"] < time.time()]:
        privacy_tokens.pop(t, None)
    token = secrets.token_urlsafe(24)
    privacy_tokens[token] = {"owner": g.owner, "expires": time.time() + 30 * 60, "reveal": False}
    return jsonify(token=token, expires_in=30 * 60)


@app.get("/api/privacy")
def privacy_info():
    if not privacy_token():
        return jsonify(error="locked"), 403
    prefs = privacy_get(g.owner)
    manual = q("SELECT id, COALESCE(NULLIF(json_extract(analysis,'$.title'),''),NULLIF(title,''),'未命名视频') title "
               "FROM jobs WHERE owner=? AND id IN (SELECT value FROM json_each(?)) ORDER BY id DESC",
               (g.owner, json.dumps(prefs["ids"])))
    response = jsonify(**prefs, manual_items=[dict(row) for row in manual],
                       revealed=revealed(), library_tags=llm.library_tags()[:300])
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.post("/api/privacy")
def privacy_update():
    """{"tags": [...]} sets the hidden tags; {"reveal": true/false} shows or hides them in this page."""
    tok = privacy_token()
    if not tok:
        return jsonify(error="locked"), 403
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or ("tags" in body and not isinstance(body["tags"], list)) \
            or ("reveal" in body and type(body["reveal"]) is not bool):
        return jsonify(error="隐私设置格式无效"), 400
    if "tags" in body:
        tags = list(dict.fromkeys(str(t).strip()[:40] for t in body["tags"] if str(t).strip()))[:200]
        # Update only this field, preserving concurrent manual selections and the PIN.
        q("INSERT INTO privacy(owner,tags) VALUES (?,?) ON CONFLICT(owner) DO UPDATE SET tags=excluded.tags",
          (g.owner, json.dumps(tags, ensure_ascii=False)))
    if "reveal" in body:
        tok["reveal"] = body["reveal"]
    g.pop("hidden_ids", None)
    return jsonify(ok=True)


@app.post("/api/privacy/ids")
def privacy_select():
    """Atomically add/remove this owner's explicit hidden videos after unlocking."""
    if not privacy_token():
        return jsonify(error="locked"), 403
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or type(body.get("hidden")) is not bool:
        return jsonify(error="请选择视频并指定隐藏状态"), 400
    ids = body.get("ids")
    if not isinstance(ids, list) or not 1 <= len(ids) <= 1000 \
            or any(type(jid) is not int or not 0 < jid <= 9223372036854775807 for jid in ids):
        return jsonify(error="请选择 1–1000 个有效的视频编号"), 400
    wanted = set(ids)
    with db_lock:
        db = core.DB
        db.execute('BEGIN IMMEDIATE')
        try:
            rows = db.execute('SELECT id,owner FROM jobs WHERE id IN (SELECT value FROM json_each(?))',
                              (json.dumps(sorted(wanted)),)).fetchall()
            if len(rows) != len(wanted) or any(row['owner'] != g.owner for row in rows):
                db.rollback()
                return jsonify(error="只能修改自己账号中的视频，请刷新后重试"), 404
            row = db.execute('SELECT ids FROM privacy WHERE owner=?', (g.owner,)).fetchone()
            selected = set(json.loads(row['ids'])) if row else set()
            selected = selected | wanted if body['hidden'] else selected - wanted
            selected = sorted(selected)
            db.execute('INSERT INTO privacy(owner,ids) VALUES (?,?) ON CONFLICT(owner) DO UPDATE SET ids=excluded.ids',
                       (g.owner, json.dumps(selected)))
            db.commit()
        except BaseException:
            db.rollback()
            raise
    g.pop('hidden_ids', None)
    return jsonify(ok=True, ids=selected)


def credentials():
    body = request.get_json(silent=True) or {}
    return str(body.get("name", "")).strip(), str(body.get("password", ""))


@app.post("/api/login")
def login():
    ip = client_ip()
    if locked_out(ip):
        return jsonify(error="尝试次数太多，请 15 分钟后再试"), 429
    name, pw = credentials()
    if g.external and is_admin(name):  # (refused before the password is checked: no guessing it from outside)
        return jsonify(error="管理员账号只能在家里的网络登录"), 403
    if account_locked(name):
        return jsonify(error="这个账号密码错太多次，请 15 分钟后再试（在家里的网络可以直接登录）"), 429
    row = q("SELECT pw FROM users WHERE name=?", (name,), one=True)
    if not row or not check_password_hash(row["pw"], pw):
        if g.external:
            fails, since = login_failures.get("account:" + name, (0, time.time()))
            recent = time.time() - since < 15 * 60
            login_failures["account:" + name] = (fails + 1 if recent else 1, since if recent else time.time())
        note_failure(ip)
        return jsonify(error="用户名或密码不对"), 403
    login_failures.pop(ip, None)
    sign_in(name)
    return jsonify(ok=True)


@app.get("/api/name-available")
def name_available():
    name = request.args.get("name", "").strip()
    return jsonify(available=bool(NAME_RE.fullmatch(name)) and not q("SELECT 1 FROM users WHERE name=?", (name,), one=True))


@app.post("/api/register")
def register():
    if g.external:  # accounts are made at home; strangers on the internet can't sign up
        return jsonify(error="只能在家里的网络注册新账号"), 403
    name, pw = credentials()
    if not NAME_RE.fullmatch(name):
        return jsonify(error="用户名：1-32 个字母、数字、汉字或 . - _"), 400
    if len(pw) < 8:  # the page can be reached from the internet
        return jsonify(error="密码至少 8 位"), 400
    try:
        with db_lock:
            core.DB.execute("INSERT INTO users (name, pw, created) VALUES (?,?,?)",
                       (name, generate_password_hash(pw), time.time()))
            core.DB.commit()
    except sqlite3.IntegrityError:
        return jsonify(error="这个用户名已被注册"), 409
    sign_in(name)
    return jsonify(ok=True)


@app.get("/api/account")
def account():
    """Devices tied to the logged-in account: browsers that logged in, and iPhones using the shortcut."""
    if not g.user:
        return jsonify(user=None, devices=[])
    # The same browser gets a new cookie for every address it opens the page by (192.168.3.200 and
    # pi-gateway.local are two sites to it), so it shows up as several devices: one row per kind of browser
    # on one IP, removed together
    devices, rows = [], {}
    for d in q("SELECT * FROM devices WHERE user=? ORDER BY seen DESC", (g.user,)):
        phones = [p["name"] for p in q("SELECT name FROM phones WHERE device=?", (d["id"],))]
        row = rows.get((d["label"], d["ip"]))
        if row:
            row["ids"].append(d["id"])
            row["current"] = row["current"] or d["id"] == g.device
            row["phones"] += [p for p in phones if p not in row["phones"]]
            continue
        row = rows[(d["label"], d["ip"])] = {"id": d["id"], "ids": [d["id"]], "label": d["label"] or "设备", "seen": d["seen"],
                                             "current": d["id"] == g.device, "phones": phones}
        devices.append(row)
    # Count the same visible jobs as the device view, including shortcut aliases.
    from . import library_search
    library_search.register(read_connection.connection())
    counts = {r["label"] or "未知设备": r["n"] for r in q(
        "SELECT library_phone(device,source) label, COUNT(*) n FROM jobs "
        "WHERE owner=? AND status!='cancelled' AND id NOT IN (SELECT value FROM json_each(?)) GROUP BY 1",
        (g.owner, json.dumps(sorted(hidden_ids()))))}
    return jsonify(user=g.user, devices=devices, counts=counts, shortcut_key=shortcut_key(g.user),
                   public_url=PUBLIC_URL, remote_shortcut=remote_shortcut_state(g.user, make=False))


@app.post("/api/shortcut-key/new")
def new_shortcut_key():
    """A new key for the iOS shortcut (a phone was lost): shortcuts with the old key stop working."""
    if not g.user:
        return jsonify(error="not logged in"), 403
    key = shortcut_key(g.user, new=True)
    remote_shortcut_state(g.user)  # the Mac makes the shortcut for the new key
    return jsonify(shortcut_key=key)


@app.post("/api/devices/<device_id>/remove")
def remove_device(device_id):
    """Untie a browser (and the iPhone shortcut that goes with it) from the account; its jobs stay."""
    if not g.user:
        return jsonify(error="not logged in"), 403
    ids = device_id.split(",")  # one row in the list can be several cookies of the same browser
    for i in ids:
        q("UPDATE devices SET user=NULL WHERE id=? AND user=?", (i, g.user))
    if g.device in ids:
        session.clear()
    return jsonify(ok=True)


@app.post("/api/password")
def change_password():
    """Change the logged-in account's password: only from home (from outside a stolen login could lock the owner out)."""
    if not g.user:
        return jsonify(error="先登录"), 403
    if g.external:
        return jsonify(error="只能在家里的网络改密码"), 403
    body = request.get_json(silent=True) or {}
    old, new = str(body.get("old", "")), str(body.get("new", ""))
    if locked_out(client_ip()):
        return jsonify(error="尝试次数太多，请 15 分钟后再试"), 429
    if not check_password_hash(q("SELECT pw FROM users WHERE name=?", (g.user,), one=True)["pw"], old):
        note_failure(client_ip())
        return jsonify(error="原密码不对"), 403
    if len(new) < 8:
        return jsonify(error="新密码至少 8 位"), 400
    q("UPDATE users SET pw=? WHERE name=?", (generate_password_hash(new), g.user))
    return jsonify(ok=True)


@app.post("/api/logout")
def logout():
    # This browser goes back to being anonymous; the account keeps its jobs
    q("UPDATE devices SET user=NULL WHERE id=?", (g.device,))
    session.clear()
    return jsonify(ok=True)


_page = [0, b""]  # index.html's mtime and bytes


@app.get("/")
def index():
    """From memory (it's read again when it changes), so it can go gzipped and revalidated like the API."""
    path = HERE / "index.html"
    mtime = path.stat().st_mtime
    if _page[0] != mtime or not _page[1]:
        _page[:] = [mtime, path.read_bytes()]
    return Response(_page[1], mimetype="text/html")


@app.post("/api/timings")
def page_timings():
    """How long opening the page took on a device (sent by the page once the list shows): kept in the web log."""
    data = request.get_json(force=True, silent=True) or {}
    if app.config.get('PERFORMANCE_TIMING', True):
        app.logger.warning('navigation_timing sample=%s', performance.navigation_sample(data))
    return "", 204


_SHELL_TEXT = re.compile(r'(?:[a-z0-9_-]+\.(?:css|js)|pdfjs/pdf(?:\.worker)?\.min\.mjs)')
_SECTION_IMPORT = re.compile(rb'@import "/static/([a-z0-9_-]+\.css)\?v=[A-Za-z0-9_-]+";')


@lru_cache(maxsize=64)
def _asset_bytes(path, mtime_ns, size):
    return path.read_bytes()


def _read_asset(path):
    if path.is_symlink():
        raise OSError('linked asset')
    stat = path.stat()
    return _asset_bytes(path, stat.st_mtime_ns, stat.st_size)


def _section_styles(root):
    """Expand only the flat local imports in the manifest, in cascade order."""
    manifest = _read_asset(root / 'sections.css')
    sheets = {}
    for line in re.sub(rb'/\*.*?\*/', b'', manifest, flags=re.S).splitlines():
        if not line.strip():
            continue
        match = _SECTION_IMPORT.fullmatch(line.strip())
        if not match or match[1] in sheets or match[1] == b'sections.css':
            raise ValueError('invalid section manifest')
        sheet = _read_asset(root / match[1].decode('ascii'))
        if not sheet.strip() or re.search(rb'@import\b', sheet, re.I):
            raise ValueError('incomplete section stylesheet')
        sheets[match[1]] = sheet
    if not sheets:
        raise ValueError('empty section manifest')
    return b'\n'.join(sheets.values())


@lru_cache(maxsize=64)
def _gzip_asset(raw):
    return gzip.compress(raw, 5, mtime=0)


@app.get("/static/<path:name>")
def static_file(name):
    root = HERE / "static"
    if not _SHELL_TEXT.fullmatch(name):
        return send_from_directory(root, name, max_age=30 * 86400)
    if name == 'sections.css':
        try:
            body = _section_styles(root)
        except (OSError, ValueError):
            # Fail the worker's atomic addAll. The page can still use the prior
            # worker's individual cached styles without replacing its snapshot.
            return Response(status=503, headers={'Cache-Control': 'no-store'})
    else:
        try:
            body = _read_asset(root / name)
        except OSError:
            return Response(status=404)
    compressed = 'Range' not in request.headers and request.accept_encodings['gzip'] > 0
    if compressed:
        body = _gzip_asset(body)
    response = Response(body, mimetype='text/css' if name.endswith('.css') else 'text/javascript')
    if compressed:
        response.headers['Content-Encoding'] = 'gzip'
    response.vary.add('Accept-Encoding')
    response.cache_control.public = True
    response.cache_control.max_age = 30 * 86400 if request.args.get('v') else 0
    response.add_etag()
    return response.make_conditional(request, accept_ranges=True, complete_length=len(body))


@app.get("/sw.js")
def service_worker():
    """Keeps the page itself for reading cached books without the Pi (only works over https; see static/sw.js)."""
    resp = send_from_directory(HERE / "static", "sw.js", mimetype="text/javascript", max_age=0)
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.get("/favicon.ico")
def favicon():
    return send_from_directory(HERE / "static", "favicon.ico", max_age=30 * 86400, mimetype="image/x-icon")


@app.get("/shortcut")
def shortcut():
    """iOS share-sheet shortcut for home: share a link from any app and it goes to /api/add at the Pi's LAN address."""
    return send_from_directory(HERE, "send-to-pi.shortcut", as_attachment=True, download_name="发送到拾光.shortcut")


# The shortcut for outside carries the account's key and the public address, so each account gets its own; iOS only
# opens signed shortcuts, and only a Mac can sign, so the Mac worker makes it (a `shortcut` task) and the Pi keeps it
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")  # e.g. https://example.org:8443 (not in the code)


def remote_shortcut(name):
    """(file, task target) of this account's shortcut for outside, for its current key."""
    h = hashlib.sha256(shortcut_key(name).encode()).hexdigest()[:20]
    return tasks.SHORTCUTS / f"{h}.shortcut", f"shortcut:{h}"


def remote_shortcut_state(name, make=True):
    """"ready", "making", "failed: why" or "off" (no public address); asks the Mac for it when it's missing."""
    if not PUBLIC_URL:
        return "off"
    f, target = remote_shortcut(name)
    if f.exists():
        return "ready"
    t = q("SELECT state, error FROM tasks WHERE kind='shortcut' AND target=?", (target,), one=True)
    if t and t["state"] == "failed" and not make:
        return "failed: " + (t["error"] or "")[:200]
    if make and (not t or t["state"] in ("done", "failed")):
        board.publish("shortcut", target, 95, force=True,
                      payload={"url": PUBLIC_URL + "/api/add", "key": shortcut_key(name), "file": f.name,
                               "title": f"快捷指令 · {name}"})
    return "making"


@app.get("/shortcut/remote")
def shortcut_remote():
    """This account's shortcut for outside (public address + key); while the Mac is still making it: 202."""
    if not g.user:
        return jsonify(error="先登录"), 403
    state = remote_shortcut_state(g.user)
    if state != "ready":
        return jsonify(state=state), 202 if state == "making" else 503
    return send_file(remote_shortcut(g.user)[0], as_attachment=True, download_name="发送到拾光（外网）.shortcut")


ADD_PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width">
<title>发送到拾光</title><body style="font:15px system-ui;margin:16px;word-break:break-all">{}</body>"""


@app.route("/add", methods=["GET", "POST"])
def add_get():
    """Target for the bookmarklet: /add?url=... asks first, the button (a POST from this page) adds it."""
    url = (request.args.get("url") or request.form.get("url") or "").strip()
    if not URL_RE.fullmatch(url):
        return ADD_PAGE.format("没有链接"), 400
    shown = html.escape(url)
    if request.method == "GET":
        return ADD_PAGE.format(f"<p>{shown}</p><form method=post><input type=hidden name=url value=\"{shown}\">"
                               "<button style='font-size:17px;padding:6px 18px'>发送到拾光</button></form>"
                               "<script>document.querySelector('button').focus()</script>")
    if (bad := internal_link(url)):
        return ADD_PAGE.format(html.escape(bad)), 400
    from .native_series import bili_collection_download, collection_receipt_text

    try:
        collection = bili_collection_download(url)
    except ValueError as exc:
        return ADD_PAGE.format(html.escape(str(exc))), 400
    except requests.RequestException:
        return ADD_PAGE.format("暂时无法获取 B 站合集，请稍后重试"), 502
    if collection is not None:
        _, receipt = collection.submit(owner=g.owner, device=g.device_label)
        message = collection_receipt_text(receipt)
        if receipt['remaining']:
            return ADD_PAGE.format(html.escape(message)), 503
        return ADD_PAGE.format(f"{html.escape(message)} – {shown}"
                               "<script>setTimeout(() => close(), 1800)</script>")
    if channels.channel_of(url):
        channels.add_sub(url, g.owner, g.device_label)
        return ADD_PAGE.format(f"开始追更 – {shown}<script>setTimeout(() => close(), 1200)</script>")
    parts, count = pipeline.bili_parts(url)
    jids = [pipeline.add_job(part, source="web", owner=g.owner, device=g.device_label) for part in parts]
    added = f"#{jids[0]}" if len(jids) == 1 else f"{len(jids)} 个分P"
    note = f"<p>{html.escape(pipeline.parts_left_note(count))}</p>" if len(parts) == 1 and (count or 0) > 1 else ""
    return ADD_PAGE.format(f"已加入 {added} – {shown}{note}<script>setTimeout(() => close(), {4000 if note else 1200})</script>")


def internal_link(url):
    """Links into the home network (the router, the Pi's own services) aren't fetched: the Pi would be reaching
    them for whoever sent the link. Returns why, or None for a normal link."""
    if not url.lower().startswith(("http://", "https://")):
        return None
    host = urllib.parse.urlsplit(url).hostname or ""
    try:
        addrs = {a[4][0] for a in socket.getaddrinfo(host, None)}
    except (socket.gaierror, UnicodeError):
        return None  # doesn't resolve: the download fails on its own
    for a in addrs:
        ip = ipaddress.ip_address(a.split("%")[0])
        # (198.18/15 is what a proxy's fake-IP DNS hands out for real sites)
        if not ip.is_global and not (ip.version == 4 and ip in ipaddress.ip_network("198.18.0.0/15")):
            return f"不下载家里网络内部的地址：{host}"
    return None


@app.post("/api/add")
def add_post():
    from .native_series import bili_collection_download, collection_receipt_text

    body = request.get_json(silent=True)
    body = body if isinstance(body, dict) else {}
    ids = []
    if "torrent" in request.files:
        f = request.files["torrent"]
        path = STATE / "uploads" / f"{int(time.time())}-{safe_name(f.filename)}"
        path.parent.mkdir(exist_ok=True)
        f.save(path)
        ids.append(pipeline.add_job("torrent-file:" + str(path), owner=g.owner, device=g.device_label))
    raw = "" if body or request.form else request.get_data(as_text=True)
    text = request.form.get("text") or body.get("text", "") or raw
    device = str(body.get("device", "")).strip()[:60]
    if raw and not device:
        # Android's HTTP Shortcuts pastes shared text into a JSON template without escaping it, so a title
        # with quotes breaks the JSON; still take the links and the device name out of the raw body
        m = re.search(r'"device"\s*:\s*"([^"]{1,60})"', raw)
        device = m.group(1) if m else ""
    source = f"shortcut:{device}" if device else "web"
    try:  # 追更 page: follow with a filter (which videos to cache)
        flt = request.form.get("filter") or body.get("filter")
        flt = channels.clean_filter(json.loads(flt) if isinstance(flt, str) else flt) if flt else None
    except ValueError as e:
        return jsonify(error=str(e)), 400
    hows, subs, shelf, many = [], [], [], []
    blocked, collection_errors = [], []
    collection_receipts = []
    collection_count = 0
    urls = find_urls(text) if isinstance(text, str) else []
    for u in urls:
        if (bad := internal_link(u)):
            blocked.append(bad)
            continue
        if not flt:
            try:
                collection = bili_collection_download(u)
            except ValueError as exc:
                collection_errors.append(str(exc))
                continue
            except requests.RequestException:
                collection_errors.append("暂时无法获取 B 站合集，请稍后重试")
                continue
            if collection is not None:
                collection_count += len(collection.links)
                results, receipt = collection.submit(source=source, owner=g.owner, device=g.device_label)
                collection_receipts.append(receipt)
                if receipt['remaining']:
                    collection_errors.append(collection_receipt_text(receipt))
                for jid, how in results:
                    ids.append(jid)
                    hows.append(how)
                continue
        if channels.channel_of(u):  # an uploader's page: follow it instead of downloading the page
            sid, how = channels.add_sub(u, g.owner, g.device_label, flt)
            subs.append({"id": sid, "how": how})
            continue
        if books.is_book_url(u):  # a link to an .epub / .pdf / .txt / .mobi file: onto the shelf
            bid, how = books.add_url(g.owner, g.device_label, u)
            if how == "new":
                board.publish("book_import", f"book:{bid}", 80, force=True)
            shelf.append({"id": bid, "how": how})
            continue
        parts, count = pipeline.bili_parts(u)  # a B站 video in parts (分P): every part
        for part in parts:
            jid, how = pipeline.add_job_ex(part, source=source, owner=g.owner, device=g.device_label)
            ids.append(jid)
            hows.append(how)
        if len(parts) == 1 and (count or 0) > 1:
            many.append(count)
    if not ids and (subs or shelf):
        if g.shortcut:
            return Response("，".join(x for x in (f"开始追更 {len(subs)} 个 UP 主，新视频会自动下载" if subs else "",
                                                  f"{len(shelf)} 本电子书加到书架了" if shelf else "",
                                                  *collection_errors) if x), mimetype="text/plain")
        return jsonify(ids=[], duplicates=[], linked=[], subs=subs, books=shelf, collection_errors=collection_errors,
                       collection_receipts=collection_receipts)
    errors = collection_errors + blocked
    if errors and not ids and not subs and not shelf:
        status = 503 if collection_receipts else 400
        return (Response(errors[0], mimetype="text/plain", status=status) if g.shortcut
                else (jsonify(error=errors[0], collection_receipts=collection_receipts), status))
    if not ids and g.shortcut and text.strip():
        # the iOS / Android shortcut shared plain text (no link): keep it as a 随记
        now = time.time()
        q("INSERT INTO notes (owner, text, device, created, updated) VALUES (?,?,?,?,?)",
          (g.owner, text.strip()[:20000], g.device_label, now, now))
        return Response("没有链接，已经记到「随记」里", mimetype="text/plain")
    if not ids:
        if g.shortcut:
            return Response("没找到链接", mimetype="text/plain", status=400)
        return jsonify(error="No link found"), 400
    dupes = [i for i, h in zip(ids, hows) if h == "duplicate"]
    linked = [i for i, h in zip(ids, hows) if h == "linked"]
    if g.shortcut:
        # iOS shortcut / Android HTTP Shortcuts show the reply as a notification: keep it readable
        new = len(ids) - len(dupes) - len(linked)
        msg = "，".join(x for x in (f"开始追更 {len(subs)} 个 UP 主" if subs else "", f"{len(shelf)} 本电子书加到书架了" if shelf else "",
                                    f"开始下载 {new} 个" if new else "",
                                    f"{len(linked)} 个别人已经下过，直接加进来了" if linked else "",
                                    f"{len(dupes)} 个已经在拾光里了" if dupes else "",
                                    pipeline.parts_left_note(many[0]) if many else "",
                                    *(collection_receipt_text(r) for r in collection_receipts if not r['remaining']),
                                    *collection_errors) if x)
        return Response(msg, mimetype="text/plain")
    return jsonify(ids=ids, duplicates=dupes, linked=linked, subs=subs, books=shelf, many_parts=many,
                   collection_count=collection_count, collection_errors=collection_errors,
                   collection_receipts=collection_receipts)


def owner_label(o):
    o = o or ""
    return o[5:] if o.startswith("user:") else "快捷指令（未识别）" if o == "shortcut" else "匿名设备" if o else "旧任务"


# A video's category chip: its folder in the Videos library, else the library; "Other" when there's none
CATEGORY_SQL = ("CASE WHEN json_extract(analysis, '$.library') = 'Videos' "
                "THEN COALESCE(NULLIF(json_extract(analysis, '$.folder'), ''), 'Other') "
                "ELSE COALESCE(NULLIF(json_extract(analysis, '$.library'), ''), 'Other') END")


def category_counts(*, owner_only=False):
    """Aggregate visible finished videos once. Search never includes other owners."""
    scope, args = ("owner = ?", (g.owner,)) if owner_only else scope_sql()
    hidden = hidden_ids()
    if hidden:
        scope += " AND id NOT IN (SELECT value FROM json_each(?))"
        args = (*args, json.dumps(sorted(hidden)))
    rows = q(f"SELECT {CATEGORY_SQL} AS category_key, COUNT(*) AS n FROM jobs "
             f"WHERE {scope} AND status IN ('done','linked') GROUP BY 1", args)
    return {row['category_key']: row['n'] for row in rows}


_list_columns = []


def list_columns():
    """The jobs columns the list needs: all but the transcripts (job_dict drops them anyway, and reading every
    finished video's transcript was a good part of the list's time)."""
    if not _list_columns:
        _list_columns.append(", ".join(r["name"] for r in q("PRAGMA table_info(jobs)")
                                       if r["name"] not in ("transcript", "segments", "speech")))
    return _list_columns[0]


@app.get('/api/speech/<int:jid>/<int:part>')
def speech_record(jid, part):
    if not visible(jid) or jid in hidden_ids():
        return jsonify(error='not found'), 404
    row = q('SELECT speech FROM jobs WHERE id=?', (jid,), one=True)
    track = (json.loads(row['speech'] or '{}') if row else {}).get(str(part))
    if not track:
        return jsonify(error='not found'), 404
    # Rollback copies stay server-side and never enter list/detail responses.
    return jsonify(storage_owner=g.owner, speech=track['body'])


def card_columns():
    """Explicit first-card projection, never transfer long analysis fields to Python."""
    fields = ('id', 'url', 'source', 'status', 'stage', 'progress', 'speed', 'kind',
              'title', 'files', 'thumb', 'error', 'owner', 'created', 'updated',
              'ref', 'attempts', 'retry_at', 'device', 'advice', 'cancel', 'key', 'backfill')
    analysis = ('library', 'folder', 'title', 'creator', 'published', 'show', 'season',
                'episode', 'episode_title', 'tags', 'language', 'duration', 'year',
                'needs_transcript', 'needs_classification')
    return ', '.join(fields) + ', json_object(' + ', '.join(
        "'" + key + "', json_extract(analysis, '$." + key + "')" for key in analysis) + ') analysis'



@app.get("/api/jobs")
@read_connection.library_reader
@read_connection.media_batch
def jobs(*, metadata_override=False):
    from . import library_search
    metadata_only = metadata_override or request.args.get('metadata') == '1'
    compact = request.args.get('compact') == '1'
    stream_boot = job_stream.bootstrap() if compact and not metadata_only else None
    deferred = (compact and not metadata_only and request.args.get('defer_metadata') == '1'
                and not request.args.get('q') and not request.args.get('mode'))
    visual = request.args.get("visual") == "1"
    search_mode = request.args.get('mode')
    if search_mode is not None and search_mode not in ('exact', 'wildcard', 'regex', 'ai'):
        return jsonify(error='搜索模式无效'), 400
    term = request.args.get("q", "") if search_mode else request.args.get("q", "").strip()
    if search_mode == 'exact' and len(term) > 256:
        return jsonify(error='搜索词最多 256 字符'), 400
    if search_mode == 'wildcard' and len(term) > 256:
        return jsonify(error='搜索词最多 256 字符'), 400
    if request.headers.get('X-Privacy-Token') and not privacy_token():
        return jsonify(error='隐私权限已失效，请重新解锁'), 403
    search_reveal = revealed()
    search_access = library_search.access_stamp(g.owner)
    permission_owner = '*' if g.admin else g.owner
    permission_row = q('SELECT revision FROM browse_access WHERE owner=?',(permission_owner,),one=True)
    permission_revision = permission_row['revision'] if permission_row else 0
    search_page = {}
    if not search_mode:
        term = kv_get("tag_aliases", {}).get(term, term)  # a merged-away tag searches for its canonical form
    wanted_tags = tag_query(term) if search_mode in (None, 'exact') else []  # "#标签": only by tags
    # Sort before the finished-item page is cut off. The page repeats this for
    # its mixed cards (unfinished and resume items).
    sort = request.args.get("sort", "added")
    order = {
        "published": "json_extract(analysis, '$.published') DESC, id DESC",
        "added": "created DESC, id DESC",
        "title": "COALESCE(json_extract(analysis, '$.title'), title, '') COLLATE NOCASE, id DESC",
        "author": "(COALESCE(json_extract(analysis, '$.creator'), '') = ''), "
                  "COALESCE(json_extract(analysis, '$.creator'), '') COLLATE NOCASE, "
                  "COALESCE(json_extract(analysis, '$.title'), title, '') COLLATE NOCASE, id DESC",
    }.get(sort, "created DESC, id DESC")
    scope, scope_args = ("owner = ?", (g.owner,)) if search_mode else scope_sql()
    # Apply privacy before pagination and all search/model branches, so neither
    # candidate text nor counts can expose inherited restricted-source videos.
    hidden = hidden_ids()
    mode_hidden = hidden.copy()
    if hidden:
        scope += ' AND id NOT IN (SELECT value FROM json_each(?))'
        scope_args = (*scope_args, json.dumps(sorted(hidden)))
    if request.args.get('only') == '1' and request.args.get('ids'):
        ids = [int(x) for x in request.args['ids'].split(',') if x.isdigit()][:500]
        scope += " AND id IN (" + ','.join('?' for _ in ids) + ")" if ids else " AND 0"
        scope_args = (*scope_args, *ids)
    scope += " AND status != 'cancelled'"  # cancelled jobs are hidden
    if metadata_only:
        scope += ' AND 0'  # account/navigation for workspaces that do not display video cards
    sub = request.args.get("sub", "")
    # every unfinished job (queued / downloading / failed) is always sent; finished ones a page at a time
    limit = int(request.args["limit"]) if request.args.get("limit", "").isdigit() else 100
    browse_limit = min(100,max(1,limit))
    if sub.isdigit():  # one followed uploader's videos
        scope, scope_args, limit = scope + " AND source = ?", (*scope_args, f"sub:{sub}"), limit if search_mode else max(limit, 1000)
    cat = request.args.get("cat", "")
    if cat:  # a category chip: every video in it (a small category can be spread over many pages of the newest)
        scope += f" AND {CATEGORY_SQL} = ?"  # the same key category_counts counts by ("Other" includes unsorted ones)
        scope_args, limit = (*scope_args, cat), limit if search_mode else max(limit, 2000)
    if request.args.get('state') == 'device':
        # Apply the complete device group before pagination, including on a blank search.
        devices = list(dict.fromkeys(request.args.getlist('device')))
        if not devices or len(devices) > 100 or any(not d or len(d) > 200 for d in devices):
            return jsonify(error='设备筛选无效'), 400
        library_search.register(read_connection.connection())
        scope += ' AND owner=? AND library_phone(device,source) IN (SELECT value FROM json_each(?))'
        scope_args = (*scope_args, g.owner, json.dumps(devices))
    search_offset = 0
    if search_mode:
        value = request.args.get('offset', '0')
        state = request.args.get('state', '')
        if not value.isascii() or not value.isdecimal() or int(value) > 1_000_000 or state not in ('', 'all', 'active', 'failed', 'device'):
            return jsonify(error='搜索分页或状态无效'), 400
        search_offset = int(value)
        if state == 'all':
            scope += " AND NOT(status='queued' AND COALESCE(source,'') LIKE 'sub:%')"
        elif state == 'active':
            scope += " AND (status IN ('queued','downloading','processing','linked') OR (status='failed' AND retry_at IS NOT NULL))"
        elif state == 'failed':
            scope += " AND status='failed' AND retry_at IS NULL"
    more = False
    browse_page = None
    parsed = None
    search_interpretation, search_notice = None, None
    grouped = request.args.get("grouped") == "1" and not term and not search_mode
    subscriptions = {f"sub:{r['id']}": dict(r) for r in q("SELECT id, platform, name FROM subs WHERE owner=? OR ?",
                                                        (g.owner, int(g.admin)))} if grouped else {}
    # A sentence ("上个月小王讲伊朗、画面里有地图的片段"): an AI reads it into keywords, what's on screen, an
    # uploader and dates (the page asks for this once typing pauses; `exact` searches the words as typed)
    if term and not search_mode and not wanted_tags and request.args.get("nl") == "1" and LLM_API_KEY and len(term) >= 6:
        try:
            ups = sub_names()
            parsed = llm.parse_query(term, ups, time.strftime("%Y-%m-%d"))
        except Exception:
            traceback.print_exc()
        if parsed and not (parsed["keywords"] or parsed["visual"]) and not (parsed["uploader"] or parsed["since"]):
            parsed = None
    if term and search_mode in ('exact', 'wildcard') and not wanted_tags and not visual:
        limit = max(1, min(limit, 500))
        try:
            out, search_page, more = library_search.find(term, search_mode, scope, scope_args, order,
                                                         list_columns(), limit, search_offset)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        search_interpretation = ('精准搜索：按原文匹配，包含字幕。' if search_mode == 'exact' else
                                 '通配搜索：* 匹配任意长度，? 匹配单个字符；包含字幕。')
    elif search_mode == 'ai':
        limit = max(1, min(limit, 500))
        try:
            out, search_page, more, search_interpretation, search_notice = library_search.semantic_find(
                term, scope, scope_args, order, list_columns(), g.owner, limit, search_offset)
        except (ValueError, TypeError) as exc:
            return jsonify(error=str(exc)), 400
    elif search_mode == 'regex':
        from .crawl_search import search_items
        hidden = hidden_ids()
        rows = q(f"SELECT {list_columns()} FROM jobs WHERE {scope} ORDER BY {order}", scope_args)
        candidates = [job_dict(row) for row in rows if row['id'] not in hidden]
        records = []
        for d in candidates:
            analysis = d.get('analysis') or {}
            description = []
            for field in ('description', 'summary', 'tags', 'key_points', 'creator', 'show', 'episode_title'):
                value = analysis.get(field)
                if isinstance(value, str):
                    description.append(value)
                elif isinstance(value, list):
                    description.extend(part for part in value if isinstance(part, str))
            records.append({'id': d['id'], 'title': ' '.join(str(value) for value in
                            (d.get('title'), analysis.get('title')) if value),
                            'description': '\n'.join(description), 'url': d.get('url') or ''})
        try:
            found = search_items(records, term, search_mode, g.owner)
        except (ValueError, TypeError) as exc:
            return jsonify(error=str(exc)), 400
        search_interpretation, search_notice = found['interpretation'], found.get('notice')
        by_id = {d['id']: d for d in candidates}
        out = []
        for hit in found['items']:
            d = by_id[hit['id']]
            for field in ('score', 'match_reason'):
                if field in hit:
                    d[field] = hit[field]
            out.append(d)
        limit = max(1, min(limit, 500))
        if search_mode == 'regex':
            search_page = {'search_total': len(out), 'search_offset': search_offset, 'search_limit': limit}
            more, out = search_offset + limit < len(out), out[search_offset:search_offset + limit]
        else:
            more, out = len(out) > limit, out[:limit]
    elif wanted_tags:
        rows = q(f"SELECT * FROM jobs WHERE {scope} AND {' AND '.join(['analysis LIKE ?'] * len(wanted_tags))} ORDER BY {order}",
                 (*scope_args, *(f"%{t}%" for t in wanted_tags)))
        out = [d for d in map(job_dict, rows) if has_tags((d["analysis"] or {}).get("tags"), wanted_tags)]
        if search_mode:
            limit = max(1, min(limit, 500))
            search_page = {'search_total': len(out), 'search_offset': search_offset, 'search_limit': limit}
            more, out = search_offset + limit < len(out), out[search_offset:search_offset + limit]
    elif parsed:
        out = search.smart_search(parsed, scope, scope_args, g.owner)
    elif term:
        # Searches titles, links, summaries, key points, tags, file paths and transcripts
        literal = term.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') if search_mode == 'exact' else term
        like = f"%{literal}%"
        escape = " ESCAPE '\\'" if search_mode == 'exact' else ''
        rows = q(f"SELECT * FROM jobs WHERE {scope} AND (title LIKE ?{escape} OR url LIKE ?{escape} OR analysis LIKE ?{escape} OR files LIKE ?{escape} "
                 f"OR transcript LIKE ?{escape}) ORDER BY {order} LIMIT ?", (*scope_args, *(like,) * 5, max(limit, 200)))
        # The idle-time index belongs to the job that downloaded the files; entries linked to it share it
        by_source = {}
        for r in q(f"SELECT id, ref FROM jobs WHERE {scope} AND status IN ('done', 'linked')", scope_args):
            by_source.setdefault(r["ref"] or r["id"], []).append(r["id"])
        said = {}  # lines said in the video (subtitles) or written on its cover
        # Use seg_ref to search only this view's source jobs, including shared downloads.
        segments = q("SELECT ref, part, t, src, text FROM seg WHERE kind='job' AND ref IN "
                     f"(SELECT COALESCE(ref, id) FROM jobs WHERE {scope} AND status IN ('done', 'linked')) "
                     f"AND text LIKE ?{escape} ORDER BY ref, part, t", (*scope_args, like)) if by_source else []
        for r in segments:
            for jid in by_source.get(r["ref"], []):
                said.setdefault(jid, []).append({"part": r["part"], "t": r["t"], "src": r["src"],
                                                 "text": search.snippet(r["text"], term, 10, 40).strip("…") if len(r["text"]) > 50 else r["text"]})
        looks = {}  # covers and frames that look like it
        for source, found in (search.visual_hits(term, "job", set(by_source)) if visual else {}).items():
            for jid in by_source[source]:
                looks[jid] = found
        known = {r["id"] for r in rows}
        extra = [i for i in dict.fromkeys([*said, *looks]) if i not in known]
        if extra:
            rows += q(f"SELECT * FROM jobs WHERE id IN ({','.join('?' * len(extra))})", extra)
        out, only_looks = [], []
        for r in rows:
            d = job_dict(r)
            hits = said.get(r["id"], [])[:30]
            if not hits and d["status"] == "done" and term.lower() in (r["transcript"] or "").lower():
                hits = [{**h, "src": "字幕"} for h in search.subtitle_hits(d, r, term)]  # not indexed yet
            seen = [{"part": p, "t": t, "src": "画面" if t is not None else "封面", "text": f"看起来像「{term}」"}
                    for _, p, t, _ in looks.get(r["id"], [])[:5]]
            if term.lower() not in search.titleish(d).lower():
                # say where it was found when it isn't in the title, so the result doesn't look random
                if hits:
                    d["match_where"], d["match"] = hits[0]["src"], hits[0]["text"]
                else:
                    d["match_where"], d["match"] = next(((k, search.snippet(t, term)) for k, t in search.match_fields(d, r)
                                                         if term.lower() in t.lower()), ("", ""))
                if not d["match"] and seen:
                    d["match_where"], d["match"] = seen[0]["src"], seen[0]["text"]
                    if seen[0]["t"] is not None:
                        d["frame"] = {"part": seen[0]["part"], "t": seen[0]["t"]}  # show that moment as the cover
            d["hits"] = hits + seen
            # matched only by how it looks: after the text matches, most alike first
            (only_looks if d.get("match_where") in ("画面", "封面") and not hits else out).append(d)
        # at most a dozen: further down the list the likeness gets thin
        out += sorted(only_looks, key=lambda d: -looks[d["id"]][0][0])[:12]
    else:
        unfinished = "status IN ('queued', 'downloading', 'processing', 'linked', 'failed')"
        cols = card_columns() if deferred else list_columns()
        active_order = " ORDER BY CASE WHEN status IN ('downloading','processing') THEN 0 WHEN status='failed' AND retry_at IS NOT NULL THEN 1 WHEN status='queued' THEN 2 ELSE 3 END,id DESC LIMIT 200" if deferred else ''
        rows = q(f"SELECT {cols} FROM jobs WHERE {scope} AND {unfinished}"+active_order, scope_args)
        if grouped:
            if deferred and request.args.get('browse') == '1' and request.args.get('state') != 'device':
                if request.args.get('ids') or request.args.get('only') == '1':
                    return jsonify(error='分页请求不支持指定视频'),400
                from . import browse_index
                try:
                    browse_page = browse_index.page(owner=g.owner, admin=g.admin, hidden=mode_hidden,
                        reveal=search_reveal, access=search_access, sort=sort, cursor=request.args.get('cursor',''),
                        limit=browse_limit, category=cat, source=f'sub:{sub}' if sub.isdigit() else '')
                except browse_index.CursorError as error:
                    return jsonify(error=str(error),refresh_required=True), error.status
            if browse_page is not None:
                ids = [item['job_id'] for item in browse_page['items']]
                more = browse_page['more']
            else:
                # Read only the naming fields for pagination, not every video's full analysis and media info.
                candidates = q("SELECT id, source, title, json_object('library', json_extract(analysis, '$.library'), "
                               "'show', json_extract(analysis, '$.show'), 'title', json_extract(analysis, '$.title')) analysis "
                               f"FROM jobs WHERE {scope} AND NOT {unfinished} ORDER BY {order}", scope_args)
                hidden = hidden_ids()
                candidates = [{**dict(r), "analysis": json.loads(r["analysis"])} for r in candidates if r["id"] not in hidden]
                from . import native_series
                native_series.attach(candidates)
                ids, more = page_ids(candidates, max(1, limit), subscriptions)
            finished = q(f"SELECT {cols} FROM jobs WHERE {scope} AND id IN ({','.join('?' * len(ids))})",
                         (*scope_args, *ids)) if ids else []
        else:
            finished = q(f"SELECT {cols} FROM jobs WHERE {scope} AND NOT {unfinished} ORDER BY {order} LIMIT ?",
                         (*scope_args, limit + 1))
            more = len(finished) > limit
            finished = finished[:limit]
        if request.args.get("ids"):  # particular videos (opened from a digest, a note...), wherever they are
            wanted = [int(x) for x in request.args["ids"].split(",") if x.isdigit()][:50]
            finished += q(f"SELECT {cols} FROM jobs WHERE {scope} AND id IN ({','.join('?' * len(wanted))})", (*scope_args, *wanted)) if wanted else []
            finished = list({r["id"]: r for r in finished}.values())
        shown = {r["id"] for r in rows + finished}
        # videos you're in the middle of are always there, also when they're further back than the first page
        resume = [r["job_id"] for r in q("SELECT job_id FROM watch WHERE owner=? AND done=0 AND pos >= 5 AND resume_dismissal IS NULL "
                                         "ORDER BY updated DESC LIMIT 12", (g.owner,)) if r["job_id"] not in shown]
        extra = q(f"SELECT {cols} FROM jobs WHERE {scope} AND id IN ({','.join('?' * len(resume))})", (*scope_args, *resume)) if resume else []
        out = [job_dict(r) for r in sorted(rows + finished + extra, key=lambda r: r["id"], reverse=True)]
        if grouped:
            for d in out:
                d["series"] = series_name(d, subscriptions)
                # Continue-watching videos outside this page belong in that strip, not as partial series.
                if d["id"] not in shown:
                    d["resume_only"] = True
    from . import native_series
    native_series.attach(out)
    if browse_page is not None:
        summaries = {item['job_id']:item for item in browse_page['items']}
        for item in out:
            summary = summaries.get(item['id'])
            item['page_item'] = summary is not None
            if summary and summary['series'] and summary['unit_count'] > 1:
                item['series_summary'] = {'key':summary['unit_key'],'name':summary['series'],
                                          'count':summary['unit_count'],'revision':browse_page['revision']}
    if browse_page is not None:
        positions = {item['job_id']:i for i,item in enumerate(browse_page['items'])}
        out.sort(key=lambda item: (1,positions[item['id']]) if item['id'] in positions else
                 (2,-item['id']) if item.get('resume_only') else (0,-item['id']))
    # Unlocking switches to the private library rather than mixing private and public cards.
    prefs, show_hidden = privacy_get(g.owner), revealed()
    actual_private = privacy_job_ids()
    kept = []
    for d in out:
        private = d['id'] in actual_private
        if private != show_hidden or show_hidden and d.get('owner') != g.owner:
            continue
        if private:
            d["hidden"] = True
        kept.append(d)
    out = kept
    watch_ids = [d["id"] for d in out]
    watched = {r["job_id"]: r for r in q(
        "SELECT * FROM watch WHERE owner=? AND job_id IN (SELECT value FROM json_each(?))",
        (g.owner, json.dumps(watch_ids)))} if watch_ids else {}
    linked_refs = {d["ref"] for d in out if d["status"] == "linked" and d.get("ref")}
    linked_sources = {r["id"]: r for r in q(
        "SELECT id, status, stage, progress, speed, title, thumb, files FROM jobs "
        f"WHERE id IN ({','.join('?' * len(linked_refs))})", tuple(linked_refs))} if linked_refs else {}
    for d in out:
        if d['status']=='linked' and d.get('ref') and d['ref'] in linked_sources:
            src=linked_sources[d['ref']]
            d.update(status=src['status'] if src['status'] in ('queued','downloading','processing','done') else 'queued',
                     stage=src['stage'],progress=src['progress'],speed=src['speed'],title=d['title'] or src['title'])
            if src['status']=='done':d['files']=json.loads(src['files'] or '[]')
    cards = library.card_media(out) if compact else {}
    for d in out:
        w = watched.get(d["id"])
        if w:
            d["watch"] = {"part": w["part"], "pos": w["pos"], "dur": w["dur"], "done": bool(w["done"]), "at": w["updated"]}
            if w["resume_dismissal"]:
                d["watch"]["resume_dismissal"] = w["resume_dismissal"]
        owner = d.pop("owner", None)
        d["privacy_editable"] = owner == g.owner
        d["manual_hidden"] = owner == g.owner and d["id"] in prefs["ids"]
        d["media"] = cards.get(d['id'], []) if compact else library.media_info(d) if d["status"] == "done" else []
        d["missing"] = d["status"] == "done" and not d["media"] and any(
            Path(f).suffix.lower() in VIDEO_EXT | AUDIO_EXT for f in d["files"])
        if g.admin:
            d["owner_label"] = owner_label(owner)
    if compact:
        for d in out:
            for key in ('files', 'dir', 'info', 'error_detail'):
                d.pop(key, None)
            d['analysis'] = {k: v for k, v in (d.get('analysis') or {}).items()
                             if k not in ('summary', 'key_points', 'chapters', 'usage', 'raw', 'transcript')}
            d['compact'] = True
    # A player opening one authorized item does not consume library-wide metadata.
    # Keep the same final, live authorization checks as the regular response.
    detail_only = (request.args.get('detail') == '1' and request.args.get('only') == '1'
                   and request.args.get('ids', '').isascii() and request.args.get('ids', '').isdigit()
                   and not term and not metadata_only and not compact)
    if detail_only:
        response = jsonify(jobs=out, storage_owner=g.owner)
    else:
        usage = None if deferred else storage.usage(MEDIA)
        listed_subs, listed_cats = ([], {}) if deferred else (subs_list(), category_counts(owner_only=bool(search_mode)))
        if search_mode and g.admin:
            owned_subs = {r['id'] for r in q('SELECT id FROM subs WHERE owner=?', (g.owner,))}
            listed_subs = [sub for sub in listed_subs if sub['id'] in owned_subs]
        response = jsonify(jobs=out, job_stream=stream_boot, task_counts=stream_boot['task_counts'] if stream_boot else None, disk={"free": usage.free if usage else None, "total": usage.total if usage else None}, metadata_pending=deferred,
                       storage_owner=g.owner, secure_url=PUBLIC_URL if PUBLIC_URL.startswith("https://") else None,
                       features={"live_archive_only": core.LIVE_ARCHIVE_ONLY, "content_search": bool(g.user and content_search.enabled() and not revealed()), "files": bool(g.user and file_browser.available(g.owner) and not revealed()), "ai": bool(LLM_API_KEY), "telegram": bool(TG_TOKEN), "note_sources": True, "note_idempotency": True}, admin=g.admin, user=g.user,
                       privacy={"revealed": show_hidden}, external=g.external,  # no hidden counts on purpose
                       subs=listed_subs, sub_interval=channels.SUB_INTERVAL,
                       bili_cookie=channels.bili_cookie_state() if g.admin and not deferred else None, more=more, next_cursor=browse_page['cursor'] if browse_page else None,
                       pagination_mode='cursor' if browse_page is not None else 'legacy',
                       library_version=browse_page['revision'] if browse_page else None,
                       page_scope=browse_page['scope'] if browse_page else None,
                       notes=0 if show_hidden else q("SELECT COUNT(*) n FROM notes WHERE owner=?", (g.owner,), one=True)["n"],
                       books=0 if show_hidden else q("SELECT COUNT(*) n FROM books WHERE owner=?", (g.owner,), one=True)["n"],
                       # ... and books: by title / author and by what's written in them
                       book_hits=book_hits(term) if not show_hidden and term and not search_mode and not parsed and not wanted_tags else [],
                       reading=reading_now() if not deferred and not show_hidden and not term else [],
                       # a search also shows matching 随记 among the videos
                       note_hits=[] if search_mode or show_hidden else [notes.note_dict(r, [], []) for r in q("SELECT * FROM notes WHERE owner=? ORDER BY created DESC, id DESC",
                                                                        (g.owner,)) if has_tags(json.loads(r["tags"] or "[]"), wanted_tags)][:50]
                       if wanted_tags else
                       [notes.note_dict(r, m, seen) for r, m, seen in
                        search.notes_search(" ".join(parsed["keywords"]) if parsed and parsed["keywords"] else term, visual=visual)[:50]]
                       if term else [],
                       understood=search.understood(parsed) if parsed else None,
                       parsed=parsed, search_interpretation=search_interpretation, notice=search_notice,
                       partial=bool(parsed and out and out[0].get("partial")), cats=listed_cats, **search_page)
    snapshot_updated = False
    with read_connection.authorization_reader():
        if browse_page is not None:
            from . import browse_index
            latest = browse_index.state()
            snapshot_updated = not latest['ready'] or latest['revision'] != browse_page['revision']
        if g.user:
            current_user = q('SELECT admin FROM users WHERE name=?', (g.user,), one=True)
            current_device = q('SELECT user FROM devices WHERE id=?', (g.device,), one=True)
            if (not current_user or not current_device or current_device['user'] != g.user
                    or bool(current_user['admin']) != g.admin):
                return jsonify(error='账号权限已变化，请重新登录'), 403
        permission_row = q('SELECT revision FROM browse_access WHERE owner=?',(permission_owner,),one=True)
        if (permission_row['revision'] if permission_row else 0) != permission_revision:
            return jsonify(error='访问范围已变化，请刷新'),403
        if (revealed() != search_reveal or request.headers.get('X-Privacy-Token') and not privacy_token()):
            return jsonify(error='隐私权限已变化，请刷新'), 403
        for key in ('hidden_ids', 'privacy_job_ids', 'source_hidden_ids', 'tag_aliases'):
            g.pop(key, None)
        if (hidden_ids() != mode_hidden or library_search.access_stamp(g.owner) != search_access or
                revealed() != search_reveal or request.headers.get('X-Privacy-Token') and not privacy_token()):
            return jsonify(error='隐藏内容设置已变化，请刷新'), 403
    if snapshot_updated:
        # The first page is one real SQLite snapshot, not an appended mixture.
        # New admissions can change layout while it is read. Keep authorized
        # first content usable, explicitly mark it stale and disable its cursor.
        if request.args.get('cursor') or read_connection.connection() is None:
            return jsonify(error='片库已更新，请重新加载',refresh_required=True),409
        data = response.get_json()
        data.update(library_updated=True,next_cursor=None,more=False)
        response = jsonify(data)
    response.headers['Cache-Control'] = 'no-store'
    return response


def tag_query(term):
    """"#猫" or "#猫 #狗" (also ＃): the tags to search by, and nothing else; [] for an ordinary search."""
    if not term.startswith(("#", "＃")):
        return []
    aliases = kv_get("tag_aliases", {})
    return [aliases.get(t, t).lower() for t in re.findall(r"[#＃]([^\s#＃]+)", term)]


def has_tags(tags, wanted):
    """Every wanted tag is (part of) one of these tags: #成人 finds 成人视频, case doesn't matter."""
    tags = [str(t).lower() for t in tags or []]
    return bool(wanted) and all(any(w in t for t in tags) for w in wanted)


def reading_now():
    """继续阅读: the books you're in the middle of, last read first."""
    reads = q("SELECT * FROM book_read WHERE owner=? AND done=0 AND pct > 0 ORDER BY updated DESC LIMIT 8", (g.owner,))
    rows = {r["id"]: r for r in q(f"SELECT * FROM books WHERE owner=? AND id IN ({','.join('?' * len(reads))})",
                                  (g.owner, *[r["book"] for r in reads]))} if reads else {}
    return [books.book_dict(rows[r["book"]], r) for r in reads if r["book"] in rows]


def book_hits(term):
    found = books.search(g.owner, term, limit=60)
    if not found:
        return []
    reads = {r["book"]: r for r in q("SELECT * FROM book_read WHERE owner=?", (g.owner,))}
    out = []
    for r in q(f"SELECT * FROM books WHERE id IN ({','.join('?' * len(found))})", list(found)):
        d = books.book_dict(r, reads.get(r["id"]))
        d["hits"] = found[r["id"]][:5]
        out.append(d)
    return sorted(out, key=lambda d: -d["updated"])[:20]


def subs_list():
    """Followed uploaders visible here, with how many of their videos are downloaded / waiting."""
    where, args = ("1", ()) if g.admin else ("owner = ?", (g.owner,))
    job_scope, job_args = scope_sql()
    excluded = hidden_ids()
    if excluded:
        job_scope += ' AND id NOT IN (SELECT value FROM json_each(?))'
        job_args = (*job_args, json.dumps(sorted(excluded)))
    counts = {}
    for r in q(f"SELECT source, status, COUNT(*) n FROM jobs WHERE {job_scope} AND source LIKE 'sub:%' GROUP BY source, status", job_args):
        c = counts.setdefault(r["source"], {})
        c[r["status"]] = c.get(r["status"], 0) + r["n"]
    out, hide = [], hidden_subs()
    for r in q(f"SELECT * FROM subs WHERE {where} ORDER BY id DESC", args):
        if r["id"] in hide:
            continue
        c = counts.get(f"sub:{r['id']}", {})
        out.append({"id": r["id"], "platform": r["platform"], "name": r["name"], "url": r["url"],
                    "avatar": bool(r["avatar"]), "total": r["total"], "backfill": r["backfill"],
                    # `everything` stays set after a failed full backfill so it
                    # can resume later. It does not mean a request is still in
                    # flight; treating it as one hid the useful error message.
                    "checked": r["checked"], "error": r["error"], "pending": not r["paused"] and r["checked"] is None, "paused": bool(r["paused"]),
                    "filter": json.loads(r["filter"]) if r["filter"] else None,
                    "done": c.get("done", 0), "active": sum(c.get(k, 0) for k in ("queued", "downloading", "processing", "linked")),
                    "failed": c.get("failed", 0), "next": None if r["paused"] else (r["checked"] or time.time()) + (channels.SUB_RETRY if r["error"] else channels.SUB_INTERVAL),
                    **({"owner_label": owner_label(r["owner"])} if g.admin else {})})
    return out


@app.get('/api/library/series/<int:jid>')
@read_connection.library_reader
def library_series_page(jid):
    """Paged library cards, with the same visibility scope as the library itself."""
    from . import browse_index, library_search, native_series
    if request.headers.get('X-Privacy-Token') and not privacy_token():
        return jsonify(error='隐私权限已失效'),403
    hidden, access, reveal = hidden_ids(), library_search.access_stamp(g.owner), revealed()
    try:
        limit = request.args.get('limit','30')
        if not limit.isascii() or not limit.isdecimal():
            raise browse_index.CursorError('分页参数无效',400)
        page = browse_index.page(owner=g.owner,admin=g.admin,hidden=hidden,reveal=reveal,access=access,
                                 members_of=jid,limit=int(limit),sort=request.args.get('sort','added'),
                                 cursor=request.args.get('cursor',''))
        if page is None:
            return jsonify(error='片库正在更新，请稍后重试'),503
    except browse_index.CursorError as error:
        return jsonify(error=str(error)),error.status
    ids = [item['job_id'] for item in page['items']]
    rows = q('SELECT '+card_columns()+' FROM jobs WHERE id IN (SELECT value FROM json_each(?))',(json.dumps(ids),)) if ids else []
    by_id = {row['id']:job_dict(row) for row in rows}
    cards = [by_id[jid] for jid in ids if jid in by_id]
    native_series.attach(cards)
    media = library.card_media(cards)
    watches = {row['job_id']:dict(row) for row in q('SELECT * FROM watch WHERE owner=? AND job_id IN (SELECT value FROM json_each(?))',
                                                  (g.owner,json.dumps(ids)))} if ids else {}
    for card in cards:
        card['media'] = media.get(card['id'],[])
        card['watch'] = watches.get(card['id'])
        card['compact'] = True
        card['privacy_editable'] = card.pop('owner',None) == g.owner
        card.pop('files',None)
    with read_connection.live():
        if g.user:
            user = q('SELECT admin FROM users WHERE name=?',(g.user,),one=True)
            device = q('SELECT user FROM devices WHERE id=?',(g.device,),one=True)
            if not user or not device or device['user'] != g.user or bool(user['admin']) != g.admin:
                return jsonify(error='账号权限已变化，请重新登录'),403
        for name in ('hidden_ids','privacy_job_ids','source_hidden_ids','tag_aliases'):
            g.pop(name,None)
        if hidden_ids() != hidden or library_search.access_stamp(g.owner) != access or revealed() != reveal:
            return jsonify(error='访问范围已变化，请重新加载'),403
        if request.headers.get('X-Privacy-Token') and not privacy_token():
            return jsonify(error='隐私权限已失效'),403
        latest = browse_index.state()
        if not latest['ready'] or latest['revision'] != page['revision']:
            return jsonify(error='片库已更新，请重新加载'),409
    return jsonify(items=cards,total=page['total'],more=page['more'],next_cursor=page['cursor'],
                   storage_owner=g.owner,page_scope=page['scope'],library_version=page['revision']),200,{'Cache-Control':'no-store'}


@app.get('/api/library/metadata')
def library_metadata():
    """Existing scoped account/library statistics, fetched after the first cards."""
    if request.args:
        return jsonify(error='统计接口不接受搜索参数'), 400
    return jobs(metadata_override=True)


@app.post("/api/bilibili/cookies")
def upload_bilibili_cookies():
    """Install a Netscape cookies.txt exported from the administrator's B站 browser."""
    if not g.admin:
        return jsonify(error="只有管理员能更新 B站登录状态"), 403
    upload = request.files.get("cookies")
    if not upload or not upload.filename:
        return jsonify(error="请选择导出的 cookies.txt"), 400
    raw = upload.read((1 << 20) + 1)
    if len(raw) > 1 << 20:
        return jsonify(error="cookies.txt 太大了"), 400
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return jsonify(error="cookies.txt 必须是 UTF-8 文本"), 400
    tmp_name = None
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=STATE, prefix="cookies-", delete=False) as tmp:
            tmp.write(text)
            tmp_name = tmp.name
        jar = http.cookiejar.MozillaCookieJar(tmp_name)
        jar.load(ignore_discard=True, ignore_expires=True)
        if not channels.BILI_LOGIN_COOKIES <= channels.bili_cookie_names(jar):
            return jsonify(error="这不是完整的 B站登录 Cookie；请重新导出包含 SESSDATA、bili_jct 和 DedeUserID 的 cookies.txt"), 400
        channels.save_bili_cookies(jar)
    except (OSError, http.cookiejar.LoadError, ValueError):
        return jsonify(error="cookies.txt 格式不对，请用 Netscape 格式重新导出"), 400
    finally:
        if tmp_name:
            Path(tmp_name).unlink(missing_ok=True)
    # A fresh session is made for every listing; clear failures so the worker
    # picks all B站 subscriptions up on its next pass.
    q("UPDATE subs SET checked=NULL, error='' WHERE platform='bilibili'")
    return jsonify(ok=True)


def bili_login_required():
    if not g.admin:
        return jsonify(error="只有管理员能更新 B站登录状态"), 403


@app.post("/api/bilibili/login/qr")
def bilibili_login_qr():
    if denied := bili_login_required():
        return denied
    BILI_QR_LOGINS.clear()  # only the current administrator login needs to exist
    try:
        import qrcode
        client = requests.Session()
        client.headers.update({"User-Agent": UA, "Referer": "https://www.bilibili.com/"})
        body = client.get("https://passport.bilibili.com/x/passport-login/web/qrcode/generate", timeout=15).json()
        if body.get("code") != 0:
            raise RuntimeError(body.get("message") or "B站没有返回二维码")
        data = body["data"]
        image = qrcode.make(data["url"])
        png = BytesIO()
        image.save(png, format="PNG")
    except Exception as e:
        return jsonify(error=f"二维码获取失败：{e}"), 502
    lid = secrets.token_urlsafe(24)
    BILI_QR_LOGINS[lid] = {"client": client, "key": data["qrcode_key"], "expires": time.time() + BILI_QR_TTL}
    return jsonify(login=lid, qr="data:image/png;base64," + base64.b64encode(png.getvalue()).decode(), expires=BILI_QR_TTL)


@app.get("/api/bilibili/login/qr/<login>")
def bilibili_login_qr_poll(login):
    if denied := bili_login_required():
        return denied
    item = BILI_QR_LOGINS.get(login)
    if not item or item["expires"] < time.time():
        BILI_QR_LOGINS.pop(login, None)
        return jsonify(status="expired")
    try:
        body = item["client"].get("https://passport.bilibili.com/x/passport-login/web/qrcode/poll",
                                  params={"qrcode_key": item["key"]}, timeout=15).json()
        data = body.get("data") or {}
        status = data.get("code")
        if body.get("code") != 0:
            raise RuntimeError(body.get("message") or "B站没有返回登录状态")
        if status == 0:
            # B站 has used both Set-Cookie and a cross-domain URL with the
            # same cookies in its query string. Keep the latter too: requests
            # follows that redirect, so otherwise the one useful response can
            # be lost after a successful scan.
            cookies = item["client"].cookies.copy()
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(data.get("url") or "").query)
            expires = query.get("Expires", [None])[0]
            for name in channels.BILI_LOGIN_COOKIES | {"DedeUserID__ckMd5", "sid"}:
                if value := query.get(name, [None])[0]:
                    cookies.set(name, value, domain=".bilibili.com", path="/", expires=int(expires) if str(expires).isdigit() else None)
            channels.save_bili_cookies(cookies)
            BILI_QR_LOGINS.pop(login, None)
            refresh_bili_subscriptions()
            return jsonify(status="done")
        return jsonify(status={86101: "waiting", 86090: "scanned", 86038: "expired"}.get(status, "waiting"))
    except (OSError, RuntimeError, ValueError, requests.RequestException) as e:
        return jsonify(error=f"登录状态检查失败：{e}"), 502


def refresh_bili_subscriptions():
    q("UPDATE subs SET checked=NULL,error='',schedule_version=schedule_version+1 "
      "WHERE platform='bilibili' AND paused=0")


def sub_visible(sid):
    row = q("SELECT owner FROM subs WHERE id=?", (sid,), one=True)
    return bool(row) and (g.admin or row["owner"] == g.owner)


@app.post("/api/subs/<int:sid>/<action>")
def sub_action(sid, action):
    """refresh: check for new videos now · all: download every video of the uploader (that passes its filter) ·
    filter: change which videos are cached · delete: stop following
    (videos already downloaded stay; ones still waiting in the queue are dropped)"""
    from .read_connection import using
    if request.headers.get('X-Privacy-Token') and not privacy_token():
        return jsonify(error='隐私权限已失效，请重新解锁'), 403
    if not sub_visible(sid) or sid in hidden_subs():
        return jsonify(error="not found"), 404
    if action in ('pause', 'resume'):
        with board.mutation() as db, using(db):
            # Recheck after obtaining the write lock; the page's visibility may be stale.
            for key in ('hidden_ids', 'privacy_job_ids', 'source_hidden_ids', 'tag_aliases'):
                g.pop(key, None)
            if request.headers.get('X-Privacy-Token') and not privacy_token():
                return jsonify(error='隐私权限已失效，请重新解锁'), 403
            if not sub_visible(sid) or sid in hidden_subs():
                return jsonify(error="not found"), 404
            channels.set_paused(sid, action == 'pause', db=db)
        return jsonify(ok=True, paused=action == 'pause', storage_owner=g.owner)
    if action in ('refresh', 'all'):
        with board.mutation() as db, using(db):
            row = db.execute('SELECT paused FROM subs WHERE id=?', (sid,)).fetchone()
            if not row or not sub_visible(sid):
                return jsonify(error="not found"), 404
            if row['paused']:
                return jsonify(error='请先恢复订阅'), 409
            db.execute('UPDATE subs SET checked=NULL,schedule_version=schedule_version+1, '
                       'everything=CASE WHEN ? THEN 1 ELSE everything END WHERE id=?', (action == 'all', sid))
        return jsonify(ok=True)
    if action == "filter":  # {"filter": {...} | null}: which of its videos to cache from now on
        try:
            channels.set_filter(sid, channels.clean_filter((request.get_json(silent=True) or {}).get("filter") or {"op": "and", "items": []}))
        except ValueError as e:
            return jsonify(error=str(e)), 400
    elif action == "delete":
        q("DELETE FROM subs WHERE id=?", (sid,))
        for r in q("SELECT id FROM jobs WHERE source=? AND status='queued'", (f"sub:{sid}",)):
            pipeline.cancel_job(r["id"])
        (channels.AVATARS / f"{sid}.jpg").unlink(missing_ok=True)
    else:
        return jsonify(error="unknown action"), 400
    return jsonify(ok=True)


@app.get("/subavatar/<int:sid>")
def sub_avatar(sid):
    row = q("SELECT avatar FROM subs WHERE id=?", (sid,), one=True)
    if not row or not row["avatar"] or not Path(row["avatar"]).exists():
        return "", 404
    return send_file(row["avatar"], max_age=86400)


def compute_auth():
    if g.external or not board.COMPUTE_TOKEN or not hmac.compare_digest(request.headers.get("X-Compute-Token", ""), board.COMPUTE_TOKEN):
        return jsonify(error="forbidden"), 403
    return None


def _worker():
    return str((request.get_json(silent=True) or {}).get("worker") or request.args.get("worker") or "")[:40] or None


@app.route('/api/tasks/<int:tid>/compat', methods=['GET','POST'])
def compat_transfer(tid):
    if (denied := compute_auth()):
        return denied
    return compat_video.transfer(tid, _worker())


@app.route('/play/<int:jid>/<int:part>/preview', methods=['GET','POST'])
def playback_preview(jid, part):
    return video_preview.serve(jid, part)


@app.route('/play/<int:jid>/<int:part>/compat', methods=['GET','POST'])
def compat_profile(jid, part):
    return thumbnail_access.no_store(core.app.make_response(compat_video.profile(jid, part)))


@app.post("/api/tasks/publish")
def api_publish():
    if (denied := compute_auth()):
        return denied
    body = request.get_json(silent=True) or {}
    kind, target = str(body.get("kind", "")), str(body.get("target", ""))
    if not board.TASK_KINDS.get(kind, {}).get("remote"):
        return jsonify(error=f"may not publish {kind!r}"), 403
    try:
        tid = board.publish(kind, target, int(body.get("priority") or 20), by=_worker() or "remote", force=bool(body.get("force")))
    except ValueError as e:
        return jsonify(error=str(e)), 400
    return jsonify(id=tid)


@app.post("/api/tasks/claim")
def api_claim():
    """The next task this worker can do (caps), waiting up to `wait` seconds (at most 25) for one to come in."""
    if (denied := compute_auth()):
        return denied
    body = request.get_json(silent=True) or {}
    worker, caps = _worker(), [str(c) for c in body.get("caps") or []]
    if not worker:
        return jsonify(error="worker name missing"), 400
    if body.get("paused"):
        # still there, just not taking tasks for a while (a game in front): others keep leaving it its kinds,
        # until it's been paused for PREFER_WAIT
        row = q("SELECT paused, seen FROM workers WHERE name=?", (worker,), one=True)
        since = json.loads(row["paused"]).get("since") if row and row["paused"] else time.time()
        if time.time() - since < board.PREFER_WAIT_PAUSED:
            board.seen_worker(worker, caps, paused=json.dumps({"why": str(body["paused"])[:40], "since": since}))
        return jsonify(task=None)
    deadline = time.time() + min(float(body.get("wait") or 0), 25)
    while True:
        mark = bell_mark("tasks")
        task = board.claim_task(worker, caps)
        if task or time.time() >= deadline:
            return jsonify(task=task)
        bell_wait("tasks", mark, max(0.1, deadline - time.time()))


def _claim_identity(body):
    """New workers fence reports with a claim token; older workers may omit it."""
    if not isinstance(body, dict):
        raise ValueError("expected a JSON object")
    token, attempt = body.get("claim_token"), body.get("attempt")
    if token is not None and (not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token)):
        raise ValueError("invalid claim token")
    if attempt is not None and (type(attempt) is not int or attempt < 1):
        raise ValueError("invalid task attempt")
    return {"claim_token": token, "attempt": attempt}


@app.post("/api/tasks/<int:tid>/heartbeat")
def api_heartbeat(tid):
    if (denied := compute_auth()):
        return denied
    body = request.get_json(silent=True) or {}
    try:
        identity = _claim_identity(body)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(ok=board.heartbeat_task(tid, _worker(), body.get("progress"), **identity))


@app.post("/api/tasks/<int:tid>/done")
def api_done(tid):
    if (denied := compute_auth()):
        return denied
    body = request.get_json(silent=True) or {}
    try:
        identity = _claim_identity(body)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    if not board.complete_task(tid, _worker(), body.get("result") or {}, **identity):
        return jsonify(error="not your task (any more)"), 409
    return jsonify(ok=True)


@app.post("/api/tasks/<int:tid>/fail")
def api_fail(tid):
    if (denied := compute_auth()):
        return denied
    body = request.get_json(silent=True) or {}
    try:
        identity = _claim_identity(body)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(ok=board.fail_task(tid, _worker(), body.get("error", ""), retry=bool(body.get("retry", True)),
                                      trace=str(body.get("trace") or "")[-8000:], expected=bool(body.get("expected")),
                                      **identity))


@app.post("/api/tasks/ingest")
def api_ingest():
    """The Mac's drop folder (~/拾光投递): a file dropped there becomes a 随记 of `account`, with the file's date."""
    if (denied := compute_auth()):
        return denied
    request.max_content_length = NOTE_MAX_UPLOAD
    account = str(request.form.get("account", ""))
    if not q("SELECT 1 FROM users WHERE name=?", (account,), one=True):
        return jsonify(error=f"no account {account!r}"), 400
    g.owner, g.device_label = f"user:{account}", "Mac mini · 投递"
    return note_add()


@app.post("/api/tasks/ingest-book")
def api_ingest_book():
    """The Mac's drop folder: an e-book dropped there goes onto `account`'s shelf."""
    if (denied := compute_auth()):
        return denied
    request.max_content_length = BOOK_MAX_UPLOAD
    account = str(request.form.get("account", ""))
    if not q("SELECT 1 FROM users WHERE name=?", (account,), one=True):
        return jsonify(error=f"no account {account!r}"), 400
    g.owner, g.device_label = f"user:{account}", "Mac mini · 投递"
    return books_upload()


@app.post("/api/tasks/<int:tid>/release")
def api_release(tid):
    """Not a failure: the worker is wanted for something else (a game on the Mac). Back on the board, progress kept."""
    if (denied := compute_auth()):
        return denied
    body = request.get_json(silent=True) or {}
    try:
        identity = _claim_identity(body)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(ok=board.release_task(tid, _worker(), **identity))


@app.get("/api/tasks/<int:tid>/audio")
def api_task_audio(tid):
    """The task's video's first sound track as it is (no re-encoding: the Pi only unpacks it, ~60 MB an hour of
    AAC); the worker decodes it. Re-encoding here made the Pi the bottleneck: 2 minutes for 27 minutes of sound."""
    if (denied := compute_auth()):
        return denied
    row = q("SELECT * FROM tasks WHERE id=? AND worker=? AND state='running'", (tid, _worker()), one=True)
    if not row:
        return jsonify(error="not your task"), 404
    try:
        path, _ = board.task_media({"payload": json.loads(row["payload"])})
    except ValueError as e:
        return jsonify(error=str(e)), 404
    proc = subprocess.Popen(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0", "-c", "copy", "-f", "matroska", "-"],
                            stdout=subprocess.PIPE)

    def stream():
        try:
            while chunk := proc.stdout.read(1 << 16):
                yield chunk
        finally:
            proc.kill()
            proc.wait()
    return Response(stream(), mimetype="audio/x-matroska")


def my_task(tid):
    row = q("SELECT * FROM tasks WHERE id=? AND worker=? AND state='running'", (tid, _worker()), one=True)
    return board.task_dict(row) if row else None


@app.get("/api/tasks/<int:tid>/keyframes")
def api_task_keyframes(tid):
    """The task's video's keyframes as a tar of 224x224 JPEGs named by their time in seconds (~3 MB for 24 min)."""
    if (denied := compute_auth()):
        return denied
    task = my_task(tid)
    if not task:
        return jsonify(error="not your task"), 404
    import tarfile
    path, _ = board.task_media(task)
    (INCOMPLETE / "tmp").mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=INCOMPLETE / "tmp") as tmp:
        frames = library.keyframes(path, Path(tmp))
        out = tempfile.NamedTemporaryFile(dir=INCOMPLETE / "tmp", suffix=".tar", delete=False)
        with tarfile.open(fileobj=out, mode="w") as tar:
            for t, f in frames:
                tar.add(f, arcname=f"{t:.2f}.jpg")
        out.close()

    def stream():
        try:
            with open(out.name, "rb") as f:
                while chunk := f.read(1 << 16):
                    yield chunk
        finally:
            os.unlink(out.name)
    return Response(stream(), mimetype="application/x-tar")


@app.get("/api/tasks/<int:tid>/note-file")
def api_task_note_file(tid):
    """One attachment of the note a note_media task is about."""
    if (denied := compute_auth()):
        return denied
    task = my_task(tid)
    name = request.args.get("file", "")
    if not task or name not in [f["file"] for f in task["payload"].get("files", [])]:
        return jsonify(error="not your task / not its file"), 404
    return send_file(NOTES_DIR / name, conditional=True)


@app.get("/api/tasks/<int:tid>/cover")
def api_task_cover(tid):
    if (denied := compute_auth()):
        return denied
    task = my_task(tid)
    if not task:
        return jsonify(error="not your task"), 404
    return send_file(library.job_thumb(task))


@app.post('/api/tasks/<int:tid>/retry')
def retry_task(tid):
    task = q('SELECT * FROM tasks WHERE id=?', (tid,), one=True)
    if not task or not board.retry_allowed(task, g.owner, g.admin):
        return jsonify(error='任务不存在或不能在这里重试'), 404
    if task['state'] != 'failed':
        return jsonify(error='任务已在运行或已经完成，请刷新查看'), 409
    payload = json.loads(task['payload'])
    if task['kind'] == 'live_render':
        from . import live
        clip = q('SELECT * FROM live_clips WHERE id=?', (payload.get('clip'),), one=True)
        if not clip or clip['version'] != payload.get('version') or clip['state'] in ('uploading','submitted','uncertain','rejected'):
            return jsonify(error='切片已更新，请在切片卡片中重试'), 409
        try:
            live.queue_render(clip['id'])
        except ValueError as exc:
            return jsonify(error=str(exc)), 409
    else:
        board.publish(task['kind'], task['target'], max(25, task['priority']), force=True, payload=payload)
    return jsonify(ok=True)


@app.get("/api/tasks")
def api_board():
    """The board (for `task board` on the Mac and for 资源使用)."""
    if g.external and not g.user and (denied := compute_auth()):
        return denied
    return jsonify(board.board_summary())


@app.get("/api/notes")
def notes_list():
    term = request.args.get("q", "").strip()
    where, args = "owner = ?", [g.owner]
    # newest first by the note's date (which can be changed); 更早的 continues after the last one shown
    before, before_id = notes.note_time(request.args.get("before")), request.args.get("before_id", "")
    if before and before_id.isdigit():
        where, args = where + " AND (created < ? OR (created = ? AND id < ?))", args + [before, before, int(before_id)]
    if term:  # the text and what's said in voice notes and videos; forgiving (see _note_find)
        found = search.notes_search(term, visual=request.args.get("visual") == "1")
        return jsonify(notes=[notes.note_dict(r, m, seen) for r, m, seen in found[:200]], more=False)
    rows = q(f"SELECT * FROM notes WHERE {where} ORDER BY created DESC, id DESC LIMIT 51", args)
    extra = {}
    if not before:  # first page: 那年今天, and the places your notes were made
        today = time.strftime("%m-%d")
        extra["onthisday"] = [notes.note_dict(r) for r in q(
            "SELECT * FROM notes WHERE owner=? AND strftime('%m-%d', created, 'unixepoch', 'localtime')=? "
            "AND strftime('%Y', created, 'unixepoch', 'localtime') < strftime('%Y', 'now', 'localtime') "
            "ORDER BY created DESC", (g.owner, today))]
        places = {}
        for r in q("SELECT media FROM notes WHERE owner=?", (g.owner,)):
            for p in {m.get("place") for m in json.loads(r["media"]) if m.get("place")}:
                places[p] = places.get(p, 0) + 1
        extra["places"] = sorted(places.items(), key=lambda x: -x[1])[:20]
        extra["recap"] = kv_get(f"notes_recap:{g.owner}")  # last week, looked back on (Monday mornings)
    return jsonify(notes=[notes.note_dict(r, term) for r in rows[:50]], more=len(rows) > 50, **extra)


@app.post("/api/notes/submit")
def note_submit():
    """Keep retryable uploads separate so an older server cannot silently create duplicates."""
    try:
        key = notes.ordinary_note_key(request.headers.get("Idempotency-Key", ""))
    except ValueError:
        return jsonify(error="随记提交编号缺失或格式无效"), 400
    return note_add(key)


@app.post("/api/notes")
def note_add(key=None):
    text = (request.form.get("text") or "").strip()[:20000]
    files = request.files.getlist("media")
    if not text and not files:
        return jsonify(error="空的"), 400
    try:
        row, created = notes.create_note(text, files, notes.note_time(request.form.get("created")), key)
    except ValueError as error:
        return jsonify(error=str(error)), 400
    if created:
        if row["pending"]:
            board.publish("note_media", f"note:{row['id']}", 60, force=True)  # note_ai follows it
        elif LLM_API_KEY:
            board.publish("note_ai", f"note:{row['id']}", 30)
    return jsonify(note=notes.note_dict(row))


@app.post("/api/notes/<int:nid>")
def note_edit(nid):
    """Change the text and/or drop attachments (`drop`: their positions)."""
    row = notes.note_row(nid)
    if not row:
        return jsonify(error="not found"), 404
    body = request.get_json(silent=True) or {}
    media = json.loads(row["media"])
    drop = {int(i) for i in body.get("drop", []) if str(i).isdigit()}
    for i in drop:
        if i < len(media):
            for k in ("file", "poster"):
                if media[i].get(k):
                    (NOTES_DIR / media[i][k]).unlink(missing_ok=True)
            q("DELETE FROM vec WHERE kind='note' AND ref=? AND src=?", (nid, "照片:" + media[i]["file"]))
    media = [m for i, m in enumerate(media) if i not in drop]
    text = str(body.get("text", row["text"])).strip()[:20000]
    if not text and not media:
        return note_delete(nid)
    created = notes.note_time(body.get("created")) or row["created"]
    q("UPDATE notes SET text=?, media=?, created=?, updated=? WHERE id=?",
      (text, json.dumps(media, ensure_ascii=False), created, time.time(), nid))
    if text != row["text"] and LLM_API_KEY:
        board.publish("note_ai", f"note:{nid}", 30, force=True)
    return jsonify(note=notes.note_dict(notes.note_row(nid)))


@app.post("/api/notes/<int:nid>/media")
def note_add_media(nid):
    """More photos / videos / voice for a note that's already there."""
    row = notes.note_row(nid)
    if not row:
        return jsonify(error="not found"), 404
    added = notes.save_note_files(nid, request.files.getlist("media"))
    if not added:
        return jsonify(error="不是照片、视频或音频"), 400
    row = notes.note_row(nid)  # re-read: saving big files takes a while
    q("UPDATE notes SET media=?, pending=1, updated=? WHERE id=?",
      (json.dumps(json.loads(row["media"]) + added, ensure_ascii=False), time.time(), nid))
    board.publish("note_media", f"note:{nid}", 60, force=True)
    return jsonify(note=notes.note_dict(notes.note_row(nid)))


@app.post("/api/notes/<int:nid>/delete")
def note_delete(nid):
    row = notes.note_row(nid)
    if not row:
        return jsonify(error="not found"), 404
    for m in json.loads(row["media"]):
        for k in ("file", "poster"):
            if m.get(k):
                (NOTES_DIR / m[k]).unlink(missing_ok=True)
    q("DELETE FROM notes WHERE id=?", (nid,))
    q("DELETE FROM vec WHERE kind='note' AND ref=?", (nid,))
    return jsonify(ok=True)


@app.get("/notefile/<int:nid>/<int:n>")
@app.get("/notefile/<int:nid>/<int:n>/<what>")
def note_file(nid, n, what="file"):
    row = notes.note_row(nid)
    media = json.loads(row["media"]) if row else []
    if n >= len(media) or what not in ("file", "poster") or not media[n].get(what):
        return "", 404
    path = NOTES_DIR / media[n][what]
    if not path.exists():
        return "", 404
    return send_file(path, conditional=True, max_age=86400)  # Range requests: videos seek, iPhones play them


# ---------------------------------------------------------------- 书架: e-books

def book_row(bid):
    """The book if it's on this browser's / account's shelf (shelves are private, like 随记)."""
    row = q("SELECT * FROM books WHERE id=?", (bid,), one=True)
    return row if row and row["owner"] == g.owner else None


@app.get("/api/books")
def books_list():
    """The shelf; with q: books whose title / author / text has the words, and where in the text."""
    term = request.args.get("q", "").strip()
    hits = books.search(g.owner, term) if term else None
    reads = {r["book"]: r for r in q("SELECT * FROM book_read WHERE owner=?", (g.owner,))}
    out = []
    for r in q("SELECT * FROM books WHERE owner=? ORDER BY id DESC", (g.owner,)):
        if hits is not None and r["id"] not in hits:
            continue
        d = books.book_dict(r, reads.get(r["id"]))
        if hits:
            d["hits"] = hits[r["id"]]
        out.append(d)
    return jsonify(books=out)


@app.post("/api/books")
def books_upload():
    """Files (`file`, several at once) and/or a link (`url`) onto the shelf."""
    added, dupes, bad = [], [], []
    for f in request.files.getlist("file"):
        bid, how = books.add_file(g.owner, g.device_label, f)
        if how == "new":
            added.append(bid)
        elif how == "duplicate":
            dupes.append(bid)
        else:
            bad.append(f.filename)
    url = (request.form.get("url") or (request.get_json(silent=True) or {}).get("url") or "").strip()
    if url:
        if not URL_RE.fullmatch(url):
            bad.append(url)
        else:
            bid, how = books.add_url(g.owner, g.device_label, url)
            (added if how == "new" else dupes).append(bid)
    for bid in added:
        board.publish("book_import", f"book:{bid}", 80, force=True)
    if not added and not dupes:
        return jsonify(error="不是电子书（支持 EPUB、PDF、TXT、MOBI、AZW3）", bad=bad), 400
    return jsonify(ids=added, duplicates=dupes, bad=bad)


@app.get("/api/books/<int:bid>")
def book_info(bid):
    row = book_row(bid)
    if not row:
        return jsonify(error="not found"), 404
    read = q("SELECT * FROM book_read WHERE owner=? AND book=?", (g.owner, bid), one=True)
    d = books.book_dict(row, read)
    d["toc"] = json.loads(row["toc"] or "[]")
    d["marks"] = [{"id": m["id"], "pos": json.loads(m["pos"] or "null"), "pct": m["pct"], "text": m["text"], "created": m["created"]}
                  for m in q("SELECT * FROM book_marks WHERE owner=? AND book=? ORDER BY pct", (g.owner, bid))]
    return jsonify(book=d)


@app.get("/api/books/<int:bid>/pack")
def book_pack(bid):
    """Everything needed to read the book (chapters, contents; for a PDF its page sizes), gzipped once at import."""
    row = book_row(bid)
    path = BOOKS_DIR / f"{bid}.pack.json.gz"
    if not row or row["status"] != "ready" or not path.exists():
        return jsonify(error="not ready"), 404
    if "gzip" not in request.headers.get("Accept-Encoding", ""):
        return Response(gzip.decompress(path.read_bytes()), mimetype="application/json")
    resp = send_file(path, mimetype="application/json", conditional=False)
    resp.headers.update({"Content-Encoding": "gzip", "Vary": "Accept-Encoding", "Cache-Control": "no-cache"})
    return resp


@app.get("/bookres/<int:bid>")
def book_res(bid):
    """A picture inside a book (`p`: its path in the EPUB). Served so that an SVG can't run anything."""
    row = book_row(bid)
    path = request.args.get("p", "")
    zpath = books.res_zip(row) if row else None
    ctype = books.IMAGE_TYPES.get(Path(path).suffix.lower())
    if not zpath or not ctype:
        return "", 404
    try:
        with zipfile.ZipFile(zpath) as z:
            data = z.read(path)
    except KeyError:
        return "", 404
    resp = Response(data, mimetype=ctype)
    resp.headers.update({"Cache-Control": "private, max-age=2592000", "X-Content-Type-Options": "nosniff",
                         "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox"})
    return resp


@app.get("/bookcover/<int:bid>")
def book_cover(bid):
    row = book_row(bid)
    path = BOOKS_DIR / f"{bid}.jpg"
    if not row or not path.exists():
        return "", 404
    return send_file(path, max_age=86400)


@app.get("/bookfile/<int:bid>")
def book_file(bid):
    """The book's file: as it was sent (?download=1), or the PDF the reader shows (Range requests work)."""
    row = book_row(bid)
    if not row or not row["file"] or not (BOOKS_DIR / row["file"]).exists():
        return "", 404
    if request.args.get("download"):
        return send_file(BOOKS_DIR / row["file"], as_attachment=True,
                         download_name=safe_name(row["title"] or "book", 100) + Path(row["file"]).suffix)
    if row["view"] != "pdf":
        return "", 404
    return send_file(books.pdf_file(row), mimetype="application/pdf", conditional=True, max_age=0)


@app.post("/api/books/<int:bid>")
def book_edit(bid):
    """title, author, shelf ("want" / ""), done (true/false: 读完 / not), reset (forget where you are)."""
    row = book_row(bid)
    if not row:
        return jsonify(error="not found"), 404
    body = request.get_json(silent=True) or {}
    title = str(body.get("title", row["title"])).strip()[:200] or row["title"]
    author = str(body.get("author", row["author"])).strip()[:100]
    shelf = body.get("shelf", row["shelf"]) if body.get("shelf", row["shelf"]) in ("", "want") else row["shelf"]
    q("UPDATE books SET title=?, author=?, shelf=?, updated=? WHERE id=?", (title, author, shelf, time.time(), bid))
    now = time.time()
    if body.get("reset"):
        q("DELETE FROM book_read WHERE owner=? AND book=?", (g.owner, bid))
    elif "done" in body:
        done = bool(body["done"])
        q("INSERT INTO book_read (owner, book, pct, done, started, finished, updated) VALUES (?,?,?,?,?,?,?) "
          "ON CONFLICT(owner, book) DO UPDATE SET done=excluded.done, finished=excluded.finished, updated=excluded.updated",
          (g.owner, bid, 1.0 if done else 0, int(done), now, now if done else None, now))
    return jsonify(ok=True)


@app.post("/api/books/<int:bid>/delete")
def book_delete(bid):
    row = book_row(bid)
    if not row:
        return jsonify(error="not found"), 404
    books.remove(row)
    return jsonify(ok=True)


@app.post("/api/books/<int:bid>/retry")
def book_retry(bid):
    row = book_row(bid)
    if not row:
        return jsonify(error="not found"), 404
    q("UPDATE books SET status='importing', error='', updated=? WHERE id=?", (time.time(), bid))
    board.publish("book_import", f"book:{bid}", 80, force=True)
    return jsonify(ok=True)


@app.post("/api/books/<int:bid>/replace")
def book_replace(bid):
    """A newer file of the same book (a TXT novel with new chapters): read again; where you are stays."""
    row = book_row(bid)
    f = request.files.get("file")
    if not row or not f:
        return jsonify(error="not found"), 404
    err = books.replace_file(row, f)
    if err:
        return jsonify(error=err), 400
    board.publish("book_import", f"book:{bid}", 80, force=True)
    return jsonify(ok=True)


def reading_position(value):
    if value is None:
        return 'null'
    if not isinstance(value, dict) or set(value) - {'ch', 'page', 'f'}:
        raise ValueError('invalid reading position')
    out = {}
    for key in ('ch', 'page'):
        if key in value:
            n = core.number(value[key], high=1000000)
            if n != int(n):
                raise ValueError('invalid page')
            out[key] = int(n)
    if 'f' in value:
        out['f'] = core.number(value['f'], high=1)
    return json.dumps(out)


@app.post("/api/books/<int:bid>/progress")
def book_progress(bid):
    """Where reading is (pos: {ch, f} or {page, f}; pct: of the whole book) and the seconds read since the last save.
    `at`: when it was read (saves made offline come later); an older position doesn't overwrite a newer one."""
    if not book_row(bid):
        return jsonify(error="not found"), 404
    body = request.get_json(silent=True) or {}
    try:
        pct = core.number(body.get('pct'), high=1)
        at = min(core.number(body.get('at'), default=time.time()), time.time())
        secs = min(core.number(body.get('secs')), weekly.MAX_SAVE_SECONDS)
    except (TypeError, ValueError):
        return jsonify(error="bad position"), 400
    try:
        pos = reading_position(body.get("pos"))
    except (TypeError, ValueError):
        return jsonify(error="bad position"), 400
    if body.get('storage_owner') and body['storage_owner'] != g.owner:
        return jsonify(error="账号已切换，请刷新后重试"), 409
    prev = q("SELECT * FROM book_read WHERE owner=? AND book=?", (g.owner, bid), one=True)
    weekly.record(g.owner, "book", bid, secs, prev["pct"] if prev else 0, pct)
    if prev and prev["updated"] and at < prev["updated"]:  # a newer position came from another device meanwhile
        q("UPDATE book_read SET seconds=seconds+? WHERE owner=? AND book=?", (secs, g.owner, bid))
        return jsonify(ok=True, stale=True)
    done = bool(prev and prev["done"]) or pct >= 0.99
    finished = (prev["finished"] if prev and prev["finished"] else time.time()) if done else None
    q("INSERT INTO book_read (owner, book, pos, pct, done, seconds, started, finished, updated) VALUES (?,?,?,?,?,?,?,?,?) "
      "ON CONFLICT(owner, book) DO UPDATE SET pos=excluded.pos, pct=excluded.pct, done=excluded.done, "
      "seconds=seconds+excluded.seconds, started=COALESCE(started, excluded.started), finished=excluded.finished, "
      "updated=excluded.updated", (g.owner, bid, pos, pct, int(done), secs, time.time(), finished, at))
    if not prev and q("SELECT shelf FROM books WHERE id=?", (bid,), one=True)["shelf"] == "want":
        q("UPDATE books SET shelf='' WHERE id=?", (bid,))  # started reading: no longer just 想读
    return jsonify(ok=True, done=done)


@app.post("/api/books/<int:bid>/marks")
def book_mark_add(bid):
    if not book_row(bid):
        return jsonify(error="not found"), 404
    body = request.get_json(silent=True) or {}
    try:
        pct = core.number(body.get('pct'), high=1)
        pos = reading_position(body.get("pos"))
    except (TypeError, ValueError):
        return jsonify(error="bad position"), 400
    q("INSERT INTO book_marks (owner, book, pos, pct, text, created) VALUES (?,?,?,?,?,?)",
      (g.owner, bid, pos, pct, str(body.get("text", ""))[:300], time.time()))
    return book_info(bid)


@app.post("/api/books/<int:bid>/marks/<int:mid>/delete")
def book_mark_delete(bid, mid):
    if not book_row(bid):
        return jsonify(error="not found"), 404
    q("DELETE FROM book_marks WHERE id=? AND owner=? AND book=?", (mid, g.owner, bid))
    return book_info(bid)


@app.get("/api/books/<int:bid>/search")
def book_search(bid):
    term = request.args.get("q", "").strip()
    if not book_row(bid) or not term:
        return jsonify(hits=[])
    return jsonify(hits=books.search_in(bid, term))


def _report_visibility():
    """Current owner permissions for cached reports, including archived activity."""
    hidden = hidden_ids()
    jobs = {row['id']: dict(row) for row in q(
        "SELECT id,title,analysis FROM jobs WHERE owner=? AND status!='cancelled'", (g.owner,))
        if row['id'] not in hidden}
    history = {row['ref'] for row in q(
        "SELECT ref FROM activity WHERE owner=? AND kind='video' UNION SELECT job_id FROM watch WHERE owner=?",
        (g.owner, g.owner))}
    # A deleted/purged video must not survive through a historical count or an
    # AI-written cached title, even when its live jobs row no longer exists.
    skip = hidden | (history - jobs.keys())
    hide = hidden_subs(skip)
    if not revealed():
        prefs = privacy_get(g.owner)
        for row in q('SELECT job_id,snapshot FROM job_trash WHERE owner=?', (g.owner,)):
            data = json.loads(row['snapshot'])
            data['id'] = row['job_id']
            data['analysis'] = json.loads(data.get('analysis') or '{}')
            # Removing an active row also clears its obsolete manual ID. The
            # archive's own privacy flag survives that cleanup and ID reuse.
            if data.get('_trash_private') is True or is_hidden(data, prefs):
                source = data.get('source') or ''
                if source.startswith('sub:') and source[4:].isdigit():
                    hide.add(int(source[4:]))
    return jobs, skip, hide


@app.get("/api/weekly")
def weekly_get():
    """每周总结: this week so far, and the weeks kept on Monday mornings."""
    start = weekly.week_start()
    _, skip, hide = _report_visibility()
    subs = {row['id'] for row in q('SELECT id FROM subs WHERE owner=?', (g.owner,))} - hide
    books = {row['id'] for row in q('SELECT id FROM books WHERE owner=?', (g.owner,))}
    past = []
    for r in q("SELECT * FROM weekly WHERE owner=? ORDER BY start DESC LIMIT 12", (g.owner,)):
        saved = json.loads(r["body"])
        t0 = time.mktime(time.strptime(r["start"], "%Y-%m-%d"))
        body = weekly.report(g.owner, t0, weekly.plus_days(t0, 7), backlog=False, skip=skip)
        if saved.get('backlog'):
            backlog = saved['backlog']
            excluded = {s['id'] for s in backlog.get('subs', []) if s['id'] not in subs}
            body['backlog'] = weekly.without_subs(backlog, excluded)
            body['backlog']['reading'] = [b for b in backlog.get('reading', []) if b['id'] in books]
        past.append({**body, "created": r["created"]})
    current = weekly.report(g.owner, start, weekly.plus_days(start, 7), skip=skip, skip_subs=hide)
    return jsonify(current=current, past=past), 200, {'Cache-Control': 'no-store'}


@app.get("/api/points/<int:jid>")
def key_point_times(jid):
    from . import media_quality, library_search, steward
    if request.headers.get('X-Privacy-Token') and not privacy_token():
        return steward._reply(error='隐私权限已失效'),403
    if not visible(jid) or jid in hidden_ids():
        return steward._reply(error="not found"), 404
    access,reveal=library_search.access_stamp(g.owner),revealed()
    row = q("SELECT * FROM jobs WHERE id=?", (jid,), one=True)
    if not row:return steward._reply(error='not found'),404
    a = json.loads(row["analysis"] or "{}")
    if row["ref"]:  # linked entry: the downloading job has the chapters
        a = {**json.loads(q("SELECT analysis FROM jobs WHERE id=?", (row["ref"],), one=True)["analysis"] or "{}"), **a}
    times = [{"part": 0, "t": t} if t is not None else None for t in a["point_times"]] if a.get("point_times") \
        else search.point_times(jid)
    reviewed=media_quality.review({**dict(row),'analysis':json.dumps(a)},times=times)
    for key in ('hidden_ids','privacy_job_ids','source_hidden_ids','tag_aliases'):g.pop(key,None)
    current=q('SELECT owner,files,analysis,ref FROM jobs WHERE id=?',(jid,),one=True)
    if (not current or any(current[k]!=row[k] for k in current.keys()) or media_quality.durations(row)[1]!=reviewed['_source_stamps'] or access!=library_search.access_stamp(g.owner)
            or reveal!=revealed() or jid in hidden_ids() or not visible(jid)
            or request.headers.get('X-Privacy-Token') and not privacy_token()):
        return steward._reply(error='媒体或权限已变化'),409
    response=jsonify(storage_owner=g.owner,**{k:reviewed[k] for k in ('times','chapters','markers','heat','unavailable','quality')})
    response.headers['Cache-Control']='no-store'
    return response


@app.get("/api/similar/<int:jid>")
def similar_of(jid):
    """Same content elsewhere in the library: re-uploads, clips of it, or what it's a clip of."""
    if not visible(jid):
        return jsonify(error="not found"), 404
    out, skip = [], hidden_ids()
    if jid in skip or request.args.get("evidence") != "1":
        return jsonify(similar=[])
    grams = None
    for r in q("SELECT * FROM similar WHERE a=? OR b=?", (jid, jid)):
        other = r["b"] if r["a"] == jid else r["a"]
        if not visible(other) or other in skip:
            continue
        fp = q("SELECT shingles, nframes FROM fingerprints WHERE job_id IN (?,?)", (jid, other))
        if len(fp) != 2:
            continue
        if min(f["shingles"] for f in fp) >= 300:
            if grams is None:
                grams = search.transcript_grams(q("SELECT transcript FROM jobs WHERE id=?", (jid,), one=True)["transcript"])
            peer = q("SELECT transcript FROM jobs WHERE id=?", (other,), one=True)
            match = peer and search.transcript_match(grams, search.transcript_grams(peer["transcript"]))
            if not match:
                continue
        else:
            mine, theirs = (r["a_in_b"], r["b_in_a"]) if r["a"] == jid else (r["b_in_a"], r["a_in_b"])
            if max(mine, theirs) < 0.8 or min(f["nframes"] for f in fp) < 10:
                continue
            match = dict(mine=mine, theirs=theirs, evidence=dict(method="frames"))
        row = q("SELECT title, analysis FROM jobs WHERE id=?", (other,), one=True)
        if row:
            out.append(dict(match, job=other, title=json.loads(row["analysis"] or "{}").get("title") or row["title"]))
    return jsonify(similar=out)


@app.post("/api/ask")
def ask_question():
    """问拾光: answer a question from what's said in the videos and written in the notes, with sources."""
    question = str((request.get_json(silent=True) or {}).get("q", "")).strip()[:300]
    if not question:
        return jsonify(error="问点什么"), 400
    if not LLM_API_KEY:
        return jsonify(error="没有配置 AI"), 400
    scope, scope_args = scope_sql()
    ups = sub_names()
    skip = hidden_ids()
    if skip:
        scope, scope_args = scope + f" AND id NOT IN ({','.join('?' * len(skip))})", (*scope_args, *skip)
    return jsonify(ask.answer(question, scope + " AND status != 'cancelled'", scope_args, g.owner, ups))


@app.get("/api/digests")
def digests_list():
    rows = q("SELECT * FROM digests WHERE owner=? ORDER BY end DESC, id DESC LIMIT 8", (g.owner,))
    pending = q("SELECT state FROM tasks WHERE kind='digest' AND target LIKE ? AND state IN ('queued','running')",
                (f"digest:{g.owner}:%",), one=True)
    allowed, skip, hide = _report_visibility()
    subs = {row['id']: row['name'] for row in q('SELECT id,name FROM subs WHERE owner=?', (g.owner,))
            if row['id'] not in hide}
    out = []
    for r in rows:
        body = json.loads(r["body"])
        uploaders, redacted = [], bool(skip or hide)
        for u in body.get('uploaders') or []:
            videos = [v for v in u.get('videos') or [] if v.get('job') in allowed]
            if u.get('sub') not in subs or not videos:
                redacted = True
                continue
            redacted |= len(videos) != len(u.get('videos') or [])
            uploaders.append({**u, 'name': subs[u['sub']], 'videos': [
                {**v, 'title': json.loads(allowed[v['job']]['analysis'] or '{}').get('title') or allowed[v['job']]['title']}
                for v in videos]})
        body['uploaders'] = uploaders
        if redacted:
            # Aggregate prose and even a per-video line can quote another video
            # from the original model context. Keep only revalidated titles.
            body['headline'] = ''
            for u in uploaders:
                u['overview'] = ''
                for video in u['videos']:
                    video['line'] = ''
        out.append({"id": r["id"], **body, "created": r["created"]})
    return jsonify(digests=out,
                   pending=bool(pending)), 200, {'Cache-Control': 'no-store'}


@app.post("/api/notes/recap")
def notes_recap_now():
    """The last 7 days of 随记, looked back on now (the automatic one comes on Monday mornings)."""
    end = time.strftime("%Y-%m-%d")
    start = time.strftime("%Y-%m-%d", time.localtime(time.time() - 6 * 86400))
    board.publish("notes_recap", f"notes-recap:{g.owner}:{start}:{end}", 70, force=True)
    return jsonify(ok=True)


@app.post("/api/digests/now")
def digest_now():
    """The last 7 days, now (the automatic one comes on Monday mornings)."""
    if not q("SELECT 1 FROM subs WHERE owner=?", (g.owner,), one=True):
        return jsonify(error="还没有追更的 UP 主"), 400
    end = time.strftime("%Y-%m-%d")
    start = time.strftime("%Y-%m-%d", time.localtime(time.time() - 6 * 86400))
    board.publish("digest", f"digest:{g.owner}:{start}:{end}", 70, force=True)
    return jsonify(ok=True)


@app.post("/api/watch/<int:jid>")
def save_watch(jid):
    """Where playback is (sent every ~10 s, on pause and when the page is left): picked up on any device."""
    if not visible(jid):
        return jsonify(error="not found"), 404
    body = request.get_json(silent=True) or {}
    if body.get('storage_owner') and body['storage_owner'] != g.owner:
        return jsonify(error='账号已切换'), 409
    try:
        if 'ended' in body and not isinstance(body['ended'], bool):
            raise ValueError('bad ended')
        pos, dur = core.number(body.get('pos')), core.number(body.get('dur'))
        part = core.number(body.get('part'), high=100000)
        secs = min(core.number(body.get('secs')), weekly.MAX_SAVE_SECONDS)
        if not part.is_integer() or (dur and pos > dur + 1):
            raise ValueError('bad position')
        part = int(part)
    except (TypeError, ValueError):
        return jsonify(error="bad position"), 400
    done = bool(body.get("ended")) or core.watched_to_end(pos, dur)
    dismissal = body.get("resume_dismissal")
    # Only playback that started after this dismissal may put the video back.
    resumed = dismissal if dur > 0 and secs > 0 and isinstance(dismissal, str) and len(dismissal) == 32 else None
    prev = q("SELECT done, pos, dur FROM watch WHERE owner=? AND job_id=?", (g.owner, jid), one=True)
    if dur > 0:  # how long it was really played since the last save (每周总结)
        weekly.record(g.owner, "video", jid, secs, ((prev["pos"] or 0) / prev["dur"]) if prev and prev["dur"] else 0,
                      1.0 if done and body.get("ended") else min(1.0, pos / dur))
    q("INSERT INTO watch (owner, job_id, part, pos, dur, done, updated) VALUES (?,?,?,?,?,?,?) "
      "ON CONFLICT(owner, job_id) DO UPDATE SET part=excluded.part, pos=excluded.pos, dur=excluded.dur, "
      "done=excluded.done, updated=excluded.updated, "
      "resume_dismissal=CASE WHEN watch.resume_dismissal=? THEN NULL ELSE watch.resume_dismissal END",
      # once seen to the end it stays 已看完, even when it's watched again
      (g.owner, jid, part, pos, dur, int(done or bool(prev and prev["done"])), time.time(), resumed))
    if done or prev and prev['done']:
        q("UPDATE source_inbox SET state='read',updated=? WHERE owner=? AND state='unread' AND id IN "
          "(SELECT item_id FROM source_inbox_links WHERE (content_kind='job' AND content_id=?) OR "
          "(content_kind='crawl' AND content_id IN (SELECT id FROM crawl_items WHERE owner=? AND job_id=?)))",
          (time.time(), g.owner, jid, g.owner, jid))
    return jsonify(ok=True, done=done)


@app.post("/api/watch/<int:jid>/dismiss")
@app.delete("/api/watch/<int:jid>")  # older open pages used DELETE for the same × button
def dismiss_watch(jid):
    if not visible(jid):
        return jsonify(error="not found"), 404
    dismissal = secrets.token_hex(16)
    q("UPDATE watch SET resume_dismissal=? WHERE owner=? AND job_id=?", (dismissal, g.owner, jid))
    return jsonify(ok=True, resume_dismissal=dismissal)


@app.delete("/api/watch/<int:jid>/history")
def clear_watch(jid):
    """Forget this account's playback position without touching the video or activity totals."""
    if not visible(jid):
        return jsonify(error="not found"), 404
    q("DELETE FROM watch WHERE owner=? AND job_id=?", (g.owner, jid))
    from . import resume_recap
    resume_recap.clear(g.owner,jid)
    return jsonify(ok=True)


@app.post("/api/jobs/<int:jid>/<action>")
def job_action(jid, action):
    if not visible(jid):
        return jsonify(error="not found"), 404
    if action == "cancel":
        return jsonify(msg=pipeline.cancel_job(jid))
    if action == "retry":
        return jsonify(msg=pipeline.retry_job(jid))
    if action == "parts":  # the video page's offer: all the 分P of this B站 video
        return jsonify(msg=pipeline.take_parts(jid))
    if action == "delete":
        result, files = pipeline.remove_job(jid, owner=g.owner)
        return jsonify(msg="已移入回收站，30 天内可恢复" if result != "stopping" else "任务正在停止，请稍后再次删除",
                       result=result, files=files)
    return jsonify(error="unknown action"), 400


@app.post("/api/tags/merge")
def tags_merge():
    if not g.admin:
        return jsonify(error="admin only"), 403
    return jsonify(merged=llm.merge_tags())


@app.post("/api/jobs/remove")
def remove_many():
    """Move this account's selected jobs to the recycle bin: {"ids": [...]}"""
    body = request.get_json(silent=True) or {}
    ids = body.get("ids", []) if isinstance(body, dict) else []
    if not isinstance(ids, list):
        return jsonify(error="ids 必须是列表"), 400
    out = {"removed": 0, "trashed": 0, "stopping": 0, "files": 0, "errors": []}
    for jid in list(dict.fromkeys(value for value in ids[:500] if isinstance(value, int) and not isinstance(value, bool))):
        if visible(jid):
            try:
                result, files = pipeline.remove_job(jid, owner=g.owner)
                out[result] = out.get(result, 0) + 1
                out["files"] += files
            except Exception:
                out["errors"].append({"id": jid, "error": "暂时无法移入回收站，请重试"})
    return jsonify(out)


def _subtitle_webvtt(text):
    """Convert SRT timing lines only. Native VTT may have regions, tags and inline timestamps."""
    text = text.removeprefix("\ufeff")
    if text.startswith("WEBVTT"):
        return text
    stamp = r"(?:(\d{1,9}):)?(\d\d):(\d\d)[.,](\d+)"

    def clock(hours, minutes, seconds, fraction):
        t = int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds) + float("0." + fraction)
        return library.subtitle_timestamp(t, ".")

    def timing(match):
        parts = match.groups()
        return f"{clock(*parts[:4])} --> {clock(*parts[4:])}"

    text = text.replace("\r\n", "\n").replace("\r", "\n")
    pattern = r"^[ \t]*" + stamp + r"[ \t]*-->[ \t]*" + stamp + r"(?=[ \t]|$)"
    return "WEBVTT\n\n" + re.sub(pattern, timing, text, flags=re.M)


_BILINGUAL_MAX_BYTES = 32 << 20  # Twice the combined input limit, allowing for extra cue boundaries.


def _bilingual_webvtt(zh, other):
    """Sweep the boundaries of two non-overlapping cue lists on the player's millisecond clock."""
    from heapq import merge
    from werkzeug.exceptions import RequestEntityTooLarge

    def changes(cues, track):
        last = 0
        for start, end, text in cues:
            a, b = round(start * 1000), round(end * 1000)
            if a < last or a >= b or not text:
                continue
            # srt_cues gives us plain text. Keep VTT entities but never create a tag or a new timing line.
            line = text.replace("<", "&lt;").replace(">", "&gt;")
            yield a, track, line.encode() + b"\n"
            yield b, track, b""
            last = b

    out = BytesIO()
    out.write(b"WEBVTT\n\n")
    active = [b"", b""]
    previous = 0
    for at, track, line in merge(changes(zh, 0), changes(other, 1)):
        if at > previous and any(active):
            start = library.subtitle_timestamp(previous / 1000, ".")
            end = library.subtitle_timestamp(at / 1000, ".")
            block = (f"{start} --> {end}\n".encode(), *active, b"\n")
            # One very long line spanning many short cues must not multiply into an unbounded response.
            if out.tell() + sum(map(len, block)) > _BILINGUAL_MAX_BYTES:
                raise RequestEntityTooLarge("双语字幕过大，请选择单语字幕")
            out.writelines(block)
        active[track] = line
        previous = at
    return out.getvalue()


@app.get("/subs/<int:jid>/<int:n>/bi")
def subs_bilingual(jid, n):
    """Display each language only while its own cue is active, Chinese first."""
    m = library.job_media(jid, n)
    pair = library.bilingual_pair(m) if m else None
    if not pair:
        return thumbnail_access.denied()
    from . import media_access, media_metadata
    try:
        zh, other = (library.srt_cues(path, text=media_access.text(path, m["_access"])) for path in pair)
    except (PermissionError, media_metadata.MediaMetadataError):
        return thumbnail_access.denied()
    return media_access.finish(Response(_bilingual_webvtt(zh, other), mimetype="text/vtt"), m["_access"])


@app.get("/hls/<int:jid>/<int:n>/<key>/<asset>")
def play_hls(jid,n,key,asset):
    from . import playback_cache,media_access,media_metadata
    if asset not in ('index.m3u8','media.mp4') or not re.fullmatch('[0-9a-f]{64}',key):return thumbnail_access.denied()
    item=library.job_media(jid,n)
    if not item:return thumbnail_access.denied()
    try:
        if playback_cache.ready(item['path'])!=key:return thumbnail_access.no_store(Response('',409))
        directory=playback_cache.cache_root()/key
        os.utime(directory,None)
        if asset=='media.mp4':return media_access.send(directory/asset,item['_access'],mime='video/mp4')
        playlist=media_access.text(directory/asset,item['_access'])
        for line in playlist.splitlines():
            if line and not line.startswith('#') and line!='media.mp4':raise ValueError('invalid_playlist')
            if '#EXT-X-KEY' in line or any(uri!='media.mp4' for uri in re.findall(r'''URI\s*=\s*["']?([^"',\s]+)''',line)):raise ValueError('invalid_playlist')
        token=request.args.get('t','')
        if not token.startswith('m2.'):token,_=media_access.mint(jid,n,item['path'])
        uri=f'/hls/{jid}/{n}/{key}/media.mp4?t={token}'
        return media_access.finish(Response(playlist.replace('media.mp4',uri),mimetype='application/vnd.apple.mpegurl'),item['_access'])
    except (PermissionError,OSError,ValueError,media_metadata.MediaMetadataError):return thumbnail_access.denied()




@app.get("/play/<int:jid>/<int:n>")
def play(jid, n):
    from . import media_access,media_metadata
    m = library.job_media(jid, n)
    if not m:
        return thumbnail_access.denied()
    path = Path(m["path"])
    listen = request.args.get('listen') == '1'
    if not listen and path.suffix.lower() in library.BROWSER_DIRECT:
        try:return media_access.send(path,m['_access'])
        except (PermissionError,media_metadata.MediaMetadataError):return thumbnail_access.denied()
    # Browsers can't open MKV/AVI/TS (or APE/WMA): repackage once as MP4 into a cache and serve that with
    # Range support (iPhones refuse video without it). Video is copied; only odd audio gets re-encoded.
    from . import playback_cache
    try:cached,state=playback_cache.request_remux(m['_access'], listen=listen)
    except (OSError,media_metadata.MediaMetadataError):return thumbnail_access.denied()
    if cached:
        try:return media_access.send(cached,m['_access'],mime='audio/mp4' if listen else 'video/mp4')
        except (PermissionError,media_metadata.MediaMetadataError):return thumbnail_access.denied()
    response = jsonify(state=state)
    response.status_code = 202 if state == 'pending' else 415
    if state == 'pending': response.headers['Retry-After'] = '2'
    return thumbnail_access.no_store(response)


@app.get('/original/<int:jid>/<int:n>')
def original_media(jid,n):
    from . import media_access,media_metadata
    item=library.job_media(jid,n)
    if not item:return thumbnail_access.denied()
    try:return media_access.send(item['path'],item['_access'],attachment=True)
    except (PermissionError,media_metadata.MediaMetadataError):return thumbnail_access.denied()


@app.get("/castplay/<int:jid>/<int:n>/<path:name>")
def cast_play(jid, n, name):
    """A DLNA-friendly alias of /play: some TVs reject a media URL without a file extension."""
    out = play(jid, n)
    if isinstance(out, Response):
        out.headers["transferMode.dlna.org"] = "Streaming"
        out.headers["contentFeatures.dlna.org"] = "DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"
    return out


@app.get("/api/cast/devices")
def cast_devices():
    """DLNA discovery runs on the Pi; a web page has no access to SSDP multicast."""
    return jsonify(devices=cast.discover())


@app.post("/api/cast/start")
def cast_start():
    data = request.get_json(silent=True) or {}
    try:
        jid, n = int(data.get("id")), int(data.get("part", 0))
    except (TypeError, ValueError):
        return jsonify(error="视频不对"), 400
    try:thumbnail_access.check(jid,False)
    except (PermissionError,ValueError):return jsonify(error='这个视频不能投屏'),404
    media = library.job_media(jid, n)
    row = q("SELECT title FROM jobs WHERE id=?", (jid,), one=True)
    if not media or not row:
        return jsonify(error="这个视频不能投屏"), 404
    base = CAST_URL or request.host_url.rstrip("/")
    if not re.match(r"^https?://", base):
        return jsonify(error="CAST_URL 要写成 http://地址:端口"), 500
    from . import media_access,media_metadata
    try:token,_=media_access.mint(jid,n,media['path'])
    except (PermissionError,media_metadata.MediaMetadataError):return jsonify(error='这个视频不能投屏'),404
    media_url = f"{base}/castplay/{jid}/{n}/{urllib.parse.quote(Path(media['path']).stem[:120])}.mp4?t={token}"
    try:thumb_url=thumbnail_access.cast_url(jid,base)
    except (PermissionError,ValueError):return jsonify(error='这个视频不能投屏'),404
    mime = "audio/mpeg" if Path(media["path"]).suffix.lower() in AUDIO_EXT else "video/mp4"
    try:
        name = cast.start(str(data.get("device", "")), media_url, row["title"] or Path(media["path"]).stem, thumb_url, mime,
                          data.get("position", 0))
    except (ValueError, RuntimeError) as e:
        return jsonify(error=str(e)), 502
    return jsonify(ok=True, name=name, preparing=True)


@app.post("/api/cast/control")
def cast_control():
    data = request.get_json(silent=True) or {}
    try:
        cast.control(str(data.get("device", "")), str(data.get("action", "")), data.get("position"), data.get("volume"))
    except (ValueError, RuntimeError) as e:
        return jsonify(error=str(e)), 502
    return jsonify(ok=True)


@app.get("/api/cast/status")
def cast_status():
    try:
        return jsonify(cast.status(str(request.args.get("device", ""))))
    except (ValueError, RuntimeError) as e:
        return jsonify(error=str(e)), 502


@app.get("/subs/<int:jid>/<int:n>/<int:k>")
def subs(jid, n, k):
    from . import media_access,media_metadata
    m = library.job_media(jid, n)
    if not m or not 0 <= k < len(m["subs"]):
        return thumbnail_access.denied()
    try:text=media_access.text(m['subs'][k],m['_access'])
    except (PermissionError,media_metadata.MediaMetadataError):return thumbnail_access.denied()
    # Normal player URLs are signed too. A media grant alone must never expose
    # personal corrections to a share recipient or a cookie-less player.
    access = m['_access']
    if (k == 0 and (g.user or not g.external) and not access.get('share') and not access.get('view')
            and g.owner == access['owner'] == access['record_owner']
            and g.device == access['device'] and g.user == access['user']):
        from . import goal_evidence
        text = goal_evidence.subtitles(text, jid, n)
    return media_access.finish(Response(_subtitle_webvtt(text), mimetype="text/vtt"), m["_access"])


@app.get("/frame/<int:jid>/<int:n>")
def frame(jid, n):
    """The frame `t` seconds into a video (a search found something there), cached."""
    try:_,stamp=thumbnail_access.check(jid,False)
    except (PermissionError,ValueError):return thumbnail_access.denied()
    m = library.job_media(jid, n)
    try:
        t = max(0.0, float(request.args.get("t", "0")))
    except ValueError:
        return "", 400
    if not m:
        return "", 404
    out = MEDIA / ".cache" / "frames" / f"{jid}-{n}-{int(t)}.jpg"
    if not out.exists():
        out.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", str(t), "-i", m["path"], "-frames:v", "1", "-vf", "scale=640:-2",
                        str(out)], capture_output=True, timeout=60)
    if not out.exists():return thumbnail_access.denied()
    response=send_file(out,conditional=False,etag=False,max_age=0)
    return thumbnail_access.finish(response,jid,stamp,False)


@app.get("/thumb/<int:jid>")
def thumb(jid):
    try:row,stamp=thumbnail_access.check(jid)
    except (PermissionError,ValueError):return thumbnail_access.denied()
    thumb = row["thumb"]
    if not thumb or not Path(thumb).exists():
        # the file was renamed or moved: use the cover that sits with the media now, and remember it
        thumb = next((f for f in json.loads(row["files"] or "[]") if f.endswith(".jpg") and Path(f).exists()), None)
        if not thumb:
            return thumbnail_access.denied()
        q("UPDATE jobs SET thumb=? WHERE id=?", (thumb, jid))
    response=send_file(thumb,conditional=False,etag=False,max_age=0)
    return thumbnail_access.finish(response,jid,stamp)


def setup_app():
    app.secret_key = secret_key()
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                      MAX_CONTENT_LENGTH=10 << 20)  # uploads are only .torrent files
    app.permanent_session_lifetime = 365 * 86400
    # big uploads (随记 videos) are spooled to temp files: keep those on the disks, not the SD card / RAM
    tmp = INCOMPLETE / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    tempfile.tempdir = str(tmp)


# The other modules, imported last: they import this one too, and are only used at run time
from . import ask, board, books, cast, channels, compat_video, video_preview, file_browser, content_search, core, heal, library, llm, notes, pipeline, search, tasks, weekly  # noqa: E402
__import__(__package__ + '.note_sources')  # register note source routes
__import__(__package__ + '.share')  # register sharing routes
__import__(__package__ + '.devices')  # home television status and administration
__import__(__package__ + '.directory_retired')  # collector retirement and upgrade cleanup
__import__(__package__ + '.crawl')  # directory collection and result search
__import__(__package__ + '.trash')  # per-account recycle bin and legacy file recovery


def _request_crashed(sender, exception, **extra):
    """A request that crashed (a 500) goes to 自修复 too."""
    import traceback
    heal.request_failed(request.method, request.path, exception, traceback.format_exc())


got_request_exception.connect(_request_crashed, app)
