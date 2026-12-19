"""Publish a minimal public feed; never replace a good feed with an API failure."""
import json
from html.parser import HTMLParser
from datetime import datetime, timezone
import os
from pathlib import Path
import sys
import tempfile
import subprocess
import shutil
import time
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen


class FeedError(ValueError):
    pass


def safe_url(value, hosts):
    if not isinstance(value, str):
        return None
    try:
        url = urlsplit(value)
        if (url.scheme == 'https' and url.hostname in hosts and not url.username
                and not url.password and url.port in (None, 443) and not url.query
                and not url.fragment and url.path.startswith('/')):
            return value
    except ValueError:
        pass
    return None


def text(value, required=False):
    if not isinstance(value, str) or (required and not value.strip()):
        raise FeedError('Invalid track metadata')
    return value.strip()


def make_feed(payload):
    if not isinstance(payload, dict) or 'error' in payload:
        raise FeedError('Last.fm API unavailable')
    recent = payload.get('recenttracks')
    if not isinstance(recent, dict) or not isinstance(recent.get('track'), list):
        raise FeedError('Malformed recent tracks')
    items = []
    for track in recent['track']:
        if not isinstance(track, dict):
            raise FeedError('Malformed track')
        attrs = track.get('@attr', {})
        if not isinstance(attrs, dict):
            raise FeedError('Malformed track attributes')
        if attrs.get('nowplaying') == 'true':
            continue
        try:
            title = text(track['name'], True)
            artist = text(track['artist']['#text'], True)
            album = text(track.get('album', {}).get('#text', ''))
            stamp = track['date']['uts']
            if not isinstance(stamp, str) or not stamp.isdecimal() or int(stamp) <= 0:
                raise FeedError('Invalid scrobble date')
            link = safe_url(track['url'], {'www.last.fm', 'last.fm'})
            if not link or not urlsplit(link).path.startswith('/music/'):
                raise FeedError('Invalid track URL')
            art = None
            images = track.get('image', [])
            if not isinstance(images, list):
                raise FeedError('Malformed artwork')
            for entry in reversed(images):
                if not isinstance(entry, dict):
                    raise FeedError('Malformed artwork')
                candidate = safe_url(entry.get('#text'), {'lastfm.freetls.fastly.net'})
                if candidate and '2a96cbd8b46e442fc41c2b86b821562f' not in candidate:
                    art = candidate
                    break
            items.append(dict(title=title, artist=artist, album=album,
                              url=link, image=art, played_at=int(stamp)))
        except (KeyError, TypeError, AttributeError) as exc:
            raise FeedError('Malformed completed scrobble') from exc
    if len(items) < 5:
        raise FeedError('Expected five completed scrobbles')
    # Stable sort preserves repeat plays, including ties; no deduplication.
    items.sort(key=lambda item: item['played_at'], reverse=True)
    return {'version': 1, 'user': 'rudrakabir', 'items': items[:5]}


class Library(HTMLParser):
    """Extract completed rows from the public library, never page scripts."""
    def __init__(self):
        super().__init__()
        self.rows = []
        self.row = self.column = None

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        classes = (fields.get('class') or '').split()
        if tag == 'tr':
            self.row = {} if 'chartlist-row' in classes and 'chartlist-row--now-scrobbling' not in classes else None
            self.column = None
        if self.row is None:
            return
        if tag == 'td':
            self.column = next((c[10:] for c in classes if c.startswith('chartlist-')), None)
        elif tag == 'a' and self.column in ('name', 'artist', 'album'):
            link = fields.get('href') or ''
            if link.startswith('/music/'):
                self.row[self.column] = fields.get('title') or ''
                if self.column == 'name':
                    self.row['url'] = 'https://www.last.fm' + link
        elif tag == 'img' and self.column in ('image', 'cover'):
            self.row['image'] = fields.get('src')
        elif self.column == 'timestamp' and fields.get('title'):
            self.row['date'] = fields['title']
        if fields.get('data-timestamp'):
            self.row['uts'] = fields['data-timestamp']

    def handle_data(self, data):
        if self.row is not None and self.column in ('name', 'artist', 'album') and data.strip():
            if not self.row.get(self.column):
                self.row[self.column] = data.strip()

    def handle_endtag(self, tag):
        if tag == 'td':
            self.column = None
        if tag == 'tr' and self.row is not None:
            self.rows.append(self.row)
            self.row = None

    def payload(self):
        tracks = []
        for row in self.rows[:5]:
            stamp = row.get('uts')
            if not stamp:
                for fmt in ('%d %b %Y, %H:%M', '%d %B %Y, %H:%M', '%d %b %Y, %H:%M:%S'):
                    try:
                        date = datetime.strptime(row.get('date', ''), fmt)
                        stamp = str(int(date.replace(tzinfo=timezone.utc).timestamp()))
                        break
                    except ValueError:
                        continue
            if not stamp:
                raise FeedError('Public library timestamp missing or changed')
            tracks.append({'name': row.get('name'), 'artist': {'#text': row.get('artist')},
                           'album': {'#text': row.get('album', '')}, 'url': row.get('url'),
                           'date': {'uts': stamp}, 'image': [{'#text': row.get('image')}]})
        if len(tracks) != 5:
            raise FeedError('Public library missing completed rows; check visibility or markup')
        return {'recenttracks': {'track': tracks}}


AGENT = 'RudraKabirNow/2.0 (+https://rudrakabir.com/Now/)'


