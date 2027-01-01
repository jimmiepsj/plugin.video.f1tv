# -*- coding: utf-8 -*-
"""Camera switching while an F1 TV video is playing.

Nothing in here depends on the plugin's command line, so the background service
can call it directly: pressing the camera key sends a notification to the
service, which shows the list at once from data saved when playback started.
"""
import json
import time
from urllib.parse import quote, urlparse

import xbmc
import xbmcgui

F1TV_IMAGE_BASE = 'https://f1tv.formula1.com/image-resizer/image'
_PLAYBACK = 'f1tv.playback'
_CAMERAS = 'f1tv.cameras'
_busy = False


def _image_url(picture, width=640, height=360):
    """The API sends an image id in pictureUrl; Kodi needs a full URL."""
    if not isinstance(picture, str) or not picture.strip():
        return ''
    picture = picture.strip()
    if picture.lower().startswith(('http://', 'https://')):
        return picture
    return '{}/{}?w={}&h={}&q=HI&o=L'.format(
        F1TV_IMAGE_BASE, quote(picture.lstrip('/'), safe='/'), width, height)


def _set_video_info(list_item, info):
    get_video_tag = getattr(list_item, 'getVideoInfoTag', None)
    if not callable(get_video_tag):
        list_item.setInfo('video', info)
        return
    video_tag = get_video_tag()
    if video_tag is None:
        list_item.setInfo('video', info)
        return

    fields = {
        'title': ('setTitle', str),
        'plot': ('setPlot', str),
        'year': ('setYear', int),
        'genre': ('setGenres', lambda value: [value] if isinstance(value, str) else value),
        'mediatype': ('setMediaType', str)
    }
    setters = []
    for key, (method_name, convert) in fields.items():
        value = info.get(key)
        if value is None:
            continue
        method = getattr(video_tag, method_name, None)
        if not callable(method):
            list_item.setInfo('video', info)
            return
        try:
            value = convert(value)
        except (TypeError, ValueError):
            if key == 'year':
                continue
            raise
        setters.append((method, value))

    for method, value in setters:
        method(value)


def _camera_label(stream, fallback_title=''):
    if stream['type'] == 'obc' and stream['driver']:
        label = stream['driver']
        if stream['team']:
            label += ' ({})'.format(stream['team'])
        if stream['number']:
            label += ' #{}'.format(stream['number'])
        return label
    return stream['title'] or fallback_title


def _apply_quality(play_item, get_setting):
    """Quality choice from the add-on settings.

    Adaptive mode leaves InputStream Adaptive's global settings alone (it
    starts at an estimated bandwidth and ramps up, which is why 1080p takes
    a while to appear). Fixed modes start at the chosen resolution.
    """
    try:
        quality = str(get_setting('quality') or '1')
    except Exception:
        quality = '1'
    fixed = {'1': '1080p', '2': '720p'}.get(quality)
    if fixed:
        play_item.setProperty('inputstream.adaptive.stream_selection_type', 'fixed-res')
        play_item.setProperty('inputstream.adaptive.chooser_resolution_max', fixed)
        play_item.setProperty('inputstream.adaptive.chooser_resolution_secure_max', fixed)


def build_play_item(get_setting, stream_url, manifest_type='hls', entitlement_token=None,
                    start_offset=0, label=None, image=None):
    manifest_type = (manifest_type or 'hls').lower()
    play_item = xbmcgui.ListItem(path=stream_url)
    play_item.setProperty('IsPlayable', 'true')
    # InputStream Adaptive for both: native HLS probing in Kodi
    # walks every variant/audio/subtitle rendition and took ~6.5s
    # to open the first stream (log 2026-12-28); ISA opens the
    # manifest directly at the fixed quality.
    play_item.setProperty('inputstream', 'inputstream.adaptive')

    if manifest_type == 'mpd':
        license_key = ('https://v3.license.tiled.media/renew'
                       '|Referer=https://f1tv.formula1.com/'
                       '&Origin=https://f1tv.formula1.com')
        if entitlement_token:
            license_key += '&EntitlementToken=' + quote(entitlement_token, safe='')
            license_key += '&X-Entitlement-Token=' + quote(entitlement_token, safe='')
        license_key += '|R{SSM}|JBlicense'
        play_item.setProperty('inputstream.adaptive.license_type', 'com.widevine.alpha')
        play_item.setProperty('inputstream.adaptive.license_key', license_key)

    if entitlement_token and manifest_type == 'mpd':
        # Only the DASH fallback needs the entitlement on manifest/segments.
        # The HLS playlist URL is signed and plays without any header.
        headers = 'X-Entitlement-Token={}&EntitlementToken={}'.format(
            quote(entitlement_token, safe=''), quote(entitlement_token, safe='')
        )
        play_item.setProperty('inputstream.adaptive.manifest_headers', headers)
        play_item.setProperty('inputstream.adaptive.stream_headers', headers)
    _apply_quality(play_item, get_setting)

    if start_offset and start_offset > 5:
        play_item.setProperty('StartOffset', str(int(start_offset)))
    if label:
        play_item.setLabel(label)
        _set_video_info(play_item, {'title': label, 'genre': 'Motorsport', 'mediatype': 'video'})
    if image:
        play_item.setArt({'thumb': image, 'icon': image, 'fanart': image})
    return play_item


