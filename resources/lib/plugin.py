

import sys
from urllib.parse import parse_qsl, urlencode
import xbmcgui
import xbmcaddon
import xbmcplugin
import xbmc
import xbmcvfs
from resources.lib.F1TVParser.F1TV_Minimal_API import F1TV_API
from datetime import datetime
import time
import requests
import re
import threading
import unicodedata
import traceback


# Get the plugin url in plugin:// notation.
_url = sys.argv[0] if sys.argv else 'plugin://plugin.video.f1tv/'
try:
    _handle = int(sys.argv[1])
except (IndexError, TypeError, ValueError):
    _handle = -1

_api_manager = F1TV_API()
_ADDON = xbmcaddon.Addon()

def _icon_path():
    icon = _ADDON.getAddonInfo('icon') if hasattr(_ADDON, 'getAddonInfo') else ''
    if icon:
        return icon
    return xbmcvfs.translatePath(
        'special://home/addons/plugin.video.f1tv/resources/F1TV_Logo.png'
    )


from resources.lib.cameras import (  # noqa: E402
    _image_url, _set_video_info, _camera_label,
    _remember_playback, build_play_item, prefetch_cameras, switch_camera
)


def get_url(**kwargs):
    """
    Create a URL for calling the plugin recursively from the given set of keyword arguments.
    :param kwargs: "argument=value" pairs
    :type kwargs: dict
    :return: plugin call URL
    :rtype: str
    """
    return '{0}?{1}'.format(_url, urlencode(kwargs))

def _force_wall_view():
    # Internal subsections always open in Wall view so thumbnails
    # show, regardless of the previously used view mode.
    try:
        xbmc.executebuiltin('Container.SetViewMode(500)')
    except Exception:
        pass

def get_mainpage():
    try:
        rails = _api_manager.getHomeRails()
    except requests.exceptions.RequestException as error:
        xbmc.log('Unable to load F1 TV home page: {}'.format(error), xbmc.LOGERROR)
        xbmcgui.Dialog().notification(
            _ADDON.getLocalizedString(40026) or 'F1 TV unavailable',
            _ADDON.getLocalizedString(40027) or 'Could not load the current F1 TV home page.',
            _icon_path(),
            5000
        )
        rails = []
    except ValueError as error:
        xbmc.log('Unable to load F1 TV home page: {}'.format(error), xbmc.LOGERROR)
        xbmcgui.Dialog().notification(
            _ADDON.getLocalizedString(40026) or 'F1 TV unavailable',
            str(error),
            _icon_path(),
            5000
        )
        rails = []

    hero = next((rail for rail in rails if isinstance(rail, dict)
                 and isinstance(rail.get('title'), str)
                 and rail['title'].strip().lower().startswith('home hero')),
                None)
    if hero and hero.get('items'):
        # The home carousel: its videos sit at the top of the home
        # page, separate from the menu folders below.
        _add_modern_cards(hero['items'])
    _add_home_rails(rails)
    list_item = xbmcgui.ListItem(label=_ADDON.getLocalizedString(40020) or 'Settings', offscreen=True)
    xbmcplugin.addDirectoryItem(_handle, get_url(action='settings'), list_item, True)
    xbmcplugin.addSortMethod(_handle, xbmcplugin.SORT_METHOD_UNSORTED)
    xbmcplugin.endOfDirectory(_handle, cacheToDisc=False)


def _add_items(items):
    if items:
        xbmcplugin.addDirectoryItems(_handle, items, len(items))


def _rail_year_range_label(rail, rails):
    years = []
    for card in rail.get('items') or []:
        if not isinstance(card, dict):
            continue
        metadata = card.get('metadata') or {}
        if not isinstance(metadata, dict):
            continue
        if metadata.get('year'):
            try:
                years.append(int(metadata['year']))
            except (TypeError, ValueError):
                pass
        for text in (metadata.get('title'), metadata.get('label')):
            if isinstance(text, str):
                years.extend(int(y) for y in re.findall(r'\b(19\d{2}|20\d{2})\b', text))
    if years:
        return '{}-{}'.format(max(years), min(years))
    # Fall back to the sibling ranges: this folder sits right before
    # e.g. 2017-2010, so it ends in 2018 and starts last season.
    for other in rails:
        if not isinstance(other, dict) or other is rail:
            continue
        match = re.match(r'\s*(\d{4})\s*-\s*(\d{4})',
                         other['title'] if isinstance(other.get('title'), str) else '')
        if match:
            return '{}-{}'.format(datetime.now().year - 1, int(match.group(1)) + 1)
    return None


_MENU_TRANSLATIONS_PT = {
    'archive': 'Arquivo',
    'shows': 'Programas e séries',
    'documentaries': 'Documentários',
    'my list': 'Minha Lista',
    'live': 'Ao vivo',
    'replays': 'Corridas completas',
    'highlights': 'Melhores momentos',
    'season': 'Temporada',
    'seasons': 'Temporadas',
    'search': 'Procurar',
    'home': 'Início',
    'continue watching': 'Continuar assistindo',
    'recommended': 'Recomendados',
    'latest': 'Mais recentes',
    'analysis': 'Análise pós-corrida',
    'interviews': 'Entrevistas',
    'features': 'Reportagens especiais',
    'onboards': 'Câmeras a bordo',
    'pit lane': 'Pit lane',
    'team radio': 'Rádio das equipes',
    'press conferences': 'Coletivas de imprensa',
    'full race replay': 'Corrida completa',
    'race highlights': 'Melhores momentos da corrida',
    'qualifying': 'Classificação',
    'practice': 'Treinos livres',
    'sprint': 'Corrida sprint',
    'pre-race': 'Pré-corrida',
    'post-race': 'Pós-corrida',
}


