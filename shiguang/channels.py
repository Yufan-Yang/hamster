"""Following uploaders (追更): listing their videos, weekly checks."""
from .cookie_store import cookie_snapshot
from contextlib import nullcontext
from functools import partial
import hashlib
import http.cookiejar
import json
import os
import re
import requests
import time
import traceback
import urllib.parse
from copy import copy
from .core import (COOKIES, STATE, UA, db_lock, link_key, q)


# ---------------------------------------------------------------- following channels (追更)
# A link to an uploader's page (a B站 space, a YouTube channel, a Pornhub model / pornstar / channel) follows it instead of downloading one video:
# its latest videos are queued right away (SUB_BACKFILL of them, or all with "缓存全部"), and the worker
# checks it again every SUB_INTERVAL seconds (a week) and queues whatever is new, like following a show.
SUB_INTERVAL = int(os.environ.get("SUB_INTERVAL", str(7 * 86400)))  # once a week
SUB_BACKFILL = int(os.environ.get("SUB_BACKFILL", "50"))
SUB_WORKERS = int(os.environ.get("SUB_WORKERS", "2"))  # download slots followed channels may use; the rest stay free for links you send
SUB_SEEN_MAX = 5000
SUB_RETRY = 3600  # a failed check (e.g. B站 risk control) is tried again an hour later, not next week
SUB_FILTER_SCAN = int(os.environ.get("SUB_FILTER_SCAN", "300"))  # with a filter, the first check looks this far back
# Adult sites: their uploaders are left out of 追更周报 (its AI headline covers everyone) and, in privacy mode, out of
# every list that names uploaders (web.hidden_subs)
ADULT_PLATFORMS = {"pornhub"}


def channel_of(url, _followed_short=False):
    """(platform, id, URL of the uploader's video list) when `url` is an uploader page, else None."""
    parts = urllib.parse.urlsplit(url.strip())
    host = parts.netloc.lower().removeprefix("www.").removeprefix("m.")
    if host == "b23.tv" and not _followed_short:
        # Resolve only the known B站 shortener, once, before classifying the
        # resulting space URL. Other submitted URLs are never fetched here.
        try:
            resolved = requests.get(url.strip(), headers={"User-Agent": UA},
                                    allow_redirects=True, timeout=10).url
        except requests.RequestException:
            return None
        if resolved and resolved.strip() != url.strip():
            return channel_of(resolved, _followed_short=True)
    if host == "space.bilibili.com":
        m = re.match(r"/(\d+)", parts.path)
        if m:
            return "bilibili", m.group(1), f"https://space.bilibili.com/{m.group(1)}/upload/video"
    if host == "bilibili.com":  # a 番剧's own page (追番): followed as its season; an episode link is one video
        m = re.match(r"/bangumi/media/md(\d+)", parts.path)
        if m:
            try:
                sid = bangumi_season_id(m.group(1))
            except Exception:
                traceback.print_exc()
                return None
            return "bangumi", f"ss{sid}", f"https://www.bilibili.com/bangumi/play/ss{sid}"
    if host == "youtube.com":
        m = re.match(r"/(@[^/?#]+|channel/[\w-]+|c/[^/?#]+|user/[^/?#]+)", parts.path)
        if m:
            path = urllib.parse.unquote(m.group(1))
            return "youtube", path, f"https://www.youtube.com/{urllib.parse.quote(path, safe='/@')}/videos"
    if host == "pornhub.com" or host.endswith(".pornhub.com"):  # a model / pornstar / channel / user page
        m = re.match(r"/(model|pornstar|channels|users)/([\w.-]+)", parts.path)
        if m:
            path = f"{m.group(1)}/{m.group(2).lower()}"
            return "pornhub", path, f"https://www.pornhub.com/{path}/videos" + ("/public" if m.group(1) == "users" else "")
    return None


def bangumi_season_id(media_id):
    """The season a 番剧's page (bilibili.com/bangumi/media/md<id>) is about."""
    r = requests.get("https://api.bilibili.com/pgc/review/user", params={"media_id": media_id}, timeout=15,
                     headers={"User-Agent": UA, "Referer": "https://www.bilibili.com/"})
    return int(r.json()["result"]["media"]["season_id"])


