"""Versioned rich media metadata. Callers authorize a record before using its path.

Probe execution and browser negotiation are separate: cache reads never run
ffprobe, and publishing requires the version captured before background work.
"""
from contextlib import contextmanager
import errno
import hashlib
import json
import math
import os
import sqlite3
from pathlib import Path
import stat
import subprocess
import tempfile
import time


class MediaMetadataError(ValueError):
    pass


def number(value,integer=False):
    if isinstance(value,bool):return None
    try:result=float(value)
    except (ValueError,TypeError,OverflowError):return None
    if not math.isfinite(result) or result<0 or result>2**53:return None
    if integer:
        return int(result) if result.is_integer() else None
    return result


def text(value,limit=160):
    if not isinstance(value,str):return None
    from .diagnostics import redact
    value=''.join(char for char in value if ord(char)>=32 and ord(char)!=127).strip()
    return redact(value)[:limit] or None


def frame_rate(value):
    if not isinstance(value,str):return number(value)
    try:
        parts=value.split('/')
        if len(parts) not in (1,2):return None
        rate=float(parts[0])/(float(parts[1]) if len(parts)==2 else 1)
    except (ValueError,ZeroDivisionError,OverflowError):return None
    return rate if math.isfinite(rate) and 0<rate<=1000 else None


def normalize_probe(info,size):
    if not isinstance(info,dict) or not isinstance(info.get('streams'),list) or type(size)is not int or size<0:
        raise MediaMetadataError('invalid_probe')
    streams=info['streams']
    if len(streams)>128:raise MediaMetadataError('too_many_tracks')
    fmt=info.get('format') or {}
    if not isinstance(fmt,dict):raise MediaMetadataError('invalid_probe')
    data={'schema':1,'size':size,'duration':number(fmt.get('duration')),'bitrate':number(fmt.get('bit_rate'),True),
          'containers':[item for item in (text(fmt.get('format_name'),200) or '').split(',') if item],
          'video':[],'audio':[],'subtitles':[],'cover_art':False}
    indices=set()
    for stream in streams:
        if not isinstance(stream,dict):raise MediaMetadataError('invalid_track')
        index=stream.get('index')
        if type(index)is not int or not 0<=index<=100000 or index in indices:raise MediaMetadataError('invalid_track_index')
        indices.add(index);kind=stream.get('codec_type')
        disposition=stream.get('disposition') or {};tags=stream.get('tags') or {}
        if not isinstance(disposition,dict) or not isinstance(tags,dict):raise MediaMetadataError('invalid_track')
        if kind=='video' and disposition.get('attached_pic')==1:data['cover_art']=True;continue
        if kind not in ('video','audio','subtitle'):continue
        track={'index':index,'codec':text(stream.get('codec_name'),40),'codec_tag':text(stream.get('codec_tag_string'),40),'language':text(tags.get('language'),40),
               'title':text(tags.get('title')),'default':disposition.get('default')==1,'forced':disposition.get('forced')==1}
        if kind=='video':
            rotation=0
            for item in stream.get('side_data_list') or []:
                if isinstance(item,dict) and type(item.get('rotation'))in (int,float) and math.isfinite(item['rotation']):rotation=item['rotation']%360
            if not rotation:
                try:rotation=float(tags.get('rotate',0))%360
                except (ValueError,TypeError,OverflowError):rotation=0
            if not math.isfinite(rotation):rotation=0
            track.update(width=number(stream.get('width'),True),height=number(stream.get('height'),True),
                         profile=text(stream.get('profile'),80),level=number(stream.get('level'),True),
                         pixel_format=text(stream.get('pix_fmt'),40),frame_rate=frame_rate(stream.get('avg_frame_rate') or stream.get('r_frame_rate')),
                         rotation=rotation,bitrate=number(stream.get('bit_rate'),True))
            data['video'].append(track)
        elif kind=='audio':
            track.update(profile=text(stream.get('profile'),80),sample_format=text(stream.get('sample_fmt'),40),channels=number(stream.get('channels'),True),sample_rate=number(stream.get('sample_rate'),True),
                         channel_layout=text(stream.get('channel_layout'),80),bitrate=number(stream.get('bit_rate'),True))
            data['audio'].append(track)
        else:data['subtitles'].append(track)
    if not data['video'] and not data['audio']:raise MediaMetadataError('no_audio_or_video')
    if data['duration'] is None:
        values=[number(stream.get('duration')) for stream in streams]
        data['duration']=max((value for value in values if value is not None),default=None)
    return data


