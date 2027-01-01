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


def keymap_xml(key, button_code=''):
    """Empty key disables the camera shortcut entirely (keyboard+remote).

    button_code is the raw code captured from the user's own remote or
    keyboard on first use, written as <key id="..."/> so any device works
    without a per-device mapping table.
    """
    if not key and not button_code:
        return ('<?xml version="1.0" encoding="UTF-8"?>\n<keymap>\n</keymap>\n')
    key = {'0': 'zero', '1': 'one', '2': 'two', '3': 'three',
           '4': 'four', '5': 'five', '6': 'six', '7': 'seven',
           '8': 'eight', '9': 'nine'}.get(key, key)
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<keymap>']
    for window in ('FullscreenVideo', 'VideoOSD'):
        lines.append('    <{}>'.format(window))
        lines.append('        <keyboard>')
        if key:
            lines.append('            <{0}>{1}</{0}>'.format(key, ACTION))
        if button_code:
            lines.append('            <key id="{}">{}</key>'.format(
                button_code, ACTION))
        lines.append('        </keyboard>')
        # A captured remote may report as remote/gamepad instead of
        # keyboard on Android/Google TV; bind the same raw code in
        # every device section so the button works either way.
        for device in ('remote', 'gamepad'):
            lines.append('        <{}>'.format(device))
            if device == 'remote' and key:
                lines.append('            <yellow>{}</yellow>'.format(ACTION))
            if button_code:
                lines.append('            <key id="{}">{}</key>'.format(
                    button_code, ACTION))
            lines.append('        </{}>'.format(device))
        lines.append('    </{}>'.format(window))
    lines.append('</keymap>')
    return '\n'.join(lines) + '\n'


def configured_key():
    key = (ADDON.getSetting('camera_key') or '').strip().lower()
    return key if re.fullmatch(r'[a-z0-9_]+', key) else ''


def configured_button_code():
    code = (ADDON.getSetting('camera_button_code') or '').strip()
    return code if re.fullmatch(r'-?\d+', code) else ''


class _ButtonCapture(xbmcgui.WindowDialog):
    """Modal prompt that records the next button the user presses."""

    # Buttons that must keep their job during playback; pressing one
    # during capture is ignored instead of mapped.
    _RESERVED_ACTIONS = frozenset((
        1, 2, 3, 4,      # arrows
        7,               # select/OK
        9, 10, 92,       # parent dir / previous menu / back
        11, 12, 13,      # pause, stop, play
        14, 15, 16, 17,  # skip next/previous, forward, rewind
        18, 19,          # fullscreen, info
        79, 80, 81, 82,  # play/pause and transport variants
        88, 89, 90, 91,  # volume/mute
        100, 101, 102, 103, 104, 105, 106, 107))  # mouse

    def __init__(self, title, text):
        super().__init__()
        self.code = None
        # Dark backdrop so the text stays readable over bright video.
        backdrop = xbmcgui.ControlImage(
            0, 0, 1920, 1080,
            'special://home/addons/plugin.video.f1tv/resources/'
            'skins/Default/media/rounded-mask.png')
        backdrop.setColorDiffuse('0xE6000000')
        self.addControl(backdrop)
        self.addControl(xbmcgui.ControlLabel(
            240, 420, 1440, 60, title, font='font24_title',
            textColor='0xFFFFFFFF', alignment=2))
        self.addControl(xbmcgui.ControlLabel(
            240, 490, 1440, 120, text, font='font16',
            textColor='0xFFCCCCCC', alignment=2))

    def onAction(self, action):
        if action.getId() in (10, 92):  # back / previous menu: cancel
            self.close()
            return
        if action.getId() in self._RESERVED_ACTIONS:
            return
        code = action.getButtonCode()
        if code:
            self.code = str(code)
            self.close()


def prompt_camera_button():
    """Ask once, on the first multicamera video, which button opens
    the camera menu; capture whatever the user's device sends."""
    dialog = _ButtonCapture(
        ADDON.getLocalizedString(40057) or 'Camera menu button',
        ADDON.getLocalizedString(40058) or
        'Press the remote or keyboard button you want to use to open '
        'the camera menu during playback. Press Back to skip.')
    timer = threading.Timer(30, dialog.close)
    timer.daemon = True
    timer.start()
    try:
        dialog.doModal()
    finally:
        timer.cancel()
    code = dialog.code
    del dialog
    return code


_MAP_LOCK = threading.Lock()


def map_camera_button():
    if not _MAP_LOCK.acquire(blocking=False):
        return
    try:
        _map_camera_button()
    finally:
        _MAP_LOCK.release()


def _map_camera_button():
    code = prompt_camera_button()
    # Asked once, whatever the outcome; only marked after the prompt
    # actually ran, so a failed thread does not burn the one chance.
    ADDON.setSetting('camera_button_prompted', 'true')
    if not code:
        return
    ADDON.setSetting('camera_button_code', code)
    write_keymap()
    xbmc.log('F1 TV: camera button mapped (code {}).'.format(code),
             xbmc.LOGINFO)
    xbmcgui.Dialog().notification(
        'F1 TV',
        ADDON.getLocalizedString(40059) or
        'Button mapped: it now opens the camera menu during playback.',
        '', 5000)


def write_keymap():
    folder = xbmcvfs.translatePath('special://profile/keymaps/')
    path = os.path.join(folder, KEYMAP_FILE)
    content = keymap_xml(configured_key(), configured_button_code())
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
        elif sender == 'plugin.video.f1tv' and method.endswith('remap_camera'):
            threading.Thread(target=map_camera_button, daemon=True).start()

    def onSettingsChanged(self):
        global ADDON
        ADDON = xbmcaddon.Addon()
        write_keymap()


def _prompt_when_cameras_ready(content_id):
    window = xbmcgui.Window(10000)
    for _ in range(20):
        time.sleep(0.5)
        try:
            cameras = json.loads(window.getProperty('f1tv.cameras') or '{}')
            saved = json.loads(window.getProperty('f1tv.playback') or '{}')
        except ValueError:
            return
        if str(saved.get('content_id')) != content_id:
            return
        if isinstance(cameras, dict) and cameras.get('extra'):
            map_camera_button()
            return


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
            if not content_id:
                return
            if not cameras.get('extra'):
                # Camera prefetch is async; wait for it briefly so the
                # first multicamera video still gets the prompt.
                if configured_button_code() or \
                        ADDON.getSetting('camera_button_prompted') == 'true':
                    return
                threading.Thread(target=_prompt_when_cameras_ready,
                                 args=(str(content_id),),
                                 daemon=True).start()
                return
            if urlparse(self.getPlayingFile()).path != saved.get('path'):
                return
            if not configured_button_code() and \
                    ADDON.getSetting('camera_button_prompted') != 'true':
                # First multicamera video: offer to map any button on
                # the user's own device. Asked once; remapping stays
                # available in the add-on settings.
                threading.Thread(target=map_camera_button,
                                 daemon=True).start()
                return
            if window.getProperty('f1tv.hint_shown_for') == str(content_id):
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
