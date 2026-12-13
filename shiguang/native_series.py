"""Original creator collections, refreshed independently of video downloads.

Only platform catalogue/playlist metadata is fetched. Request handlers read the
owned local snapshot, and never wait for the network or modify job analysis.
"""
import hashlib
import http.cookiejar
import json
import re
import sqlite3
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

import requests

from .core import COOKIES, UA, kv_get, kv_set, q
from .series import numbered_name, series_key

PREFIX = 'native-series:v1:'
REFRESH = 86400
RETRY = 3600
PAGE_SIZE = 50
BILI_CATALOGUE_SIZE = 20  # The space catalogue rejects larger page sizes (-400).
BILI_MEMBER_SIZE = 30
BILI_DOWNLOAD_MAX = 500
BILI_DOWNLOAD_GROUP = 'bili-download-group:'
MULTIPART = 'bili-multipart:'


def remember_multipart(vid, view):
    if len(view.get('pages') or []) > 1 and view.get('title'):
        # Bilibili's parent title is independent of the individual part's title.
        kv_set(MULTIPART + 'bilibili:' + vid, str(view['title']).strip()[:500])


def restore_multipart():
    """Recover pre-existing multipart uploads even if the platform is unavailable."""
    from .core import _write
    _write("INSERT OR IGNORE INTO kv(k,v) SELECT DISTINCT ? || substr(key,1,instr(key,':p')-1), 'null' "
           "FROM jobs WHERE key GLOB 'bilibili:*:p[0-9]*' AND CAST(substr(key,instr(key,':p')+2) AS INTEGER)>1",
           (MULTIPART,))


def refresh_multipart_titles():
    from .pipeline import bili_view
    # Rotate misses to the back so an unavailable upload cannot starve the rest.
    for row in q("SELECT k FROM kv WHERE k GLOB 'bili-multipart:bilibili:*' AND v='null' ORDER BY rowid LIMIT 3"):
        vid = row['k'].rsplit(':', 1)[1]
        if re.fullmatch(r'BV[0-9A-Za-z]{10}|av[0-9]+', vid):
            remember_multipart(vid, bili_view(vid, tries=1) or {})
        from .core import _write
        _write("INSERT OR REPLACE INTO kv(k,v) SELECT k,v FROM kv WHERE k=? AND v='null'", (row['k'],))


@dataclass(frozen=True)
class BiliDownload:
    key: str
    title: str
    links: list[str]

    def record(self, db, job_id, _how=None):
        db.execute('INSERT OR REPLACE INTO kv(k,v) VALUES(?,?)',
                   (BILI_DOWNLOAD_GROUP + str(job_id), json.dumps([self.title, self.key])))

    def queue(self, **job_options):
        from .pipeline import add_job_ex

        for link in self.links:
            yield add_job_ex(link, on_queued=self.record, **job_options)

    def submit(self, **job_options):
        results = []
        try:
            for result in self.queue(**job_options):
                results.append(result)
        except sqlite3.Error as exc:
            from .core import app
            from . import heal
            app.logger.warning('bili_collection_queue_interrupted processed=%d expected=%d error=%s',
                               len(results), len(self.links), type(exc).__name__)
            heal.report('collection_queue', '合集入队', '合集入队未完成',
                        context={'owner': job_options.get('owner'), 'collection': self.key,
                                 'processed': len(results), 'expected': len(self.links),
                                 'exception': type(exc).__name__})
        return results, {'expected': len(self.links), 'processed': len(results),
                         'remaining': len(self.links) - len(results)}


def collection_receipt_text(receipt):
    expected, processed, remaining = (receipt[k] for k in ('expected', 'processed', 'remaining'))
    if remaining:
        return f'合集共 {expected} 集，已确认 {processed} 集，还有 {remaining} 集未确认入队，请重新提交原链接'
    return f'合集共 {expected} 集，已确认全部在列表中'


class _QuietLogger:
    def debug(self, message):
        pass

    warning = debug
    error = debug