def list_bangumi(season_id, limit):
    """追番: a 番剧 season's 正片, newest first (its previews, PVs and 花絮 aren't followed)."""
    s = pipeline.bangumi_season({"season_id": season_id})
    eps = [e for e in s["episodes"] if e["episode"] is not None][::-1]
    return {"name": s["name"], "avatar": s["cover"], "total": len(eps), "entries": eps[:limit] if limit else eps}


def add_sub(url, owner, device=None, flt=None):
    """Follow an uploader, caching only the videos `flt` lets through (see clean_filter; None = all of them).
    A B站 space search link (space.bilibili.com/<mid>/search?keyword=X) without a filter follows with "title has X".
    Returns (subscription id, "new" | "duplicate")."""
    platform, cid, videos = channel_of(url)
    if not flt and platform == "bilibili":
        kw = (urllib.parse.parse_qs(urllib.parse.urlsplit(url.strip()).query).get("keyword") or [""])[0]
        flt = clean_filter({"op": "and", "items": [{"f": "title", "op": "has", "v": kw}]})
    key = f"{platform}:{cid.lower()}"
    row = q("SELECT id FROM subs WHERE owner IS ? AND key=?", (owner, key), one=True)
    if row:
        if flt:  # followed already: the filter sent with it replaces the old one
            set_filter(row["id"], flt)
        return row["id"], "duplicate"
    with db_lock:
        cur = core.DB.execute("INSERT INTO subs (owner, platform, key, url, name, backfill, device, created, filter) "
                              "VALUES (?,?,?,?,?,?,?,?,?)",
                              (owner, platform, key, videos, cid.removeprefix("@").rsplit("/", 1)[-1],
                               0 if platform == "bangumi" else SUB_BACKFILL, device,  # 追番: every episode
                               time.time(), json.dumps(flt, ensure_ascii=False) if flt else ""))
        core.DB.commit()
    return cur.lastrowid, "new"  # the worker fetches the list within a minute (checked IS NULL)


# ---------------------------------------------------------------- filters: which of an uploader's videos to cache
# A filter is a group: {"op": "and" | "or", "items": [...]}, each item a condition or another group (nested at most
# FILTER_DEPTH deep), so "(keyword A or keyword B) and after 2026-01-01" is
#   {"op": "and", "items": [{"op": "or", "items": [{"f": "title", "op": "has", "v": "A"}, {...}]},
#                           {"f": "date", "op": "after", "v": "2026-01-01"}]}
# Conditions:  title has / not  (keyword, case-insensitive)   ·   date after / before  (YYYY-MM-DD, both ends included)
#              len gt / lt  (minutes)
# A video whose list entry doesn't tell its date or length (Pornhub's) passes those conditions: they can't be judged.
FILTER_DEPTH = 3
FILTER_OPS = {"title": ("has", "not"), "date": ("after", "before"), "len": ("gt", "lt")}


def clean_filter(f, depth=1):
    """`f` as sent by the page, checked and tidied: empty conditions and groups dropped. None when nothing is left;
    ValueError when it's malformed."""
    if not isinstance(f, dict):
        raise ValueError("筛选条件格式不对")
    if "items" in f:
        if depth > FILTER_DEPTH or f.get("op") not in ("and", "or") or not isinstance(f["items"], list):
            raise ValueError("筛选条件格式不对")
        items = [c for c in (clean_filter(x, depth + 1) for x in f["items"][:50]) if c]
        return {"op": f["op"], "items": items} if items else None
    field, op, v = f.get("f"), f.get("op"), f.get("v")
    if op not in FILTER_OPS.get(field, ()):
        raise ValueError("筛选条件格式不对")
    if field == "title":
        v = str(v or "").strip()[:100]
        return {"f": field, "op": op, "v": v} if v else None
    if field == "date":
        v = str(v or "").strip()
        if not v:
            return None
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
            raise ValueError(f"日期要写成 2026-01-31 这样：{v}")
        return {"f": field, "op": op, "v": v}
    try:
        v = float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        raise ValueError(f"时长要填分钟数：{v}")
    return {"f": field, "op": op, "v": v} if v is not None and v >= 0 else None