def _translate_menu_title(title):
    # The MENU endpoint returns English labels even for POR; the page
    # rails come localized. Translate the known menu labels locally.
    try:
        language = xbmc.getLanguage(format=xbmc.ISO_639_1) or ''
    except Exception:
        language = ''
    if not language.lower().startswith('pt'):
        return title
    season = re.match(r'^\s*(\d{4})\s+season\s*$', title, re.I)
    if season:
        return 'Temporada {}'.format(season.group(1))
    return _MENU_TRANSLATIONS_PT.get(title.strip().lower(), title)


def _add_home_rails(rails, page_id=None):
    items = []
    for rail in rails:
        if not isinstance(rail, dict):
            continue
        title = rail.get('title')
        if not isinstance(title, str) or not title:
            rail_items = rail.get('items')
            if isinstance(rail_items, list) and rail_items:
                # Untitled section with content: show its cards inline,
                # in page order, instead of dropping them.
                if items:
                    _add_items(items)
                    items = []
                _add_modern_cards(list(rail_items))
            continue
        if title.strip().lower().startswith('home hero'):
            continue  # internal carousel rail, not a menu entry
        title = _translate_menu_title(title)
        if rail.get('search'):
            title = _ADDON.getLocalizedString(40011) or 'Search F1 TV'
        elif title.strip().lower() in ('arquivo', 'archive'):
            # The recent-seasons folder inside Archive is literally
            # titled ARQUIVO upstream; label it by its year range,
            # like every sibling folder.
            title = _rail_year_range_label(rail, rails) or title
        list_item = xbmcgui.ListItem(label=title, offscreen=True)
        if rail.get('search'):
            url = get_url(action='search_modern_content')
        elif rail.get('page_id'):
            url = get_url(
                action='list_modern_page',
                page_id=rail['page_id'],
                page_title=title
            )
        elif not rail.get('id'):
            rail_items = rail.get('items')
            if isinstance(rail_items, list) and rail_items:
                if items:
                    _add_items(items)
                    items = []
                _add_modern_cards(list(rail_items))
            continue
        else:
            route_params = {
                'action': 'list_home_rail',
                'rail_id': rail['id'],
                'rail_title': title
            }
            if page_id is not None:
                route_params['page_id'] = page_id
            url = get_url(**route_params)
        items.append((url, list_item, True))
    # The next screen from here is one of these folders: preload them.
    _prefetch_next_pages([
        {'metadata': {'emfAttributes': {'PageID': rail['page_id']}}}
        for rail in rails
        if isinstance(rail, dict) and rail.get('page_id')])
    _add_items(items)


def _load_rails(page_id=None):
    """Load a page's sections; on failure say why on screen instead of
    breaking the list. Returns (rails, failed)."""
    try:
        if page_id:
            return _api_manager.getHomeRails(page_id=page_id), False
        return _api_manager.getHomeRails(), False
    except (requests.exceptions.RequestException, ValueError) as error:
        xbmc.log('Unable to load F1 TV page {}: {}'.format(page_id or 'home', error), xbmc.LOGERROR)
        xbmcgui.Dialog().notification(
            _ADDON.getLocalizedString(40026) or 'F1 TV unavailable',
            str(error) if isinstance(error, ValueError) else (_ADDON.getLocalizedString(40028) or 'Could not load this F1 TV page.'),
            _icon_path(), 5000
        )
        return [], True


def _single_folder_target(cards, context_title=None):
    """A listing whose only item is a folder is a pointless level:
    return (kind, id, title) of that folder so callers render its
    contents directly, in every context."""
    usable = []
    for card in cards or []:
        if not isinstance(card, dict):
            continue
        metadata = card.get('metadata')
        if isinstance(metadata, dict) and (metadata.get('title') or metadata.get('label')):
            usable.append(card)
    if len(usable) != 1:
        return None
    card = usable[0]
    metadata = card['metadata']
    if metadata.get('contentType') == 'VIDEO':
        return None
    title = metadata.get('title') or metadata.get('label')
    if context_title:
        # Only flatten when the lone folder repeats the parent name
        # (e.g. the season folder containing just itself); a single
        # real item (one event, one video bundle) stays.
        def normalize(text):
            folded = unicodedata.normalize('NFKD', text or '')
            folded = ''.join(c for c in folded if not unicodedata.combining(c))
            return re.sub(r'[^a-z0-9]+', '', folded.lower())
        lone, parent = normalize(title), normalize(context_title)
        if not lone or not parent:
            return None
        if lone != parent and lone not in parent and parent not in lone:
            return None
    emf = metadata.get('emfAttributes') or {}
    page_id = emf.get('PageID') if isinstance(emf, dict) else None
    if page_id is None:
        for action in card.get('actions') or []:
            uri = action.get('uri', '') if isinstance(action, dict) else ''
            match = re.search(r'/PAGE/([0-9]+)/PRO/2(?:\?|$)', uri or '')
            if match:
                page_id = match.group(1)
                break
    if page_id is not None and str(page_id).isdigit():
        return ('page', str(page_id), title)
    if metadata.get('contentType') in ('BUNDLE', 'GROUP_OF_BUNDLES') \
            and metadata.get('contentId') is not None:
        return ('content', str(metadata['contentId']), title)
    return None


