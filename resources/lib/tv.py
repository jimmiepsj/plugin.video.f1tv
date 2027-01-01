"""F1TV TV mode: full-screen window like a TV app.

Opened from Kodi's Programs section (xbmc.python.script /
provides executable). Sidebar mirrors the home folders (season,
archive with every season, shows, documentaries, ...); the panel
shows videos and subfolders as tiles. Selecting a video plays it
directly through the same manifest path as the folder view, so
sign-in, cameras and ambient audio behave the same.
"""
import re
import threading

import xbmc
import xbmcaddon
import xbmcgui

ADDON = xbmcaddon.Addon()
SIDEBAR = 100
PANEL = 200
HEADING = 300


def _card_entry(card):
    if not isinstance(card, dict):
        return None
    metadata = card.get('metadata')
    if not isinstance(metadata, dict):
        return None
    title = metadata.get('title') or metadata.get('label')
    if not isinstance(title, str) or not title:
        return None
    content_id = metadata.get('contentId')
    content_type = metadata.get('contentType')
    page_id = None
    emf = metadata.get('emfAttributes')
    if isinstance(emf, dict) and str(emf.get('PageID')).isdigit():
        page_id = str(emf['PageID'])
    else:
        for action in card.get('actions') or []:
            uri = action.get('uri') if isinstance(action, dict) else None
            if isinstance(uri, str):
                match = re.search(r'/PAGE/([0-9]+)(?:/|$)', uri)
                if match:
                    page_id = match.group(1)
                    break
    if content_type == 'VIDEO' and content_id is not None:
        kind, target = 'video', str(content_id)
    elif page_id:
        kind, target = 'page', page_id
    elif (content_type in ('BUNDLE', 'GROUP_OF_BUNDLES')
            and content_id is not None):
        kind, target = 'bundle', str(content_id)
    else:
        return None
    return {'title': title, 'kind': kind, 'target': target,
            'picture': metadata.get('pictureUrl'),
            'duration': _format_duration(metadata)}


def _format_duration(metadata):
    for key in ('duration', 'durationSeconds', 'runtime'):
        value = metadata.get(key)
        if isinstance(value, (int, float)) and value > 0:
            seconds = int(value)
            hours, rest = divmod(seconds, 3600)
            minutes, secs = divmod(rest, 60)
            if hours:
                return '{}:{:02d}:{:02d}'.format(hours, minutes, secs)
            return '{}:{:02d}'.format(minutes, secs)
        if isinstance(value, str) and ':' in value:
            return value
    return ''


def _entries(cards):
    entries, seen = [], set()
    for card in cards or []:
        entry = _card_entry(card)
        if entry and (entry['kind'], entry['target']) not in seen:
            seen.add((entry['kind'], entry['target']))
            entries.append(entry)
    return entries


def _rail_entries(rails):
    entries = []
    for rail in rails or []:
        if isinstance(rail, dict):
            entries.extend(_entries(rail.get('items')))
    # dedupe across rails, keep order
    seen, unique = set(), []
    for entry in entries:
        key = (entry['kind'], entry['target'])
        if key not in seen:
            seen.add(key)
            unique.append(entry)
    return unique