def _remember_playback(content_id, stream_url, channel_id=None):
    """Remember which F1 TV stream is playing, so a camera switch can tell it apart
    from any other media and knows which camera is on."""
    try:
        xbmcgui.Window(10000).setProperty(_PLAYBACK, json.dumps({
            'content_id': str(content_id),
            'path': urlparse(stream_url).path,
            'channel_id': str(channel_id) if channel_id else ''
        }))
    except Exception:
        pass


def _fetch_cameras(api, content_id):
    data = api.getModernStreams(content_id)
    return {
        'content_id': str(content_id),
        'picture': data.get('picture'),
        'extra': [
            {'label': _camera_label(stream), 'channel_id': stream['channel_id']}
            for stream in data.get('streams', [])
            if stream['channel_id'] and not stream.get('default')
        ]
    }


def prefetch_cameras(api, content_id):
    """Save the session's cameras when playback starts, so the key press needs no
    network access. Returns how many extra cameras there are."""
    try:
        last = getattr(api, 'last_streams', None)
        if isinstance(last, dict) and last.get('content_id') == str(content_id):
            data = last['data']
            cameras = {
                'content_id': str(content_id),
                'picture': data.get('picture'),
                'extra': [
                    {'label': _camera_label(stream), 'channel_id': stream['channel_id']}
                    for stream in data.get('streams', [])
                    if stream['channel_id'] and not stream.get('default')
                ]
            }
        else:
            cameras = _fetch_cameras(api, content_id)
        try:
            playing = json.loads(
                xbmcgui.Window(10000).getProperty(_PLAYBACK) or '{}')
        except ValueError:
            playing = {}
        if isinstance(playing, dict) and playing.get('content_id') \
                and playing['content_id'] != str(content_id):
            return 0
        xbmcgui.Window(10000).setProperty(_CAMERAS, json.dumps(cameras))
        return len(cameras['extra'])
    except Exception as error:
        xbmc.log('F1 TV camera prefetch failed for {}: {}'.format(content_id, error), xbmc.LOGERROR)
        return 0


def _cached_cameras(content_id):
    try:
        cameras = json.loads(xbmcgui.Window(10000).getProperty(_CAMERAS) or '{}')
    except ValueError:
        return None
    if not isinstance(cameras, dict) \
            or cameras.get('content_id') != str(content_id) \
            or not isinstance(cameras.get('extra'), list):
        return None
    cameras['extra'] = [
        entry for entry in cameras['extra']
        if isinstance(entry, dict) and entry.get('label')
        and entry.get('channel_id')
    ]
    if not cameras['extra']:
        return None
    return cameras


def _new_api():
    import xbmcaddon
    from resources.lib.F1TVParser.F1TV_Minimal_API import F1TV_API
    api = F1TV_API()
    api.setLanguage(xbmc.getLanguage(format=xbmc.ISO_639_1))
    addon = xbmcaddon.Addon()
    username = addon.getSetting('username').strip()
    password = addon.getSetting('password')
    if username and password:
        api.login(username, password)
    return api


def renew_session():
    """Force one session renewal (used by the background keep-alive)."""
    import xbmcaddon
    from resources.lib.F1TVParser.F1TV_Minimal_API import F1TV_API
    api = F1TV_API()
    api.setLanguage(xbmc.getLanguage(format=xbmc.ISO_639_1))
    addon = xbmcaddon.Addon()
    api.account_manager.username = addon.getSetting('username').strip()
    api.account_manager.password = addon.getSetting('password')
    api.account_manager.refreshSession(force=True, adopt=False)
    return api