def matches(f, e):
    """Whether list entry `e` (title, and date / duration when the list has them) passes filter `f` (None: all do)."""
    if not f:
        return True
    if "items" in f:
        hits = (matches(x, e) for x in f["items"])
        return all(hits) if f["op"] == "and" else any(hits)
    if f["f"] == "title":
        has = f["v"].casefold() in (e.get("title") or "").casefold()
        return has if f["op"] == "has" else not has
    if f["f"] == "date":
        if not e.get("date"):
            return True
        return e["date"] >= f["v"] if f["op"] == "after" else e["date"] <= f["v"]
    if not e.get("duration"):
        return True
    return e["duration"] >= f["v"] * 60 if f["op"] == "gt" else e["duration"] <= f["v"] * 60


def search_keyword(f):
    """A keyword every video passing `f` has in its title (a "title has" at the top, or in a top-level "and"
    group), or None. B站 searches the space for it, so a big uploader's matching videos aren't looked for among
    thousands of others (its plain list also stops short of the end on spaces with ~10k videos)."""
    items = [f] if f and "items" not in f else f["items"] if f and f["op"] == "and" else []
    return next((x["v"] for x in items if x.get("f") == "title" and x["op"] == "has"), None)


def set_filter(sub_id, flt):
    """Change what's cached of this uploader: the next check (within a minute) looks through the latest videos again,
    queues the ones that now pass and drops the queued ones that no longer do."""
    q("UPDATE subs SET filter=?, refilter=1, checked=CASE WHEN paused THEN checked ELSE NULL END, "
      "schedule_version=schedule_version+1 WHERE id=?",
      (json.dumps(flt, ensure_ascii=False) if flt else "", sub_id))


def next_check(sub):
    if sub['paused'] or sub['checked'] is None:
        return None
    return sub['checked'] + (SUB_RETRY if sub['error'] else SUB_INTERVAL)


def set_paused(sub_id, paused, *, db=None):
    """Stop or resume discovery. Existing queued downloads keep their place."""
    if type(paused) is not bool:
        raise ValueError('暂停状态无效')
    with (board.mutation() if db is None else nullcontext(db)) as conn:
        return bool(conn.execute('UPDATE subs SET paused=?, schedule_version=schedule_version+1, '
                                 'checked=CASE WHEN ? THEN checked ELSE NULL END WHERE id=? AND paused!=?',
                                 (paused, paused, sub_id, paused)).rowcount)


MIXIN_KEY = [46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39,
             12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63,
             57, 62, 11, 36, 20, 34, 44, 52]


BILI_LOGIN_COOKIES = {"SESSDATA", "bili_jct", "DedeUserID"}


def bili_cookie_names(cookies):
    return {c.name for c in cookies if c.domain.lstrip(".").endswith("bilibili.com")}


def bili_cookie_state():
    """Whether the shared cookie file has the login cookies a B站 listing needs.

    Cookie values deliberately never leave the server. This is only used to
    tell the administrator why a listing is being rejected.
    """
    if not COOKIES.exists():
        return "missing"
    try:
        jar = http.cookiejar.MozillaCookieJar(str(COOKIES))
        jar.load(ignore_discard=True, ignore_expires=True)
        names = bili_cookie_names(jar)
    except (OSError, http.cookiejar.LoadError):
        return "invalid"
    return "ready" if BILI_LOGIN_COOKIES <= names else "incomplete"


def save_bili_cookies(cookies):
    """Merge a newly authenticated B站 session into the shared cookie file."""
    fresh = [copy(c) for c in cookies if c.domain.lstrip(".").endswith("bilibili.com")]
    if not BILI_LOGIN_COOKIES <= bili_cookie_names(fresh):
        raise ValueError("登录没有返回完整的 B站 Cookie，请重新扫码")
    jar = http.cookiejar.MozillaCookieJar()
    if COOKIES.exists():
        try:
            jar = http.cookiejar.MozillaCookieJar(str(COOKIES))
            jar.load(ignore_discard=True, ignore_expires=True)
        except (OSError, http.cookiejar.LoadError):
            jar = http.cookiejar.MozillaCookieJar()
    for c in list(jar):
        if c.domain.lstrip(".").endswith("bilibili.com"):
            jar.clear(c.domain, c.path, c.name)
    for c in fresh:
        jar.set_cookie(c)
    COOKIES.parent.mkdir(parents=True, exist_ok=True)
    tmp = COOKIES.with_name(f".{COOKIES.name}.{os.getpid()}")
    try:
        jar.filename = str(tmp)
        jar.save(ignore_discard=True, ignore_expires=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, COOKIES)
    finally:
        tmp.unlink(missing_ok=True)


