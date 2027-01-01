# -*- coding: utf-8 -*-

import hashlib
import json
import os
import time
import uuid

import xbmcaddon
import xbmcvfs

CACHE_TTL_SECONDS = 900
CACHE_MAX_AGE_SECONDS = 24 * 60 * 60
CACHE_MAX_FILES = 5000


def _profile_path():
    addon = xbmcaddon.Addon()
    return xbmcvfs.translatePath(addon.getAddonInfo('profile'))


def _ensure_directory(path):
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        pass


def conditional_headers(cached):
    headers = cached.get('headers', {}) if isinstance(cached, dict) else {}
    if not isinstance(headers, dict):
        return {}
    result = {}
    for name in headers:
        if not isinstance(name, str):
            continue
        lower_name = name.lower()
        if lower_name == 'etag':
            result['If-None-Match'] = headers[name]
        elif lower_name == 'last-modified':
            result['If-Modified-Since'] = headers[name]
    return result


def _safe_headers(headers):
    """Persist only validators; never cookies or auth-related headers."""
    result = {}
    for name, value in dict(headers or {}).items():
        if name.lower() in ('etag', 'last-modified'):
            result[name] = value
    return result


class Cache:
    def __init__(self):
        self.directory = os.path.join(_profile_path(), 'cache')
        _ensure_directory(self.directory)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def _path(self, key):
        digest = hashlib.sha256(key.encode('utf-8')).hexdigest()
        return os.path.join(self.directory, digest + '.json')

    def get(self, key):
        path = self._path(key)
        if not os.path.isfile(path):
            return None
        try:
            with open(path, 'r', encoding='utf-8') as cache_file:
                cached = json.load(cache_file)
            if not isinstance(cached, dict) or 'blob' not in cached:
                return None
            age = time.time() - cached.get('timestamp', 0)
            cached['fresh'] = 0 <= age < CACHE_TTL_SECONDS
            return cached
        except (OSError, IOError, ValueError, TypeError):
            return None

    def _write(self, path, cached):
        temporary_path = '{}.{}.{}.tmp'.format(path, os.getpid(), uuid.uuid4().hex)
        with open(temporary_path, 'w', encoding='utf-8') as cache_file:
            json.dump(cached, cache_file)
        os.replace(temporary_path, path)

    def set(self, key, blob, headers):
        path = self._path(key)
        if isinstance(blob, bytes):
            blob = blob.decode('utf-8', 'ignore')
        try:
            cached = {
                'timestamp': time.time(),
                'blob': blob if isinstance(blob, str) else json.dumps(blob),
                'headers': _safe_headers(headers)
            }
            self._write(path, cached)
            self._prune_maybe()
        except (OSError, IOError, TypeError, ValueError):
            return

    def touch(self, key, headers):
        path = self._path(key)
        if not os.path.isfile(path):
            return
        try:
            with open(path, 'r', encoding='utf-8') as cache_file:
                cached = json.load(cache_file)
            cached['timestamp'] = time.time()
            merged = dict(cached.get('headers') or {})
            merged.update(_safe_headers(headers))
            cached['headers'] = merged
            self._write(path, cached)
        except (OSError, IOError, ValueError, TypeError):
            return

    _last_prune = 0

    def _prune_maybe(self):
        now = time.time()
        if now - Cache._last_prune < 300:
            return
        Cache._last_prune = now
        self._prune()

    def _prune(self):
        try:
            entries = []
            now = time.time()
            for name in os.listdir(self.directory):
                if name.endswith('.tmp'):
                    # Orphan from an interrupted write.
                    path = os.path.join(self.directory, name)
                    try:
                        if now - os.path.getmtime(path) > 3600:
                            os.remove(path)
                    except OSError:
                        pass
                    continue
                if not name.endswith('.json'):
                    continue
                path = os.path.join(self.directory, name)
                try:
                    modified = os.path.getmtime(path)
                except OSError:
                    continue
                if now - modified > CACHE_MAX_AGE_SECONDS:
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                else:
                    entries.append((modified, path))
            entries.sort()
            for _, path in entries[:-CACHE_MAX_FILES] if len(entries) > CACHE_MAX_FILES else []:
                try:
                    os.remove(path)
                except OSError:
                    pass
        except OSError:
            return