def _localized(string_id, fallback):
    try:
        import xbmcaddon
        return xbmcaddon.Addon().getLocalizedString(string_id) or fallback
    except Exception:
        return fallback


def switch_camera():
    """Show the cameras of the session being played and switch to the chosen one,
    keeping the current position."""
    global _busy
    if _busy:
        return
    _busy = True
    try:
        _switch_camera()
    except Exception as error:
        xbmc.log('F1 TV camera switch failed: {}'.format(error),
                 xbmc.LOGERROR)
    finally:
        _busy = False


def _switch_camera():
    import xbmcaddon
    notify = xbmcgui.Dialog().notification
    player = xbmc.Player()
    try:
        saved = json.loads(xbmcgui.Window(10000).getProperty(_PLAYBACK) or '{}')
        playing = player.isPlayingVideo() and urlparse(player.getPlayingFile()).path == saved.get('path')
    except Exception:
        saved, playing = {}, False
    if not isinstance(saved, dict):
        saved, playing = {}, False
    content_id = saved.get('content_id')
    if not playing or not content_id:
        # The key is mapped globally in fullscreen; stay silent for other media.
        return
    menu_started = time.time()

    api = None
    cameras = _cached_cameras(content_id)
    if cameras is None:
        # not saved at playback start: look it up now (slower)
        try:
            api = _new_api()
            cameras = _fetch_cameras(api, content_id)
            if cameras.get('extra'):
                try:
                    xbmcgui.Window(10000).setProperty(_CAMERAS, json.dumps(
                        dict(cameras, content_id=str(content_id))))
                except Exception:
                    pass
        except Exception as error:
            xbmc.log('F1 TV camera lookup failed for {}: {}'.format(content_id, error), xbmc.LOGERROR)
            cameras = {'picture': None, 'extra': []}
    if not cameras['extra']:
        notify('F1 TV', _localized(40048, 'No extra cameras for this video.'), '', 3000)
        return

    current = saved.get('channel_id') or None
    entries = [(_localized(40049, 'Main feed'), None)] + [(c['label'], c['channel_id']) for c in cameras['extra']]
    labels = [('> ' if channel == current else '') + label for label, channel in entries]
    preselect = next((i for i, (_, channel) in enumerate(entries) if channel == current), 0)
    xbmc.log('F1 TV camera menu ready in {:.3f}s (cached={}).'.format(
        time.time() - menu_started, cameras is not None and api is None), xbmc.LOGINFO)
    choice = xbmcgui.Dialog().select(_localized(40050, 'Camera'), labels, preselect=preselect)
    if choice < 0 or entries[choice][1] == current:
        return
    label, channel = entries[choice]

    position = player.getTime()
    try:
        total = player.getTotalTime()
    except Exception:
        total = 0
    # Live/DVR has no fixed total: join at the live edge instead of
    # seeking by elapsed time. VOD keeps the current position.
    if not total:
        position = 0
    switch_started = time.time()
    try:
        api = api or _new_api()
        stream_url, manifest_type, entitlement_token = \
            api.getModernManifest(content_id, channel)
    except Exception as error:
        xbmc.log('F1 TV camera switch failed: {}'.format(error), xbmc.LOGERROR)
        notify('F1 TV', _localized(40055, 'Could not switch camera.'), '', 4000)
        return
    if channel and getattr(api, 'last_channel_fallback', False):
        notify('F1 TV', _localized(40051, 'Selected camera unavailable; playing the main feed.'),
               '', 5000)
    xbmc.log('F1 TV camera manifest lookup took {:.3f}s.'.format(
        time.time() - switch_started), xbmc.LOGINFO)
    xbmc.log('F1 TV camera switch: content_id={} channel_id={} manifest={} position={:.0f}'.format(
        content_id, channel, manifest_type, position), xbmc.LOGINFO)
    if not stream_url or manifest_type not in ('mpd', 'hls'):
        notify('F1 TV', _localized(40052, 'This camera is unavailable.'), '', 4000)
        return
    try:
        if not player.isPlayingVideo() or \
                urlparse(player.getPlayingFile()).path != saved.get('path'):
            return
        if position:
            position = player.getTime()
    except Exception:
        return
    item = build_play_item(xbmcaddon.Addon().getSetting, stream_url, manifest_type,
                           entitlement_token, position, label, _image_url(cameras.get('picture')))
    _remember_playback(content_id, stream_url,
                       channel if manifest_type == 'hls' and not getattr(
                           api, 'last_channel_fallback', False) else None)
    player.play(stream_url, item)