def bili_session(mid):
    """A B站 space session with real browser cookies and a fresh WBI key.

    A logged-in cookies.txt is optional, but must be used here too: recent B站
    risk control rejects the listing API when it sees only SESSDATA, or only a
    newly invented buvid pair.
    """
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Referer": f"https://space.bilibili.com/{mid}/upload/video",
                      "Accept": "application/json, text/plain, */*", "Accept-Language": "zh-CN,zh;q=0.9"})
    if COOKIES.exists():
        try:
            jar = http.cookiejar.MozillaCookieJar(str(COOKIES))
            jar.load(ignore_discard=True, ignore_expires=True)
            for c in jar:
                if c.domain.lstrip(".").endswith("bilibili.com"):
                    s.cookies.set(c.name, c.value, domain=c.domain, path=c.path)
        except (OSError, http.cookiejar.LoadError):
            pass
    # Warm the same space page first.  This supplies the browser-side cookies
    # and makes each retry a genuinely new browser session, rather than six
    # copies of a request B站 already decided to reject.
    s.get(f"https://space.bilibili.com/{mid}/upload/video", timeout=20)
    s.get("https://www.bilibili.com/", timeout=15)
    spi = s.get("https://api.bilibili.com/x/frontend/finger/spi", timeout=15).json()["data"]
    if not any(c.name == "buvid3" for c in s.cookies):
        s.cookies.set("buvid3", spi["b_3"], domain=".bilibili.com")
    if not any(c.name == "buvid4" for c in s.cookies):
        s.cookies.set("buvid4", spi["b_4"], domain=".bilibili.com")
    img = s.get("https://api.bilibili.com/x/web-interface/nav", timeout=15).json()["data"]["wbi_img"]
    raw = "".join(u.rsplit("/", 1)[1].split(".")[0] for u in (img["img_url"], img["sub_url"]))
    s.wbi_key = "".join(raw[i] for i in MIXIN_KEY)[:32]
    return s


def bili_signed(s, params):
    params = {**params, "wts": int(time.time())}
    params = {k: "".join(c for c in str(v) if c not in "!'()*") for k, v in sorted(params.items())}
    return {**params, "w_rid": hashlib.md5((urllib.parse.urlencode(params) + s.wbi_key).encode()).hexdigest()}