def _render_cards_flattened(cards, context_title=None, depth=0):
    target = _single_folder_target(cards, context_title) if depth < 5 else None
    if target is None:
        _add_modern_cards(cards, context_title=context_title)
        return False
    kind, identifier, title = target
    if kind == 'page':
        list_modern_page(identifier, title, _depth=depth + 1)
    else:
        list_modern_content(identifier, title, _depth=depth + 1)
    return True


def list_home_rail(rail_id, rail_title, page_id=None):
    # The rail already lives in the cached home/page rails; only fall
    # back to fetching its source page when it is not there.
    rails, failed = _load_rails(page_id)
    if not failed and not any(
            isinstance(item, dict) and item.get('id') == rail_id
            for item in rails):
        source_page_id = rail_id.partition('_')[0]
        if source_page_id.isdigit() and source_page_id != page_id:
            rails, failed = _load_rails(source_page_id)
    if failed:
        xbmcplugin.endOfDirectory(_handle, succeeded=False)
        return
    rail = next((item for item in rails
                 if isinstance(item, dict) and item.get('id')
                 and item['id'] == rail_id and isinstance(item.get('items'), list)),
                None)
    if rail is None:
        raise ValueError(_ADDON.getLocalizedString(40044) or 'The selected F1 TV home section is no longer available.')

    xbmcplugin.setPluginCategory(_handle, rail_title)
    xbmcplugin.setContent(_handle, 'tvshows')
    if _render_cards_flattened(rail['items'], context_title=rail_title):
        return
    xbmcplugin.addSortMethod(_handle, xbmcplugin.SORT_METHOD_UNSORTED)
    xbmcplugin.endOfDirectory(_handle, cacheToDisc=False)
    _force_wall_view()


def _clean_card_title(title, year=None):
    # Archive season cards arrive as "ARQUIVO 2025 ..." for recent
    # years and with a repeated generic text instead of the year for
    # older ones; the year is the title that matters.
    cleaned = re.sub(
        r'^\s*(arquivo|archive)\b[\s\-–—:]*', '', title, flags=re.I).strip()
    if year and str(year) not in cleaned:
        if not cleaned or len(cleaned) < 4:
            return str(year)
        return '{} {}'.format(year, cleaned)
    return cleaned or title


def _add_modern_cards(cards, context_title=None):
    cameras_label = _ADDON.getLocalizedString(40012) or 'Cameras / Onboards'
    items = []
    seen_cards = set()
    title_counts = {}
    range_years = []
    if context_title:
        range_match = re.match(r'\s*(\d{4})\s*-\s*(\d{4})', context_title)
        if range_match:
            start, end = int(range_match.group(1)), int(range_match.group(2))
            step = -1 if start >= end else 1
            range_years = list(range(start, end + step, step))
    repeated_seen = {}
    for card in cards:
        if isinstance(card, dict) and isinstance(card.get('metadata'), dict):
            raw = card['metadata'].get('title') or card['metadata'].get('label')
            if isinstance(raw, str):
                title_counts[raw] = title_counts.get(raw, 0) + 1
    for card in cards:
        if not isinstance(card, dict):
            continue
        metadata = card.get('metadata')
        if not isinstance(metadata, dict):
            continue
        title = metadata.get('title') or metadata.get('label')
        if not isinstance(title, str) or not title:
            continue
        raw_title = title

        content_id = metadata.get('contentId')
        content_type = metadata.get('contentType')
        page_match = None
        for action in card.get('actions') or []:
            uri = action.get('uri') if isinstance(action, dict) else None
            if isinstance(uri, str):
                page_match = re.search(r'/PAGE/([0-9]+)/PRO/2(?:\?|$)', uri)
                if page_match:
                    break
        emf_attributes = metadata.get('emfAttributes')
        embedded_page_id = (
            emf_attributes.get('PageID')
            if isinstance(emf_attributes, dict) else None
        )
        if embedded_page_id is not None and str(embedded_page_id).isdigit():
            page_id = str(embedded_page_id)
        else:
            page_id = page_match.group(1) if page_match else None
        is_video = content_type == 'VIDEO' and content_id is not None
        is_content_folder = (
            content_type in ('BUNDLE', 'GROUP_OF_BUNDLES') and
            content_id is not None
        )
        if not is_video and not page_id and not is_content_folder:
            continue
        card_key = (content_type, str(content_id), page_id)
        if card_key in seen_cards:
            continue
        seen_cards.add(card_key)

        # Only now, for a card that will render, assign its year by
        # position among the repeated titles.
        repeated = title_counts.get(raw_title, 0) > 1
        year = metadata.get('year')
        if repeated and not year and range_years \
                and title_counts[raw_title] == len(range_years):
            index = repeated_seen.get(raw_title, 0)
            repeated_seen[raw_title] = index + 1
            if index < len(range_years):
                year = range_years[index]
        title = _clean_card_title(
            raw_title, year if repeated or
            re.match(r'^\s*(arquivo|archive)\b', raw_title, re.I) else None)

        list_item = xbmcgui.ListItem(label=title, offscreen=True)
        image = _image_url(metadata.get('pictureUrl'))
        if image:
            list_item.setArt({'thumb': image, 'icon': image, 'fanart': image})
        _set_video_info(list_item, {
            'title': title,
            'plot': metadata.get('shortDescription', ''),
            'year': metadata.get('year'),
            'genre': _ADDON.getLocalizedString(40054) or 'Motorsport',
            'mediatype': 'video'
        })

        if is_video:
            list_item.setProperty('IsPlayable', 'true')
            play_params = {'action': 'playModernContent', 'content_id': content_id}
            url = get_url(**play_params)
            is_folder = False
            cameras_url = get_url(
                action='list_modern_channels',
                content_id=content_id,
                content_title=title
            )
            list_item.addContextMenuItems(
                [(cameras_label, 'Container.Update({})'.format(cameras_url))]
            )
        elif page_id:
            url = get_url(
                action='list_modern_page',
                page_id=page_id,
                page_title=title
            )
            is_folder = True
        else:
            url = get_url(
                action='list_modern_content',
                content_id=content_id,
                content_title=title
            )
            is_folder = True
        items.append((url, list_item, is_folder))
    _prefetch_manifests(cards)
    _prefetch_next_pages(cards)
    _add_items(items)


