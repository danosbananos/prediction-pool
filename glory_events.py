"""
Glory events: upcoming cards, fight lists and results.

Sources (stdlib HTTP only):
- Glory API (Statamic) `events` collection: the card for each event, with the
  Glory ids of both fighters. After a fight the embedded stats JSON carries
  the winner, win type and round.
- Wikipedia "<year> in Glory": fight card tables, usually updated within
  minutes of each fight. Used as a second source for result suggestions.

Everything here is best-effort: on any network or parsing problem the
functions return empty results and the app keeps working by hand.
"""

import json
import logging
import re
import time
import unicodedata
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from difflib import SequenceMatcher

logger = logging.getLogger(__name__)

API_ROOT = 'https://glory-api.pinkyellow.computer/api/collections'
EVENTS_URL = f'{API_ROOT}/events/entries'
FIGHTERS_URL = f'{API_ROOT}/fighters/entries'
WIKI_RAW = 'https://en.wikipedia.org/w/index.php'
USER_AGENT = 'PredictionPool/1.0 (fight prediction game; github.com/danosbananos/prediction-pool)'

_cache = {}  # key -> (expires_at, value)


def _cached(key, ttl, producer):
    now = time.time()
    hit = _cache.get(key)
    if hit and hit[0] > now:
        return hit[1]
    value = producer()
    # Cache failures briefly too, so a slow source does not stall every request
    _cache[key] = (now + (ttl if value else min(ttl, 20)), value)
    return value


def _get(url, timeout=15, as_json=True):
    req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read()
    return json.loads(body) if as_json else body.decode('utf-8', 'replace')


def norm(text):
    """Lowercase, accent-free, letters only: for comparing fighter names."""
    text = unicodedata.normalize('NFKD', text or '')
    text = ''.join(c for c in text if not unicodedata.combining(c))
    return re.sub(r'[^a-z ]', '', text.lower().replace('-', ' ')).strip()


def same_fighter(x, y):
    """Loose name match that survives spelling variants ('Bakkali' / 'Bakali') and single names."""
    a, b = norm(x).split(), norm(y).split()
    if not a or not b:
        return False
    if a == b:
        return True
    if len(a) == 1 or len(b) == 1:
        return a[-1] == b[-1] or a[0] == b[0]
    if a[-1] == b[-1] and a[0][0] == b[0][0]:
        return True
    return SequenceMatcher(None, ' '.join(a), ' '.join(b)).ratio() >= 0.85


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------

def _parse_dt(value):
    try:
        return datetime.strptime((value or '')[:19], '%Y-%m-%dT%H:%M:%S')
    except ValueError:
        return None


def list_events(limit=12):
    """Upcoming events first (soonest on top), then the most recent past ones."""
    def produce():
        try:
            url = (f'{EVENTS_URL}?sort=-starts_at&limit={limit}'
                   '&fields=id,title,slug,starts_at,city,venue,country')
            data = _get(url).get('data', [])
        except Exception:
            logger.exception('Could not list Glory events')
            return []
        now = datetime.utcnow() - timedelta(hours=8)  # tonight's event stays "upcoming"
        upcoming, past = [], []
        for e in data:
            starts = _parse_dt(e.get('starts_at'))
            country = e.get('country') or {}
            item = {
                'id': e.get('id'),
                'title': pretty_title(e.get('title') or ''),
                'starts_at': starts.isoformat() if starts else None,
                'date_label': starts.strftime('%a %d %b %Y') if starts else '',
                'city': e.get('city') or '',
                'venue': e.get('venue') or '',
                'country': country.get('label') if isinstance(country, dict) else '',
                'upcoming': bool(starts and starts >= now),
            }
            (upcoming if item['upcoming'] else past).append(item)
        upcoming.sort(key=lambda i: i['starts_at'] or '')
        return upcoming + past[:4]
    return _cached(('events', limit), 600, produce)


