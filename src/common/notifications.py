"""Desktop release alerts and aggregate dashboard coverage progress."""

# standard imports
import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
from threading import Lock, RLock
import time
from typing import Iterator
from urllib.parse import quote

# lib imports
from packaging.version import InvalidVersion, Version
import requests
from sqlalchemy.orm import Session

# local imports
from common import config, definitions, helpers, locales, logger, threads, version
from media_servers import get_backend, ignored_library_ids
from themerr import storage

log = logger.get_logger(__name__)
_lock = RLock()
_loop_lock = Lock()
_loop: asyncio.AbstractEventLoop | None = None
_notifier = None
_RELEASE_KEY = 'release_notifications'
_COVERAGE_KEY = 'coverage_notifications'
_RELEASE_API = 'https://api.github.com/repos/Themerr/Themerr/releases'
_RELEASE_PAGE = 'https://github.com/Themerr/Themerr/releases'


def _load(key: str) -> dict:
    with Session(storage.engine()) as database:
        row = database.get(storage.AppSetting, key)
        try:
            data = json.loads(row.value) if row else {}
        except (TypeError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}


def _save(key: str, data: dict) -> None:
    with Session(storage.engine()) as database:
        database.merge(storage.AppSetting(key=key, value=json.dumps(data)))
        database.commit()


def _desktop_available() -> bool:
    return not definitions.Modes.DOCKER and (
        definitions.Platform.os_platform != 'linux' or bool(os.environ.get('DBUS_SESSION_BUS_ADDRESS'))
    )


@contextmanager
def listen() -> Iterator[None]:
    """Keep the notification backend on the application's running event loop."""
    global _loop, _notifier
    with _loop_lock:
        _loop = asyncio.get_running_loop()
    try:
        yield
    finally:
        with _loop_lock:
            _loop = None
        _notifier = None


def _open_link(url: str) -> None:
    try:
        if url == '/':
            from common import webapp

            if webapp.URL is None:
                return
            url = f'{webapp.URL}/'
        helpers.open_url_in_browser(url=url)
    except Exception as error:
        log.warning('Unable to open desktop notification link (%s)', type(error).__name__)


async def _dispatch(title: str, message: str, url: str) -> bool:
    global _notifier
    if _loop is not asyncio.get_running_loop():
        return False
    if _notifier is None:
        from desktop_notifier import DesktopNotifier, Icon

        _notifier = DesktopNotifier(
            app_name=definitions.Names.name,
            app_icon=Icon(path=Path(definitions.Paths.ROOT_DIR) / 'web' / 'images' / 'icon-default.png'),
        )

    def clicked() -> None:
        # The browser launch can block, so run it outside the notification loop.
        threads.run_in_thread(target=_open_link, args=(url,), name='Notification click', daemon=True).start()

    # The notifier can return an identifier even when the backend fails to send.
    dispatched_ids: set[str] = set()
    notifier = _notifier
    notifier.on_dispatched = dispatched_ids.add
    try:
        notification_id = await notifier.send(title=title, message=message, on_clicked=clicked)
    finally:
        notifier.on_dispatched = None
    return notification_id in dispatched_ids


def _send(title: str, message: str, *, url: str) -> bool:
    if not _desktop_available():
        return False

    with _lock:
        try:
            # Release the loop lock before waiting so shutdown can still unregister the loop.
            with _loop_lock:
                if _loop is None:
                    return False
                future = asyncio.run_coroutine_threadsafe(_dispatch(title, message, url), _loop)
            return future.result()
        except Exception as error:
            # Notification availability must never change the outcome of a refresh.
            log.warning('Desktop notification unavailable (%s)', type(error).__name__)
            return False


def _release_candidate(release: object, prereleases: bool) -> tuple[Version, str] | None:
    if not isinstance(release, dict) or type(release.get('draft')) is not bool or (
            type(release.get('prerelease')) is not bool or not isinstance(release.get('tag_name'), str)):
        raise ValueError('Invalid release metadata')
    if release['draft'] or (release['prerelease'] and not prereleases):
        return None
    try:
        available = Version(release['tag_name'])
    except InvalidVersion:
        return None
    if not prereleases and (available.is_prerelease or available.is_devrelease):
        return None
    return available, release['tag_name']