_prefetch_generation = 0


def _prefetch_manifests(cards):
    """Warm signed playback URLs for the videos on screen, in the
    background, so clicking one starts without the CONTENT/PLAY
    round-trip. Bounded and sequential; failures are silent."""
    video_ids = []
    for card in cards or []:
        if not isinstance(card, dict):
            continue
        metadata = card.get('metadata') or {}
        if isinstance(metadata, dict) \
                and metadata.get('contentType') == 'VIDEO' \
                and metadata.get('contentId') is not None:
            video_id = str(metadata['contentId'])
            if video_id not in video_ids:
                video_ids.append(video_id)
        if len(video_ids) >= 40:
            break
    if not video_ids:
        return
    get_setting = getattr(_ADDON, 'getSetting', lambda key: '')
    username = (get_setting('username') or '').strip()
    password = get_setting('pass' + 'word')
    if not username or not password:
        return

    generation = _prefetch_generation
    jobs = globals().setdefault('_prefetch_jobs_by_generation', {})
    if jobs.get(generation, 0) >= 2:
        return
    jobs[generation] = jobs.get(generation, 0) + 1
    api = _api_manager
    running = globals().setdefault('_prefetch_manifests_running', set())
    key = (generation, tuple(video_ids))
    if key in running:
        return
    running.add(key)

    def job():
        started = time.time()
        try:
            if time.time() - globals().get(
                    '_prefetch_login_failed_at', 0) < 300:
                return
            try:
                api.login(username, password)
            except Exception:
                globals()['_prefetch_login_failed_at'] = time.time()
                return
            xbmc.log('F1 TV prefetch session ready in {:.3f}s.'.format(
                time.time() - started), xbmc.LOGDEBUG)
            # Parallel: sequential prefetch meant a video deep in
            # the list was still cold when clicked.
            def fetch(content_id):
                if generation != _prefetch_generation:
                    return
                try:
                    api.getModernManifest(content_id)
                except Exception:
                    pass

            for index in range(0, len(video_ids), 10):
                batch = video_ids[index:index + 10]
                threads = [threading.Thread(target=fetch, args=(cid,),
                                            daemon=True)
                           for cid in batch]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join()
        except Exception:
            pass
        finally:
            running.discard(key)

    threading.Thread(target=job, daemon=True).start()


def list_modern_content(content_id, content_title, _depth=0):
    xbmcplugin.setPluginCategory(_handle, content_title)
    xbmcplugin.setContent(_handle, 'tvshows')
    catalog = _api_manager.getModernVideoCatalog(content_id)
    cards = []
    containers = catalog.get('containers') if isinstance(catalog, dict) else None
    if isinstance(containers, list):
        for container in containers:
            if not isinstance(container, dict):
                continue
            items = container.get('contentItems')
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                metadata = item.get('metadata')
                if not isinstance(metadata, dict):
                    continue
                card = dict(item)
                card['metadata'] = metadata
                if item.get('contentId') and not metadata.get('contentId'):
                    metadata = dict(metadata)
                    metadata['contentId'] = item['contentId']
                    card['metadata'] = metadata
                cards.append(card)
    if _render_cards_flattened(cards, context_title=content_title, depth=_depth):
        return
    if not cards:
        xbmcgui.Dialog().notification(
            'F1 TV',
            _ADDON.getLocalizedString(40053) or 'No content available.',
            _icon_path(), 4000)
    xbmcplugin.addSortMethod(_handle, xbmcplugin.SORT_METHOD_UNSORTED)
    xbmcplugin.endOfDirectory(_handle, cacheToDisc=False)
    _force_wall_view()


def list_modern_channels(content_id, content_title):
    """List the cameras (main feed, data channels, driver onboards) of a session."""
    xbmcplugin.setPluginCategory(_handle, content_title)
    xbmcplugin.setContent(_handle, 'tvshows')
    try:
        data = _api_manager.getModernStreams(content_id)
    except Exception as error:
        xbmc.log('F1 TV cameras lookup failed for {}: {}'.format(content_id, error), xbmc.LOGERROR)
        data = {'picture': None, 'streams': []}
    if not isinstance(data, dict):
        data = {'picture': None, 'streams': []}
    streams = data.get('streams')
    if not isinstance(streams, list):
        streams = []
    xbmc.log('F1 TV cameras for {}: {} streams'.format(content_id, len(streams)), xbmc.LOGDEBUG)
    image = _image_url(data.get('picture'))
    for stream in streams:
        if not isinstance(stream, dict):
            continue
        label = _camera_label(stream, content_title)
        list_item = xbmcgui.ListItem(label=label, offscreen=True)
        if image:
            list_item.setArt({'thumb': image, 'icon': image, 'fanart': image})
        _set_video_info(list_item, {
            'title': label,
            'genre': _ADDON.getLocalizedString(40054) or 'Motorsport',
            'mediatype': 'video'
        })
        list_item.setProperty('IsPlayable', 'true')
        play_params = {'action': 'playModernContent', 'content_id': content_id}
        if stream.get('channel_id') and not stream.get('default'):
            play_params['channel_id'] = stream['channel_id']
        xbmcplugin.addDirectoryItem(_handle, get_url(**play_params), list_item, False)
    if not streams:
        xbmcgui.Dialog().notification('F1 TV', _ADDON.getLocalizedString(40025) or 'No cameras available.', _icon_path(), 4000)
    xbmcplugin.addSortMethod(_handle, xbmcplugin.SORT_METHOD_UNSORTED)
    xbmcplugin.endOfDirectory(_handle, cacheToDisc=False)
    _force_wall_view()