def pretty_title(title):
    """'COLLISION 10' -> 'Glory Collision 10', 'GLORY RIVALS 8' -> 'Glory Rivals 8'."""
    words = title.strip().title().split()
    if words and words[0].lower() != 'glory':
        words.insert(0, 'Glory')
    return ' '.join(words)


FIGHT_TYPE_LABELS = {
    'world-title-fight': 'World title',
    'title-fight': 'World title',
    'interim-title-fight': 'Interim title',
    'final': 'Grand Prix final',
    'tournament-reserve': 'Grand Prix reserve',
    'featured-fight': '',
}


def _fight_type_label(slug):
    if not slug:
        return ''
    if slug in FIGHT_TYPE_LABELS:
        return FIGHT_TYPE_LABELS[slug]
    m = re.match(r'(quarterfinal|semifinal)-?(\d+)?$', slug)
    if m:
        name = 'quarter-final' if m.group(1) == 'quarterfinal' else 'semi-final'
        return f'Grand Prix {name}' + (f' {m.group(2)}' if m.group(2) else '')
    return slug.replace('-', ' ').capitalize()


def _first(value):
    """Statamic gives relations as lists of ids/slugs, or as full dicts on older entries."""
    if isinstance(value, list):
        value = value[0] if value else None
    return value


def _corner(value):
    """-> (glory_id, name or None)"""
    value = _first(value)
    if isinstance(value, dict):
        return value.get('id'), value.get('title')
    try:
        return int(value), None
    except (TypeError, ValueError):
        return None, None


def _slug_of(value):
    value = _first(value)
    if isinstance(value, dict):
        return value.get('slug') or value.get('value') or (value.get('title') or '').lower().replace(' ', '-')
    return value or ''


def _battle(fight):
    """The post-fight stats blob, if the fight has one."""
    stats = fight.get('stats')
    raw = stats.get('value') if isinstance(stats, dict) else None
    if not raw:
        return None
    try:
        return (json.loads(raw) if isinstance(raw, str) else raw).get('battle')
    except (ValueError, AttributeError):
        return None


def _result_from_fight(fight, card_entry):
    """-> {'winner': 'a'|'b'|'draw', 'method': 'ko'|'dec'|None, 'round': int|None} or None"""
    # Older entries: result fields directly on the card entry
    if card_entry.get('white_corner_win') or card_entry.get('black_corner_win'):
        winner = 'a' if card_entry.get('white_corner_win') else 'b'
        method, rnd = classify_method(card_entry.get('wow') or '', None)
        return {'winner': winner, 'method': method, 'round': rnd}
    battle = _battle(fight)
    if not battle or (battle.get('Status') or '').lower() != 'finished':
        return None
    win_id = battle.get('Winner')
    if win_id and win_id == battle.get('Red'):
        winner = 'a'
    elif win_id and win_id == battle.get('Blue'):
        winner = 'b'
    elif not win_id and (battle.get('WinType') or '').lower() in ('draw', 'd', 'md draw'):
        winner = 'draw'
    else:
        return None
    method, rnd = classify_method(battle.get('WinType') or '', battle.get('WinRound'))
    return {
        'winner': winner, 'method': method, 'round': rnd,
        # Stats use their own spelling of names: lets us check which corner "red" really is
        'red_name': battle.get('RedLastName') or battle.get('RedName') or '',
        'blue_name': battle.get('BlueLastName') or battle.get('BlueName') or '',
    }


def classify_method(text, rnd):
    """Map a free-form method ('TKO (referee stoppage)', 'UD', 'Ext.R Decision') to our two buckets."""
    t = (text or '').lower()
    method = None
    if re.search(r'\b(t?ko|knockout|stoppage|corner|retire|rtd|doctor|injur)', t):
        method = 'ko'
    elif re.search(r'\b(ud|sd|md|dec|decision|unanimous|split|majority|points)\b', t) or 'decision' in t:
        method = 'dec'
    try:
        rnd = int(rnd)
    except (TypeError, ValueError):
        rnd = None
    if method != 'ko' or not rnd or rnd < 1:
        rnd = None
    return method, rnd


