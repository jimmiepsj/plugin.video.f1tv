# -*- coding: utf-8 -*-
"""Background service: camera keymap, playback hint, session keep-alive
."""
import json
import os
import re
import threading
import time
from urllib.parse import urlparse

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

ADDON = xbmcaddon.Addon()
KEYMAP_FILE = 'f1tv_cameras.xml'
# NotifyAll reaches the service Monitor directly: no plugin startup,
# no sign-in round-trip before the menu can open.
ACTION = 'NotifyAll(plugin.video.f1tv,select_camera)'


def keymap_xml(key):
    """Empty key disables the camera shortcut entirely (keyboard+remote)."""
    if not key:
        return ('<?xml version="1.0" encoding="UTF-8"?>\n<keymap>\n</keymap>\n')
    key = {'0': 'zero', '1': 'one', '2': 'two', '3': 'three',
           '4': 'four', '5': 'five', '6': 'six', '7': 'seven',
           '8': 'eight', '9': 'nine'}.get(key, key)
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<keymap>']
    for window in ('FullscreenVideo', 'VideoOSD'):
        lines.append('    <{}>'.format(window))
        lines.append('        <keyboard>')
        lines.append('            <{0}>{1}</{0}>'.format(key, ACTION))
        lines.append('        </keyboard>')
        lines.append('        <remote>')
        lines.append('            <yellow>{}</yellow>'.format(ACTION))
        lines.append('        </remote>')
        lines.append('    </{}>'.format(window))
    lines.append('</keymap>')
    return '\n'.join(lines) + '\n'


def configured_key():
    key = (ADDON.getSetting('camera_key') or '').strip().lower()
    return key if re.fullmatch(r'[a-z0-9_]+', key) else ''


def write_keymap():
    folder = xbmcvfs.translatePath('special://profile/keymaps/')
    path = os.path.join(folder, KEYMAP_FILE)
    content = keymap_xml(configured_key())
    try:
        unchanged = False
        if os.path.exists(path):
            try:
                with open(path, 'r', encoding='utf-8') as handle:
                    unchanged = handle.read() == content
            except (OSError, UnicodeDecodeError):
                pass
        if not unchanged:
            os.makedirs(folder, exist_ok=True)
            with open(path, 'w', encoding='utf-8') as handle:
                handle.write(content)
        xbmc.executebuiltin('ReloadKeymaps')
    except OSError as error:
        xbmc.log('F1 TV: could not write the camera keymap: {}'.format(error),
                 xbmc.LOGERROR)


def _credentials_configured():
    return bool((ADDON.getSetting('username') or '').strip()
                and ADDON.getSetting('password'))


_JOBS_LOCK = threading.RLock()


class _BackgroundJob:
    """Periodic job with failure backoff, run off the service loop.
    Jobs share one lock: they must never touch the saved session at
    the same time."""

    def __init__(self, name, interval, function):
        self.name = name
        self.interval = interval
        self.function = function
        self.next_run = 0
        self.failures = 0
        self.running = False
        self.lock = _JOBS_LOCK
        self.state_lock = threading.Lock()

    def tick(self):
        now = time.time()
        with self.state_lock:
            if self.running or now < self.next_run:
                return
            if not _credentials_configured():
                self.next_run = now + 300
                return
            self.running = True
            try:
                threading.Thread(target=self._run_locked, daemon=True).start()
            except Exception:
                self.running = False
                self.next_run = now + 300
            return

    def _run_locked(self):
        with self.lock:
            self._run()

    def _run(self):
        try:
            self.function()
            self.failures = 0
            delay = self.interval
        except Exception as error:
            self.failures += 1
            delay = min(self.interval * (2 ** self.failures), 600)
            xbmc.log('F1 TV: {} failed ({}); retrying in {}s.'.format(
                self.name, error, delay), xbmc.LOGERROR)
        with self.state_lock:
            self.running = False
            self.next_run = time.time() + delay