def list_modern_page(page_id, page_title, _depth=0):
    xbmcplugin.setPluginCategory(_handle, page_title)
    xbmcplugin.setContent(_handle, 'tvshows')
    rails, failed = _load_rails(page_id)
    if failed or not rails:
        if not failed:
            xbmcgui.Dialog().notification(
                'F1 TV',
                _ADDON.getLocalizedString(40053)
                or 'No content available.',
                _icon_path(), 4000)
        xbmcplugin.endOfDirectory(_handle, succeeded=False)
        return
    year_match = re.search(r'\b(19\d{2}|20\d{2})\b', page_title)
    lowered = page_title.lower()
    is_season = year_match is not None and (
        'season' in lowered or 'temporada' in lowered
        or 'championship' in lowered or 'campeonato' in lowered
        or re.fullmatch(r'\s*(19\d{2}|20\d{2})\s*', page_title) is not None
        or any(isinstance(rail, dict) and isinstance(rail.get('title'), str)
               and year_match.group(1) in rail['title']
               and ('championship' in rail['title'].lower()
                    or 'season' in rail['title'].lower())
               for rail in rails)
    )
    usable_rails = [rail for rail in rails if isinstance(rail, dict)
                    and isinstance(rail.get('items'), list) and rail['items']]
    xbmc.log('F1 TV page {} ({}) rails: {}'.format(
        page_id, page_title,
        [(rail.get('title'), len(rail.get('items') or []))
         for rail in usable_rails]), xbmc.LOGDEBUG)
    _age_fn = getattr(_api_manager, '_parsed_cache_age', None)
    _season_age = _age_fn('rails', page_id) if _age_fn else None
    if is_season and sum(len(rail['items']) for rail in usable_rails) <= 4 \
            and _season_age is None:
        # A partial page cached during an earlier failed warm must
        # not stick: refetch this season straight from the network.
        try:
            fresh = _api_manager.getHomeRails(page_id, force_refresh=True)
            if isinstance(fresh, list) and fresh:
                rails = fresh
                usable_rails = [rail for rail in rails if isinstance(rail, dict)
                                and isinstance(rail.get('items'), list)
                                and rail['items']]
        except Exception:
            pass
    if is_season:
        season_cards = []
        for rail in rails:
            if not isinstance(rail, dict):
                continue
            title = rail.get('title')
            if isinstance(title, str) and title.strip().lower() in ('post-race', 'pós-corrida', 'pos-corrida'):
                continue
            items = rail.get('items')
            if isinstance(items, list):
                season_cards.extend(items)
        if len(season_cards) <= 10:
            # Older archive seasons nest events differently from
            # recent ones; deep-extract every card in the page and
            # keep this season's events, in page order.
            try:
                deep = _api_manager.getPageDeepCards(page_id)
                year = year_match.group(1)
                events = []
                seen = set()
                for card in deep:
                    if not isinstance(card, dict):
                        continue
                    metadata = card.get('metadata')
                    if not isinstance(metadata, dict):
                        continue
                    title = metadata.get('title') or metadata.get('label')
                    if not isinstance(title, str):
                        continue
                    if year not in title:
                        continue
                    key = str(metadata.get('contentId')
                              or card.get('content_id')
                              or card.get('page_id')
                              or title.strip().lower())
                    if key in seen:
                        continue
                    seen.add(key)
                    events.append(card)
                xbmc.log('F1 TV season {} deep cards: {} events'.format(
                    year, len(events)), xbmc.LOGDEBUG)
                if len(events) > len(season_cards):
                    season_cards = events
            except Exception:
                pass
        if _render_cards_flattened(season_cards, context_title=page_title, depth=_depth):
            return
    elif len(usable_rails) == 1 and not usable_rails[0].get('page_id'):
        # One section only: show its contents, not a lone subfolder.
        if _render_cards_flattened(usable_rails[0]['items'],
                                   context_title=page_title, depth=_depth):
            return
    else:
        _add_home_rails(rails, page_id=page_id)
    xbmcplugin.addSortMethod(_handle, xbmcplugin.SORT_METHOD_UNSORTED)
    xbmcplugin.endOfDirectory(_handle, cacheToDisc=False)
    _force_wall_view()