def fetch_event(event_id, ttl=600):
    """Card of one event: chronological list of fights (first fight of the night first)."""
    def produce():
        try:
            e = _get(f'{EVENTS_URL}/{int(event_id)}', timeout=20).get('data') or {}
        except Exception:
            logger.warning('Could not fetch Glory event %s', event_id)
            return None
        if not e:
            return None
        starts = _parse_dt(e.get('starts_at'))
        fights = []
        programs = e.get('programs') or []
        for p_index, program in enumerate(programs):
            if not isinstance(program, dict):
                continue
            for c_index, entry in enumerate(program.get('fight_cards') or []):
                fight = entry.get('fight') if isinstance(entry.get('fight'), dict) else entry
                a_id, a_name = _corner(fight.get('white_corner'))
                b_id, b_name = _corner(fight.get('black_corner'))
                type_slug = _slug_of(fight.get('fight_type'))
                weight = (_slug_of(fight.get('weight_class')) or '').replace('-', ' ').capitalize()
                type_label = _fight_type_label(type_slug)
                try:
                    fight_id = int(fight.get('id'))
                except (TypeError, ValueError):
                    fight_id = None
                fights.append({
                    'glory_fight_id': fight_id,
                    'title': fight.get('title') or '',
                    'a_id': a_id, 'b_id': b_id, 'a_name': a_name, 'b_name': b_name,
                    # Tournament slots without fighters yet point both corners at one placeholder
                    'tbd': (not a_id or not b_id or a_id == b_id),
                    'weight_class': weight,
                    'type_slug': type_slug,
                    'type_label': type_label,
                    'label': ' · '.join(x for x in (weight, type_label) if x),
                    'is_title': 'title' in type_slug or type_slug == 'final',
                    'program': program.get('title') or '',
                    'result': _result_from_fight(fight, entry),
                    '_sort': (-p_index, -c_index),
                })
        # Programs and fights are listed headliner-first; the night runs the other way round
        fights.sort(key=lambda f: f.pop('_sort'))
        return {
            'id': e.get('id'),
            'title': pretty_title(e.get('title') or ''),
            'starts_at': starts.isoformat() if starts else None,
            'date_label': starts.strftime('%a %d %b %Y') if starts else '',
            'year': starts.year if starts else None,
            'city': e.get('city') or '',
            'venue': e.get('venue') or '',
            'fights': fights,
        }
    return _cached(('event', int(event_id)), ttl, produce)