def list_bilibili(mid, limit, keyword=None, *, check_current=lambda: None):
    check_current()
    s = bili_session(mid)
    check_current()
    card = s.get("https://api.bilibili.com/x/web-interface/card", params={"mid": mid}, timeout=15).json()["data"]
    out, total, pn = [], 0, 1
    while limit is None or len(out) < limit:
        params = {"mid": mid, "ps": 30, "pn": pn, "order": "pubdate", "order_avoided": "true", "platform": "web", "web_location": 1550101,
                  # canvas/WebGL fingerprint fields the web page sends; without them the API answers -352
                  "dm_img_list": "[]", "dm_img_str": "V2ViR0wgMS4wIChPcGVuR0wgRVMgMi4wIENocm9taXVtKQ",
                  "dm_cover_img_str": "QU5HTEUgKEludGVsLCBJbnRlbChSKSBIRCBHcmFwaGljcyBEaXJlY3QzRDExIHZzXzVfMCBwc181XzApR29vZ2xlIEluYy4gKEludGVsKQ",
                  "dm_img_inter": '{"ds":[],"wh":[0,0,0],"of":[0,0,0]}'}
        if keyword:
            params["keyword"] = keyword
        for attempt in range(6):
            check_current()
            if attempt:
                # 412 is bound to the fingerprint/session.  Reuse would only
                # repeat it, so start again and re-fetch the rotating WBI key.
                s = bili_session(mid)
                check_current()
            r = s.get("https://api.bilibili.com/x/space/wbi/arc/search", params=bili_signed(s, params), timeout=15)
            body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {"code": r.status_code}
            if body.get("code") == 0:
                break
            if body.get("code") not in (-412, -352, 412) and r.status_code < 500:
                raise RuntimeError(f"B站列表获取失败（{body.get('code')} {body.get('message') or ''}）")
            # A paused channel should release the shared polling worker during a long backoff.
            for _ in range(min(30, 2 ** (attempt + 1))):
                check_current()
                time.sleep(1)
        else:
            raise RuntimeError(f"B站列表获取失败（{body.get('code')} {body.get('message') or ''}）")
        data = body["data"]
        total = data["page"]["count"]
        vlist = data["list"]["vlist"] or []
        out += [{"url": f"https://www.bilibili.com/video/{v['bvid']}", "title": v["title"],
                 "date": time.strftime("%Y-%m-%d", time.localtime(v["created"])) if v.get("created") else None,
                 "duration": clock_seconds(v.get("length"))} for v in vlist]
        if not vlist or pn * 30 >= total:
            break
        pn += 1
        check_current()
        time.sleep(1)
    return {"name": card["card"]["name"], "avatar": card["card"]["face"], "total": total,
            "entries": out[:limit] if limit else out}


def clock_seconds(s):
    """ "1:02:03" / "12:34" -> seconds (None when it isn't one)."""
    try:
        sec = 0
        for part in str(s).split(":"):
            sec = sec * 60 + int(part)
        return sec or None
    except ValueError:
        return None


def entry_date(e):
    """A yt-dlp entry's upload day, YYYY-MM-DD, if the flat list has one."""
    if e.get("upload_date"):
        d = e["upload_date"]
        return f"{d[:4]}-{d[4:6]}-{d[6:8]}"
    ts = e.get("timestamp") or e.get("release_timestamp")
    return time.strftime("%Y-%m-%d", time.localtime(ts)) if ts else None


def list_ytdlp(url, limit):
    """An uploader's videos through yt-dlp's flat playlist (YouTube, Pornhub), newest first."""
    import yt_dlp
    opts = {"quiet": True, "no_warnings": True, "extract_flat": "in_playlist", "skip_download": True,
            # YouTube's list says "3 weeks ago": turned into an approximate date, for the date filters
            "extractor_args": {"youtubetab": {"approximate_date": [""]}}}
    if limit:
        opts["playlistend"] = limit
    if COOKIES.exists():
        opts["cookiefile"] = str(COOKIES)
    with cookie_snapshot(opts, COOKIES) as cookie_opts, yt_dlp.YoutubeDL(cookie_opts) as ydl:
        info = ydl.extract_info(url, download=False)
    entries = [{"url": re.sub(r"^http://", "https://", e.get("url") or f"https://www.youtube.com/watch?v={e['id']}"),
                "title": e.get("title") or "", "date": entry_date(e), "duration": e.get("duration") or None}
               for e in info.get("entries") or [] if e and (e.get("url") or e.get("id"))]  # (Pornhub's have no id)
    avatar = next((t["url"] for t in info.get("thumbnails") or [] if t.get("id") == "avatar_uncropped"), "")
    return {"name": info.get("channel") or info.get("uploader") or "", "avatar": avatar,
            "total": info.get("playlist_count") or (None if limit else len(entries)), "entries": entries}


def list_channel(sub, limit, flt=None):
    """The uploader's videos, newest first (at most `limit`; None = all). B站 only lists the ones whose title
    may pass `flt` (see search_keyword)."""
    if sub["platform"] == "bangumi":
        return list_bangumi(sub["key"].split(":", 1)[1].removeprefix("ss"), limit)
    if sub["platform"] == "bilibili":
        return list_bilibili(sub["key"].split(":", 1)[1], limit, search_keyword(flt),
                             check_current=partial(_require_current, sub))
    return list_ytdlp(sub["url"], limit)


AVATARS = STATE / "avatars"