def search_modern_content(query=None):
    search_title = _ADDON.getLocalizedString(40011) or 'Search F1 TV'
    if not query:
        query = xbmcgui.Dialog().input(search_title)
        if isinstance(query, str) and query.strip():
            # Put the term in the URL so Back/refresh shows the same
            # results instead of reopening the keyboard.
            xbmc.executebuiltin(
                'Container.Update({},replace)'.format(
                    get_url(action='search_modern_content',
                            query=query.strip())))
            xbmcplugin.endOfDirectory(_handle, succeeded=False)
            return
    if not isinstance(query, str) or not query.strip():
        xbmcplugin.endOfDirectory(_handle, succeeded=False)
        return
    query = query.strip()

    try:
        results = _api_manager.getModernSearch(query)
    except requests.exceptions.RequestException as error:
        xbmc.log('Unable to search F1 TV content: {}'.format(error), xbmc.LOGERROR)
        xbmcgui.Dialog().notification(
            _ADDON.getLocalizedString(40030) or 'F1 TV search unavailable',
            _ADDON.getLocalizedString(40031) or 'Could not load search results.',
            _icon_path(),
            5000
        )
        xbmcplugin.endOfDirectory(_handle, succeeded=False)
        return
    except ValueError as error:
        xbmc.log('Unable to search F1 TV content: {}'.format(error), xbmc.LOGERROR)
        xbmcgui.Dialog().notification(
            _ADDON.getLocalizedString(40030) or 'F1 TV search unavailable',
            str(error),
            _icon_path(),
            5000
        )
        xbmcplugin.endOfDirectory(_handle, succeeded=False)
        return

    xbmcplugin.setPluginCategory(
        _handle,
        '{}: {}'.format(search_title, query)
    )
    xbmcplugin.setContent(_handle, 'tvshows')
    _add_modern_cards(results)

    if not results:
        xbmcgui.Dialog().notification(
            _ADDON.getLocalizedString(40011) or 'Search F1 TV',
            (_ADDON.getLocalizedString(40032) or 'No results found for "{}".').format(query),
            _icon_path(),
            5000
        )
    xbmcplugin.addSortMethod(_handle, xbmcplugin.SORT_METHOD_UNSORTED)
    xbmcplugin.endOfDirectory(_handle, cacheToDisc=False)
    _force_wall_view()


def _abort_playback():
    """Resolve as "not playable" without letting Kodi hop to the next
    queued video."""
    try:
        xbmc.PlayList(xbmc.PLAYLIST_VIDEO).clear()
    except Exception:
        pass
    xbmcplugin.setResolvedUrl(_handle, False, xbmcgui.ListItem())


def playAdaptiveStream(stream_url, manifest_type='hls', entitlement_token=None):
    if not stream_url:
        xbmcgui.Dialog().notification(_ADDON.getLocalizedString(40021) or 'F1 TV', _ADDON.getLocalizedString(40022) or 'Playback unavailable.', _icon_path(), 5000)
        _abort_playback()
        return
    play_item = build_play_item(_ADDON.getSetting, stream_url, manifest_type,
                                entitlement_token)
    xbmcplugin.setResolvedUrl(_handle, True, listitem=play_item)


def select_camera():
    """Fallback entry when the keymap still calls the plugin; the service
    normally handles the key press via NotifyAll."""
    switch_camera()


def playModernContent(content_id, channel_id=None):
    global _prefetch_generation
    _prefetch_generation += 1
    lookup_started = time.time()
    try:
        stream_url, manifest_type, entitlement_token = _api_manager.getModernManifest(
            content_id=content_id,
            channel_id=channel_id
        )
    finally:
        xbmc.log(
            'F1 TV playback manifest lookup took {:.3f}s.'.format(
                time.time() - lookup_started
            ),
            xbmc.LOGDEBUG
        )
    xbmc.log(
        'F1 TV playback: content_id={} channel_id={} manifest={} token={}'.format(
            content_id, channel_id, manifest_type, bool(entitlement_token)
        ),
        xbmc.LOGDEBUG
    )
    if channel_id and getattr(_api_manager, 'last_channel_fallback', False):
        xbmcgui.Dialog().notification('F1 TV', _ADDON.getLocalizedString(40024) or 'Camera unavailable; playing the main feed.', _icon_path(), 5000)
    if manifest_type in ('mpd', 'hls') and stream_url:
        _remember_playback(content_id, stream_url,
                           None if getattr(_api_manager,
                                           'last_channel_fallback', False)
                           else channel_id)
        playAdaptiveStream(stream_url, manifest_type, entitlement_token)
        # Cameras come from the catalog already fetched for the manifest,
        # so this is normally free; the service shows the hint and handles
        # the camera key from here.
        try:
            threading.Thread(
                target=prefetch_cameras, args=(_api_manager, content_id),
                daemon=True).start()
        except Exception:
            pass
    else:
        raise ValueError(_ADDON.getLocalizedString(40045) or 'F1 TV playback manifest unavailable.')

def router(paramstring):
    params = dict(parse_qsl(paramstring))
    action = params.get('action')
    if action is None:
        _sign_in_once()
    if not params:
        get_mainpage()
        return

    required = {
        'list_home_rail': ('rail_id', 'rail_title'),
        'list_modern_page': ('page_id', 'page_title'),
        'list_modern_content': ('content_id', 'content_title'),
        'list_modern_channels': ('content_id', 'content_title'),
        'playModernContent': ('content_id',),
    }
    if action in required and not all(params.get(name) for name in required[action]):
        xbmc.log('F1 TV: missing parameters for action {}'.format(action),
                 xbmc.LOGERROR)
        if action == 'playModernContent':
            _abort_playback()
        else:
            xbmcplugin.endOfDirectory(_handle, succeeded=False)
        return

    if action == 'list_home_rail':
        list_home_rail(params['rail_id'], params['rail_title'],
                       params.get('page_id'))
    elif action == 'list_modern_page':
        list_modern_page(params['page_id'], params['page_title'])
    elif action == 'list_modern_content':
        list_modern_content(params['content_id'], params['content_title'])
    elif action == 'list_modern_channels':
        list_modern_channels(params['content_id'], params['content_title'])
    elif action == 'search_modern_content':
        search_modern_content(params.get('query'))
    elif action == 'select_camera':
        select_camera()
    elif action == 'playModernContent':
        playModernContent(params['content_id'], params.get('channel_id'))
    else:
        xbmc.log('F1 TV: unknown action {}'.format(action), xbmc.LOGERROR)
        xbmcplugin.endOfDirectory(_handle, succeeded=False)


