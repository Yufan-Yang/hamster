"""Host observations for admin goals and opt-in playback preparation for visible media.

The goal runner verifies scope at every run. Only the existing, version-keyed browser
queue may write media here. No file cleanup, restarts or playback grants.
"""
import os
from pathlib import Path
import re
import shutil
import stat
import time

from . import core, library, media_access, media_metadata, playback_cache, read_connection


def _row(label, detail, item=None):
    row = {'label': label, 'detail': detail}
    if item:
        row.update(job=item['id'], part=item['part'], start=item['position'])
    return row


def _media_path(item):
    with read_connection.snapshot(seconds=2) as db:
        row = media_access._row(db, item['id'])
        paths = media_access._paths(db, row) if row and row['status'] in ('done', 'linked') else []
    part = item['part']
    if not 0 <= part < len(paths):
        raise ValueError('媒体不可用')
    return Path(paths[part])


def _disk():
    try:
        root = core.MEDIA
        if root.is_symlink() or not root.is_dir():
            return None
        if root.parent.parent == Path('/Volumes') and not root.parent.is_mount():
            return None
        return shutil.disk_usage(root)
    except OSError:
        return None


def _health(memory, items):
    now = time.time()
    audit = core.kv_get('health-audit:last', {}) or {}
    checked = audit.get('checked', 0)
    fresh = checked and 0 <= now - checked < 3600
    failures = {kind for kind, _ in audit.get('failures', [])}
    signals = []
    names = {'backend': '本机首页或接口', 'assets': '静态资源',
             'frontend': '页面执行', 'browser_audit': '浏览器巡检'}
    if not fresh:
        observed = '缺少一小时内的巡检记录'
    elif failures:
        observed = '、'.join(sorted({names.get(k, '其他检查') for k in failures})) + ' 异常'
        signals.append(observed)
    else:
        observed = '本机首页与任务接口检查通过'
    if checked:
        observed += time.strftime('（%m-%d %H:%M）', time.localtime(checked))
    rows = [_row('最近巡检', observed)]
    incidents = core.q("""SELECT kind, MAX(last) seen FROM incidents
                          WHERE kind IN ('backend','frontend','assets','browser_audit')
                          AND last BETWEEN ? AND ? GROUP BY kind ORDER BY seen DESC""", (now-86400, now))
    if incidents:
        detail = '、'.join(names[r['kind']] + time.strftime(' %H:%M', time.localtime(r['seen'])) for r in incidents)
        rows.append(_row('近 24 小时异常末次记录', detail + '。历史事件不代表此刻仍有故障。'))
    disk = _disk()
    if disk is None:
        signals.append('媒体目录不可用')
        rows.append(_row('媒体盘', '检查供电、连接与挂载，等待原盘就绪后复查。'))
    else:
        rows.append(_row('媒体盘', '目录可访问，剩余 ' + core.human(disk.free)))
        if items:
            item = items[0]
            try:
                with media_metadata.source_file(_media_path(item)) as source:
                    size = source['size']
                    began = time.monotonic()
                    length = min(65536, size)
                    if not size or any(len(os.pread(source['fd'], length, off)) != length
                                       for off in (0, size - length)):
                        raise ValueError('short read')
                    elapsed = (time.monotonic() - began) * 1000
                rows.append(_row('本机分段抽读', f'首尾各 {length} 字节，合计 {elapsed:.1f} 毫秒', item))
            except (OSError, ValueError):
                signals.append('所选媒体抽读失败')
                rows.append(_row('本机分段抽读', '请核对原文件是否移动或不可读。'))
    queue = core.q("""SELECT COUNT(*) n, MIN(created) oldest FROM tasks
                      WHERE kind IN ('compat_video','browser_remux','prepare_playback')
                      AND state='queued' AND COALESCE(not_before,0)<=?""", (now,), one=True)
    if queue['n']:
        age = max(0, int((now - queue['oldest']) // 60))
        rows.append(_row('播放准备队列', f"{queue['n']} 项等待，最早提交于 {age} 分钟前。"))
        if age >= 10:
            signals.append('播放准备任务积压')
    issue = '、'.join(signals)
    history = {}
    if issue:
        prior = memory if memory.get('issue') == issue else {}
        history = {'issue': issue, 'since': prior.get('since', now)}
        if prior:
            issue += time.strftime('（%m-%d %H:%M 起重复观测）', time.localtime(prior['since']))
    rows.append(_row('还缺哪些证据', '没有公网入口、手机缓冲和实际播放请求记录，无法追溯历史卡顿或确认播放恢复。'))
    return {'summary': issue or '现有观测不足以确定卡顿原因', 'rows': rows, 'memory': history}


def _reserve(text):
    requested = re.search(r'(?:留|需|准备|腾出|目标)\s*([0-9]{1,6}(?:\.\d{1,3})?)\s*([gmt])(?:i?b)?(?![a-z0-9])', text, re.I)
    if not requested:
        return 0
    return round(float(requested[1]) * (1 << {'m': 20, 'g': 30, 't': 40}[requested[2].lower()]))


def _cache_sample():
    """Count completed browser outputs only. Skip symlinks, hard links and partial files."""
    count = size = oldest = 0
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = None
    try:
        directory = os.open(core.MEDIA, flags)
        for name in ('.cache', 'play'):
            child = os.open(name, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        with os.scandir(directory) as files:
            for index, file in enumerate(files):
                if index >= 2048:
                    return '抽样 · ' + _cache_text(count, size, oldest)
                if not re.fullmatch(r'[a-f0-9]{64}(?:\.listen)?\.mp4', file.name):
                    continue
                info = file.stat(follow_symlinks=False)
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    count += 1
                    size += info.st_size
                    oldest = min(oldest or info.st_atime, info.st_atime)
        return _cache_text(count, size, oldest)
    except FileNotFoundError:
        return '尚无缓存或文件已变动，等待复查'
    except OSError:
        return '缓存目录暂时无法核验'
    finally:
        if directory is not None:
            os.close(directory)


def _cache_text(count, size, oldest):
    detail = f'{count} 个音轨及浏览器缓存，共 {core.human(size)}'
    if count:
        detail += time.strftime('，最早访问记录 %Y-%m-%d', time.localtime(oldest))
    return detail


def _space(goal):
    disk = _disk()
    if not disk:
        return {'summary': '媒体盘不可用，暂停估算', 'rows': [], 'memory': {}}
    pending = core.q("""SELECT COUNT(*) n FROM jobs WHERE status IN ('downloading','queued')
                        AND COALESCE(cancel,0)=0 AND ref IS NULL""", one=True)['n']
    recent = core.q("SELECT amount FROM usage WHERE kind='download' AND amount>0 ORDER BY id DESC LIMIT 100")
    reserve = _reserve(goal)
    detail = f'空闲 {core.human(disk.free)}，'
    detail += f'目标预留 {core.human(reserve)}' if reserve else '可在目标中指定「预留 50 GB」'
    rows = [_row('媒体盘', detail)]
    need = reserve
    if pending and recent:
        estimate = round(sum(row['amount'] for row in recent) * pending / len(recent))
        need += estimate
        rows.append(_row(f'下载中及排队 {pending} 项', f'按最近 {len(recent)} 项下载均值估算约 {core.human(estimate)}，未扣除已下载部分。'))
    elif pending:
        rows.append(_row('下载队列', f'{pending} 项，缺少历史样本，无法估算所需容量。'))
    else:
        rows.append(_row('下载队列', '暂无正在下载或排队的任务。'))
    rows.append(_row('可重建的播放缓存', _cache_sample() + '。重建需重新封装或编码音频。'))
    rows.append(_row('只读盘点', '缓存可能正在播放或被共享，未计为可释放空间。没有删除文件。'))
    if pending and not recent:
        summary = '队列占用未知，预留目标尚缺 ' + core.human(max(0, reserve - disk.free))
    elif need > disk.free:
        summary = '预计缺口 ' + core.human(need - disk.free)
    else:
        summary = '扣除预计下载及预留后剩余 ' + core.human(disk.free - need)
    return {'summary': summary, 'rows': rows, 'memory': {}}


def _probe(path, version):
    info = media_metadata.read_cached(path)
    if info and info['file_version'] == version:
        return info
    _, probe = media_metadata.inspect_file(path, version, timeout=4)
    return media_metadata.normalize_probe(probe, path.stat().st_size)


def _check(item, listen, config):
    path = _media_path(item)
    with media_metadata.source_file(path) as source:
        version = source['version']
        direct = not listen and path.suffix.lower() in library.BROWSER_DIRECT
        output = path if direct else library.browser_cache_path(version, listen)
        audio = listen or path.suffix.lower() in core.AUDIO_EXT
        if output.exists():
            with media_metadata.source_file(output) as artifact:
                info = _probe(output, artifact['version'])
                if not info['audio' if audio else 'video']:
                    return False, '缺少所需音轨' if audio else '缺少视频轨'
                media_metadata.ensure_unchanged(artifact, output)
            media_metadata.ensure_unchanged(source, path)
            return True, '原文件可读，支持直接请求' if direct else ('后台听音轨已验证' if listen else '浏览器封装已验证')
        if config.get('allow_prepare') is not True:
            return False, '需生成后台听音轨' if listen else '需生成浏览器播放版本'
        if core.q("SELECT 1 FROM watch WHERE updated>? AND done=0 LIMIT 1", (time.time()-30,), one=True):
            return False, '播放优先，稍后再准备'
        disk = _disk()
        if not disk or disk.free < source['size'] + (512 << 20):
            return False, '媒体盘不可用或剩余空间不足，暂缓准备'
        media_metadata.ensure_unchanged(source, path)
        authorized = config.get('authorized')
        if not callable(authorized) or not authorized():
            return False, '目标或授权发生变化，停止准备'
        entry = {'jid': item['id'], 'part': item['part'], 'version': version}
        _, state = playback_cache.request_remux(entry, listen=listen)
        if state == 'failed':
            return False, '上次准备失败，请检查源文件和音轨'
        return False, '等待复核产物' if state == 'ready' else '已进入播放准备队列，等待产物验证'


def _prepare(goal, config, items):
    listen = bool(re.search('后台听|后[台臺]播放音频|听课|音频|音轨|收听|只听|听接下|听下|听第|通勤听|手机上?听', goal))
    rows = []
    ready = 0
    for item in items[:6]:
        try:
            verified, detail = _check(item, listen, config)
            ready += verified
        except (OSError, ValueError):
            detail = '无法核验，请检查文件和媒体格式'
        rows.append(_row(item['title'], detail, item))
    if not rows:
        return {'summary': '请选择要准备的内容', 'rows': [], 'memory': {}}
    mode = '后台听' if listen else '视频'
    summary = f'{mode}服务端检查通过 {ready}/{len(rows)}，手机端待实测'
    if len(items) > len(rows):
        summary += '。本次只检查前 6 项'
    return {'summary': summary, 'rows': rows, 'memory': {}}


def run(kind, goal, config, memory, items):
    """Caller checks admin for health/space and resolves visible, unhidden items every time."""
    if kind == 'health':
        return _health(memory, items)
    if kind == 'space':
        return _space(goal)
    if kind == 'prepare':
        return _prepare(goal, config, items)
    raise ValueError('未知服务任务')