def cache_key(owner, sub_key):
    return PREFIX + hashlib.sha256((owner + '\0' + sub_key).encode()).hexdigest()


def _valid_scope(owner, sub_key):
    return (isinstance(owner, str) and bool(owner) and isinstance(sub_key, str)
            and bool(re.fullmatch(r'(?:bilibili:\d+|youtube:.+)', sub_key)))


def video_key(value):
    """Normalize known platform keys/URLs without resolving arbitrary URLs."""
    value = str(value or '')
    if value.startswith('bilibili:'):
        return re.sub(r':p\d+$', ':p', value)
    if value.startswith('youtube:'):
        return value
    u = urlsplit(value)
    host = (u.hostname or '').lower().removeprefix('www.').removeprefix('m.')
    if host == 'bilibili.com' and (m := re.match(r'/video/(BV\w+|av\d+)', u.path)):
        return f'bilibili:{m[1]}:p'
    if host == 'youtu.be' and re.fullmatch(r'[\w-]{11}', u.path.strip('/')):
        return 'youtube:' + u.path.strip('/')
    if host == 'youtube.com':
        ident = (parse_qs(u.query).get('v') or [''])[0]
        m = re.match(r'/(?:shorts|live|embed)/([\w-]{11})(?:/|$)', u.path)
        ident = ident or (m[1] if m else '')
        if re.fullmatch(r'[\w-]{11}', ident):
            return 'youtube:' + ident
    return ''


def _numbered_families(entries):
    return sorted({family for entry in entries if (family := series_key(numbered_name(entry.get('title'))))})


def _native_identity(owner, sub_key, ident):
    return 'native:' + hashlib.sha256((owner + '\0' + sub_key + '\0' + ident).encode()).hexdigest()[:24]


def attach(jobs):
    """Decorate selected jobs with stable native names/identities, in place.

    IDs are looked up in one light query; the database's owner/subscription
    identity is authoritative even when a caller supplies incomplete job rows.
    The caller remains responsible for its normal per-video visibility filter.
    """
    if not jobs:
        return jobs
    ids = [job['id'] for job in jobs]
    rows = q("SELECT j.id,j.key,j.owner,j.title,json_extract(j.analysis,'$.library') library,s.key sub_key,"
             "k.v download_group,p.v multipart FROM jobs j LEFT JOIN subs s "
             "ON j.source='sub:'||s.id AND j.owner=s.owner AND s.platform IN ('bilibili','youtube') "
             "LEFT JOIN kv k ON k.k=?||j.id LEFT JOIN kv p ON j.key GLOB 'bilibili:*:p[0-9]*' "
             "AND p.k=?||substr(j.key,1,instr(j.key,':p')-1) WHERE j.id IN (SELECT value FROM json_each(?)) "
             "AND (s.id IS NOT NULL OR k.k IS NOT NULL OR p.k IS NOT NULL)", (BILI_DOWNLOAD_GROUP, MULTIPART, json.dumps(ids)))
    maps, matches, snapshots = {}, {}, {}

    def groups_for(scope):
        if scope not in snapshots:
            data = kv_get(cache_key(*scope), {})
            snapshots[scope] = data if data.get('owner') == scope[0] and data.get('sub_key') == scope[1] else {}
        return snapshots[scope]

    for row in rows:
        if row['multipart'] and row['owner']:
            parent = row['key'].rsplit(':p', 1)[0]
            matches[row['id']] = (json.loads(row['multipart']) or 'B 站分集 · ' + parent.split(':')[1],
                                  _native_identity(row['owner'], parent, 'multipart'))
        if row['download_group']:
            title, key = json.loads(row['download_group'])
            imported = re.fullmatch(r'bili-collection:([0-9]+):((?:season|series):[0-9]+)', key)
            if imported and row['owner']:
                scope = (row['owner'], 'bilibili:' + imported[1])
                group = groups_for(scope).get('groups', {}).get(imported[2], {})
                matches[row['id']] = (group.get('title') or title, _native_identity(*scope, imported[2]))
                continue
        scope = (row['owner'], row['sub_key'])
        if not _valid_scope(*scope):
            continue
        if scope not in maps:
            data = groups_for(scope)
            mapping, families = {}, {}
            if data:
                # A video can belong to several native playlists. The first
                # collection in the platform catalogue is its stable primary.
                order = [entry['id'] for entry in data.get('catalogue', [])]
                groups = data.get('groups', {})
                for ident in order:
                    group = groups.get(ident, {})
                    if not group.get('title'):
                        continue
                    identity = _native_identity(*scope, ident)
                    native = (group['title'], identity)
                    for key in group.get('members', []):
                        mapping.setdefault(key, native)
                    for family in group.get('families', []):
                        families[family] = native if family not in families else None
            maps[scope] = mapping, families
        mapping, families = maps[scope]
        key = video_key(row['key'])
        native = mapping.get(key)
        if not native and key and row['library'] in (None, '', 'Videos', 'TV'):
            # Creators sometimes publish the next numbered episode before
            # adding it to their playlist. Only one owned creator collection
            # may claim that exact title family; explicit membership wins.
            native = families.get(series_key(numbered_name(row['title'])))
        if native:
            matches[row['id']] = native
    for job in jobs:
        if job['id'] in matches:
            job['series'], job['series_key'] = matches[job['id']]
    return jobs