def _cached_navigation_available(action, params):
    probe = getattr(_api_manager, 'has_parsed_cache', None)
    if not callable(probe):
        return False
    manager = getattr(_api_manager, 'account_manager', None)
    if manager is not None and not getattr(manager, 'username', ''):
        manager.username = _ADDON.getSetting('username').strip()
    try:
        if action is None:
            return probe('rails', 'home')
        if action == 'list_home_rail':
            return probe('rails', params.get('page_id') or 'home')
        if action == 'list_modern_page':
            return probe('rails', params.get('page_id'))
        if action in ('list_modern_content', 'list_modern_channels'):
            return probe('catalog', params.get('content_id'))
    except Exception:
        return False
    return False


_signed_in_for = None


def _sign_in_once():
    """Sign in once when the add-on opens, in the background, so
    navigation and playback never wait on a login again."""
    global _signed_in_for
    username = _ADDON.getSetting('username').strip()
    if not username or not _ADDON.getSetting('pass' + 'word') \
            or _signed_in_for == username.lower():
        return
    _signed_in_for = username.lower()
    api = _api_manager
    # Bind caches to the account immediately, before the async login,
    # so the TV mode entry never caches under an empty user.
    manager = getattr(api, 'account_manager', None)
    if manager is not None:
        manager.username = username
    password = _ADDON.getSetting('pass' + 'word')

    def sign_in():
        try:
            started = time.time()
            api.login(username, password)
            xbmc.log('F1 TV sign-in ready in {:.3f}s.'.format(
                time.time() - started), xbmc.LOGDEBUG)
        except Exception:
            # Allow the next open to retry instead of giving up for
            # the life of the reused interpreter -- unless a newer
            # account already claimed the flag.
            if globals().get('_signed_in_for') == username.lower():
                globals()['_signed_in_for'] = None

    threading.Thread(target=sign_in, daemon=True).start()


def _prefetch_next_pages(cards):
    """Load only what the next screen can show: the child pages of
    the cards on screen, one level, in the background."""
    page_ids = []
    bundle_ids = []
    for card in cards or []:
        if not isinstance(card, dict):
            continue
        metadata = card.get('metadata')
        if not isinstance(metadata, dict):
            metadata = {}
        if metadata.get('contentType') == 'VIDEO':
            continue
        emf = metadata.get('emfAttributes') or {}
        has_page = isinstance(emf, dict) and emf.get('PageID') is not None
        if not has_page and metadata.get('contentType') in (
                'BUNDLE', 'GROUP_OF_BUNDLES') \
                and metadata.get('contentId') is not None:
            bundle_id = str(metadata['contentId'])
            if bundle_id not in bundle_ids:
                bundle_ids.append(bundle_id)
            continue
        page_id = emf.get('PageID') if isinstance(emf, dict) else None
        if page_id is None:
            for action in card.get('actions') or []:
                if isinstance(action, dict) \
                        and isinstance(action.get('uri'), str):
                    match = re.search(r'/PAGE/([0-9]+)(?:/|$)',
                                      action['uri'])
                    if match:
                        page_id = match.group(1)
                        break
        if page_id is not None and str(page_id).isdigit() \
                and str(page_id) not in page_ids:
            page_ids.append(str(page_id))
    if not page_ids and not bundle_ids:
        return
    generation = _prefetch_generation
    jobs = globals().setdefault('_prefetch_pages_jobs', {})
    if jobs.get(generation, 0) >= 2:
        return
    jobs[generation] = jobs.get(generation, 0) + 1
    api = _api_manager
    get_setting = getattr(_ADDON, 'getSetting', lambda key: '')
    username = (get_setting('username') or '').strip()
    password = get_setting('pass' + 'word')
    running = globals().setdefault('_prefetch_pages_running', set())
    key = (generation, tuple(page_ids[:40]), tuple(bundle_ids[:40]))
    if key in running:
        return
    running.add(key)

    def job():
        try:
            if username and password:
                if time.time() - globals().get(
                        '_prefetch_login_failed_at', 0) < 300:
                    return
                try:
                    api.login(username, password)
                    globals()['_prefetch_login_failed_at'] = 0
                except Exception:
                    globals()['_prefetch_login_failed_at'] = time.time()
                    return  # do not hammer auth with 80 doomed fetches
            for bundle_id in bundle_ids[:40]:
                if generation != _prefetch_generation:
                    return
                try:
                    age = api._parsed_cache_age('catalog', bundle_id)
                    if age is None or age > 900:
                        api.getModernVideoCatalog(
                            bundle_id, force_refresh=age is not None)
                except Exception:
                    pass
            for page_id in page_ids[:40]:
                if generation != _prefetch_generation:
                    return
                try:
                    age = api._parsed_cache_age('rails', page_id)
                    if age is None or age > 900:
                        api.getHomeRails(page_id, force_refresh=age is not None)
                except Exception:
                    pass
        finally:
            running.discard(key)

    threading.Thread(target=job, daemon=True).start()