def public_tracks():
    """Read the same public library visitors see, in a clean browser profile."""
    browser = shutil.which('google-chrome') or shutil.which('chromium')
    if not browser:
        raise FeedError('Chrome required for public library on this runner')
    for attempt in range(2):
        with tempfile.TemporaryDirectory() as profile:
            try:
                result = subprocess.run(
                    [browser, '--headless', '--lang=en-US', '--disable-extensions',
                     '--user-data-dir=' + profile, '--virtual-time-budget=10000', '--dump-dom',
                     'https://www.last.fm/user/rudrakabir/library'],
                    env={k: os.environ[k] for k in ('PATH', 'HOME', 'LANG') if k in os.environ},
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=35)
            except subprocess.TimeoutExpired:
                if attempt:
                    raise FeedError('Public library timed out twice') from None
                time.sleep(3)
                continue
            if result.returncode:
                raise FeedError('Chrome failed to load public library; check runner browser')
            parser = Library()
            page = result.stdout.decode('utf-8')
            parser.feed(page)
            if len(parser.rows) < 5:
                if any(marker in page.lower() for marker in ('challenge-platform', 'captcha', 'just a moment', 'client challenge', 'fastly-challenge', 'verify you are human')):
                    raise FeedError('Public library requires interactive verification')
                print(f'Library rows: {len(parser.rows)}, table rows: {page.count("<tr")}, '
                      f'chart markers: {page.count("chartlist")}, page bytes: {len(result.stdout)}')
            return parser.payload()


def request_tracks(key):
    query = urlencode(dict(method='user.getRecentTracks', user='rudrakabir',
                           api_key=key, format='json', limit=10))
    request = Request('https://ws.audioscrobbler.com/2.0/?' + query,
                      headers={'User-Agent': AGENT})
    with urlopen(request, timeout=15) as response:
        return json.load(response)


def fetch_payload(key):
    for attempt in range(3):
        delay = 2 ** (attempt + 1)
        try:
            payload = request_tracks(key.strip())
            if not isinstance(payload, dict) or 'error' not in payload:
                return payload
            code = payload['error']
            if type(code) is not int or not 0 <= code <= 999:
                raise FeedError('Unexpected API error format')
            reason = f'Last.fm API error {code}'
            if code == 33:
                print('Last.fm API error 33 (Pro required). Reading public library.')
                return public_tracks()
            if code in (10, 26):
                raise FeedError(reason + ': check LASTFM_API_KEY and app status')
            if code not in (11, 16, 29):
                raise FeedError(reason)
            if code == 29:
                delay = 30
        except HTTPError as exc:
            reason = f'Last.fm HTTP {exc.code}'
            # Only report known provider codes, never echoed text or request URLs.
            try:
                body = json.loads(exc.read(65536))
                code = body.get('error') if isinstance(body, dict) else None
            except (ValueError, OSError, HTTPException):
                code = None
            if type(code) is int and code in (2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 13, 16, 26, 29, 33):
                reason += f' (API error {code})'
            else:
                reason += ' (no recognized API error code)'
            if code == 33:
                print('Last.fm API error 33 (Pro required). Reading public library.')
                return public_tracks()
            if code in (10, 26):
                raise FeedError(reason + ': check LASTFM_API_KEY and app status') from None
            if exc.code in (401, 403) and code != 29:
                raise FeedError(reason + ': check app key and runner access') from None
            if code != 29 and exc.code not in (408, 429) and exc.code < 500:
                raise FeedError(reason) from None
            retry = (exc.headers or {}).get('Retry-After', '')
            if retry.isdecimal() and len(retry) < 6:
                delay = int(retry)
            elif exc.code == 429 or code == 29:
                delay = 30
        except (URLError, TimeoutError, HTTPException, ConnectionError):
            reason = 'Last.fm network or timeout error'
        except (json.JSONDecodeError, UnicodeError):
            reason = 'Last.fm returned invalid JSON'
        if attempt == 2 or delay > 60:
            raise FeedError(reason + ': retry on next run')
        print(f'::warning::{reason}. Retry in {delay}s')
        time.sleep(delay)


def refresh(path, key, fetcher=fetch_payload):
    feed = make_feed(fetcher(key) if key and key.strip() else public_tracks())
    if Path(path).exists():
        try:
            previous = json.loads(Path(path).read_text())['items'][0]['played_at']
        except (ValueError, KeyError, IndexError, TypeError):
            previous = None
        if isinstance(previous, int) and feed['items'][0]['played_at'] + 59 < previous:
            raise FeedError('Refusing an older library snapshot')
    data = json.dumps(feed, ensure_ascii=False, indent=2) + '\n'
    path = Path(path)
    if path.exists() and path.read_text(encoding='utf-8') == data:
        return False
    # Validate the entire response before writing, then atomically replace.
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                     delete=False) as handle:
        temporary = Path(handle.name)
        handle.write(data)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return True


if __name__ == '__main__':
    try:
        changed = refresh('lastfm_data.json', os.environ.get('LASTFM_API_KEY'))
        print('Public feed updated.' if changed else 'Public feed unchanged.')
    except FeedError as exc:
        # FeedError messages are controlled locally, never raw provider data.
        print(f'::error::{exc}. Last good feed retained.', file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        # Never log HTTP exceptions: their URLs can contain the API key.
        print(f'::error::Last.fm refresh failed ({type(exc).__name__}). Last good feed retained.', file=sys.stderr)
        sys.exit(1)
