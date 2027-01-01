try:
    from . import AccountManager
except ImportError:
    import AccountManager
import json
import xbmc
from urllib.parse import urlencode, urlparse
import uuid
import re
import threading
import time
import unicodedata

from resources.lib.kodicache import Cache, conditional_headers

REQUEST_TIMEOUT = (5, 30)
_NON_CACHEABLE_MARKERS = ('CONTENT/PLAY', 'FEATURESTEERING', '/USER/', '/CONTENT/VIDEO/')

def _is_cacheable(endpoint):
    return not any(marker in endpoint for marker in _NON_CACHEABLE_MARKERS)


def _normalize_home_title(title):
    if not isinstance(title, str):
        return ''
    normalized = unicodedata.normalize('NFKD', title.lower())
    normalized = ''.join(
        character for character in normalized
        if not unicodedata.combining(character)
    )
    return re.sub(r'[^a-z0-9]+', '', normalized)


def _is_home_survey_title(title):
    return _normalize_home_title(title) in (
        'pesquisadaf1tv', 'f1tvpesquisa', 'f1tvsurvey',
        'f1tvsatisfaction', 'satisfaction'
    )


def _home_title_key(title):
    normalized = _normalize_home_title(title)
    aliases = {
        'documentaries': 'documentaries',
        'documentarios': 'documentaries',
        'shows': 'shows',
        'programas': 'shows',
        'mylist': 'mylist',
        'aminhalista': 'mylist',
        'minhalista': 'mylist'
    }
    return aliases.get(normalized, normalized)


def _is_search_title(title):
    if not isinstance(title, str):
        return False
    normalized = re.sub(r'[^a-z0-9]+', '', title.lower())
    return normalized in (
        'search', 'searchf1tv', 'pesquisa', 'pesquisanaf1tv',
        'procura', 'procuranaf1tv', 'procurar', 'procurarf1tv',
        'procurarnaf1tv'
    )


def _is_search_action(action):
    if not isinstance(action, dict):
        return False
    href = action.get('href')
    uri = action.get('uri')
    for value in (href, uri):
        if not isinstance(value, str):
            continue
        path = urlparse(value).path.rstrip('/').lower()
        if path == '/search' or '/page/search/' in path:
            return True
    return False

__MODERN_API_HEADERS__ = {
    'User-Agent': (
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
        '(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36 Edg/158.0.0.0'
    ),
    'X-F1-Device-Info': (
        'device=web;screen=browser;os=windows;browser=edge;browserVersion=158;'
        'osVersion=11;appVersion=55.1.6;playerVersion=8.212.0;p=false;tms=1'
    )
}

def find_manifest_url(value, _depth=0):
    """Find an MPD or manifest URL in a variable-shaped DASH response."""
    if _depth > 12:
        return None
    if isinstance(value, dict):
        for key in ('manifestUrl', 'manifestURL', 'mpdUrl', 'mpdURL'):
            manifest_url = value.get(key)
            if isinstance(manifest_url, str) and manifest_url:
                return manifest_url
        generic_url = value.get('url')
        if isinstance(generic_url, str):
            lowered_url = generic_url.lower()
            if '.mpd' in lowered_url or 'manifest.dash' in lowered_url:
                return generic_url
        for nested in value.values():
            manifest_url = find_manifest_url(nested, _depth + 1)
            if manifest_url:
                return manifest_url
    elif isinstance(value, list):
        for nested in value:
            manifest_url = find_manifest_url(nested, _depth + 1)
            if manifest_url:
                return manifest_url
    return None


__TV_API_ENDPOINTS__ = {
    "video_catalog": "/4.0/R/POR/WEB_DASH/ALL/CONTENT/VIDEO/{content_id}/PRO/2",
    "dash_feature_steering": "/3.0/R/POR/WEB_DASH/ALL/FEATURESTEERING/PRO/2",
    "hls_play": "/3.0/R/POR/WEB_HLS/ALL/CONTENT/PLAY",
    "home_menu": "/2.0/R/POR/WEB_DASH/ALL/MENU/PRO/2",
    "home_page": "/2.0/R/POR/WEB_DASH/ALL/PAGE/{page_id}/PRO/2",
    "search": "/2.0/R/POR/WEB_DASH/ALL/PAGE/SEARCH/VOD/PRO/2"
}