def _fetch_release(prereleases: bool) -> tuple[Version, str] | None:
    with requests.get(
        _RELEASE_API if prereleases else _RELEASE_API + '/latest',
        params={'per_page': 100} if prereleases else None,
        headers={'Accept': 'application/vnd.github+json', 'Cache-Control': 'no-cache'},
        timeout=10, allow_redirects=False,
    ) as response:
        if response.status_code == 404 and not prereleases:
            return None
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError('Unexpected release response')
        payload = response.json()
    releases = payload if prereleases else [payload]
    if not isinstance(releases, list):
        raise ValueError('Invalid release list')
    candidates = []
    for release in releases:
        candidate = _release_candidate(release, prereleases)
        if candidate is not None:
            candidates.append(candidate)
    return max(candidates, key=lambda candidate: candidate[0]) if candidates else None


def check_for_releases() -> None:
    """Check hourly for a newer release and remember alerts across restarts.

    Pre-releases require the installation's explicit opt-in. Source checkouts
    compare against 0.0.0; installations without a desktop skip the check.
    """
    if not config.CONFIG['Notifications']['NEW_RELEASE'] or not _desktop_available():
        return
    try:
        installed = Version(version.VERSION)
        with _lock:
            prereleases = config.CONFIG['Notifications']['FOLLOW_PRERELEASES']
            state = _load(_RELEASE_KEY)
            now = time.time()
            if state.get('prereleases') == prereleases and now < state.get('next_check', 0):
                return
            state.update(prereleases=prereleases, next_check=now + 3600)
            _save(_RELEASE_KEY, state)
            release = _fetch_release(prereleases)
            if release is None:
                return
            available, tag = release
            if available <= installed or available <= Version(state.get('notified_version', '0.0.0')):
                return
            _ = locales.get_text()
            url = f'{_RELEASE_PAGE}/tag/{quote(tag, safe="")}'
            message = _('%(app)s %(version)s is available.\n%(url)s') % {
                'app': definitions.Names.name,
                'version': tag,
                'url': url,
            }
            if _send(_('New release available'), message, url=url):
                state['notified_version'] = str(available)
                _save(_RELEASE_KEY, state)
    except Exception as error:
        log.warning('Release notification check failed (%s)', type(error).__name__)


def refresh_completed() -> None:
    """Notify only when total theme coverage rises between successful refreshes.

    Counts include media and collections across all saved servers, matching the
    dashboard. The first refresh or a changed server or library selection sets a baseline.
    """
    try:
        with _lock:
            records = get_backend().list_servers()
            items = []
            exclusions = {}
            for record in records:
                ignored = ignored_library_ids(record)
                if ignored:
                    exclusions[record['id']] = sorted(ignored)
                with storage.server_scope(record['id']):
                    snapshot = storage.get_dashboard(excluded_library_ids=ignored) or {}
                items.extend(item for section in snapshot.values() for item in section['items'])
            server_states = sorted((record['id'], record['enabled']) for record in records)
            current = {
                'servers': [list(state) for state in server_states],
                'ignored_libraries': exclusions,
                'total': len(items),
                'installed': sum(bool(item['theme']) for item in items),
            }
            previous = _load(_COVERAGE_KEY)
            _save(_COVERAGE_KEY, current)
            if not config.CONFIG['Notifications']['COVERAGE_INCREASE'] or (
                    previous.get('servers') != current['servers']
                    or previous.get('ignored_libraries', {}) != exclusions
                    or not previous.get('total')
                    or not current['total']
            ):
                return
            if current['installed'] * previous['total'] <= previous['installed'] * current['total']:
                return
            before = previous['installed'] / previous['total'] * 100
            after = current['installed'] / current['total'] * 100
            _ = locales.get_text()
            message = _(
                'Theme coverage increased by %(increase)s percentage points: %(before)s%% → %(after)s%%. '
                '%(installed)s of %(total)s items have themes.'
            ) % {
                'increase': f'{after - before:.3g}',
                'before': f'{before:.2f}',
                'after': f'{after:.2f}',
                'installed': current['installed'],
                'total': current['total'],
            }
            _send(_('Refresh completed'), message, url='/')
    except Exception as error:
        log.warning('Coverage notification unavailable (%s)', type(error).__name__)