def _session():
    session = requests.Session()
    session.headers.update({'User-Agent': UA, 'Referer': 'https://space.bilibili.com/', 'Accept': 'application/json'})
    if COOKIES.exists():
        try:
            jar = http.cookiejar.MozillaCookieJar(str(COOKIES))
            jar.load(ignore_discard=True, ignore_expires=True)
            for cookie in jar:
                if cookie.domain.lstrip('.').endswith('bilibili.com'):
                    session.cookies.set_cookie(cookie)
        except (OSError, http.cookiejar.LoadError):
            pass
    return session


def _bili_get(session, endpoint, params):
    response = session.get('https://api.bilibili.com/' + endpoint, params=params, timeout=(8, 15))
    response.raise_for_status()
    body = response.json()
    if body.get('code') != 0 or not isinstance(body.get('data'), dict):
        raise ValueError('B站合集元数据暂不可用')
    return body['data']


def _bili_catalogue(sub, page):
    mid = sub['key'].split(':', 1)[1]
    if not mid.isdecimal():
        raise ValueError('B站账号无效')
    with _session() as session:
        data = _bili_get(session, 'x/polymer/web-space/seasons_series_list',
                         {'mid': mid, 'page_num': page, 'page_size': BILI_CATALOGUE_SIZE})['items_lists']
    out = []
    for kind, field in (('season', 'seasons_list'), ('series', 'series_list')):
        for entry in data.get(field) or []:
            meta = entry.get('meta') or {}
            ident = str(meta.get('season_id' if kind == 'season' else 'series_id') or '')
            title = str(meta.get('name') or meta.get('title') or '').strip()
            if not ident.isdecimal() or not title:
                continue
            archives = [v for v in entry.get('archives') or [] if re.fullmatch(r'BV\w+', str(v.get('bvid') or ''))]
            members = [f"bilibili:{v['bvid']}:p" for v in archives]
            total = meta.get('total')
            out.append({'id': kind + ':' + ident, 'title': title[:500],
                        'members': members, 'families': _numbered_families(archives),
                        'complete': type(total) is int and total == len(members)})
    total = int(data.get('page', {}).get('total') or 0)
    return out, bool(out) and page * BILI_CATALOGUE_SIZE < total