def video_of(key):
    """A job key without its 分P number: one B站 video, whichever part."""
    m = pipeline.PART_KEY.fullmatch(key or "")
    return m.group(1) if m else key


class _ObsoleteCheck(Exception):
    """Control settings or ownership changed while the listing was in flight."""


def _require_current(sub, db=None):
    read = db.execute if db is not None else q
    if not any(read('SELECT 1 FROM subs WHERE id=? AND key IS ? AND owner IS ? AND paused=0 AND schedule_version=? AND checked IS ?',
                    (sub['id'], sub['key'], sub['owner'], sub['schedule_version'], sub['checked']))):
        raise _ObsoleteCheck


class _PreviouslyRecorded(Exception):
    """Another check admitted this item before our enqueue transaction began."""


def _scan_seen(sub, db=None):
    # subs.seen represents completed scans, so a partial first scan still gets the
    # full backfill and read/unread baseline on restart. Apply its committed changes in order.
    read = db.execute if db is not None else q
    keys = dict.fromkeys(json.loads(sub['seen'] or '[]'))
    for row in read('SELECT video_key,accepted FROM sub_scan_progress WHERE sub_id=? ORDER BY rowid', (sub['id'],)):
        keys.pop(row['video_key'], None)
        if row['accepted']:
            keys[row['video_key']] = None
    return keys


def check_sub(sub_id, everything=None):
    """Queue the uploader's videos not seen yet that pass its filter. First check: the newest `backfill` (0 = all)
    of them, looking up to SUB_FILTER_SCAN back when there's a filter; later checks only look at the newest 30;
    everything=True goes through the whole list. After the filter changed (refilter) it's a first check again, and
    queued videos that no longer pass are dropped (they come back if a later filter lets them through).
    Returns how many were queued, or None if the list couldn't be fetched."""
    sub = q("SELECT * FROM subs WHERE id=?", (sub_id,), one=True)
    if not sub or sub['paused']:
        return 0
    try:
        return _check_active(sub, bool(sub['everything']) if everything is None else everything)
    except _ObsoleteCheck:
        return 0


