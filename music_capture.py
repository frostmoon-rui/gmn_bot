"""Detect recordings from supported players using Live Stream Downloader or direct browser capture."""

import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from urllib.parse import parse_qs, urlsplit

try:
    import fcntl
except ImportError:
    fcntl = None

from media_separation import MediaError, download_media


EXTENSION_ID = 'looepbdllpjgdmkpdcdffhdbmpbcfekj'
QQ_TRACK = 'https://y.qq.com/n/ryqq_v2/songDetail/'
QQ_PLAYER_URL = re.compile(r'^https://y\.qq\.com/n/ryqq_v2/player/?(?:[?#].*)?$')
QQ_PLAY_LABEL = re.compile(r'^(?:播放(?:歌曲)?|立即播放|play(?: song)?)$', re.I)
BROWSER_PROFILES = ('Microsoft/Edge/User Data', 'Google/Chrome/User Data')
BROWSER_SLOT = Lock()
BRIDGE = r"""
async ({extensionId, url}) => {
 const [tab] = await chrome.tabs.query({url});
 if (!tab) return [];
 return new Promise(resolve => {
  const port = chrome.runtime.connect(extensionId);
  const hits = [];
  const finish = () => {
    clearTimeout(timer);
    resolve(hits);
  };
  const timer = setTimeout(() => { port.disconnect(); finish(); }, 4500);
  port.onDisconnect.addListener(finish);
  port.onMessage.addListener(message => {
    for (const hit of Array.isArray(message) ? message : [message]) {
      if (hit?.cmd === 'media-detected' && typeof hit.value?.url === 'string') {
        hits.push(hit.value.url);
      }
    }
  });
  port.postMessage({cmd: 'find-media', tabId: tab.id, stream: true});
 });
}
"""


def _jamendo_url(url):
    try:
        parts = urlsplit(url)
        host = parts.hostname or ''
        if (parts.scheme == 'https' and parts.port in {None, 443}
                and parts.username is None and '\\' not in url
                and (host == 'jamendo.com' or host.endswith('.jamendo.com'))):
            return parts
    except (TypeError, ValueError):
        pass
    return None


def jamendo_track_id(url):
    parts = _jamendo_url(url)
    if parts and parts.hostname in {'jamendo.com', 'www.jamendo.com'}:
        match = re.fullmatch(r'/track/([0-9]{1,12})(?:/[^/]+)?/?', parts.path)
        if match:
            return match[1]
    return None


def match_jamendo_media(url, track_id):
    parts = _jamendo_url(url)
    if not parts or len(url) > 2048:
        return False
    if parts.hostname in {'jamendo.com', 'www.jamendo.com'}:
        return False
    fields = parse_qs(parts.query, max_num_fields=128) if parts.query.count('&') < 128 else {}
    return fields.get('trackid') == [track_id] or bool(
        re.fullmatch(rf'/(?:download/)?track/{track_id}(?:/[^/]+)*\.(?:mp3|ogg|flac|m4a|m3u8)', parts.path, re.I)
    )


@contextmanager
def _profile_file_lock(profile, timeout=0.0):
    if fcntl is None or profile is None:
        yield True
        return
    lock_path = Path(profile).parent / f'.{Path(profile).name}.browser.lock'
    handle = None
    locked = False
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock_path, 'a+', encoding='utf-8')
    except OSError:
        yield True
        return
    try:
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(0.1)
        yield True
    finally:
        if locked:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            handle.close()
        except OSError:
            pass


def qqmusic_browser_executable():
    for env_name in ('QQMUSIC_BROWSER_PATH', 'WEBSITE_BROWSER_PATH'):
        raw = os.environ.get(env_name, '').strip()
        if raw and Path(raw).is_file():
            return Path(raw)
    if os.name != 'nt':
        base = Path(__file__).resolve().parent / '.cache' / 'ms-playwright'
        for pattern in (
            'chromium-*/chrome-linux*/chrome',
            'chromium_headless_shell-*/chrome-headless-shell-linux*/chrome-headless-shell',
        ):
            for candidate in sorted(base.glob(pattern), reverse=True):
                if candidate.is_file():
                    return candidate
        for cmd in ('chromium', 'chromium-browser', 'google-chrome'):
            found = shutil.which(cmd)
            if found:
                return Path(found)
    return None


def _is_headless_shell(executable):
    return bool(executable and 'headless-shell' in Path(executable).name.lower())