def _version(path,info):
    values=[str(path),info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns]
    return hashlib.sha256(json.dumps(values,separators=(',',':')).encode()).hexdigest()


@contextmanager
def source_file(value,root=None):
    """Anchor each component at an opened managed root; deny symlink replacement."""
    if not isinstance(value,(str,Path)) or '\x00' in str(value):raise MediaMetadataError('media_unavailable')
    if root is None:
        from . import core
        root=core.MEDIA
    handles=[];opened=False
    try:
        configured=Path(os.path.abspath(root));base=configured.resolve(strict=True)
        lexical=Path(os.path.abspath(value))
        if lexical.is_relative_to(configured):parts=lexical.relative_to(configured).parts
        elif lexical.is_relative_to(base):parts=lexical.relative_to(base).parts
        else:raise MediaMetadataError('outside_managed_media')
        path=base.joinpath(*parts)
        if not parts:raise MediaMetadataError('not_a_media_file')
        directory=os.open(base,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW);handles.append(directory)
        for part in parts[:-1]:
            directory=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=directory);handles.append(directory)
        fd=os.open(parts[-1],os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=directory);handles.append(fd)
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):raise MediaMetadataError('not_a_media_file')
        opened=True
        yield {'fd':fd,'path':str(path),'version':_version(path,info),'size':info.st_size}
    except OSError as error:
        # PermissionError from the caller's authorization block is not a file
        # open error; preserve it so the route can return its normal denial.
        if opened:raise
        if error.errno==errno.ELOOP:raise MediaMetadataError('symlink_not_allowed') from error
        raise MediaMetadataError('media_unavailable') from error
    finally:
        for fd in reversed(handles):
            try:os.close(fd)
            except OSError:pass


def file_stat(source):
    try:return os.fstat(source['fd'])
    except OSError as error:raise MediaMetadataError('media_unavailable') from error


def ensure_unchanged(source,path,root=None):
    if _version(source['path'],file_stat(source))!=source['version']:raise MediaMetadataError('source_changed')
    with source_file(path,root) as current:
        if current['version']!=source['version']:raise MediaMetadataError('source_changed')


