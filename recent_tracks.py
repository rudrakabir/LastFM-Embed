"""Publish a minimal public feed; never replace a good feed with an API failure."""
import json
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from datetime import timezone
from urllib.parse import unquote_plus
import os
from pathlib import Path
import sys
import tempfile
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


def rss_payload(raw):
    # Only accept public metadata for this account. Ignore HTML descriptions.
    if len(raw) > 2000000 or b'<!DOCTYPE' in raw.upper() or b'<!ENTITY' in raw.upper():
        raise FeedError('Unexpected RSS document')
    try:
        channel = ET.fromstring(raw.decode('utf-8-sig')).find('channel')
    except (ET.ParseError, UnicodeError, ValueError):
        raise FeedError('Invalid Last.fm RSS XML') from None
    ns = '{https://www.last.fm/api}'
    profile = 'https://www.last.fm/user/rudrakabir'
    if channel is None or channel.findtext('link', '').strip().rstrip('/') not in (profile, profile + '/library'):
        raise FeedError('Unexpected RSS account or channel')
    if channel.findtext(ns + 'user', 'rudrakabir').strip() != 'rudrakabir':
        raise FeedError('Wrong RSS user')
    tracks = []
    for item in channel.findall('item'):
        date = item.findtext('pubDate')
        if not date:  # currently playing
            continue
        try:
            played = parsedate_to_datetime(date)
            if played.tzinfo is None:
                played = played.replace(tzinfo=timezone.utc)
            stamp = int(played.timestamp())
        except (TypeError, ValueError, OverflowError, OSError):
            raise FeedError('Invalid RSS play date') from None
        if stamp > time.time() + 300:
            raise FeedError('RSS play date in future')
        link = item.findtext('link', '').strip()
        artist = item.findtext(ns + 'artist', '').strip()
        title = item.findtext(ns + 'track', '').strip()
        if not title or not artist:
            parts = urlsplit(link).path.split('/')
            if len(parts) != 5 or parts[1] != 'music' or parts[3] != '_':
                raise FeedError('Missing RSS artist or title')
            artist, title = unquote_plus(parts[2]), unquote_plus(parts[4])
        enclosure = item.find('enclosure')
        image = enclosure.get('url') if enclosure is not None else None
        if safe_url(image, {'lastfm-img.freetls.fastly.net'}):
            image = image.replace('lastfm-img.', 'lastfm.', 1)
        tracks.append({'name': title, 'artist': {'#text': artist},
                       'album': {'#text': item.findtext(ns + 'album', '')},
                       'url': link, 'date': {'uts': str(stamp)}, 'image': [{'#text': image}]})
        if len(tracks) == 5:
            break
    return {'recenttracks': {'track': tracks}}


AGENT = 'RudraKabirNow/2.0 (+https://rudrakabir.com/Now/)'


def public_tracks():
    # Independent, public RSS request. Do not pass any API credentials.
    request = Request('https://lfm.xiffy.nl/rudrakabir', headers={'User-Agent': AGENT})
    for attempt in range(3):
        try:
            with urlopen(request, timeout=15) as response:
                if urlsplit(response.url).hostname != 'lfm.xiffy.nl':
                    raise FeedError('Unexpected RSS redirect')
                return rss_payload(response.read(2000001))
        except HTTPError as exc:
            reason = f'Last.fm RSS HTTP {exc.code}'
            if exc.code < 500 and exc.code != 408:
                raise FeedError(reason + ': check feed availability on next run') from None
        except (URLError, TimeoutError, HTTPException, ConnectionError):
            reason = 'RSS network error'
        if attempt == 2:
            raise FeedError(reason)
        time.sleep(2 ** (attempt + 1))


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
                print('Last.fm API error 33 (Pro required). Reading public RSS.')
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
                print('Last.fm API error 33 (Pro required). Reading public RSS.')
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
            raise FeedError('Refusing an older snapshot')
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
