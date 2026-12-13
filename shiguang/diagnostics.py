"""Remove transport credentials before an error crosses a persistence boundary."""
import re
import logging

_URL = re.compile(r"(?:https?|wss?|socks5h?|ftp)://[^\s<>\"']+|magnet:\?[^\s<>\"']+",re.I)
# Transport libraries sometimes show only the request target, including a signed query.
_QUERY = re.compile(r"[^\s<>\"']*(?:\?|%3f)[^\s<>\"']+",re.I)
_SECRET = re.compile(r"((?:[\"']?)(?:auth[_-]?key|access[_-]?token|refresh[_-]?token|token|signature|sig|sign|secret|password|passwd|credential|api[_-]?key|x-amz-[\w-]+|x-goog-[\w-]+)(?:[\"']?)\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;&}\]]+)",re.I)
_HEADER = re.compile(r"\b(authorization|proxy-authorization|cookie|set-cookie)\s*[:=][^\r\n]+",re.I)


def redact(error):
    text = str(error)
    text = _HEADER.sub(lambda m:m[1]+': [已隐藏]',text)
    text = _URL.sub('[链接]',text)
    text = _QUERY.sub('[请求参数已隐藏]',text)
    return _SECRET.sub(lambda m:m[1]+'[已隐藏]',text)


class DownloadLogger:
    """yt-dlp must sanitize messages before its own logger writes stderr."""
    def debug(self, message):
        pass  # quiet download mode does not persist extractor debug messages

    def warning(self, message):
        logging.getLogger('shiguang.download').warning('%s',redact(message))

    def error(self, message):
        logging.getLogger('shiguang.download').error('%s',redact(message))