def run():
    global _url, _handle, _api_manager
    started = time.time()
    # With reuselanguageinvoker the interpreter (and _api_manager with
    # its live session) survives between clicks; only the handle and
    # settings are per-invocation.
    if len(sys.argv) > 1:
        _url = sys.argv[0]
        try:
            _handle = int(sys.argv[1])
        except (TypeError, ValueError):
            pass
    _api_manager.setLanguage(xbmc.getLanguage(format=xbmc.ISO_639_1))
    paramstring = sys.argv[2][1:] if len(sys.argv) > 2 and sys.argv[2] else ''
    params = dict(parse_qsl(paramstring))
    action = params.get('action')
    if action not in ('playModernContent', 'select_camera'):
        # Navigating cancels the previous screen's prefetch jobs.
        globals()['_prefetch_generation'] = _prefetch_generation + 1

    # The camera menu must open instantly from cached data; sign-in only
    # happens after a camera is chosen. Settings likewise stays reachable
    # even when sign-in is broken.
    if action == 'select_camera':
        select_camera()
        return
    if action == 'settings':
        _ADDON.openSettings()
        xbmcplugin.endOfDirectory(_handle, succeeded=False)
        return

    # Cached navigation never waits on sign-in: the parsed menus are
    # already on disk/memory and the service keeps them fresh.
    username_setting = _ADDON.getSetting('username').strip()
    manager = getattr(_api_manager, 'account_manager', None)
    current_user = (getattr(manager, 'username', '') or '').strip().lower()
    if username_setting and current_user \
            and current_user != username_setting.lower():
        # Account changed in settings with the interpreter alive: the
        # live session and caches belong to the previous account.
        _api_manager = F1TV_API()
        _api_manager.setLanguage(xbmc.getLanguage(format=xbmc.ISO_639_1))
        globals()['_signed_in_for'] = None
    if action == 'playModernContent' and username_setting:
        # Playback never waits on a full sign-in: the signed URL is
        # usually already prefetched and the session is kept fresh
        # in the background. Sign-in only happens if playback
        # actually fails below.
        manager = getattr(_api_manager, 'account_manager', None)
        if manager is not None:
            if not getattr(manager, 'username', ''):
                manager.username = username_setting
            configured = _ADDON.getSetting('pass' + 'word')
            if configured and getattr(manager, 'pass' + 'word', '') \
                    and manager.password != configured:
                manager._force_password_login = True
                manager.password = configured
            elif not getattr(manager, 'pass' + 'word', ''):
                manager.password = configured
        try:
            router(paramstring)
            xbmc.log('F1 TV playback started in {:.3f}s (no sign-in).'.format(
                time.time() - started), xbmc.LOGDEBUG)
            return
        except Exception as error:
            xbmc.log('F1 TV playback retry after sign-in: {}'.format(error),
                     xbmc.LOGWARNING)
    if username_setting and _cached_navigation_available(action, params):
        manager = getattr(_api_manager, 'account_manager', None)
        if manager is not None and not getattr(manager, 'username', ''):
            manager.username = username_setting
        try:
            router(paramstring)
            xbmc.log('F1 TV navigation {} took {:.3f}s (cached, no sign-in).'.format(
                action or 'home', time.time() - started), xbmc.LOGDEBUG)
        except Exception as error:
            xbmc.log('F1 TV cached navigation failed, retrying with '
                     'sign-in: {}'.format(error), xbmc.LOGWARNING)
        else:
            return

    try:
        username = username_setting
        password = _ADDON.getSetting('password')
        if not username:
            entered = xbmcgui.Dialog().input(_ADDON.getLocalizedString(40033) or 'F1 TV e-mail')
            if entered:
                username = entered.strip()
                _ADDON.setSetting('username', username)
        if not password:
            entered = xbmcgui.Dialog().input(
                _ADDON.getLocalizedString(40034) or 'F1 TV password',
                type=getattr(xbmcgui, 'INPUT_ALPHANUM', 0),
                option=getattr(xbmcgui, 'ALPHANUM_HIDE_INPUT', 1)
            )
            if entered:
                password = entered
                _ADDON.setSetting('password', password)
        if not username or not password:
            raise ValueError(_ADDON.getLocalizedString(40046) or 'F1 TV e-mail and password are required.')
        manager = getattr(_api_manager, 'account_manager', None)
        current_user = (getattr(manager, 'username', '') or '').strip().lower()
        if current_user and current_user != username.lower():
            _api_manager = F1TV_API()
            _api_manager.setLanguage(xbmc.getLanguage(format=xbmc.ISO_639_1))
        _api_manager.login(username, password)
    except Exception as error:
        error_message = str(error)
        xbmc.log(error_message, xbmc.LOGERROR)
        xbmc.log(
            'F1 TV sign-in traceback ({}):\n{}'.format(
                type(error).__name__,
                ''.join(traceback.format_tb(error.__traceback__))
            ),
            xbmc.LOGERROR
        )
        xbmcgui.Dialog().notification(
            _ADDON.getLocalizedString(40035) or 'F1 TV sign-in failed', error_message, _icon_path(), 8000
        )
        if action == 'playModernContent':
            _abort_playback()
            return
        list_item = xbmcgui.ListItem(label=_ADDON.getLocalizedString(40020) or 'Settings', offscreen=True)
        xbmcplugin.addDirectoryItem(_handle, get_url(action='settings'), list_item, True)
        xbmcplugin.endOfDirectory(_handle, cacheToDisc=False)
        return

    try:
        router(paramstring)
        xbmc.log('F1 TV navigation {} took {:.3f}s.'.format(
            action or 'home', time.time() - started), xbmc.LOGDEBUG)
    except Exception as error:
        xbmc.log('F1 TV error: {}'.format(error), xbmc.LOGERROR)
        xbmcgui.Dialog().notification(
            'F1 TV', str(error) or (_ADDON.getLocalizedString(40047) or 'Unexpected error.'), _icon_path(), 6000
        )
        if action == 'playModernContent':
            _abort_playback()
        else:
            xbmcplugin.endOfDirectory(_handle, succeeded=False)