def inspect_file(path,expected_version=None,root=None,stop=None,timeout=30):
    """Background-only bounded ffprobe; open media by inherited file descriptor.

    Only local media demuxers are enabled. Playlist/concat/network inputs cannot
    cause reads of external URLs or unrelated files. No request handler calls
    this function; callers publish only after checking the returned version.
    """
    if type(timeout) not in (int,float) or not math.isfinite(timeout) or not 0<timeout<=120:
        raise ValueError('invalid_probe_timeout')
    cancelled=lambda:stop is not None and stop.is_set()
    if cancelled():raise MediaMetadataError('probe_cancelled')
    with source_file(path,root) as source:
        if expected_version is not None and source['version']!=expected_version:raise MediaMetadataError('source_changed')
        formats='mov,matroska,webm,mp3,wav,flac,ogg,avi,mpegts,mpeg,asf,aac,ac3,eac3,aiff,ape,amr'
        command=['ffprobe','-v','error','-protocol_whitelist','file,pipe','-format_whitelist',formats,
                 '-probesize','8388608','-analyzeduration','10000000','-show_format','-show_streams',
                 '-of','json','/dev/fd/'+str(source['fd'])]
        with tempfile.TemporaryFile() as output,tempfile.TemporaryFile() as errors:
            try:
                process=subprocess.Popen(command,stdin=subprocess.DEVNULL,stdout=output,stderr=errors,pass_fds=(source['fd'],))
            except OSError as error:raise MediaMetadataError('probe_unavailable') from error
            started=time.monotonic()
            try:
                while True:
                    if cancelled():raise MediaMetadataError('probe_cancelled')
                    if time.monotonic()-started>timeout:raise MediaMetadataError('probe_timeout')
                    if os.fstat(output.fileno()).st_size>262144 or os.fstat(errors.fileno()).st_size>65536:
                        raise MediaMetadataError('probe_output_too_large')
                    code=process.poll()
                    if code is not None:break
                    time.sleep(.02)
                if code:raise MediaMetadataError('probe_failed')
                output.seek(0)
                try:info=json.loads(output.read(262145))
                except (ValueError,UnicodeError):raise MediaMetadataError('invalid_probe') from None
                normalize_probe(info,source['size'])
                ensure_unchanged(source,path,root)
                return source['version'],info
            finally:
                if process.poll() is None:process.kill()
                process.wait()


def install(db):
    db.execute('''CREATE TABLE IF NOT EXISTS media_metadata_cache(path TEXT NOT NULL,version TEXT NOT NULL,
        data TEXT NOT NULL,updated REAL NOT NULL,PRIMARY KEY(path,version))''')
    db.execute('CREATE INDEX IF NOT EXISTS media_metadata_age ON media_metadata_cache(updated)')


def cached(db,path,root=None):
    with source_file(path,root) as source:
        row=db.execute('SELECT data FROM media_metadata_cache WHERE path=? AND version=?',(source['path'],source['version'])).fetchone()
        if not row:return None
        try:data=json.loads(row[0])
        except (ValueError,TypeError):return None
        fields={'schema','size','duration','bitrate','containers','video','audio','subtitles','cover_art'}
        if not isinstance(data,dict) or set(data)!=fields or data.get('schema')!=1 or data.get('size')!=source['size']:return None
        ensure_unchanged(source,path,root)
        return {**data,'file_version':source['version']}


def read_cached(path):
    """Foreground cache-only lookup; never takes the shared writer lock."""
    from . import read_connection
    try:
        db=read_connection.connection()
        if db is not None:return cached(db,path)
        with read_connection.media_handle() as db:return cached(db,path)
    except (MediaMetadataError,sqlite3.OperationalError):return None


def prepare(path,expected_version,probe,root=None):
    """Validate filesystem and encode metadata before acquiring a DB writer."""
    with source_file(path,root) as source:
        if source['version']!=expected_version:raise MediaMetadataError('source_changed')
        data=normalize_probe(probe,source['size']);encoded=json.dumps(data,ensure_ascii=False,allow_nan=False)
        if len(encoded.encode())>131072:raise MediaMetadataError('metadata_too_large')
        ensure_unchanged(source,path,root)
        return {'path':source['path'],'version':source['version'],'encoded':encoded,'data':data,'mtime':file_stat(source).st_mtime}


def store(db,prepared):
    """DB-only publish of an immutable version; cache reads verify that version."""
    path=prepared['path'];version=prepared['version']
    db.execute('INSERT OR REPLACE INTO media_metadata_cache VALUES(?,?,?,?)',(path,version,prepared['encoded'],time.time()))
    db.execute('DELETE FROM media_metadata_cache WHERE path=? AND version NOT IN (SELECT version FROM media_metadata_cache WHERE path=? ORDER BY updated DESC LIMIT 2)',(path,path))
    return {'file_version':version,**prepared['data']}


def publish(db,path,expected_version,probe,root=None):
    """Background-only publish; original bytes and caller transaction stay intact."""
    return store(db,prepare(path,expected_version,probe,root))