def _bili_members(sub, group, page, metadata=None):
    mid = sub['key'].split(':', 1)[1]
    kind, ident = group['id'].split(':', 1)
    if not mid.isdecimal() or not ident.isdecimal() or kind not in ('season', 'series'):
        raise ValueError('B站合集无效')
    endpoint = 'x/polymer/web-space/seasons_archives_list' if kind == 'season' else 'x/series/archives'
    params = {'mid': mid, 'season_id': ident, 'page_num': page, 'page_size': BILI_MEMBER_SIZE} if kind == 'season' else {
        'mid': mid, 'series_id': ident, 'pn': page, 'ps': BILI_MEMBER_SIZE}
    with _session() as session:
        data = _bili_get(session, endpoint, params)
    if not isinstance(data.get('archives'), list) or not isinstance(data.get('page'), dict):
        raise ValueError('B站合集分页暂不可用')
    total = int(data.get('page', {}).get('total') or 0)
    if metadata is not None:
        meta = data.get('meta') or {}
        metadata['title'] = metadata.get('title') or meta.get('name') or meta.get('title')
        metadata['total'] = total
    archives = [v for v in data.get('archives') or [] if re.fullmatch(r'BV\w+', str(v.get('bvid') or ''))]
    members = [f"bilibili:{v['bvid']}:p" for v in archives]
    return members, bool(members) and page * BILI_MEMBER_SIZE < total, _numbered_families(archives)


def _bili_collection_destination(url):
    parsed = urlsplit(url)
    if parsed.scheme not in ('http', 'https'):
        raise ValueError('请粘贴 B 站合集分享链接')
    if parsed.netloc.lower() == 'b23.tv':
        # Only request the known shortener. Parse its destination without following it.
        with requests.head(url, allow_redirects=False, timeout=6, headers={'User-Agent': UA}) as response:
            location = response.headers.get('Location')
            if not response.is_redirect or not location:
                raise ValueError('B 站短链接暂时无法展开，请重试')
        parsed = urlsplit(urljoin(url, location))
    if parsed.scheme not in ('http', 'https'):
        raise ValueError('请粘贴 B 站合集分享链接')
    return parsed


