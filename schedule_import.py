"""Read an internal Glory running order (photo, scan or PDF with handwritten
start times) and turn it into proposed changes for a pool's fight card.

Three parts, all free of Flask so they are easy to test:
- read_programme(): Claude reads the upload and returns the fights in order.
- parse_programme_text(): the same from typed or pasted text (fallback).
- plan_changes(): compares the programme with the fights in a pool.
"""
import base64
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone

from glory_events import norm, same_fighter

logger = logging.getLogger(__name__)

MODEL = os.environ.get('SCHEDULE_MODEL', 'claude-opus-5-5')
DEFAULT_TZ = 'Europe/Amsterdam'
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MEDIA_TYPES = {
    'image/jpeg': 'image', 'image/png': 'image', 'image/webp': 'image', 'image/gif': 'image',
    'application/pdf': 'document',
}

STATUS_ON, STATUS_CANCELLED = 'on', 'cancelled'


def ai_available():
    return bool(os.environ.get('ANTHROPIC_API_KEY'))


# ---------------------------------------------------------------------------
# Reading the upload with Claude
# ---------------------------------------------------------------------------

_NULLABLE_STR = {'anyOf': [{'type': 'string'}, {'type': 'null'}]}

PROGRAMME_SCHEMA = {
    'type': 'object',
    'properties': {
        'event_title': _NULLABLE_STR,
        'fights': {
            'type': 'array',
            'items': {
                'type': 'object',
                'properties': {
                    'fighter_a': {'type': 'string'},
                    'fighter_b': {'type': 'string'},
                    'start_time': _NULLABLE_STR,
                    'label': _NULLABLE_STR,
                    'status': {'type': 'string', 'enum': [STATUS_ON, STATUS_CANCELLED]},
                    'note': _NULLABLE_STR,
                },
                'required': ['fighter_a', 'fighter_b', 'start_time', 'label', 'status', 'note'],
                'additionalProperties': False,
            },
        },
        'notes': {'type': 'string'},
    },
    'required': ['event_title', 'fights', 'notes'],
    'additionalProperties': False,
}

SYSTEM_PROMPT = """You read internal running orders ("fight programmes") of Glory kickboxing events.
They are printed or typed lists of fights, often photographed with a phone, with start times
and corrections written on them by hand.

Return every fight on the programme, in the order in which the fights take place on the night
(the first fight of the night first, the main event last). If the sheet lists the main event
first, reverse it. Rules:
- fighter_a and fighter_b: the two fighters' full names as written. When a printed name is
  crossed out and another name is written next to it, use the handwritten replacement.
  When a name on the sheet is clearly the same person as a name on the known card below
  (a spelling variant, only the surname, a nickname), use the spelling from the known card.
- start_time: the start time for that fight as 24-hour "HH:MM" (handwritten or printed),
  or null when the sheet gives none. Write "9.15" or "21u15" as "21:15" only when the
  evening context makes it clear; otherwise keep the hour as written.
- label: a short description when the sheet gives one, e.g. "Heavyweight title",
  "Grand Prix semi-final 1", "Prelims"; otherwise null.
- status: "cancelled" when the whole fight is crossed out or marked as cancelled/off/vervalt,
  otherwise "on".
- note: anything handwritten about that fight you could not fit elsewhere, or a short remark
  when you are unsure how to read something (e.g. "time could be 20:45 or 20:15"); else null.
- notes: one or two sentences about the sheet as a whole (unreadable parts, breaks, etc.).
Do not invent fights or times that are not on the sheet."""


def _content_blocks(files):
    blocks = []
    for f in files:
        kind = MEDIA_TYPES.get(f['media_type'])
        if not kind:
            continue
        blocks.append({
            'type': kind,
            'source': {'type': 'base64', 'media_type': f['media_type'],
                       'data': base64.standard_b64encode(f['data']).decode('ascii')},
        })
    return blocks