def fetch_fighters(glory_ids):
    """Fetch several fighter entries in parallel -> {glory_id: entry}."""
    ids = [i for i in dict.fromkeys(glory_ids) if i]

    def one(gid):
        try:
            return gid, _get(f'{FIGHTERS_URL}/{int(gid)}', timeout=12).get('data') or None
        except Exception:
            return gid, None

    if not ids:
        return {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        return {gid: entry for gid, entry in pool.map(one, ids) if entry}


# ---------------------------------------------------------------------------
# Wikipedia results
# ---------------------------------------------------------------------------

def _clean_wiki(cell):
    cell = re.sub(r'<ref[^>]*?/>|<ref.*?</ref>', '', cell, flags=re.S)
    cell = re.sub(r'\{\{[^{}]*\}\}', '', cell)
    cell = re.sub(r'\[\[(?:[^\]|]*\|)?([^\]]*)\]\]', r'\1', cell)
    cell = re.sub(r"'{2,}", '', cell).replace('&nbsp;', ' ')
    cell = re.sub(r'^\s*(?:align|style|colspan|rowspan)\s*=[^|]*\|', '', cell)
    cell = re.sub(r'\((?:c|ic)\)', '', cell)
    return cell.strip(' |')


def parse_wiki_results(wikitext, event_title):
    """Finished fights of one event from a '<year> in Glory' page.

    -> [{'winner_name', 'loser_name', 'method', 'round', 'draw'}]
    """
    def key(title):
        return re.sub(r'[^a-z0-9 ]', '', title.lower()).replace('glory', '').split()

    want = key(event_title)
    section = None
    for m in re.finditer(r'^==\s*([^=].*?)\s*==\s*$', wikitext, flags=re.M):
        if key(m.group(1)) == want:
            rest = wikitext[m.end():]
            nxt = re.search(r'^==\s*[^=].*?==\s*$', rest, flags=re.M)
            section = rest[:nxt.start()] if nxt else rest
            break
    if not section:
        return []
    results = []
    for row in re.split(r'^\|-.*$', section, flags=re.M):
        cells = [_clean_wiki(c) for c in re.split(r'^\|', row, flags=re.M)[1:]]
        cells = [c for c in (x.strip() for x in cells)]
        for i, cell in enumerate(cells):
            verdict = cell.lower().rstrip('.')
            if verdict in ('def', 'defeated', 'drew with', 'draw') and 0 < i < len(cells) - 1:
                method_text = cells[i + 2] if len(cells) > i + 2 else ''
                rnd = cells[i + 3] if len(cells) > i + 3 else ''
                method, rnd = classify_method(method_text, re.sub(r'\D', '', rnd) or None)
                results.append({
                    'winner_name': cells[i - 1], 'loser_name': cells[i + 1],
                    'method': method, 'round': rnd,
                    'draw': verdict.startswith('dr'),
                })
                break
    return results


def fetch_wiki_results(event_title, year, ttl=45):
    def produce():
        try:
            url = WIKI_RAW + '?' + urllib.parse.urlencode({'title': f'{year}_in_Glory', 'action': 'raw'})
            text = _get(url, timeout=10, as_json=False)
        except Exception:
            logger.warning('Could not fetch Wikipedia results for %s', event_title)
            return []
        try:
            return parse_wiki_results(text, event_title)
        except Exception:
            logger.exception('Could not parse Wikipedia results for %s', event_title)
            return []
    return _cached(('wiki', event_title, year), ttl, produce)


def suggest_results(event_id, matches):
    """Result suggestions for the unresolved matches of a pool.

    `matches`: [{'id', 'glory_fight_id', 'a', 'b'}] -> {match_id: {'winner', 'method', 'round', 'source'}}
    """
    out = {}
    event = fetch_event(event_id, ttl=45) if event_id else None
    if event:
        by_id = {f['glory_fight_id']: f for f in event['fights'] if f['glory_fight_id']}
        for m in matches:
            fight = by_id.get(m.get('glory_fight_id'))
            res = fight and fight.get('result')
            if not res:
                continue
            winner = res['winner']
            # Double-check the corners by name when the stats give names
            if winner in ('a', 'b') and res.get('red_name'):
                red_is_a = same_fighter(res['red_name'], m['a'])
                red_is_b = same_fighter(res['red_name'], m['b'])
                if red_is_b and not red_is_a:
                    winner = 'b' if winner == 'a' else 'a'
            out[m['id']] = {'winner': winner, 'method': res['method'], 'round': res['round'], 'source': 'Glory'}
    missing = [m for m in matches if m['id'] not in out]
    if missing and event and event.get('year'):
        for r in fetch_wiki_results(event['title'], event['year']):
            for m in missing:
                if m['id'] in out:
                    continue
                pair = (same_fighter(r['winner_name'], m['a']), same_fighter(r['winner_name'], m['b']),
                        same_fighter(r['loser_name'], m['a']), same_fighter(r['loser_name'], m['b']))
                if pair[0] and pair[3] and not pair[1]:
                    winner = 'a'
                elif pair[1] and pair[2] and not pair[0]:
                    winner = 'b'
                else:
                    continue
                if r['draw']:
                    winner = 'draw'
                out[m['id']] = {'winner': winner, 'method': None if r['draw'] else r['method'],
                                'round': None if r['draw'] else r['round'], 'source': 'Wikipedia'}
    return out