def _launch_kwargs(args, *, headless=True, timeout=15000, locale='zh-CN', executable=None):
    opts = {'headless': headless, 'locale': locale, 'timeout': timeout, 'args': list(args)}
    exe = executable if executable is not None else qqmusic_browser_executable()
    if exe is not None:
        opts['executable_path'] = str(exe)
    else:
        opts['channel'] = 'chromium'
    return opts


def find_extension():
    explicit = os.environ.get('QQMUSIC_EXTENSION_DIR', '').strip()
    if explicit:
        path = Path(explicit)
        if (path / 'manifest.json').is_file():
            return path
    roots = []
    local = os.environ.get('LOCALAPPDATA')
    if local:
        roots.extend(Path(local) / profile for profile in BROWSER_PROFILES)
    profile = qqmusic_profile()
    if profile is not None:
        roots.append(profile.parent)
    for root in roots:
        candidates = []
        for pattern in (
            f'*/Extensions/{EXTENSION_ID}/*/manifest.json',
            f'extensions/{EXTENSION_ID}/*/manifest.json',
        ):
            for file in root.glob(pattern):
                try:
                    manifest = json.loads(file.read_text(encoding='utf-8-sig'))
                    version = tuple(int(part) for part in manifest['version'].split('.'))
                    if manifest.get('key') and version >= (0, 5, 7):
                        candidates.append((version, file.parent))
                except (KeyError, TypeError, OSError, ValueError):
                    continue
        if candidates:
            return max(candidates, key=lambda candidate: candidate[0])[1]
    return None