def read_programme(files, known_fights=(), event_title=''):
    """files: [{'media_type': str, 'data': bytes}] -> parsed programme dict.

    Raises RuntimeError with a short, user-facing message when it cannot be read."""
    import anthropic  # imported here so the app starts without the package

    blocks = _content_blocks(files)
    if not blocks:
        raise RuntimeError('Upload a photo (JPG, PNG, WebP) or a PDF.')
    known = '\n'.join(f'- {a} vs {b}' for a, b in known_fights) or '(no fights known yet)'
    blocks.append({'type': 'text', 'text': (
        f'Event: {event_title or "unknown"}\n'
        f'Known card from the Glory website (may be outdated or incomplete):\n{known}\n\n'
        'Read the attached running order and return the fights.')})

    client = anthropic.Anthropic()
    try:
        response = client.beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            betas=['server-side-fallback-2026-07-01'],
            fallbacks='default',
            output_config={'effort': 'high',
                           'format': {'type': 'json_schema', 'schema': PROGRAMME_SCHEMA}},
            system=SYSTEM_PROMPT,
            messages=[{'role': 'user', 'content': blocks}],
        )
    except anthropic.AuthenticationError:
        raise RuntimeError('The Claude API key is not valid.')
    except anthropic.RateLimitError:
        raise RuntimeError('Claude is busy right now. Try again in a minute.')
    except anthropic.APIStatusError as e:
        logger.warning('Claude could not read the programme: %s', e)
        raise RuntimeError(f'Claude could not read it ({e.status_code}). Try again, or type the programme.')
    except anthropic.APIConnectionError:
        raise RuntimeError('Could not reach Claude. Try again in a minute.')

    if response.stop_reason == 'refusal':
        raise RuntimeError('Claude declined to read this file. Type the programme instead.')
    if response.stop_reason == 'max_tokens':
        raise RuntimeError('The programme was too long to read in one go.')
    text = next((b.text for b in response.content if b.type == 'text'), '')
    try:
        data = json.loads(text)
    except ValueError:
        raise RuntimeError('Claude returned something unreadable. Try again.')
    return clean_programme(data)


def clean_programme(data):
    """Normalise whatever came back (Claude or text) into a safe structure."""
    fights = []
    for f in (data.get('fights') or []):
        a = ' '.join(str(f.get('fighter_a') or '').split())[:200]
        b = ' '.join(str(f.get('fighter_b') or '').split())[:200]
        if not a or not b:
            continue
        fights.append({
            'fighter_a': a, 'fighter_b': b,
            'start_time': normalise_time(f.get('start_time')),
            'label': (str(f.get('label')).strip()[:120] or None) if f.get('label') else None,
            'status': STATUS_CANCELLED if f.get('status') == STATUS_CANCELLED else STATUS_ON,
            'note': (str(f.get('note')).strip()[:300] or None) if f.get('note') else None,
        })
    return {'event_title': (data.get('event_title') or None), 'fights': fights,
            'notes': str(data.get('notes') or '').strip()[:500]}


# ---------------------------------------------------------------------------
# Typed / pasted programme
# ---------------------------------------------------------------------------

_TIME_RE = re.compile(r'(?<![\d.:])([01]?\d|2[0-3])[:.hu]([0-5]\d)(?![\d.:])')
_NUMBERING_RE = re.compile(r'^\s*\d{1,2}[.)]\s+')
_VS_RE = re.compile(r'\s+(?:vs\.?|v\.?|tegen|-|–|—)\s+', re.I)
_CANCEL_RE = re.compile(r'\b(cancel+ed|cancel|off|vervalt|vervallen|geschrapt|afgelast|scratched)\b', re.I)


def normalise_time(value):
    if not value:
        return None
    m = _TIME_RE.search(str(value))
    if not m:
        return None
    return f'{int(m.group(1)):02d}:{m.group(2)}'


def parse_programme_text(text):
    """One fight per line, e.g. '19:30 Rico Verhoeven vs Levi Rigters (title)'.

    The time may stand anywhere on the line; 'x' or 'cancelled' marks a fight as off."""
    fights = []
    for raw in (text or '').splitlines():
        line = _NUMBERING_RE.sub('', raw.strip().lstrip('-*•').strip())
        if not line:
            continue
        time = normalise_time(line)
        line_wo_time = _TIME_RE.sub(' ', line, count=1) if time else line
        label = None
        m = re.search(r'\(([^)]*)\)', line_wo_time)
        if m:
            label = m.group(1).strip()
            line_wo_time = line_wo_time.replace(m.group(0), ' ')
        cancelled = bool(_CANCEL_RE.search(line_wo_time)) or bool(label and _CANCEL_RE.search(label))
        if label and _CANCEL_RE.search(label):
            label = None
        line_wo_time = _CANCEL_RE.sub(' ', line_wo_time)
        parts = _VS_RE.split(line_wo_time.strip(' :-–'), maxsplit=1)
        if len(parts) != 2:
            continue
        fights.append({'fighter_a': parts[0].strip(' :-–'), 'fighter_b': parts[1].strip(' :-–'),
                       'start_time': time, 'label': label or None,
                       'status': STATUS_CANCELLED if cancelled else STATUS_ON, 'note': None})
    return clean_programme({'fights': fights, 'notes': ''})