class TvWindow(xbmcgui.WindowXML):
    def onInit(self):
        self.sections = []
        self.stack = []
        try:
            from resources.lib import plugin
            self.plugin = plugin
            plugin._sign_in_once()
            rails = plugin._api_manager.getHomeRails()
        except Exception as error:
            xbmc.log('F1 TV TV mode load failed: {}'.format(error),
                     xbmc.LOGERROR)
            rails = []
        for rail in rails or []:
            if not isinstance(rail, dict):
                continue
            title = rail.get('title')
            if not isinstance(title, str) or not title.strip():
                continue
            if title.strip().lower().startswith('home hero'):
                entries = _entries(rail.get('items'))
                if entries:
                    self.sections.append(
                        (ADDON.getLocalizedString(40056) or 'Home',
                         entries))
                continue
            title = self.plugin._translate_menu_title(title)
            if rail.get('page_id'):
                self.sections.append(
                    (title, [('page', str(rail['page_id']))]))
            else:
                entries = _entries(rail.get('items'))
                if entries:
                    self.sections.append((title, entries))
        sidebar = self.getControl(SIDEBAR)
        sidebar.reset()
        for title, _ in self.sections:
            sidebar.addItem(xbmcgui.ListItem(label=title))
        if self.sections:
            self._show_section(0)
        self.setFocusId(SIDEBAR)

    def _load_page(self, page_id):
        try:
            rails = self.plugin._api_manager.getHomeRails(page_id=page_id)
        except Exception as error:
            xbmc.log('F1 TV TV mode page failed: {}'.format(error),
                     xbmc.LOGERROR)
            return []
        return _rail_entries(rails)

    def _load_bundle(self, content_id):
        try:
            catalog = self.plugin._api_manager.getModernVideoCatalog(
                content_id)
        except Exception as error:
            xbmc.log('F1 TV TV mode bundle failed: {}'.format(error),
                     xbmc.LOGERROR)
            return []
        entries = []
        if isinstance(catalog, dict):
            for container in catalog.get('containers') or []:
                if isinstance(container, dict):
                    entries.extend(_entries(container.get('items')))
        return entries

    def _show_entries(self, title, entries):
        from resources.lib.cameras import _image_url
        self.current = entries
        self.getControl(HEADING).setLabel(title)
        panel = self.getControl(PANEL)
        panel.reset()
        items = []
        for entry in entries:
            item = xbmcgui.ListItem(label=entry['title'])
            item.setProperty('duration', entry.get('duration') or '')
            image = _image_url(entry.get('picture'))
            if image:
                item.setArt({'thumb': image, 'icon': image,
                             'fanart': image})
            items.append(item)
        panel.addItems(items)

    def _show_section(self, index):
        title, entries = self.sections[index]
        self.stack = []
        if entries and isinstance(entries[0], tuple):
            loaded = self._load_page(entries[0][1])
            if loaded:
                entries = loaded
                self.sections[index] = (title, entries)
            else:
                entries = []  # keep placeholder so a retry reloads
        self._show_entries(title, entries)

    def _play(self, content_id, title):
        def run():
            try:
                from resources.lib import cameras
                api = self.plugin._api_manager
                self.plugin._sign_in_once()
                stream_url, manifest_type, entitlement = (
                    api.getModernManifest(content_id))
                if not stream_url:
                    raise ValueError('manifest unavailable')
                item = cameras.build_play_item(
                    ADDON.getSetting, stream_url, manifest_type,
                    entitlement, 0, title, None)
                cameras._remember_playback(content_id, stream_url, None)
                xbmc.Player().play(stream_url, item)
                threading.Thread(
                    target=cameras.prefetch_cameras,
                    args=(api, content_id), daemon=True).start()
            except Exception as error:
                xbmc.log('F1 TV TV mode play failed: {}'.format(error),
                         xbmc.LOGERROR)
                xbmcgui.Dialog().notification(
                    'F1TV',
                    ADDON.getLocalizedString(40045)
                    or 'F1 TV playback manifest unavailable.',
                    '', 4000)
        threading.Thread(target=run, daemon=True).start()

    def onClick(self, control_id):
        if control_id == SIDEBAR:
            index = self.getControl(SIDEBAR).getSelectedPosition()
            if 0 <= index < len(self.sections):
                self._show_section(index)
                self.setFocusId(PANEL)
        elif control_id == PANEL:
            index = self.getControl(PANEL).getSelectedPosition()
            if not (0 <= index < len(getattr(self, 'current', []))):
                return
            entry = self.current[index]
            if entry['kind'] == 'video':
                self._play(entry['target'], entry['title'])
            else:
                self.stack.append(
                    (self.getControl(HEADING).getLabel(), self.current))
                loader = (self._load_page if entry['kind'] == 'page'
                    else self._load_bundle)
                self._show_entries(entry['title'],
                                   loader(entry['target']))

    def onAction(self, action):
        if action.getId() in (xbmcgui.ACTION_PREVIOUS_MENU,
                              xbmcgui.ACTION_NAV_BACK):
            if getattr(self, 'stack', None):
                title, entries = self.stack.pop()
                self._show_entries(title, entries)
            elif self.getFocusId() == PANEL:
                self.setFocusId(SIDEBAR)
            else:
                self.close()


def open_window():
    window = TvWindow('f1tv-tv.xml', ADDON.getAddonInfo('path'),
                      'Default', '1080i')
    window.doModal()
    del window