def _make_bridge(path):
    path.mkdir(exist_ok=True)
    manifest = {'manifest_version': 3, 'name': 'GMN recording detector bridge', 'version': '1.0',
                'permissions': ['tabs'], 'background': {'service_worker': 'gmn-bridge.js'}}
    (path/'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    (path/'gmn-bridge.js').write_text('chrome.runtime.onInstalled.addListener(() => {});', encoding='utf-8')
    (path/'probe.html').write_text('<!doctype html><title>Recording detector</title>', encoding='utf-8')


def qqmusic_profile():
    explicit = os.environ.get('QQMUSIC_PROFILE_DIR', '').strip()
    if explicit:
        return Path(explicit)
    local = os.environ.get('LOCALAPPDATA')
    if local:
        return Path(local, 'GMN-Bot/qqmusic-automation/profile')
    if os.name != 'nt':
        return Path(__file__).resolve().parent / 'qqmusic-automation' / 'profile'
    return None


def qqmusic_profile_ready(profile=None):
    target = qqmusic_profile() if profile is None else Path(profile)
    if not target or not target.is_dir():
        return False
    return any((
        (target / 'Local State').is_file(),
        (target / 'Default' / 'Network' / 'Cookies').is_file(),
        (target / 'Default' / 'Cookies').is_file(),
    ))


QQ_PLAYER_PAGE = 'https://y.qq.com/n/ryqq_v2/player'
QQ_LOGIN_LABEL = re.compile(r'^(?:\u767b\u5f55|log in|sign in)$', re.I)
QQ_AUTH_COOKIES = {'uin', 'skey', 'p_skey', 'qqmusic_key', 'qm_keyst', 'music_key'}


def _login_nav_timeout_ms():
    default = 18000 if sys.platform.startswith('linux') else 10000
    try:
        value = int(os.environ.get('GMN_QQMUSIC_NAV_TIMEOUT_MS', default))
    except ValueError:
        return default
    return max(8000, min(value, 30000))


def _player_login_status(page, context):
    from playwright.sync_api import TimeoutError as BrowserTimeout

    failed = False

    def auth_request(url):
        return urlsplit(url).hostname in {'y.qq.com', 'u.y.qq.com', 'c.y.qq.com', 'ptlogin2.qq.com'}

    def observe_failure(request):
        nonlocal failed
        if request.failure != 'net::ERR_ABORTED' and auth_request(request.url):
            failed = True

    def observe_response(response):
        nonlocal failed
        if response.status >= 429 and auth_request(response.url):
            failed = True

    page.on('requestfailed', observe_failure)
    page.on('response', observe_response)
    response = page.goto(QQ_PLAYER_PAGE, wait_until='domcontentloaded', timeout=_login_nav_timeout_ms())
    if not response or not response.ok or not QQ_PLAYER_URL.fullmatch(page.url):
        return 'unknown'

    header = page.locator('.mod_player_login')
    avatar = header.locator('img.player_login__cover')
    try:
        avatar.first.wait_for(state='visible', timeout=6000)
    except BrowserTimeout:
        cookies = context.cookies([QQ_PLAYER_PAGE])
        has_session = any(cookie['name'] in QQ_AUTH_COOKIES and cookie.get('value') for cookie in cookies)
        if not failed and not has_session and header.get_by_text(QQ_LOGIN_LABEL).filter(visible=True).count() == 1:
            return 'signed_out'
        return 'unknown'
    try:
        # Let QQ Music's silent refresh complete and flush cookies before closing.
        page.wait_for_timeout(2000)
    except Exception:
        pass
    return 'signed_in'


def qqmusic_session_expiry():
    """Return the earliest Unix expiry timestamp of key QQ Music session cookies (no values read)."""
    profile = qqmusic_profile()
    if not profile:
        return None
    cookies_db = profile / 'Default' / 'Network' / 'Cookies'
    if not cookies_db.is_file():
        cookies_db = profile / 'Default' / 'Cookies'
    if not cookies_db.is_file():
        return None
    epoch = datetime(1601, 1, 1, tzinfo=timezone.utc)
    try:
        with tempfile.TemporaryDirectory(prefix='gmn-qqexp-') as tmp:
            copy = Path(tmp) / 'Cookies'
            shutil.copy2(cookies_db, copy)
            conn = sqlite3.connect(copy)
            try:
                rows = conn.execute(
                    "SELECT expires_utc FROM cookies WHERE host_key LIKE '%qq.com' "
                    "AND name IN ('qqmusic_key', 'qm_keyst', 'psrf_access_token_expiresAt') AND expires_utc > 0"
                ).fetchall()
            finally:
                conn.close()
        stamps = [(epoch + timedelta(microseconds=row[0])).timestamp() for row in rows if row and row[0]]
        return min(stamps) if stamps else None
    except (OSError, sqlite3.Error, ValueError, OverflowError):
        return None


def _quick_login(page, expected):
    # Only the official account tile for the connected Bot. Never choose by position.
    account = str(expected or '')
    if not re.fullmatch(r'[1-9][0-9]{4,11}', account):
        return False
    for frame in page.frames:
        url = urlsplit(frame.url)
        if url.scheme != 'https' or url.hostname not in {
            'graph.qq.com', 'xui.ptlogin2.qq.com', 'ssl.ptlogin2.qq.com'
        }:
            continue
        tile = frame.locator(
            f'#qlogin_list a[uin="{account}"]:visible, '
            f'#qlogin_list a[data-uin="{account}"]:visible, '
            f'.quick-login-panel [data-uin="{account}"]:visible'
        )
        if tile.count() == 1:
            tile.click(timeout=1500)
            return True
    return False


def _login_panel(page):
    if not QQ_PLAYER_URL.fullmatch(page.url):
        return
    login = page.locator('.mod_player_login').get_by_text(QQ_LOGIN_LABEL).filter(visible=True)
    if login.count() == 1:
        login.click(timeout=2000)


def _recover_login(page, context, expected):
    status = _player_login_status(page, context)
    if status == 'unknown':
        return status
    if status == 'signed_in':
        now = time.time()
        def expiry():
            return min((c['expires'] for c in context.cookies([QQ_PLAYER_PAGE])
                        if c['name'] in {'qm_keyst', 'qqmusic_key', 'psrf_access_token_expiresAt'}
                        and c.get('expires', 0) > 0), default=None)
        before = expiry()
        if before is None or before > now + 12 * 3600:
            return status
        # Give the official homepage a chance to renew the session server-side.
        response = page.goto('https://y.qq.com/', wait_until='domcontentloaded', timeout=_login_nav_timeout_ms())
        if not response or not response.ok:
            return 'unknown'
        page.wait_for_timeout(2500)
        status = _player_login_status(page, context)
        after = expiry()
        if status == 'signed_in':
            print('[QQ Music renewal]:', 'extended' if after and after > before else 'not extended')
    if status != 'signed_out' or not expected:
        return status
    _login_panel(page)
    for _ in range(6):
        page.wait_for_timeout(500)
        if _quick_login(page, expected):
            page.wait_for_timeout(2500)
            break
    return _player_login_status(page, context)


def _login_launch_timeout_ms():
    default = 25000 if sys.platform.startswith('linux') else 15000
    try:
        value = int(os.environ.get('GMN_QQMUSIC_CHECK_TIMEOUT_MS', default))
    except ValueError:
        return default
    return max(10000, min(value, 45000))


def check_qqmusic_login(expected=None):
    """Check the dedicated profile without altering stored credentials or starting playback."""
    profile = qqmusic_profile()
    if not qqmusic_profile_ready(profile) or not BROWSER_SLOT.acquire(blocking=False):
        return 'unknown'
    try:
        with _profile_file_lock(profile, timeout=0.0) as acquired:
            if not acquired:
                return 'unknown'
            from playwright.sync_api import sync_playwright

            with sync_playwright() as runtime:
                context = runtime.chromium.launch_persistent_context(
                    profile, **_launch_kwargs(['--disable-background-networking'], headless=True, timeout=_login_launch_timeout_ms()),
                )
                try:
                    return _recover_login(context.pages[0], context, expected)
                finally:
                    context.close()
    except Exception as error:
        print('[QQ Music session check unavailable]:', type(error).__name__)
        return 'unknown'
    finally:
        BROWSER_SLOT.release()


def qqmusic_track_id(source):
    match = re.fullmatch(r'https://i2\.y\.qq\.com/a/song/([a-zA-Z0-9]{1,32})', source)
    return match[1] if match else None


def _qqmusic_media(url):
    try:
        parts = urlsplit(url)
        return (parts.scheme == 'https' and parts.port in (None, 443) and parts.username is None
                and '\\' not in url and len(url) <= 4096
                and bool(re.fullmatch(r'[a-z0-9-]+\.stream\.qqmusic\.qq\.com', parts.hostname or ''))
                and bool(re.fullmatch(r'/[A-Za-z0-9]+\.(?:mp3|m4a|aac|flac|ogg|opus|wav)', parts.path, re.I)))
    except ValueError:
        return False


@contextmanager
def _qqmusic_stage(name):
    try:
        yield
    except Exception as error:
        raise RuntimeError(name) from error


def _qqmusic_player(context, page):
    from playwright.sync_api import TimeoutError as BrowserTimeout

    play = page.get_by_role('button', name=QQ_PLAY_LABEL).or_(page.get_by_text(QQ_PLAY_LABEL)).filter(visible=True).first
    unavailable = page.get_by_text('\u6b4c\u66f2\u5df2\u4e0b\u67b6').filter(visible=True).first
    with _qqmusic_stage('play-button'):
        play.or_(unavailable).first.wait_for(state='visible', timeout=15000)
    if unavailable.is_visible():
        raise MediaError('qqmusic_unavailable')
    try:
        with context.expect_page(timeout=14000) as opened:
            with _qqmusic_stage('play-click'):
                play.click(timeout=5000)
        return opened.value
    except BrowserTimeout as error:
        if QQ_PLAYER_URL.fullmatch(page.url):
            return page
        raise RuntimeError('player-opening') from error


def _qqmusic_stream(context, worker, track_id):
    page = context.pages[0]
    with _qqmusic_stage('track-page'):
        page.goto(QQ_TRACK + track_id, wait_until='domcontentloaded', timeout=18000)
    observed = set()

    def remember(response):
        if (response.status in (200, 206) and _qqmusic_media(response.url)
                and not response.from_service_worker and QQ_PLAYER_URL.fullmatch(response.frame.url)):
            observed.add(response.url)

    context.on('response', remember)
    player = _qqmusic_player(context, page)
    with _qqmusic_stage('player-track'):
        player.wait_for_url(QQ_PLAYER_URL, timeout=12000)
        row = player.locator(f'a[href*="/songDetail/{track_id}"]').first.locator('xpath=ancestor::li[1]')
        row.wait_for(timeout=8000)
        match = re.search(r'(?<!\d)(\d{1,2}):([0-5]\d)(?!\d)', row.inner_text(timeout=3000))
    if match is None:
        print('[QQ Music browser unavailable]: player-duration missing')
        return None
    duration = int(match[1]) * 60 + int(match[2])
    if worker is not None:
        with _qqmusic_stage('media-discovery'):
            helper = context.new_page()
            helper.goto(worker.url.rsplit('/', 1)[0] + '/probe.html', timeout=5000)
            candidates = helper.evaluate(BRIDGE, {'extensionId': EXTENSION_ID, 'url': player.url})
        matched = {url for url in candidates if url in observed}
    else:
        with _qqmusic_stage('media-discovery'):
            for _ in range(24):
                if observed:
                    break
                player.wait_for_timeout(250)
        matched = set(observed)
    if len(matched) != 1:
        print('[QQ Music browser unavailable]: media-discovery returned', len(matched), 'matching sources')
        return None
    trial = '\u5b8c\u6574\u64ad\u653e\u9700\u8981\u5f00\u901a\u4f1a\u5458' in player.locator('body').inner_text(timeout=3000)
    return matched.pop(), duration, trial


def capture_qqmusic(source, target, *, retries=1):
    track_id = qqmusic_track_id(source)
    profile = qqmusic_profile()
    if not (track_id and qqmusic_profile_ready(profile)):
        return None
    exe = qqmusic_browser_executable()
    extension = find_extension()
    use_extension = bool(extension and not _is_headless_shell(exe))
    if not use_extension and os.name == 'nt':
        print('[QQ Music extension missing]: Live Stream Downloader not found')
        return None
    if not BROWSER_SLOT.acquire(timeout=20):
        print('[QQ Music browser busy]: skipped after waiting 20s')
        return None
    transient_stages = {'track-page', 'play-button', 'play-click', 'player-opening', 'player-track', 'media-discovery'}
    try:
        with _profile_file_lock(profile, timeout=20.0) as acquired:
            if not acquired:
                print('[QQ Music browser busy]: profile lock held by another process')
                return None
            from playwright.sync_api import sync_playwright

            base_args = [
                '--disable-background-networking', '--mute-audio',
                '--autoplay-policy=no-user-gesture-required',
                '--disk-cache-size=16777216', '--media-cache-size=16777216',
            ]
            if use_extension:
                bridge = profile.parent / 'bridge'
                _make_bridge(bridge)
                roots = f'{extension},{bridge}'
                launch_args = [f'--disable-extensions-except={roots}', f'--load-extension={roots}'] + base_args
            else:
                launch_args = base_args
            for attempt in range(max(0, retries) + 1):
                try:
                    with sync_playwright() as runtime:
                        context = runtime.chromium.launch_persistent_context(
                            profile, **_launch_kwargs(launch_args, headless=True, timeout=15000, executable=exe),
                        )
                        try:
                            worker = None
                            if use_extension:
                                worker = next((item for item in context.service_workers if item.url.endswith('/gmn-bridge.js')), None)
                                if worker is None:
                                    worker = context.wait_for_event('serviceworker',
                                        predicate=lambda item: item.url.endswith('/gmn-bridge.js'), timeout=6000)
                            stream = _qqmusic_stream(context, worker, track_id)
                            if stream is None:
                                if attempt < retries:
                                    time.sleep(1.5)
                                    continue
                                return None
                            url, duration, trial = stream
                            with _qqmusic_stage('media-download'):
                                download_media(url, target, allowed_url=_qqmusic_media)
                            return duration, trial
                        finally:
                            context.close()
                except MediaError:
                    raise
                except Exception as error:
                    stage = str(error) if error.__cause__ is not None else ''
                    if stage in transient_stages and attempt < retries:
                        print('[QQ Music browser retry]:', stage, type(error.__cause__).__name__)
                        time.sleep(1.5)
                        continue
                    if stage in transient_stages | {'media-download'}:
                        print('[QQ Music browser unavailable]:', stage, type(error.__cause__).__name__)
                    else:
                        print('[QQ Music browser unavailable]:', type(error).__name__)
                    return None
    finally:
        BROWSER_SLOT.release()


def _detect(context, bridge_url, source):
    def route_request(route):
        url = route.request.url
        if url.startswith('chrome-extension://') or _jamendo_url(url):
            route.fallback()
        else:
            route.abort()

    context.route('**/*', route_request)
    context.route_web_socket('**/*', lambda websocket: websocket.close())
    page = context.new_page()
    page.goto(source, wait_until='domcontentloaded', timeout=8000)
    track_id = jamendo_track_id(source)
    if jamendo_track_id(page.url) != track_id:
        return []
    play = page.get_by_role('button', name=re.compile(r'^(?:play|listen)(?: track)?$', re.I))
    if play.count() == 1:
        try:
            play.click(timeout=1500)
        except Exception:
            pass
    helper = context.new_page()
    helper.goto(bridge_url, timeout=3000)
    candidates = helper.evaluate(BRIDGE, {'extensionId': EXTENSION_ID, 'url': page.url})
    return list(dict.fromkeys(url for url in candidates if match_jamendo_media(url, track_id)))[:2]


def _detect_direct(context, source):
    track_id = jamendo_track_id(source)
    if not track_id:
        return []
    candidates = []

    def observe_response(response):
        url = response.url
        if not match_jamendo_media(url, track_id):
            return
        headers = getattr(response, 'headers', None)
        raw_ctype = headers.get('content-type', '') if headers and hasattr(headers, 'get') else ''
        ctype = raw_ctype.split(';', 1)[0].strip().lower() if isinstance(raw_ctype, str) else ''
        if ctype and not (
            ctype.startswith('audio/')
            or ctype in {'application/ogg', 'application/octet-stream', 'application/vnd.apple.mpegurl', 'application/x-mpegurl'}
        ):
            return
        if url not in candidates:
            candidates.append(url)

    def route_request(route):
        url = route.request.url
        if _jamendo_url(url):
            route.fallback()
        else:
            route.abort()

    context.on('response', observe_response)
    context.route('**/*', route_request)
    context.route_web_socket('**/*', lambda websocket: websocket.close())
    page = context.new_page()
    page.goto(source, wait_until='domcontentloaded', timeout=18000)
    if jamendo_track_id(page.url) != track_id:
        return []
    play = page.locator('button[title="Play" i], button[aria-label="Play" i], button[title="Listen" i]')
    try:
        play.first.wait_for(state='visible', timeout=12000)
    except Exception:
        pass
    if play.count() >= 1:
        try:
            play.first.click(timeout=3000)
        except Exception:
            pass
    else:
        fallback = page.get_by_role('button', name=re.compile(r'^(?:play|listen)(?: track)?$', re.I))
        if fallback.count() >= 1:
            try:
                fallback.first.click(timeout=3000)
            except Exception:
                pass
    deadline = time.monotonic() + 7.0
    while time.monotonic() < deadline:
        if candidates:
            page.wait_for_timeout(400)
            break
        page.wait_for_timeout(250)
    return list(dict.fromkeys(candidates))[:2]


def detect_recording(source):
    track_id = jamendo_track_id(source)
    if not track_id:
        return []
    exe = qqmusic_browser_executable()
    extension = None if _is_headless_shell(exe) else find_extension()
    if extension is None and exe is None and os.name == 'nt':
        return []
    if not BROWSER_SLOT.acquire(timeout=2):
        return []
    try:
        from playwright.sync_api import sync_playwright

        with tempfile.TemporaryDirectory(prefix='gmn-media-browser-', ignore_cleanup_errors=True) as folder:
            root = Path(folder)
            with sync_playwright() as runtime:
                if extension:
                    bridge = root / 'bridge'
                    _make_bridge(bridge)
                    roots = f'{extension},{bridge}'
                    opts = _launch_kwargs(
                        [f'--disable-extensions-except={roots}', f'--load-extension={roots}',
                         '--disable-background-networking', '--mute-audio'],
                        headless=True, timeout=12000, locale='en-US', executable=exe,
                    )
                    context = runtime.chromium.launch_persistent_context(
                        root / 'profile', service_workers='block', **opts,
                    )
                    try:
                        worker = next((item for item in context.service_workers if item.url.endswith('/gmn-bridge.js')), None)
                        if worker is None:
                            worker = context.wait_for_event(
                                'serviceworker',
                                predicate=lambda item: item.url.endswith('/gmn-bridge.js'),
                                timeout=5000,
                            )
                        return _detect(context, worker.url.rsplit('/', 1)[0] + '/probe.html', source)
                    finally:
                        context.close()
                opts = _launch_kwargs(
                    ['--disable-background-networking', '--mute-audio'],
                    headless=True, timeout=12000, locale='en-US', executable=exe,
                )
                context = runtime.chromium.launch_persistent_context(root / 'profile', **opts)
                try:
                    return _detect_direct(context, source)
                finally:
                    context.close()
    except Exception as error:
        print('[Recording browser unavailable]:', type(error).__name__)
        return []
    finally:
        BROWSER_SLOT.release()


if __name__ == '__main__':
    from playwright.sync_api import sync_playwright

    profile = qqmusic_profile()
    if profile is None:
        raise SystemExit('Could not resolve a QQ Music browser profile directory.')
    profile.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as runtime:
        context = runtime.chromium.launch_persistent_context(
            profile, **_launch_kwargs(['--disable-background-networking', '--no-first-run'], headless=False, timeout=15000),
        )
        page = context.pages[0]
        try:
            if _player_login_status(page, context) == 'signed_out':
                _login_panel(page)
        except Exception:
            print('Open the login panel manually if needed.')
        print('Sign in to QQ Music, then close the dedicated browser window.', flush=True)
        context.wait_for_event('close', timeout=0)