def _keep_session_fresh():
    """Renew the saved session before it expires, so opening a video
    never waits on a sign-in or token refresh."""
    folder = xbmcvfs.translatePath(
        'special://profile/addon_data/plugin.video.f1tv/')
    try:
        with open(os.path.join(folder, 'f1tv_session.json'),
                  encoding='utf-8') as handle:
            session = json.load(handle)
    except (OSError, ValueError):
        return
    if not isinstance(session, dict):
        return
    expires_at = session.get('expires_at')
    if isinstance(expires_at, (int, float)) \
            and not isinstance(expires_at, bool) \
            and expires_at - time.time() > 900:
        return
    from resources.lib import cameras
    cameras.renew_session()
    xbmc.log('F1 TV: session renewed in the background.', xbmc.LOGINFO)



class SettingsMonitor(xbmc.Monitor):
    def onNotification(self, sender, method, data):
        if sender == 'plugin.video.f1tv' and method.endswith('select_camera'):
            from resources.lib import cameras
            cameras.switch_camera()

    def onSettingsChanged(self):
        global ADDON
        ADDON = xbmcaddon.Addon()
        write_keymap()


class PlaybackHint(xbmc.Player):
    def onAVStarted(self):
        # Ambient/natural sound (no narration) is the default audio
        # whenever the stream offers it.
        try:
            window = xbmcgui.Window(10000)
            saved = json.loads(window.getProperty('f1tv.playback') or '{}')
            if not isinstance(saved, dict) or not saved.get('content_id'):
                return
            if urlparse(self.getPlayingFile()).path != saved.get('path'):
                return
            streams = self.getAvailableAudioStreams() or []
            for index, name in enumerate(streams):
                label = (name or '').lower()
                if 'commentary' in label and 'no commentary' not in label:
                    continue
                if 'narra' in label and 'sem narra' not in label:
                    continue
                if any(word in label for word in (
                        'ambient', 'natural', 'ambiente', 'fx',
                        'no commentary', 'sem narra', 'trackside',
                        'pit lane', 'effects')):
                    self.setAudioStream(index)
                    xbmc.log('F1 TV ambient audio selected: {}'.format(name),
                             xbmc.LOGINFO)
                    break
        except Exception:
            pass

    def onPlayBackStarted(self):
        try:
            window = xbmcgui.Window(10000)
            saved = json.loads(window.getProperty('f1tv.playback') or '{}')
            cameras = json.loads(window.getProperty('f1tv.cameras') or '{}')
            if not isinstance(saved, dict) or not isinstance(cameras, dict):
                return
            content_id = saved.get('content_id')
            if not content_id or not cameras.get('extra'):
                return
            if window.getProperty('f1tv.hint_shown_for') == str(content_id):
                return
            if urlparse(self.getPlayingFile()).path != saved.get('path'):
                return
            key = (ADDON.getSetting('camera_key') or '').strip().upper()
            if not key:
                return
            window.setProperty('f1tv.hint_shown_for', str(content_id))
            xbmcgui.Dialog().notification(
                'F1 TV',
                (ADDON.getLocalizedString(40029) or
                 'Cameras: press {} during playback.').format(key),
                '', 6000)
        except Exception:
            pass


if __name__ == '__main__':
    write_keymap()
    # Preload so the first key press does not pay the import cost.
    try:
        from resources.lib import cameras  # noqa: F401
    except Exception as error:
        xbmc.log('F1 TV: camera module preload failed: {}'.format(error),
                 xbmc.LOGERROR)
    monitor = SettingsMonitor()
    _hint_player = PlaybackHint()
    jobs = [
        _BackgroundJob('session renewal', 300, _keep_session_fresh),
    ]
    while not monitor.abortRequested():
        for job in jobs:
            try:
                job.tick()
            except Exception as error:
                xbmc.log('F1 TV: job tick failed: {}'.format(error),
                         xbmc.LOGERROR)
        if monitor.waitForAbort(30):
            break