# ---------------------------------------------------------------------------
# Start times
# ---------------------------------------------------------------------------

def _zone(name):
    from zoneinfo import ZoneInfo
    try:
        return ZoneInfo(name or DEFAULT_TZ)
    except Exception:
        return ZoneInfo(DEFAULT_TZ)


def times_to_utc(times, event_start_utc, tz_name=DEFAULT_TZ, fallback_date=None):
    """['19:30', None, '00:15'] -> ['2026-12-12T18:30:00Z', None, '2026-12-12T23:15:00Z'].

    The date is the local date of the event start (or fallback_date). Times later in the
    list that are much earlier than the one before them roll over past midnight."""
    zone = _zone(tz_name)
    if event_start_utc:
        day = event_start_utc.replace(tzinfo=timezone.utc).astimezone(zone).date()
    else:
        day = fallback_date or datetime.now(zone).date()
    out, last = [], None
    for t in times:
        if not t:
            out.append(None)
            continue
        h, m = (int(x) for x in t.split(':'))
        local = datetime(day.year, day.month, day.day, h, m, tzinfo=zone)
        if last and local < last - timedelta(hours=6):
            local += timedelta(days=1)
        last = local
        out.append(local.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))
    return out


def utc_to_local_hhmm(iso, tz_name=DEFAULT_TZ):
    if not iso:
        return ''
    try:
        t = datetime.fromisoformat(iso.replace('Z', '+00:00'))
    except ValueError:
        return ''
    return t.astimezone(_zone(tz_name)).strftime('%H:%M')


# ---------------------------------------------------------------------------
# Comparing with a pool
# ---------------------------------------------------------------------------

def _pair_match(prog, match):
    """How a programme fight relates to a pool fight.

    -> ('same', swapped) | ('one', side_kept_in_match, prog_side_new) | None"""
    pa, pb = prog['fighter_a'], prog['fighter_b']
    ma, mb = match['a'], match['b']
    if same_fighter(pa, ma) and same_fighter(pb, mb):
        return ('same', False)
    if same_fighter(pa, mb) and same_fighter(pb, ma):
        return ('same', True)
    for kept, other in (('a', 'b'), ('b', 'a')):
        for p_same, p_new in (('fighter_a', 'fighter_b'), ('fighter_b', 'fighter_a')):
            if same_fighter(prog[p_same], match[kept]):
                return ('one', other, prog[p_new])
    return None


def plan_changes(programme, matches):
    """programme: clean_programme() output. matches: [{'id', 'a', 'b', 'starts_at', 'has_result',
    'label'}] in card order. Returns rows for the review screen, in programme order, followed by
    pool fights the programme does not mention.

    Row kinds: 'keep' (same fight, maybe a new time), 'swap' (one fighter replaced),
    'add' (new fight), 'cancel' (crossed out on the programme), 'missing' (not on it)."""
    used = set()
    rows = []
    for pos, prog in enumerate(programme['fights']):
        best = None
        for m in matches:
            if m['id'] in used:
                continue
            rel = _pair_match(prog, m)
            if rel and rel[0] == 'same':
                best = (m, rel)
                break
            if rel and best is None:
                best = (m, rel)
        row = {'pos': pos, 'prog': prog, 'match': None, 'kind': 'add',
               'replace_side': None, 'replace_name': None, 'replace_old': None}
        if best:
            m, rel = best
            used.add(m['id'])
            row['match'] = m
            if prog['status'] == STATUS_CANCELLED:
                row['kind'] = 'cancel'
            elif rel[0] == 'same':
                row['kind'] = 'keep'
            else:
                row['kind'] = 'swap'
                row['replace_side'] = rel[1]
                row['replace_name'] = rel[2]
                row['replace_old'] = m[rel[1]]
        elif prog['status'] == STATUS_CANCELLED:
            row['kind'] = 'skip'   # cancelled fight that is not in the pool: nothing to do
        rows.append(row)
    for m in matches:
        if m['id'] not in used:
            rows.append({'pos': None, 'prog': None, 'match': m, 'kind': 'missing',
                         'replace_side': None, 'replace_name': None, 'replace_old': None})
    return rows


def find_match_for(prog_a, prog_b, matches):
    """The pool fight (from a list of Match objects) that a reviewed row points at, by names."""
    for m in matches:
        if (same_fighter(prog_a, m.participant_a) and same_fighter(prog_b, m.participant_b)) or \
           (same_fighter(prog_a, m.participant_b) and same_fighter(prog_b, m.participant_a)):
            return m
    return None


def names_key(a, b):
    return '|'.join(sorted((norm(a), norm(b))))