def _check_active(sub, everything):
    from . import sources
    sub_id = sub['id']
    source = f'sub:{sub_id}'

    def owns_pending(db, job):
        _require_current(sub, db)
        return job['source'] == source and job['owner'] == sub['owner']

    flt = json.loads(sub["filter"]) if sub["filter"] else None
    first = sub["seen"] in (None, "[]")  # no successful check yet
    wide = first or bool(sub["refilter"])
    limit = (None if everything or (wide and not sub["backfill"]) else
             (max(sub["backfill"], SUB_FILTER_SCAN) if flt else sub["backfill"]) if wide else 30)
    try:
        res = list_channel(sub, limit, flt)
    except _ObsoleteCheck:
        raise
    except Exception as e:
        with board.mutation() as db:
            _require_current(sub, db)
            db.execute("UPDATE subs SET checked=?, error=? WHERE id=?", (time.time(), str(e)[:300], sub_id))
        traceback.print_exc()
        return None
    _require_current(sub)
    seen = _scan_seen(sub)
    passing = [e for e in res["entries"] if matches(flt, e)]
    if wide and not everything and sub["backfill"]:
        passing = passing[:sub["backfill"]]
    if sub["refilter"]:
        # (by video: the other 分P of one the follow brought are queued under its source too, with keys B站's list
        # never shows)
        drop = {video_of(link_key(e["url"])) for e in res["entries"] if not matches(flt, e)}
        if sub["platform"] == "bilibili" and search_keyword(flt) and len(res["entries"]) >= (res["total"] or 0):
            # B站 listed every video with the keyword: a queued one it left out no longer passes either
            listed = {video_of(link_key(e["url"])) for e in res["entries"]}
            drop |= {video_of(r["key"]) for r in q("SELECT key FROM jobs WHERE source=? AND status IN ('queued','linked')",
                                                   (f"sub:{sub_id}",)) if video_of(r["key"]) not in listed}
        forgotten = [key for key in seen if video_of(key) in drop]
        if forgotten:
            with board.mutation() as db:
                _require_current(sub, db)
                db.executemany('INSERT OR REPLACE INTO sub_scan_progress(sub_id,video_key,accepted) VALUES(?,?,0)',
                               ((sub_id, key) for key in forgotten))
            for key in forgotten:
                seen.pop(key)
        for r in q("SELECT id, key FROM jobs WHERE source=? AND status IN ('queued','linked')", (source,)):
            if video_of(r["key"]) in drop:
                pipeline.cancel_job(r["id"], pending_guard=owns_pending)
    new = []
    for entry in passing:
        key = link_key(entry["url"])
        if key not in seen:
            new.append((key, entry))
            seen[key] = None
    if flt and sub["platform"] == "bilibili":
        # a 番剧's list names a preview like an episode ("195 慕兰之战19"): the filter also judges the name its page
        # shows ("慕兰之战第19集预告"), so "不含 预告" keeps it out
        for _, e in new:
            _require_current(sub)
            ep = pipeline.bili_episode(e["url"])
            if ep and not matches(flt, {**e, "title": ep["title"]}):
                e["skip"] = True
        new = [(key, e) for key, e in new if not e.get("skip")]
    # oldest first, so the newest video gets the highest id and sits at the top of the page
    def record(db, jid, how, key, entry):
        _require_current(sub, db)
        db.execute('DELETE FROM sub_scan_progress WHERE sub_id=? AND video_key=? AND accepted=0', (sub_id, key))
        inserted = db.execute('INSERT OR IGNORE INTO sub_scan_progress(sub_id,video_key,accepted) VALUES(?,?,1)',
                              (sub_id, key)).rowcount
        if not inserted:
            raise _PreviouslyRecorded
        if how == 'new':
            db.execute('UPDATE jobs SET title=?, backfill=?, updated=? WHERE id=?',
                       (entry.get('title') or '', int(wide or everything), time.time(), jid))
        sources.record_sub(sub_id, jid, entry, baseline=wide or everything, db=db)

    admitted = 0
    for key, entry in reversed(new):
        try:
            pipeline.add_job_ex(entry["url"], source=source, owner=sub["owner"], device=sub["device"],
                                on_queued=partial(record, key=key, entry=entry))
        except _PreviouslyRecorded:
            continue
        admitted += 1
    avatar_path = AVATARS / f"{sub_id}.jpg"
    avatar_bytes = None
    if res["avatar"] and not avatar_path.exists():
        _require_current(sub)
        try:
            r = requests.get(res["avatar"], timeout=20, headers={"User-Agent": UA})
            if r.ok:
                avatar_bytes = r.content
        except requests.RequestException:
            pass
    total = res["total"] if res["total"] is not None else sub["total"]
    with board.mutation() as db:
        _require_current(sub, db)
        avatar = sub["avatar"] or ""
        if avatar_bytes is not None:
            AVATARS.mkdir(parents=True, exist_ok=True)
            avatar_path.write_bytes(avatar_bytes)
            avatar = str(avatar_path)
        seen = list(_scan_seen(sub, db))[-SUB_SEEN_MAX:]
        db.execute('DELETE FROM sub_scan_progress WHERE sub_id=?', (sub_id,))
        db.execute("UPDATE subs SET name=?, avatar=?, total=?, seen=?, checked=?, error='', backfill=?, "
                   "refilter=0, everything=0 WHERE id=?",
                   (res["name"] or sub["name"], avatar, total or len(res["entries"]), json.dumps(seen),
                    time.time(), 0 if everything else sub["backfill"], sub_id))
    if admitted:
        print(f"sub {sub_id} {res['name']}: admitted {admitted}")
    return admitted


def sub_loop():
    """Worker: check followed channels that are due (new ones, refresh requests, and every SUB_INTERVAL)."""
    while True:
        try:
            for r in q("SELECT id FROM subs WHERE paused=0 AND "
                       "(checked IS NULL OR checked < ? OR (error != '' AND checked < ?)) "
                       "ORDER BY checked IS NOT NULL, checked", (time.time() - SUB_INTERVAL, time.time() - SUB_RETRY)):
                check_sub(r["id"])
        except Exception:
            traceback.print_exc()
        time.sleep(30)


# The other modules, imported last: they import this one too, and are only used at run time
from . import board, core, pipeline  # noqa: E402