class F1TV_API:
    """ Main API Object - is used to retrieve API information """

    def callAPI(self, endpoint, params=None, force_refresh=False):
        segment = getattr(self, 'language_segment', 'POR')
        endpoint = endpoint.replace('/POR/', '/{}/'.format(segment))
        if not endpoint.startswith('/') or endpoint.startswith('//'):
            xbmc.log('F1 TV: refusing non-absolute API endpoint', xbmc.LOGERROR)
            return None
        complete_url = 'https://f1tv.formula1.com' + endpoint

        def request_headers(extra=None):
            merged = {}
            get_auth = getattr(self.account_manager, 'getAuthHeaders', None)
            if callable(get_auth):
                merged.update(get_auth())
            merged['CorrelationId'] = 'WEB-{0}'.format(uuid.uuid4())
            merged.setdefault('Referer', 'https://f1tv.formula1.com/')
            merged.setdefault('Origin', 'https://f1tv.formula1.com')
            if (
                '/CONTENT/VIDEO/' in endpoint
                or endpoint.endswith('FEATURESTEERING/PRO/2')
                or endpoint.endswith('CONTENT/PLAY')
            ):
                merged.update(__MODERN_API_HEADERS__)
            if extra:
                merged.update(extra)
            return merged

        def do_request(extra_headers=None):
            session = self.account_manager.getSession()
            return session.get(
                complete_url, params=params,
                headers=request_headers(extra_headers), timeout=REQUEST_TIMEOUT, allow_redirects=False
            )

        def parse_response(response):
            try:
                return response.json()
            except ValueError:
                xbmc.log(
                    'F1 TV API returned HTTP {} for {}; refreshing '
                    'the session once.'.format(
                        r.status_code, endpoint.split('?', 1)[0]),
                    xbmc.LOGWARNING
                )
                return None

        # GET, with cache only for catalog/menu/search style responses.
        # Playback, steering and user responses carry signed URLs and
        # entitlement tokens and are never written to disk.
        cacheable = _is_cacheable(endpoint)
        username = (getattr(getattr(self, 'account_manager', None), 'username', '') or '').strip().lower()
        if params:
            url_with_parameters = "{}?{}".format(complete_url, urlencode(params))
        else:
            url_with_parameters = complete_url
        cache_key = '{}|{}'.format(username, url_with_parameters)

        with Cache() as c:
            cached = c.get(cache_key) if cacheable else None
            if cached and time.time() - cached.get('timestamp', 0) > 24 * 3600:
                cached = None
            if cached and cached.get('fresh') and not force_refresh:
                try:
                    return json.loads(cached['blob'])
                except (ValueError, TypeError, KeyError):
                    cached = None
            extra = conditional_headers(cached) if cached else None
            try:
                r = do_request(extra)
            except Exception:
                if cached:
                    self._mark_stale_served()
                    try:
                        return json.loads(cached['blob'])
                    except (ValueError, TypeError, KeyError):
                        pass
                raise
            if r.status_code == 304 and not cached:
                # Stale validator from somewhere else: retry unconditional.
                r = do_request()
            if r.status_code in (401, 403) and getattr(
                    self.account_manager, 'refreshSession', None):
                xbmc.log(
                    'F1 TV API returned HTTP {} for {}; refreshing the session once.'.format(
                        r.status_code, endpoint.split('?', 1)[0]
                    ), xbmc.LOGWARNING
                )
                try:
                    refresh = self.account_manager.refreshSession
                    try:
                        refresh(force=True)
                    except TypeError:
                        refresh()
                    r = do_request(extra)
                except Exception:
                    if cached:
                        self._mark_stale_served()
                        try:
                            return json.loads(cached['blob'])
                        except (ValueError, TypeError, KeyError):
                            pass
                    raise
                if r.status_code == 304 and not cached:
                    r = do_request()
            if r.status_code == 200:
                parsed = parse_response(r)
                if (parsed is None or (isinstance(parsed, dict)
                        and parsed.get('resultObj') is None)) and getattr(
                        self.account_manager, 'refreshSession', None) \
                        and not getattr(getattr(self, '_envelope_local', None), 'retried', False):
                    # Session may have expired behind a 200 envelope:
                    # renew once and retry before serving stale.
                    local = getattr(self, '_envelope_local', None)
                    if local is None:
                        local = self._envelope_local = threading.local()
                    try:
                        local.retried = True
                        refresh = self.account_manager.refreshSession
                        try:
                            refresh(force=True)
                        except TypeError:
                            refresh()
                        return self.callAPI(endpoint, params=params,
                                            force_refresh=force_refresh)
                    except Exception:
                        pass
                    finally:
                        local.retried = False
                if parsed is None or (isinstance(parsed, dict)
                        and not parsed.get('resultObj')):
                    # Invalid/empty envelope: never cache it over a
                    # good stale copy.
                    if cached:
                        self._mark_stale_served()
                        try:
                            return json.loads(cached['blob'])
                        except (ValueError, TypeError, KeyError):
                            pass
                    return None
                if cacheable:
                    # Signed playback URLs must never reach disk, even
                    # if a page/search payload embeds them.
                    # Always cache the stripped form: marker scans can
                    # be evaded by key variants/escapes.
                    blob = json.dumps(
                        F1TV_API._strip_playback_urls(parsed))
                    c.set(cache_key, blob, r.headers)
                return parsed
            if r.status_code == 304 and cached:
                c.touch(cache_key, r.headers)
                try:
                    return json.loads(cached['blob'])
                except (ValueError, TypeError, KeyError):
                    return None
            xbmc.log(
                'F1 TV API request failed with HTTP {} for {}'.format(
                    r.status_code, endpoint.split('?', 1)[0]
                ), xbmc.LOGWARNING
            )
            if cached:
                self._mark_stale_served()
                try:
                    return json.loads(cached['blob'])
                except (ValueError, TypeError, KeyError):
                    pass
            return None

    @property
    def last_channel_fallback(self):
        local = getattr(self, '_fallback_local', None)
        return bool(getattr(local, 'value', False)) if local else False

    @last_channel_fallback.setter
    def last_channel_fallback(self, value):
        local = getattr(self, '_fallback_local', None)
        if local is None:
            local = self._fallback_local = threading.local()
        local.value = bool(value)

    def _mark_stale_served(self):
        self._stale_count = getattr(self, '_stale_count', 0) + 1

    def _stale_was_served(self):
        local = getattr(self, '_stale_local', None)
        snapshot = getattr(local, 'snapshot', None) if local else None
        if snapshot is None:
            return False
        return getattr(self, '_stale_count', 0) != snapshot

    def _clear_stale_served(self):
        local = getattr(self, '_stale_local', None)
        if local is None:
            local = self._stale_local = threading.local()
        local.snapshot = getattr(self, '_stale_count', 0)

    def __init__(self):
        """ Initialize by creating AccountManager object"""
        self.language_segment = 'POR'
        self.last_streams = None
        self._fallback_local = threading.local()
        self._stale_local = threading.local()
        self._parsed_memory = {}
        self.account_manager = AccountManager.AccountManager()

    def login(self, username, password):
        """ Log in with supplied credentials."""
        return self.account_manager.login(username, password)

    def _parsed_cache_key(self, kind, identifier):
        username = (getattr(getattr(self, 'account_manager', None), 'username', '') or '').strip().lower()
        return 'parsed|{}|{}|{}|{}'.format(
            kind, username, getattr(self, 'language_segment', 'POR'), identifier)

    def _memory_key(self, kind, identifier):
        username = (getattr(getattr(self, 'account_manager', None), 'username', '')
                    or '').strip().lower()
        return (kind, username, str(identifier),
                getattr(self, 'language_segment', 'POR'))

    def _parsed_cache_age(self, kind, identifier):
        memory = getattr(self, '_parsed_memory', {})
        key = self._memory_key(kind, identifier)
        if key in memory:
            age = time.time() - memory[key][0]
            return age if age >= 0 else None
        try:
            with Cache() as cache:
                cached = cache.get(self._parsed_cache_key(kind, identifier))
            if cached:
                age = time.time() - cached.get('timestamp', 0)
                return age if age >= 0 else None
        except Exception:
            pass
        return None

    def _refresh_in_background(self, name, function):
        running = getattr(self, '_background_refreshes', None)
        if running is None:
            running = self._background_refreshes = set()
        lock = getattr(self, '_background_lock', None)
        if lock is None:
            lock = self._background_lock = threading.Lock()
        with lock:
            if name in running:
                return
            running.add(name)

        def run():
            try:
                function()
            except Exception as error:
                xbmc.log('F1 TV background refresh {} failed: {}'.format(
                    name, error), xbmc.LOGDEBUG)
            finally:
                running.discard(name)

        threading.Thread(target=run, daemon=True).start()

    def has_parsed_cache(self, kind, identifier, max_age=6 * 3600):
        return self._parsed_cache_get(kind, identifier, max_age=max_age) is not None

    def _parsed_cache_get(self, kind, identifier, max_age=None):
        memory = getattr(self, '_parsed_memory', None)
        if memory is None:
            memory = self._parsed_memory = {}
        key = self._memory_key(kind, identifier)
        entry = memory.get(key)
        if entry is not None:
            timestamp, value = entry
            limit = max_age if max_age is not None else 900
            if 0 <= time.time() - timestamp <= limit:
                return value
        try:
            with Cache() as cache:
                cached = cache.get(self._parsed_cache_key(kind, identifier))
            if not cached:
                return None
            if max_age is not None:
                age = time.time() - cached.get('timestamp', 0)
                if age < 0 or age > max_age:
                    return None
            elif not cached.get('fresh'):
                return None
            value = json.loads(cached['blob'])
            if len(memory) >= 64:
                memory.pop(next(iter(memory)), None)
            memory[key] = (cached.get('timestamp', time.time()), value)
            return value
        except Exception:
            return None

    def _parsed_cache_set(self, kind, identifier, value):
        value = self._strip_playback_urls(value)
        memory = getattr(self, '_parsed_memory', None)
        if memory is None:
            memory = self._parsed_memory = {}
        if len(memory) >= 64:
            memory.pop(next(iter(memory)), None)
        memory[self._memory_key(kind, identifier)] = (time.time(), value)
        try:
            with Cache() as cache:
                cache.set(self._parsed_cache_key(kind, identifier),
                          json.dumps(value), {})
        except Exception:
            pass

    @staticmethod
    def _strip_playback_urls(value, depth=0):
        if depth > 40:
            return None
        if isinstance(value, dict):
            stripped = {
                key: F1TV_API._strip_playback_urls(item, depth + 1)
                for key, item in value.items()
                if not isinstance(key, str) or not (
                    re.sub(r'[^a-z0-9]', '', key.lower()).endswith(
                        ('token', 'secret', 'apikey', 'password',
                         'passwd', 'cookie', 'credential',
                         'credentials', 'signature', 'playbackurl', 'key',
                         'manifesturl', 'signedurl'))
                    or re.sub(r'[^a-z0-9]', '', key.lower()) in (
                    'playbackurl', 'playback_url', 'manifesturl',
                    'mpdurl', 'mpd_url', 'hlsurl', 'hls_url', 'manifest_url',
                    'entitlementtoken', 'entitlement_token',
                    'ascendontoken', 'accesstoken', 'refreshtoken',
                    'authorization', 'token', 'access_token',
                    'refresh_token', 'ascendon_token', 'id_token',
                    'session_token', 'subscriptiontoken', 'auth_token',
                    'signedurl', 'streamurl', 'dashurl', 'videourl',
                    'signed_url', 'stream_url', 'dash_url', 'video_url',
                    'subscription_token', 'licenseurl', 'license_url',
                    'playbackurls', 'idtoken', 'sessiontoken',
                    'authtoken', 'bearertoken', 'jwt', 'apikey',
                    'cookie', 'sessionid', 'clientsecret',
                    'password', 'tokens', 'secret', 'privatekey',
                    'passwd', 'bearer', 'auth', 'cookies', 'setcookie',
                    'xapikey', 'entitlement', 'ascendon', 'pwd'))
            }
            # Camera streams may carry their channelId only inside the
            # signed playbackUrl: keep the id, drop the URL.
            if not stripped.get('channelId'):
                for key, item in value.items():
                    if isinstance(key, str) and key.lower() == 'playbackurl' \
                            and isinstance(item, str):
                        match = re.search(r'[?&]channelId=(\d+)', item)
                        if match:
                            stripped['channelId'] = match.group(1)
            return stripped
        if isinstance(value, list):
            return [F1TV_API._strip_playback_urls(item, depth + 1)
                    for item in value]
        if isinstance(value, str) and (
                any(marker in value.lower() for marker in
                    ('.m3u8', '.mpd', 'manifest.dash', '%2em3u8',
                     '%2empd', 'signature=', 'token=', 'hdnts='))
                or re.match(r'eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.',
                            value)):
            return None  # signed URL / JWT under any key name
        return value

    def getModernVideoCatalog(self, content_id, force_refresh=False):
        """Get current F1 TV content metadata from the DASH catalog endpoint.
        Cached (signed playback URLs stripped); stale copies are served
        instantly and revalidated in the background."""
        if not force_refresh:
            cached = self._parsed_cache_get(
                'catalog', content_id, max_age=6 * 3600)
            if isinstance(cached, dict):
                age = self._parsed_cache_age('catalog', content_id)
                if age is not None and age > 900:
                    self._refresh_in_background(
                        'catalog-{}'.format(content_id),
                        lambda: self.getModernVideoCatalog(
                            content_id, force_refresh=True))
                return cached
        if not str(content_id).isdigit():
            return None
        endpoint = __TV_API_ENDPOINTS__['video_catalog'].format(content_id=content_id)
        self._clear_stale_served()
        response = self.callAPI(endpoint, force_refresh=force_refresh)
        if not isinstance(response, dict):
            return None
        result = response.get('resultObj')
        if isinstance(result, dict) and result \
                and not self._stale_was_served():
            self._parsed_cache_set(
                'catalog', content_id, self._strip_playback_urls(result))
        return result

    def getModernStreams(self, content_id, catalog=None):
        """Return the cameras of a session: {'picture': id, 'streams': [...]}.

        Each stream has title, type ('obc' = driver onboard), channel_id
        (None for the default feed), driver, team and number.
        """
        if catalog is None:
            catalog = self.getModernVideoCatalog(content_id)
        containers = catalog.get('containers') if isinstance(catalog, dict) else None
        if not isinstance(containers, list) or not containers:
            return {'picture': None, 'streams': []}
        metadata = containers[0].get('metadata') if isinstance(containers[0], dict) else None
        if not isinstance(metadata, dict):
            return {'picture': None, 'streams': []}

        streams = []
        for item in metadata.get('additionalStreams') or []:
            if not isinstance(item, dict):
                continue
            channel_id = item.get('channelId')
            if channel_id in (None, ''):
                playback_url = item.get('playbackUrl')
                match = re.search(r'[?&]channelId=(\d+)', playback_url) if isinstance(playback_url, str) else None
                channel_id = match.group(1) if match else None
            driver = ' '.join(
                part for part in (item.get('driverFirstName'), item.get('driverLastName'))
                if isinstance(part, str) and part
            )
            streams.append({
                'title': item.get('title') or '',
                'type': item.get('type') or '',
                'channel_id': str(channel_id) if channel_id not in (None, '') else None,
                'driver': driver,
                'team': item.get('teamName') or '',
                'number': item.get('racingNumber') or 0,
                'default': bool(item.get('default'))
            })
        result = {'picture': metadata.get('pictureUrl'), 'streams': streams}
        self.last_streams = {'content_id': str(content_id), 'data': result}
        return result

    def getDashFeatureSteering(self, content_id, tech_pack="F1_FER", video_type="FER", obc="true"):
        """Get DASH feature steering data for a content item."""
        params = {
            "techPack": tech_pack,
            "obc": obc,
            "videoType": video_type,
            "contentId": str(content_id)
        }
        response = self.callAPI(
            __TV_API_ENDPOINTS__['dash_feature_steering'],
            params=params,
        )
        if not isinstance(response, dict):
            return None
        return response.get('resultObj')

    def getModernPlayback(self, content_id, channel_id=None):
        """Get current HLS playback data and entitlement for a content item."""
        params = {
            "channelId": "" if channel_id is None else str(channel_id),
            "contentId": str(content_id),
            "player": "player_tm"
        }
        response = self.callAPI(
            __TV_API_ENDPOINTS__['hls_play'],
            params=params,
        )
        if not isinstance(response, dict):
            return None
        return response.get('resultObj')

    def _getModernHlsManifest(self, content_id, channel_id=None):
        """Return (manifest_url, 'hls', entitlement_token); url/type None if absent."""
        playback = self.getModernPlayback(content_id, channel_id=channel_id)
        if not isinstance(playback, dict):
            return None, None, None

        entitlement_token = playback.get('entitlementToken')
        tme = playback.get('tme')
        if isinstance(tme, dict):
            feeds = tme.get('feeds')
            if isinstance(feeds, list):
                for feed in feeds:
                    if not isinstance(feed, dict):
                        continue
                    feed_url = feed.get('url')
                    if isinstance(feed_url, str) and feed_url:
                        # No master-playlist fetch here: it cost a
                        # full round-trip on every cold click and
                        # InputStream Adaptive picks the rendition.
                        return (feed_url, 'hls', entitlement_token)
        return None, None, entitlement_token


    def getModernManifest(self, content_id, channel_id=None):
        """Return (manifest_url, manifest_type, entitlement_token).

        HLS is preferred: the CONTENT/PLAY endpoint returns a signed
        playlist URL that plays as-is, with no DRM licence negotiation.
        The session only has to be valid when the URL is requested, which
        the periodic credential refresh guarantees. DASH/Widevine remains
        as a fallback for content the HLS endpoint does not serve.

        The camera catalog loads in the background; opening a video
        costs the single CONTENT/PLAY round-trip (usually prefetched).
        """
        self.last_channel_fallback = False
        cache = getattr(self, '_manifest_cache', None)
        if cache is None:
            cache = self._manifest_cache = {}
        username = (getattr(getattr(self, 'account_manager', None), 'username', '')
                    or '').strip().lower()
        key = (username, str(content_id), str(channel_id or ''))
        if len(cache) >= 128:
            cache.pop(next(iter(cache)), None)
        entry = cache.get(key)
        if entry and entry[1][1] == 'mpd' and entry[1][2]:
            expiry = getattr(self.account_manager,
                             '_entitlement_expires_at', None)
            if expiry is not None and expiry <= time.time():
                entry = None
        if entry and 0 <= time.time() - entry[0] < 240 and entry[1][0]:
            self.last_channel_fallback = bool(
                len(entry) > 2 and entry[2])
            return entry[1]
        # Share one in-flight lookup per video: a click while the
        # prefetch for that video is running waits on the same
        # request instead of starting a competing duplicate.
        inflight = getattr(self, '_manifest_inflight', None)
        if inflight is None:
            inflight = self._manifest_inflight = {}
        lock = getattr(self, '_manifest_lock', None)
        if lock is None:
            lock = self._manifest_lock = threading.Lock()
        with lock:
            waiter = inflight.get(key)
            if waiter is None:
                waiter = inflight[key] = {'event': threading.Event(),
                                          'result': None}
                owner = True
            else:
                owner = False
        if not owner:
            waiter['event'].wait(120)
            if waiter['result'] is not None:
                self.last_channel_fallback = bool(
                    waiter.get('fallback'))
                return waiter['result']
        try:
            result = self._getModernManifestUncached(
                content_id, channel_id, cache, key)
            waiter['result'] = result
            waiter['fallback'] = self.last_channel_fallback
            return result
        finally:
            with lock:
                if inflight.get(key) is waiter:
                    inflight.pop(key, None)
            waiter['event'].set()

    def _getModernManifestUncached(self, content_id, channel_id, cache, key):
        results = {}

        def run(name, function):
            try:
                results[name] = function()
            except Exception as error:  # network errors surface via fallback
                results[name] = error

        # The catalog only feeds the camera menu; the video must not
        # wait for it. It runs in the background and remembers the
        # cameras when it lands.
        def catalog_job():
            run('catalog', lambda: self.getModernVideoCatalog(content_id))
            catalog = results.get('catalog')
            if isinstance(catalog, dict):
                try:
                    self.getModernStreams(content_id, catalog=catalog)
                except Exception:
                    pass

        catalog_thread = threading.Thread(target=catalog_job, daemon=True)
        catalog_thread.start()
        hls_thread = threading.Thread(
            target=run, args=('hls',
                              lambda: self._getModernHlsManifest(
                                  content_id, channel_id)))
        hls_thread.start()
        hls_thread.join()
        catalog = results.get('catalog')

        hls_result = results.get('hls')
        if isinstance(hls_result, tuple) and hls_result[0]:
            cache[key] = (time.time(), hls_result, False)
            return hls_result

        if channel_id is not None:
            # A specific camera only exists on HLS; fall through to the
            # main feed and let the caller tell the user.
            main_hls = self._getModernHlsManifest(content_id)
            if main_hls[0]:
                self.last_channel_fallback = True
                cache[key] = (time.time(), main_hls, True)
                return main_hls

        # HLS did not serve this content: DASH/Widevine fallback.
        catalog_thread.join(timeout=30)
        catalog = results.get('catalog')
        tech_pack = "F1_FER"
        video_type = "FER"
        if isinstance(catalog, dict):
            tech_pack = catalog.get('techPack') or tech_pack
            containers = catalog.get('containers')
            if isinstance(containers, list) and containers \
                    and isinstance(containers[0], dict):
                metadata = containers[0].get('metadata', {})
                if isinstance(metadata, dict):
                    video_type = metadata.get('videoType') or video_type
        steering = self.getDashFeatureSteering(
            content_id, tech_pack=tech_pack, video_type=video_type)
        if isinstance(steering, dict):
            manifest_url = find_manifest_url(steering)
            if isinstance(manifest_url, str):
                entitlement = getattr(self.account_manager,
                                      'entitlement_token', None)
                expiry = getattr(self.account_manager,
                                 '_entitlement_expires_at', None)
                if entitlement and expiry is not None \
                        and expiry <= time.time():
                    entitlement = None
                result = (manifest_url, 'mpd', entitlement)
                if channel_id is not None:
                    self.last_channel_fallback = True
                if result[2]:
                    cache[key] = (time.time(), result,
                                  channel_id is not None)
                return result

        if isinstance(hls_result, tuple):
            return hls_result
        return None, None, getattr(self.account_manager, 'entitlement_token', None)

    def _remembered_home_page_id(self):
        try:
            with Cache() as cache:
                cached = cache.get('f1tv-home-page-id-' + getattr(self, 'language_segment', 'POR'))
            if cached:
                page_id = json.loads(cached['blob'])
                if str(page_id).isdigit():
                    return str(page_id)
        except Exception:
            pass
        return None

    def _remember_home_page_id(self, page_id):
        try:
            with Cache() as cache:
                cache.set('f1tv-home-page-id-' + getattr(self, 'language_segment', 'POR'), json.dumps(str(page_id)), {})
        except Exception:
            pass


    def getHomeRails(self, page_id=None, force_refresh=False):
        """Return the current F1 TV home page as displayable rails.
        Parsed rails are cached: navigation reads the small extracted
        structure instead of re-parsing the full page payload. Stale
        rails (up to 6h) are served instantly and the next screen is
        preloaded in the background."""
        cache_id = page_id or 'home'
        if not force_refresh:
            cached = self._parsed_cache_get('rails', cache_id, max_age=6 * 3600)
            if isinstance(cached, list) and cached:
                age = self._parsed_cache_age('rails', cache_id)
                if age is not None and age > 900:
                    self._refresh_in_background(
                        'rails-{}'.format(cache_id),
                        lambda: self.getHomeRails(
                            page_id, force_refresh=True))
                return cached
        self._clear_stale_served()
        rails = self._slim_rails(self._getHomeRailsUncached(
            page_id=page_id, force_refresh=force_refresh))
        if rails and not self._stale_was_served():
            self._parsed_cache_set('rails', cache_id, rails)
            if page_id is None:
                remembered = self._remembered_home_page_id()
                if remembered:
                    self._parsed_cache_set('rails', remembered, rails)
        return rails

    @staticmethod
    def _slim_rails(rails):
        """Keep only what the menus render; raw page containers carry
        far more than that and make every cache read pay for it."""
        slim = []
        seen_pages = set()
        for rail in rails or []:
            if not isinstance(rail, dict):
                continue
            if rail.get('page_id'):
                if rail['page_id'] in seen_pages:
                    continue
                seen_pages.add(rail['page_id'])
            entry = {key: rail[key] for key in
                     ('id', 'title', 'page_id', 'search') if key in rail}
            items = []
            for card in rail.get('items') or []:
                if not isinstance(card, dict):
                    continue
                metadata = card.get('metadata') or {}
                if not isinstance(metadata, dict):
                    continue
                slim_metadata = {
                    key: metadata[key] for key in
                    ('title', 'label', 'contentId', 'contentType',
                     'pictureUrl', 'shortDescription', 'year',
                     'duration', 'durationSeconds', 'runtime')
                    if key in metadata
                }
                emf = metadata.get('emfAttributes')
                if isinstance(emf, dict):
                    slim_metadata['emfAttributes'] = {
                        key: emf[key] for key in ('PageID', 'OBC') if key in emf
                    }
                actions = []
                for action in card.get('actions') or []:
                    if isinstance(action, dict) and action.get('uri'):
                        actions.append({'uri': action['uri']})
                card_entry = {'metadata': slim_metadata} if slim_metadata else {}
                if card.get('id') is not None:
                    card_entry['id'] = card['id']
                if actions:
                    card_entry['actions'] = actions
                items.append(card_entry)
            if items:
                entry['items'] = items
            slim.append(entry)
        return slim

    def _getHomeRailsUncached(self, page_id=None, force_refresh=False):
        menu_links = []
        prefetched_page = None
        if page_id is None:
            remembered = self._remembered_home_page_id()
            if remembered:
                results = {}

                def run(name, function):
                    try:
                        results[name] = function()
                    except Exception as error:
                        results[name] = error

                threads = [
                    threading.Thread(target=run, args=('menu', lambda: self.callAPI(
                        __TV_API_ENDPOINTS__['home_menu'],
                        force_refresh=force_refresh))),
                    threading.Thread(target=run, args=('page', lambda: self.callAPI(
                        __TV_API_ENDPOINTS__['home_page'].format(page_id=remembered), force_refresh=force_refresh))),
                ]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join()
                menu = results.get('menu')
                if isinstance(menu, Exception):
                    raise menu
                prefetched_page = (remembered, results.get('page'))
            else:
                menu = self.callAPI(__TV_API_ENDPOINTS__['home_menu'],
                                    force_refresh=force_refresh)
            menu_result = menu.get('resultObj') if isinstance(menu, dict) else None
            menu_items = menu_result.get('containers', []) if isinstance(menu_result, dict) else []
            home_uri = None
            for item in menu_items:
                actions = item.get('actions', []) if isinstance(item, dict) else []
                metadata = item.get('metadata', {}) if isinstance(item, dict) else {}
                if not isinstance(actions, list):
                    actions = []
                if not isinstance(metadata, dict):
                    metadata = {}
                label = metadata.get('label')
                for action in actions:
                    if not isinstance(action, dict):
                        continue
                    if action.get('href') == '/' or (isinstance(label, str) and label.lower() == 'home'):
                        home_uri = action.get('uri')
                        break
                if home_uri:
                    break
            page_match = re.fullmatch(
                r'/2\.0/R/[A-Z]{3}/WEB_DASH/ALL/PAGE/([0-9]+)/PRO/2',
                home_uri or ''
            )
            if not page_match:
                raise ValueError('F1 TV menu did not identify a valid home page.')
            page_id = page_match.group(1)
            self._remember_home_page_id(page_id)

            for item in menu_items:
                if not isinstance(item, dict):
                    continue
                metadata = item.get('metadata')
                if not isinstance(metadata, dict):
                    continue
                title = metadata.get('label') or metadata.get('title')
                if not title:
                    continue
                actions = item.get('actions')
                if not isinstance(actions, list):
                    continue
                for action in actions:
                    if not isinstance(action, dict):
                        continue
                    action_uri = action.get('uri', '')
                    if not isinstance(action_uri, str):
                        continue
                    is_search = _is_search_action(action)
                    if is_search:
                        if not any(link.get('search') for link in menu_links):
                            menu_link = {
                                'id': str(item.get('id', '')),
                                'title': title,
                                'search': True
                            }
                            page_match = re.search(
                                r'/PAGE/([0-9]+)/PRO/2(?:\?.*)?$',
                                action_uri
                            )
                            if page_match:
                                menu_link['page_id'] = page_match.group(1)
                            menu_links.append(menu_link)
                        break
                    page_match = re.search(
                        r'/PAGE/([0-9]+)/PRO/2(?:\?.*)?$',
                        action_uri
                    )
                    if page_match and action_uri != home_uri:
                        menu_link = {
                            'id': str(item.get('id', '')),
                            'title': title,
                            'page_id': page_match.group(1)
                        }
                        menu_links.append(menu_link)
                        break

        if not str(page_id).isdigit():
            raise ValueError('F1 TV page identifier is invalid.')
        if prefetched_page and prefetched_page[0] == str(page_id) \
                and isinstance(prefetched_page[1], dict):
            page = prefetched_page[1]
        else:
            page = self.callAPI(
                __TV_API_ENDPOINTS__['home_page'].format(page_id=page_id), force_refresh=force_refresh
            )
        page_result = page.get('resultObj') if isinstance(page, dict) else None
        containers = page_result.get('containers', []) if isinstance(page_result, dict) else []
        if not isinstance(containers, list):
            raise ValueError('F1 TV home page returned an invalid container list.')

        rails = []
        pending_title = ''
        for container in containers:
            if not isinstance(container, dict):
                continue
            metadata = container.get('metadata')
            if not isinstance(metadata, dict):
                metadata = {}
            retrieved = container.get('retrieveItems')
            retrieved_result = retrieved.get('resultObj') if isinstance(retrieved, dict) else None
            items = retrieved_result.get('containers', []) if isinstance(retrieved_result, dict) else []
            if not isinstance(items, list):
                items = []
            title = metadata.get('label') or container.get('title') or ''
            if title and not items:
                pending_title = title
            elif title and items:
                pending_title = ''
            elif items:
                title = pending_title
                pending_title = ''
            if items:
                # Untitled containers still carry content (archive
                # seasons chunk events across them); dropping them
                # truncated seasons to the first titled chunk.
                rails.append({
                    'id': str(container.get('id', '')),
                    'title': title,
                    'items': items
                })
        search_rail = None
        filtered_rails = []
        for rail in rails:
            if _is_search_title(rail.get('title')):
                if search_rail is None:
                    search_rail = rail
                continue
            filtered_rails.append(rail)
        rails = filtered_rails
        if not any(link.get('search') for link in menu_links) and search_rail:
            menu_links.append({
                'id': search_rail['id'],
                'title': search_rail['title'],
                'search': True
            })
        items = []
        seen_titles = set()
        for item in menu_links + rails:
            title = item.get('title')
            if _is_home_survey_title(title):
                continue
            title_key = _home_title_key(title)
            if title_key:
                if title_key in seen_titles:
                    continue
                seen_titles.add(title_key)
            items.append(item)
        return items

    def getPageDeepCards(self, page_id):
        """Every card anywhere in a page payload, however nested.

        Season pages are not built alike: recent ones (2025) list
        events flat in titled containers, older archive seasons
        nest them deeper. Deep extraction is the season-agnostic
        model: walk the whole payload and collect card-shaped
        nodes, deduplicated by content id / title."""
        if not str(page_id).isdigit():
            return []
        cached = self._parsed_cache_get('deep', page_id, max_age=6 * 3600)
        if isinstance(cached, list) and cached:
            age = self._parsed_cache_age('deep', page_id)
            if age is not None and age > 900:
                self._refresh_in_background(
                    'deep-{}'.format(page_id),
                    lambda: self._getPageDeepCardsUncached(page_id))
            return cached
        return self._getPageDeepCardsUncached(page_id)

    def _getPageDeepCardsUncached(self, page_id):
        self._clear_stale_served()
        page = self.callAPI(
            __TV_API_ENDPOINTS__['home_page'].format(page_id=page_id),
            force_refresh=True)
        cards = []
        seen = set()

        def walk(node):
            if isinstance(node, dict):
                metadata = node.get('metadata')
                if isinstance(metadata, dict) and (
                        metadata.get('title') or metadata.get('label')) and (
                        metadata.get('contentId') is not None
                        or node.get('actions')):
                    key = (str(metadata.get('contentId')),
                           metadata.get('title') or metadata.get('label'))
                    if key not in seen:
                        seen.add(key)
                        cards.append(node)
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)

        walk(page)
        result = self._slim_rails([{'id': 'deep', 'title': '',
                                    'items': cards}])[0].get('items', [])
        if result and not self._stale_was_served():
            self._parsed_cache_set('deep', page_id, result)
        return result

    def getModernSearch(self, query, force_refresh=False):
        """Return video and page cards from the current F1 TV search endpoint.
        Repeat searches are served from cache instantly."""
        if not isinstance(query, str) or not query.strip():
            raise ValueError('A search term is required.')
        cache_id = query.strip().lower()
        if not force_refresh:
            cached = self._parsed_cache_get('search', cache_id, max_age=6 * 3600)
            if isinstance(cached, list):
                age = self._parsed_cache_age('search', cache_id)
                if age is not None and age > 900:
                    self._refresh_in_background(
                        'search-{}'.format(cache_id),
                        lambda: self.getModernSearch(query, force_refresh=True))
                return cached
        self._clear_stale_served()
        results = self._strip_playback_urls(
            self._getModernSearchUncached(query, force_refresh=force_refresh))
        if results and not self._stale_was_served():
            self._parsed_cache_set('search', cache_id, results)
        return results

    def _getModernSearchUncached(self, query, force_refresh=False):

        response = self.callAPI(
            __TV_API_ENDPOINTS__['search'],
            params={'search': query.strip()},
            force_refresh=force_refresh
        )
        result = response.get('resultObj') if isinstance(response, dict) else None
        containers = result.get('containers') if isinstance(result, dict) else None
        if not isinstance(containers, list):
            raise ValueError('F1 TV returned an invalid search response.')

        results = []
        for container in containers:
            if not isinstance(container, dict):
                continue
            retrieved = container.get('retrieveItems')
            if isinstance(retrieved, dict) and retrieved.get('handling') == 'usersearch':
                retrieved_result = retrieved.get('resultObj')
                items = retrieved_result.get('containers') if isinstance(retrieved_result, dict) else None
                if isinstance(items, list):
                    results.extend(item for item in items if isinstance(item, dict))
                continue
            metadata = container.get('metadata')
            if isinstance(metadata, dict) and (
                metadata.get('contentId') is not None or container.get('actions')
            ):
                results.append(container)
        return results

    def setLanguage(self, language):
        code = (language or 'pt').strip().lower()[:2]
        segments = {'pt': 'POR', 'en': 'ENG', 'de': 'DEU', 'fr': 'FRA',
                    'es': 'ESP', 'it': 'ITA', 'nl': 'NLD'}
        self.language_segment = segments.get(code, 'ENG')
        set_language = getattr(self.account_manager, 'setLanguage', None)
        if callable(set_language):
            set_language(code)