def bili_collection_download(url):
    """Return a complete collection snapshot, or None for ordinary links."""
    from .pipeline import bili_view

    if urlsplit(url).netloc.lower() not in (
            'b23.tv', 'www.bilibili.com', 'm.bilibili.com', 'bilibili.com', 'space.bilibili.com'):
        return None
    try:
        parsed = _bili_collection_destination(url)
    except requests.RequestException as exc:
        raise ValueError('B 站短链展开失败，请稍后重试') from exc
    host = parsed.netloc.lower()
    query = parse_qs(parsed.query)
    metadata = {}
    if host in ('www.bilibili.com', 'm.bilibili.com', 'bilibili.com'):
        video = re.fullmatch(r'/video/(BV[0-9A-Za-z]{10}|av[0-9]+)/?', parsed.path)
        if not video or query.get('share_from') != ['season']:
            return None
        info = bili_view(video[1], tries=1)
        if not info:
            raise ValueError('暂时无法读取 B 站视频信息，请检查链接或稍后重试')
        season = info.get('ugc_season') or {}
        if not season:
            raise ValueError('这个视频没有可下载的 B 站合集')
        mid = str(season.get('mid') or (info.get('owner') or {}).get('mid') or '')
        group = 'season:' + str(season.get('id') or '')
        metadata['title'] = season.get('title')
        expected = season.get('ep_count')
        entries = [ep.get('bvid') for section in season.get('sections') or []
                   for ep in section.get('episodes') or []]
        if (type(expected) is int and len(entries) == expected
                and all(isinstance(bvid, str) and re.fullmatch(r'BV[0-9A-Za-z]{10}', bvid) for bvid in entries)
                and len(set(entries)) == expected):
            return _bili_download(mid, group, metadata, entries)
    elif host == 'space.bilibili.com':
        path = re.fullmatch(r'/([0-9]+)/(?:lists(?:/([0-9]+))?|channel/collectiondetail)/?', parsed.path)
        ident = (path[2] if path else None) or (query.get('sid') or [''])[0]
        if not path or not ident.isdecimal():
            return None
        mid = path[1]
        kind = (query.get('type') or ['season'])[0]
        group, expected = kind + ':' + ident, None
    else:
        return None

    if type(expected) is int and expected > BILI_DOWNLOAD_MAX:
        raise ValueError(f'单次最多添加 {BILI_DOWNLOAD_MAX} 集')
    members = {}
    for page in range(1, BILI_DOWNLOAD_MAX // BILI_MEMBER_SIZE + 2):
        try:
            keys, more, _ = _bili_members({'key': 'bilibili:' + mid}, {'id': group}, page, metadata)
        except (ValueError, requests.RequestException) as exc:
            raise ValueError(f'B 站合集目录读取失败（第 {page} 页），尚未加入下载队列') from exc
        total = metadata.get('total')
        if expected is None:
            expected = total
        if total is None or total != expected:
            raise ValueError('B 站合集目录总数不一致，尚未加入下载队列')
        if expected > BILI_DOWNLOAD_MAX:
            raise ValueError(f'单次最多添加 {BILI_DOWNLOAD_MAX} 集')
        if not keys or (page > 1 and all(key in members for key in keys)):
            raise ValueError('B 站返回的合集分集不完整，请稍后重试')
        members.update(dict.fromkeys(keys))
        if not more:
            if type(expected) is int and len(members) != expected:
                raise ValueError('B 站返回的合集分集不完整，请稍后重试')
            return _bili_download(mid, group, metadata, [key.split(':')[1] for key in members])
    raise ValueError(f'单次最多添加 {BILI_DOWNLOAD_MAX} 集')


def _bili_download(mid, group, metadata, entries):
    entries = list(dict.fromkeys(entries))
    if not entries:
        raise ValueError('这个 B 站合集没有可下载的视频')
    if len(entries) > BILI_DOWNLOAD_MAX:
        raise ValueError(f'单次最多添加 {BILI_DOWNLOAD_MAX} 集')
    kind, ident = group.split(':', 1)
    if not mid.isdecimal() or not ident.isdecimal():
        raise ValueError('B 站合集编号无效')
    title = str(metadata.get('title') or '').strip()[:500] or f'B 站合集 {ident}'
    return BiliDownload(f'bili-collection:{mid}:{kind}:{ident}', title,
                        ['https://www.bilibili.com/video/' + bvid for bvid in entries])


def _youtube(url, page):
    import yt_dlp
    opts = {'quiet': True, 'no_warnings': True, 'extract_flat': True, 'skip_download': True,
            'logger': _QuietLogger(),
            'socket_timeout': 12, 'retries': 1, 'extractor_retries': 1,
            'playliststart': (page - 1) * PAGE_SIZE + 1, 'playlistend': page * PAGE_SIZE}
    # yt-dlp writes its cookie jar on exit; metadata refresh uses a private copy.
    with tempfile.TemporaryDirectory(prefix='native-series-') as directory:
        if COOKIES.exists():
            cookie = Path(directory) / 'cookies.txt'
            cookie.write_bytes(COOKIES.read_bytes()); cookie.chmod(0o600)
            opts['cookiefile'] = str(cookie)
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
        if not isinstance(info, dict) or 'entries' not in info:
            raise ValueError('YouTube 播放列表暂不可用')
        raw = list(info.get('entries') or [])
        entries = [entry for entry in raw if entry]
    return entries, len(raw) == PAGE_SIZE


def _youtube_catalogue(sub, page):
    u = urlsplit(sub['url'])
    channel = re.match(r'^/(@[^/?#]+|channel/[\w-]+|c/[^/?#]+|user/[^/?#]+)(?:/|$)', u.path)
    if (u.hostname or '').lower() not in ('youtube.com', 'www.youtube.com') or not channel:
        raise ValueError('YouTube 频道地址无效')
    entries, more = _youtube('https://www.youtube.com/' + channel[1] + '/playlists', page)
    out = []
    for entry in entries:
        ident = str(entry.get('id') or '')
        title = str(entry.get('title') or '').strip()
        if re.fullmatch(r'[\w-]{12,100}', ident) and title:
            out.append({'id': ident, 'title': title[:500], 'members': [], 'complete': False})
    return out, more


def _youtube_members(sub, group, page):
    ident = group['id']
    if not re.fullmatch(r'[\w-]{12,100}', ident):
        raise ValueError('YouTube 播放列表无效')
    entries, more = _youtube('https://www.youtube.com/playlist?list=' + ident, page)
    entries = [entry for entry in entries if re.fullmatch(r'[\w-]{11}', str(entry.get('id') or ''))]
    return ['youtube:' + entry['id'] for entry in entries], more, _numbered_families(entries)


_ACTIVE_SUB = 'id=:id AND owner=:owner AND key=:key AND platform=:platform AND url IS :url AND paused=0'
_CURRENT_CHECK = _ACTIVE_SUB + ' AND schedule_version=:schedule_version'


def _subscription_changed(sub, data):
    return (sub.get('checked') or 0) > data.get('subscription_checked', 0)


def sync_sub(sub):
    """One catalogue page and two playlist pages per turn, with durable cursors.

    Large channels continue next turn. A failed refresh retains every last
    successful membership; only a completed replacement removes old members.
    """
    if sub['platform'] not in ('bilibili', 'youtube') or not _valid_scope(sub['owner'], sub['key']):
        return
    sub = dict(sub)
    current = q('SELECT schedule_version,checked FROM subs WHERE ' + _ACTIVE_SUB, sub, one=True)
    if current is None or sub.get('schedule_version', current['schedule_version']) != current['schedule_version']:
        return
    sub.update(current)  # callers with older subscription dictionaries inherit the current generation
    key = cache_key(sub['owner'], sub['key'])
    data = kv_get(key, {})
    if data.get('owner') != sub['owner'] or data.get('sub_key') != sub['key']:
        data = {'owner': sub['owner'], 'sub_key': sub['key'], 'groups': {}, 'catalogue': [], 'catalog_due': 0}
    if _subscription_changed(sub, data):
        # Following a creator can discover videos while the daily snapshot is
        # still fresh. Refresh membership promptly, retaining the last known
        # groups until replacement pages finish. New uploads can shift pages.
        data.update(subscription_checked=sub['checked'], catalog_due=0, catalog_page=1)
        data.pop('catalog_work', None)
        for group in data['groups'].values():
            group['updated'] = 0
            group.pop('pending', None)
    now = time.time()
    catalogue = _bili_catalogue if sub['platform'] == 'bilibili' else _youtube_catalogue
    members = _bili_members if sub['platform'] == 'bilibili' else _youtube_members
    try:
        if data.get('catalog_due', 0) <= now:
            if not q('SELECT 1 FROM subs WHERE ' + _CURRENT_CHECK, sub, one=True):
                return
            page = data.get('catalog_page', 1)
            entries, more = catalogue(sub, page)
            work = {group['id']: group for group in data.get('catalog_work', [])}
            for entry in entries:
                work[entry['id']] = {'id': entry['id'], 'title': entry['title']}
                old = data['groups'].get(entry['id'], {})
                data['groups'][entry['id']] = {**old, 'title': entry['title'], 'members': old.get('members', [])}
                if entry['complete']:
                    data['groups'][entry['id']].update(members=entry['members'], families=entry.get('families', []), updated=now)
                    data['groups'][entry['id']].pop('pending', None)
            data['catalog_work'] = list(work.values())
            if more:
                data['catalog_page'] = page + 1
                # Initial pages can already be used while the rest are fetched.
                known = {group['id']: group for group in data.get('catalogue', [])}
                data['catalogue'] = list({**known, **work}.values())
            else:
                data['catalogue'] = data.pop('catalog_work')
                data['catalog_page'] = 1
                data['catalog_due'] = now + REFRESH
                data['groups'] = {group['id']: data['groups'][group['id']] for group in data['catalogue']}
        for _ in range(2):
            due = sorted((group for group in data['catalogue'] if data['groups'][group['id']].get('updated', 0) + REFRESH <= now
                          and data['groups'][group['id']].get('retry_at', 0) <= now),
                         key=lambda group: (not bool(data['groups'][group['id']].get('pending')), data['groups'][group['id']].get('updated', 0), group['id']))
            if not due:
                break
            if not q('SELECT 1 FROM subs WHERE ' + _CURRENT_CHECK, sub, one=True):
                return
            group = due[0]; stored = data['groups'][group['id']]
            pending = stored.get('pending') or {'page': 1, 'members': []}
            try:
                fresh, more, fresh_families = members(sub, group, pending['page'])
            except Exception as exc:
                stored.update(retry_at=now + RETRY, error=type(exc).__name__)
                continue
            stored.pop('error', None); stored.pop('retry_at', None)
            accumulated = list(dict.fromkeys(pending['members'] + fresh))
            accumulated_families = sorted(set(pending.get('families', []) + fresh_families))
            if more:
                if not fresh or not set(fresh) - set(pending['members']):
                    raise ValueError('平台重复返回同一页，稍后重试')
                stored['pending'] = {'page': pending['page'] + 1, 'members': accumulated, 'families': accumulated_families}
                stored['members'] = list(dict.fromkeys(stored.get('members', []) + accumulated))
                stored['families'] = sorted(set(stored.get('families', []) + accumulated_families))
            else:
                stored.update(members=accumulated, families=accumulated_families, updated=now)
                stored.pop('pending', None)
        data.pop('error', None)
        unfinished = data.get('catalog_due', 0) <= now or any(group.get('updated', 0) + REFRESH <= now for group in data['groups'].values())
        data['next'] = now + (30 if unfinished else 3600)
    except Exception as exc:
        # Keep only the exception class: extractor messages can contain cookies,
        # signed URLs, or private platform metadata.
        data['error'] = type(exc).__name__
        data['next'] = now + RETRY
    # The check and write share a statement: pause/resume, deletion or account
    # changes while the final page was loading cannot publish an old snapshot.
    q('INSERT OR REPLACE INTO kv(k,v) SELECT :cache_key,:cache_data FROM subs WHERE ' + _CURRENT_CHECK,
      {**sub, 'cache_key': key, 'cache_data': json.dumps(data)})


def move_owner(old, new):
    """Called during account migration, before old subscriptions are removed."""
    if old == new:
        return
    for sub in q('SELECT key FROM subs WHERE owner=?', (old,)):
        if not _valid_scope(old, sub['key']) or not isinstance(new, str) or not new:
            continue
        previous = cache_key(old, sub['key']); data = kv_get(previous, {})
        if data.get('owner') != old:
            continue
        target = cache_key(new, sub['key']); current = kv_get(target, {})
        if current.get('owner') == new and current.get('sub_key') == sub['key']:
            # A merged account may already follow this creator. Preserve the
            # most recently completed group snapshots from either account.
            groups = current.setdefault('groups', {})
            for ident, group in data.get('groups', {}).items():
                if ident not in groups or group.get('updated', 0) > groups[ident].get('updated', 0):
                    groups[ident] = group
            catalogue = {group['id']: group for group in current.get('catalogue', [])}
            for group in data.get('catalogue', []):
                catalogue.setdefault(group['id'], group)
            current['catalogue'] = list(catalogue.values())
            kv_set(target, current)
        else:
            data['owner'] = new; kv_set(target, data)
        q('DELETE FROM kv WHERE k=?', (previous,))


def loop():
    restored = False
    next_titles = 0
    while True:
        try:
            if not restored:
                restore_multipart()
                restored = True
            if next_titles <= time.time():
                next_titles = time.time() + 300
                refresh_multipart_titles()
            for row in q("SELECT id,owner,key,platform,url,checked,schedule_version FROM subs "
                         "WHERE paused=0 AND platform IN ('bilibili','youtube') ORDER BY id"):
                sub = dict(row)
                if not _valid_scope(sub['owner'], sub['key']):
                    continue
                data = kv_get(cache_key(sub['owner'], sub['key']), {})
                if data.get('next', 0) <= time.time() or (_subscription_changed(sub, data) and not data.get('error')):
                    sync_sub(sub)
        except Exception:
            # Database contention/restart should not terminate future refreshes.
            pass
        time.sleep(30)
