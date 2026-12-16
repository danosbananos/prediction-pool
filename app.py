import math
import os
import re
import io
import csv
import re
import json
import uuid
import threading
import secrets
import logging
from datetime import datetime, timedelta, timezone
from functools import wraps

from flask import (
    Flask, render_template, request, redirect, url_for,
    flash, session, abort, jsonify, Response, g, has_request_context
)
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import generate_password_hash, check_password_hash
from fighter_lookup import lookup_fighter, _has_abbreviated_first_name
from odds_lookup import lookup_odds
import glory_events
import schedule_import

logger = logging.getLogger(__name__)

app = Flask(__name__)
# Use a stable secret key: env var, or fall back to a file-based key so
# sessions survive server restarts during development.
def _get_or_create_secret_key():
    env_key = os.environ.get('SECRET_KEY')
    if env_key:
        return env_key
    key_file = os.path.join(os.path.dirname(__file__), 'instance', '.secret_key')
    os.makedirs(os.path.dirname(key_file), exist_ok=True)
    if os.path.exists(key_file):
        with open(key_file) as f:
            return f.read().strip()
    key = secrets.token_hex(32)
    with open(key_file, 'w') as f:
        f.write(key)
    return key

app.config['SECRET_KEY'] = _get_or_create_secret_key()
database_url = os.environ.get('DATABASE_URL', 'sqlite:///pool.db')
if database_url.startswith('postgres://'):
    database_url = database_url.replace('postgres://', 'postgresql://', 1)
# Newer SQLAlchemy versions default to the psycopg (v3) driver; we ship psycopg2.
if database_url.startswith('postgresql://'):
    database_url = database_url.replace('postgresql://', 'postgresql+psycopg2://', 1)
app.config['SQLALCHEMY_DATABASE_URI'] = database_url
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
if database_url.startswith('postgresql'):
    # Check connections before use and refresh them regularly, so a connection the
    # database or proxy dropped never makes a request hang.
    # Opening a connection costs several round trips, so keep them open (TCP keepalives stop
    # proxies from dropping idle ones) instead of replacing them every few minutes.
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
        'pool_pre_ping': True, 'pool_recycle': 1500, 'pool_size': 8, 'max_overflow': 10,
        'connect_args': {'keepalives': 1, 'keepalives_idle': 30, 'keepalives_interval': 10, 'keepalives_count': 3},
    }
# Keep people signed in on their phone for a year (cookie survives browser restarts)
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=365)
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
# On Railway the site is always https: never send the sign-in cookie over plain http.
ON_RAILWAY = any(k.startswith('RAILWAY_') for k in os.environ)
app.config['SESSION_COOKIE_SECURE'] = ON_RAILWAY

db = SQLAlchemy(app, session_options={'expire_on_commit': False})


# ---- Request timing: visible in the browser (Server-Timing header) and in the logs ----
import time as _time
from sqlalchemy import event as _sa_event
from sqlalchemy.engine import Engine as _Engine


@_sa_event.listens_for(_Engine, 'before_cursor_execute')
def _query_start(conn, cursor, statement, parameters, context, executemany):
    context._pp_start = _time.perf_counter()


@_sa_event.listens_for(_Engine, 'after_cursor_execute')
def _query_end(conn, cursor, statement, parameters, context, executemany):
    if has_request_context():
        g.db_ms = getattr(g, 'db_ms', 0.0) + 1000 * (_time.perf_counter() - context._pp_start)
        g.db_n = getattr(g, 'db_n', 0) + 1


@app.before_request
def _timing_start():
    g.t0 = _time.perf_counter()


@app.after_request
def _timing_end(resp):
    total = 1000 * (_time.perf_counter() - getattr(g, 't0', _time.perf_counter()))
    db_ms, db_n = getattr(g, 'db_ms', 0.0), getattr(g, 'db_n', 0)
    resp.headers['Server-Timing'] = f'app;dur={total:.0f}, db;dur={db_ms:.0f};desc="{db_n} queries"'
    if total > 400:
        logger.warning('SLOW %s %s: %.0f ms total, %.0f ms in %d queries',
                       request.method, request.path, total, db_ms, db_n)
    return resp


@app.context_processor
def _og_image():
    """Absolute URL of the link-preview image (WhatsApp and friends need https and a full URL)."""
    url = url_for('static', filename='og.jpg', v=2, _external=True)
    if not request.host.startswith(('localhost', '127.0.0.1')):
        url = url.replace('http://', 'https://', 1)
    return {'og_image_url': url}


@app.before_request
def _make_session_permanent():
    session.permanent = True


# ---- Data protection basics: same-site posts only, no indexing, safe headers ----

@app.before_request
def _same_origin_posts():
    """A form or fetch that changes something must come from our own pages."""
    if request.method in ('GET', 'HEAD', 'OPTIONS'):
        return None
    origin = request.headers.get('Origin', '')
    if not origin or origin == 'null':
        return None
    from urllib.parse import urlsplit
    ours = {request.host, request.headers.get('X-Forwarded-Host', '')}
    if urlsplit(origin).netloc not in ours:
        logger.warning('Blocked cross-site %s %s from %s', request.method, request.path, origin)
        abort(403)
    return None


PRIVATE_PREFIXES = ('/pool/', '/admin', '/settings')
# Pool pages anyone with the link may open: the join and sign-in forms (and signing out).
POOL_OPEN_ENDPOINTS = {'join_pool', 'signin', 'logout'}
# The second screen (iPad / TV) also opens with a key in its link, so it needs no PIN.
SCREEN_ENDPOINTS = {'pool_screen', 'pool_screen_json'}


def screen_key(pool_id):
    import hashlib, hmac
    return hmac.new(app.config['SECRET_KEY'].encode(), f'screen:{pool_id}'.encode(), hashlib.sha256).hexdigest()[:20]


def screen_key_ok(pool_id, key):
    import hmac
    return bool(key) and hmac.compare_digest(str(key), screen_key(pool_id))


@app.before_request
def _members_only():
    """A pool is for its players: with only the link you get the join page, not the names and picks."""
    pool_id = (request.view_args or {}).get('pool_id')
    if not pool_id or request.endpoint in POOL_OPEN_ENDPOINTS or request.endpoint.startswith('admin_'):
        return None
    if session.get(f'creator_{pool_id}') or current_participant(pool_id) or is_admin():
        return None
    if request.endpoint in SCREEN_ENDPOINTS and screen_key_ok(pool_id, request.args.get('k', '')):
        return None   # a second screen opened with the link a player sent to it
    session.pop(f'participant_{pool_id}', None)  # a player who was removed
    if request.method != 'GET' or request.is_json or request.path.endswith('.json'):
        return jsonify({'ok': False, 'error': 'Join the pool first.'}), 403
    return redirect(url_for('join_pool', pool_id=pool_id))


@app.after_request
def _safe_headers(resp):
    resp.headers.setdefault('X-Content-Type-Options', 'nosniff')
    resp.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
    # A pool's link is its key: never pass it on to other sites.
    resp.headers.setdefault('Referrer-Policy', 'same-origin')
    if request.path.startswith(PRIVATE_PREFIXES):
        resp.headers.setdefault('X-Robots-Tag', 'noindex, nofollow')
    if ON_RAILWAY:
        resp.headers.setdefault('Strict-Transport-Security', 'max-age=31536000')
    return resp


@app.route('/robots.txt')
def robots_txt():
    return Response('User-agent: *\nDisallow: /pool/\nDisallow: /admin\nDisallow: /settings\n',
                    mimetype='text/plain')


@app.template_filter('country_flag')
def country_flag_filter(code):
    if not code or len(code) != 2:
        return ''
    return ''.join(chr(0x1F1E6 + ord(c) - ord('A')) for c in code.upper())


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

BOOST_FACTOR = 2  # the Boost: doubles one pick per player
METHOD_BONUS = 2  # classic bonus (pools made before per-pool bonuses): right method, KO/TKO or decision
ROUND_BONUS = 3   # classic bonus: right KO round
# Finish bonuses for new pools: (decision, KO/TKO, right KO round). Old pools keep NULL = classic 2/2/3.
# Since 13 Dec 2026 new pools use percentages of the pick's own points (odds x multiplier),
# so the bonus grows with the odds: decision +50%, KO/TKO +75%, right KO round another +75% (Daan, 13 Dec 2026:
# about 65% of Glory fights end by decision, and the round call has to be worth the risk).
NEW_POOL_BONUS = (50, 75, 75)
MAX_ROUNDS = 5
METHOD_LABELS = {'ko': 'KO/TKO', 'dec': 'Decision'}

def _parse_utc(value):
    """ISO time string (UTC) -> naive UTC datetime, or None."""
    if not value:
        return None
    try:
        t = datetime.fromisoformat(str(value).strip().replace('Z', '+00:00'))
    except ValueError:
        return None
    if t.tzinfo is not None:
        t = t.astimezone(timezone.utc).replace(tzinfo=None)
    return t


class Pool(db.Model):
    id = db.Column(db.String(12), primary_key=True, default=lambda: uuid.uuid4().hex[:12])
    name = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, default='')
    status = db.Column(db.String(20), default='open')  # open, locked, finished
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # Participant who created the pool (set when the creator joins). NULL for
    # legacy pools, where everyone may manage the pool like before.
    creator_participant_id = db.Column(db.Integer, nullable=True)
    # Glory event this pool was built from (enables card import and result suggestions)
    glory_event_id = db.Column(db.Integer, nullable=True)
    event_starts_at = db.Column(db.String(40), nullable=True)  # ISO, UTC
    auto_lock = db.Column(db.Integer, nullable=True)   # NULL = on when a start time is known, 0 = off, 1 = on
    lock_at = db.Column(db.String(40), nullable=True)  # ISO, UTC; NULL = the event's start time
    results_by = db.Column(db.String(10), nullable=True)  # NULL/'all' = anyone in the pool, 'manager' = creator + admins
    bonus_dec = db.Column(db.Integer, nullable=True)    # finish bonuses; NULL = classic METHOD_BONUS / ROUND_BONUS
    bonus_ko = db.Column(db.Integer, nullable=True)
    bonus_round = db.Column(db.Integer, nullable=True)
    bonus_pct = db.Column(db.Integer, nullable=True)    # 1 = the three bonuses are % of the pick's points, else flat points
    boost_on = db.Column(db.Integer, nullable=True)     # NULL/1 = the Boost is part of this pool, 0 = no boost

    def bonus_points(self, base, method, with_round=False, rounds=3):
        """Bonus for calling the finish right on a pick worth `base` points (odds x multiplier)."""
        value = self.method_bonus(method) + (self.round_bonus_for(rounds) if (with_round and method == 'ko') else 0)
        return base * value / 100.0 if self.bonus_pct else value

    def round_bonus_for(self, rounds=3):
        """The right round is harder to call in a five-round fight, so the percentage grows with
        the number of rounds (75% -> 125%). Flat-point pools keep one value."""
        if self.bonus_pct and rounds and rounds > 3:
            return int(round(self.round_bonus * rounds / 3.0))
        return self.round_bonus

    def bonus_label(self, value):
        return f'+{value}%' if self.bonus_pct else f'+{value}'

    def method_bonus(self, method):
        if method == 'dec':
            return METHOD_BONUS if self.bonus_dec is None else self.bonus_dec
        if method == 'ko':
            return METHOD_BONUS if self.bonus_ko is None else self.bonus_ko
        return 0

    @property
    def round_bonus(self):
        return ROUND_BONUS if self.bonus_round is None else self.bonus_round

    @property
    def bonuses_on(self):
        return bool(self.method_bonus('dec') or self.method_bonus('ko') or self.round_bonus)

    @property
    def boost_enabled(self):
        return self.boost_on != 0

    @property
    def boost_factor(self):
        return BOOST_FACTOR if self.boost_enabled else 1

    @property
    def lock_time(self):
        """When an open pool locks itself (naive UTC datetime), or None."""
        if self.status != 'open' or self.auto_lock == 0:
            return None
        return _parse_utc(self.lock_at or self.event_starts_at)

    @property
    def lock_time_iso(self):
        t = self.lock_time
        return t.strftime('%Y-%m-%dT%H:%M:%SZ') if t else ''

    @property
    def planned_lock_iso(self):
        """The lock time shown in Manage, also while the switch is off."""
        t = _parse_utc(self.lock_at or self.event_starts_at)
        return t.strftime('%Y-%m-%dT%H:%M:%SZ') if t else ''
    matches = db.relationship('Match', backref='pool', cascade='all, delete-orphan',
                              order_by='Match.order')
    participants = db.relationship('Participant', backref='pool', cascade='all, delete-orphan')

    @property
    def all_results_entered(self):
        return all(m.result is not None for m in self.matches)


class Match(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    pool_id = db.Column(db.String(12), db.ForeignKey('pool.id'), nullable=False)
    participant_a = db.Column(db.String(200), nullable=False)
    participant_b = db.Column(db.String(200), nullable=False)
    multiplier = db.Column(db.Integer, default=1)  # renamed from 'points'
    result = db.Column(db.String(10), nullable=True)  # 'a', 'b', 'draw', or None
    order = db.Column(db.Integer, default=0)
    predictions = db.relationship('Prediction', backref='match', cascade='all, delete-orphan')

    # Odds (decimal format, e.g. 1.50, 2.80)
    odds_a = db.Column(db.Float, nullable=True)   # odds for fighter A winning
    odds_b = db.Column(db.Float, nullable=True)   # odds for fighter B winning
    odds_source = db.Column(db.String(100), nullable=True)  # e.g. "The Odds API", "Manual", "CSV"
    odds_fetched_at = db.Column(db.DateTime, nullable=True)

    # Enhanced fighter data
    fighter_a_image = db.Column(db.String(500), nullable=True)
    fighter_a_record = db.Column(db.String(50), nullable=True)
    fighter_a_nationality = db.Column(db.String(100), nullable=True)
    fighter_a_flag = db.Column(db.String(10), nullable=True)

    fighter_b_image = db.Column(db.String(500), nullable=True)
    fighter_b_record = db.Column(db.String(50), nullable=True)
    fighter_b_nationality = db.Column(db.String(100), nullable=True)
    fighter_b_flag = db.Column(db.String(10), nullable=True)

    data_fetched = db.Column(db.Boolean, default=False)

    # Picks of other participants stay hidden until the fight "walks out"
    revealed = db.Column(db.Boolean, default=False)

    # How the fight ended (optional): 'ko' or 'dec', and the round for a KO/TKO
    result_method = db.Column(db.String(10), nullable=True)
    result_round = db.Column(db.Integer, nullable=True)

    # Imported from a Glory card: the fight's id there, and e.g. 'Heavyweight · World title'
    glory_fight_id = db.Column(db.Integer, nullable=True)
    card_label = db.Column(db.String(120), nullable=True)
    rounds_set = db.Column(db.Integer, nullable=True)   # 3 or 5, chosen by the manager; NULL = read from the label

    @property
    def rounds(self):
        """Glory fights go 3 rounds, title fights 5. A Grand Prix final is 3 unless it is also for a title."""
        if self.rounds_set in (3, 5):
            return self.rounds_set
        label = (self.card_label or '').lower()
        if 'title' in label or 'championship' in label:
            return 5
        return 3

    # Added after the pool was locked (e.g. a Grand Prix semi-final): picks for
    # this fight stay open until its walkout or result.
    late = db.Column(db.Boolean, default=False)

    # Planned start (ISO, UTC), from an uploaded running order
    starts_at = db.Column(db.String(40), nullable=True)

    @property
    def start_hhmm(self):
        """Planned start in Amsterdam time, e.g. '20:15' ('' when unknown)."""
        return schedule_import.utc_to_local_hhmm(self.starts_at)

    @property
    def picks_open(self):
        if self.result or self.revealed:
            return False   # never change a pick once the fight walked out, also when the pool is reopened
        if self.pool.status == 'open':
            return True
        return bool(self.pool.status == 'locked' and self.late)

    @property
    def result_text(self):
        """e.g. 'KO/TKO · R2' or 'Decision' ('' when unknown)."""
        if not self.result or self.result == 'draw' or not self.result_method:
            return ''
        text = METHOD_LABELS.get(self.result_method, '')
        if self.result_method == 'ko' and self.result_round:
            text += f' · R{self.result_round}'
        return text

    # Link to Fighter database
    fighter_a_id = db.Column(db.Integer, db.ForeignKey('fighter.id'), nullable=True)
    fighter_b_id = db.Column(db.Integer, db.ForeignKey('fighter.id'), nullable=True)
    fighter_a_ref = db.relationship('Fighter', foreign_keys='Match.fighter_a_id')
    fighter_b_ref = db.relationship('Fighter', foreign_keys='Match.fighter_b_id')

    @property
    def odds_estimated(self):
        return (self.odds_source or '').startswith('Estimate')

    def effective_odds_a(self):
        """Return odds for fighter A, defaulting to 1.0 if not set."""
        return self.odds_a if self.odds_a else 1.0

    def effective_odds_b(self):
        """Return odds for fighter B, defaulting to 1.0 if not set."""
        return self.odds_b if self.odds_b else 1.0

    def potential_score(self, pick, boost=False):
        """Calculate potential score for a given pick."""
        odds = self.effective_odds_a() if pick == 'a' else self.effective_odds_b()
        return round(odds * (self.multiplier or 1) * (BOOST_FACTOR if boost else 1), 1)

    @property
    def favourite(self):
        """'a' or 'b' for the bookmakers' favourite (lowest odds), or None if unknown."""
        if self.odds_a and self.odds_b and self.odds_a != self.odds_b:
            return 'a' if self.odds_a < self.odds_b else 'b'
        return None

    @property
    def picks_visible(self):
        """Whether everyone's picks for this fight may be shown."""
        if self.pool.status == 'open':
            return False
        return bool(self.revealed or self.result or self.pool.status == 'finished')


class Participant(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    pool_id = db.Column(db.String(12), db.ForeignKey('pool.id'), nullable=False)
    display_name = db.Column(db.String(100), nullable=False)
    pin_hash = db.Column(db.String(256), nullable=False)
    joined_at = db.Column(db.DateTime, default=datetime.utcnow)
    failed_pins = db.Column(db.Integer, default=0)       # wrong PINs in a row
    locked_until = db.Column(db.DateTime, nullable=True)  # no sign-in before this time (UTC)
    predictions = db.relationship('Prediction', backref='participant', cascade='all, delete-orphan')
    push_subscriptions = db.relationship('PushSubscription', cascade='all, delete-orphan')
    submitted_at = db.Column(db.DateTime, nullable=True)     # first time they tapped 'Save my picks'
    submitted_sig = db.Column(db.String(16), nullable=True)  # fingerprint of the picks they last saved

    def picks_sig(self):
        import hashlib
        parts = sorted(f'{p.match_id}:{p.pick}:{p.pick_method or ""}:{p.pick_round or ""}:{1 if p.boost else 0}'
                       for p in self.predictions)
        return hashlib.sha1('|'.join(parts).encode()).hexdigest()[:16] if parts else ''

    @property
    def card_saved(self):
        """Saved, and nothing changed since."""
        return bool(self.submitted_sig) and self.submitted_sig == self.picks_sig()

    def check_pin(self, pin):
        return check_password_hash(self.pin_hash, pin)

    def score(self):
        return round(sum(pred.points() for pred in self.predictions), 1)


class Prediction(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    participant_id = db.Column(db.Integer, db.ForeignKey('participant.id'), nullable=False)
    match_id = db.Column(db.Integer, db.ForeignKey('match.id'), nullable=False)
    pick = db.Column(db.String(10), nullable=False)  # 'a' or 'b'
    boost = db.Column(db.Boolean, default=False)  # the Boost: doubles this pick

    pick_method = db.Column(db.String(10), nullable=True)  # 'ko' or 'dec' (optional bonus pick)
    pick_round = db.Column(db.Integer, nullable=True)       # round of the KO/TKO (optional bonus pick)

    @property
    def method_text(self):
        if not self.pick_method:
            return ''
        text = METHOD_LABELS.get(self.pick_method, '')
        if self.pick_method == 'ko' and self.pick_round:
            text += f' R{self.pick_round}'
        return text

    def _total(self, bonus):
        base = self.match.potential_score(self.pick)
        boosted = self.boost and self.match.pool.boost_enabled
        return round((base + bonus) * (BOOST_FACTOR if boosted else 1), 1)

    def max_points(self):
        """Points if everything on this pick comes true."""
        bonus = 0
        if self.pick_method:
            bonus = self.match.pool.bonus_points(self.match.potential_score(self.pick), self.pick_method,
                                                 with_round=bool(self.pick_round), rounds=self.match.rounds)
        return self._total(bonus)

    def bonus_earned(self):
        m = self.match
        if not m.result or self.pick != m.result or not m.result_method:
            return 0
        bonus = 0
        if self.pick_method and self.pick_method == m.result_method:
            bonus = m.pool.bonus_points(m.potential_score(self.pick), m.result_method,
                                        with_round=bool(self.pick_round and self.pick_round == m.result_round), rounds=m.rounds)
        return bonus

    def points(self):
        """Points earned by this pick (0 until the fight has a result)."""
        m = self.match
        if not m.result or self.pick != m.result:
            return 0.0
        return self._total(self.bonus_earned())

    __table_args__ = (
        db.UniqueConstraint('participant_id', 'match_id', name='uq_participant_match'),
    )


class Fighter(db.Model):
    id               = db.Column(db.Integer, primary_key=True)
    glory_id         = db.Column(db.Integer, unique=True, nullable=True)
    slug             = db.Column(db.String(200), unique=True, nullable=False)
    name             = db.Column(db.String(200), nullable=False)
    first_name       = db.Column(db.String(100))
    last_name        = db.Column(db.String(100))
    wins             = db.Column(db.Integer, default=0)
    losses           = db.Column(db.Integer, default=0)
    draws            = db.Column(db.Integer, default=0)
    kos              = db.Column(db.Integer, default=0)
    nationality      = db.Column(db.String(100))
    nationality_code = db.Column(db.String(10))
    image_url        = db.Column(db.String(500))
    weight_class     = db.Column(db.String(100))
    height           = db.Column(db.Float)
    weight           = db.Column(db.Float)
    nickname         = db.Column(db.String(200))
    retired          = db.Column(db.Boolean, default=False)
    ranking          = db.Column(db.String(50))
    last_synced      = db.Column(db.DateTime)


class AdminUser(db.Model):
    """Someone who signs in to /admin with a user name and password.

    `role` decides what they may do; today there is one role, 'admin'.
    """
    __tablename__ = 'admin_user'
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(60), unique=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    role = db.Column(db.String(20), nullable=False, default='admin')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    last_login_at = db.Column(db.DateTime, nullable=True)
    failed_pins = db.Column(db.Integer, default=0)
    locked_until = db.Column(db.DateTime, nullable=True)


class AppSetting(db.Model):
    """Small key/value store (e.g. the keys used to sign push messages)."""
    key = db.Column(db.String(60), primary_key=True)
    value = db.Column(db.Text, nullable=False)


class FighterThumb(db.Model):
    """A small copy of a fighter photo. Glory's originals are 1-2 MB each; phones get these instead."""
    key = db.Column(db.String(40), primary_key=True)   # sha1 of the original URL
    url = db.Column(db.Text, nullable=False)
    data = db.Column(db.LargeBinary, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class PushSubscription(db.Model):
    """A browser that asked for fight alerts, for one participant."""
    id = db.Column(db.Integer, primary_key=True)
    participant_id = db.Column(db.Integer, db.ForeignKey('participant.id'), nullable=False, index=True)
    endpoint = db.Column(db.Text, nullable=False)
    p256dh = db.Column(db.String(200), nullable=False)
    auth = db.Column(db.String(100), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# ---- Push alerts (Web Push). Everything here fails soft: the game never depends on it.

def _vapid_keys():
    """(private key PEM, public key for the browser) - created once and kept in the database."""
    import base64
    from py_vapid import Vapid02
    from cryptography.hazmat.primitives import serialization
    row = db.session.get(AppSetting, 'vapid_private_pem')
    if not row:
        vapid = Vapid02()
        vapid.generate_keys()
        try:
            db.session.add(AppSetting(key='vapid_private_pem', value=vapid.private_pem().decode()))
            db.session.commit()
        except Exception:
            db.session.rollback()  # another worker was first
        row = db.session.get(AppSetting, 'vapid_private_pem')
    vapid = Vapid02.from_pem(row.value.encode())
    raw = vapid.public_key.public_bytes(serialization.Encoding.X962,
                                        serialization.PublicFormat.UncompressedPoint)
    return row.value, base64.urlsafe_b64encode(raw).rstrip(b'=').decode()


def _send_pushes(jobs, contact):
    """jobs: [(subscription id, subscription info, payload dict)] - runs in a background thread."""
    import json as _json
    try:
        from pywebpush import webpush, WebPushException
        from py_vapid import Vapid02
    except Exception:
        return
    with app.app_context():
        try:
            private_pem, _ = _vapid_keys()
            vapid = Vapid02.from_pem(private_pem.encode())
        except Exception:
            logger.exception('Push keys unavailable')
            return
        dead = []
        for sub_id, info, payload in jobs:
            try:
                webpush(subscription_info=info, data=_json.dumps(payload), vapid_private_key=vapid,
                        vapid_claims={'sub': contact}, ttl=3600, timeout=8)
            except WebPushException as exc:
                status = getattr(getattr(exc, 'response', None), 'status_code', None)
                if status in (404, 410):
                    dead.append(sub_id)
                else:
                    logger.warning('Push failed (%s)', status)
            except Exception:
                logger.warning('Push failed', exc_info=True)
        if dead:
            try:
                PushSubscription.query.filter(PushSubscription.id.in_(dead)).delete(synchronize_session=False)
                db.session.commit()
            except Exception:
                db.session.rollback()


def notify_pool(pool, title, body, skip_participant_id=None, anchor='', per_participant=None):
    """Send a fight alert to everyone in the pool who turned alerts on.

    per_participant: optional function(participant) -> extra text appended to the body."""
    try:
        people = {p.id: p for p in pool.participants if p.id != skip_participant_id}
        if not people:
            return
        subs = PushSubscription.query.filter(PushSubscription.participant_id.in_(list(people))).all()
        if not subs:
            return
        url = url_for('pool_view', pool_id=pool.id) + anchor
        jobs = []
        for sub in subs:
            text = body
            if per_participant:
                extra = per_participant(people[sub.participant_id])
                if extra:
                    text = f'{body} {extra}'.strip()
            jobs.append((sub.id, {'endpoint': sub.endpoint, 'keys': {'p256dh': sub.p256dh, 'auth': sub.auth}},
                         {'title': title, 'body': text, 'url': url, 'tag': f'pool-{pool.id}{anchor}'}))
        import threading
        contact = request.url_root.rstrip('/')
        if contact.startswith('http://'):
            contact = 'https://' + contact[len('http://'):]
        threading.Thread(target=_send_pushes, args=(jobs, contact), daemon=True).start()
    except Exception:
        logger.exception('Could not queue push alerts')


def still_to_pick(pool, participant):
    """Push text for someone who has open fights (added tonight) without a pick, else ''."""
    if pool.status != 'locked':
        return ''
    mine = {p.match_id for p in participant.predictions}
    n = sum(1 for m in pool.matches if m.picks_open and m.id not in mine)
    if not n:
        return ''
    return 'Still to pick: 1 new fight.' if n == 1 else f'Still to pick: {n} new fights.'


def _ordinal(n):
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def get_pool_or_404(pool_id):
    # Load the pool with its fights, players and picks in a handful of queries
    # instead of one query per fight and per player.
    # Every query is a round trip to the database, so the whole pool comes in two.
    from sqlalchemy.orm import joinedload, selectinload
    pool = db.session.get(Pool, pool_id, options=[
        joinedload(Pool.matches).joinedload(Match.predictions),
        selectinload(Pool.participants).joinedload(Participant.predictions),
    ])
    if not pool:
        abort(404)
    _auto_lock(pool)
    return pool


def _auto_lock(pool):
    """Lock an open pool once its lock time has passed. Runs on any request that loads the pool,
    so no scheduler is needed; the UPDATE makes sure only one request does it."""
    t = pool.lock_time
    if not t or datetime.utcnow() < t:
        return
    try:
        done = Pool.query.filter_by(id=pool.id, status='open').update({'status': 'locked', 'auto_lock': 0})
        db.session.commit()
    except Exception:
        db.session.rollback()
        return
    pool.status = 'locked'
    pool.auto_lock = 0
    if done:
        notify_pool(pool, f'{pool.name}: picks are locked', 'Fight night is on. Picks unlock fight by fight.')


def fetch_fighter_data(match, skip_a=False, skip_b=False):
    """
    Fetch and store fighter data for fighters in a match.

    Args:
        skip_a: If True, don't fetch for fighter A (already has data)
        skip_b: If True, don't fetch for fighter B (already has data)

    Returns:
        dict with 'found_a' and 'found_b' booleans indicating whether
        data was found for each fighter.
    """
    found_a = False
    found_b = False

    if not skip_a:
        data_a = lookup_fighter(match.participant_a)
        logger.info("Lookup result for '%s': %s", match.participant_a, data_a)
        if any(v for k, v in data_a.items() if k not in ("nationality_flag", "full_name")):
            if data_a.get("image_url"):
                match.fighter_a_image = data_a["image_url"]
            if data_a.get("record"):
                match.fighter_a_record = data_a["record"]
            if data_a.get("nationality"):
                match.fighter_a_nationality = data_a["nationality"]
            # Flag can be empty string, so use explicit None check
            if data_a.get("nationality_flag") is not None:
                match.fighter_a_flag = data_a["nationality_flag"] or None
            # Update abbreviated name to full name (e.g. "A. Bouzid" -> "Ayoub Bouzid")
            if data_a.get("full_name") and _has_abbreviated_first_name(match.participant_a):
                match.participant_a = data_a["full_name"]
            found_a = True
    else:
        found_a = True  # already had data

    if not skip_b:
        data_b = lookup_fighter(match.participant_b)
        logger.info("Lookup result for '%s': %s", match.participant_b, data_b)
        if any(v for k, v in data_b.items() if k not in ("nationality_flag", "full_name")):
            if data_b.get("image_url"):
                match.fighter_b_image = data_b["image_url"]
            if data_b.get("record"):
                match.fighter_b_record = data_b["record"]
            if data_b.get("nationality"):
                match.fighter_b_nationality = data_b["nationality"]
            if data_b.get("nationality_flag") is not None:
                match.fighter_b_flag = data_b["nationality_flag"] or None
            if data_b.get("full_name") and _has_abbreviated_first_name(match.participant_b):
                match.participant_b = data_b["full_name"]
            found_b = True
    else:
        found_b = True  # already had data

    match.data_fetched = True
    return {'found_a': found_a, 'found_b': found_b}


def fetch_odds_data(match):
    """Try to auto-fetch odds for a match. Does not overwrite existing manual odds."""
    if match.odds_source == 'Manual' or match.odds_source == 'CSV':
        return  # don't overwrite manually entered or CSV-imported odds
    result = lookup_odds(match.participant_a, match.participant_b)
    if result:
        match.odds_a = result['odds_a']
        match.odds_b = result['odds_b']
        match.odds_source = result['source']
        match.odds_fetched_at = datetime.utcnow()


def parse_csv_matches(file_content):
    """
    Parse a CSV file with match data.

    Required columns: fighter_a, fighter_b
    Optional columns: multiplier, odds_a, odds_b,
                      fighter_a_record, fighter_a_nationality,
                      fighter_b_record, fighter_b_nationality,
                      fighter_a_image, fighter_b_image

    Returns a list of dicts, one per match.
    """
    # Try to detect encoding — handle BOM for Excel-generated CSVs
    if isinstance(file_content, bytes):
        for encoding in ('utf-8-sig', 'utf-8', 'latin-1'):
            try:
                file_content = file_content.decode(encoding)
                break
            except UnicodeDecodeError:
                continue

    reader = csv.DictReader(io.StringIO(file_content))

    # Normalize header names (strip whitespace, lowercase)
    if reader.fieldnames:
        reader.fieldnames = [f.strip().lower().replace(' ', '_') for f in reader.fieldnames]

    matches = []
    for row in reader:
        # Skip empty rows
        fighter_a = row.get('fighter_a', '').strip()
        fighter_b = row.get('fighter_b', '').strip()
        if not fighter_a or not fighter_b:
            continue

        match_data = {
            'fighter_a': fighter_a,
            'fighter_b': fighter_b,
        }

        # Optional: multiplier
        mult = row.get('multiplier', '').strip()
        if mult:
            try:
                match_data['multiplier'] = max(1, int(mult))
            except ValueError:
                match_data['multiplier'] = 1
        else:
            match_data['multiplier'] = 1

        # Optional: odds
        for key in ('odds_a', 'odds_b'):
            val = row.get(key, '').strip().replace(',', '.')
            if val:
                try:
                    match_data[key] = round(float(val), 2)
                except ValueError:
                    pass

        # Optional: fighter data
        for key in ('fighter_a_record', 'fighter_a_nationality',
                     'fighter_b_record', 'fighter_b_nationality',
                     'fighter_a_image', 'fighter_b_image'):
            val = row.get(key, '').strip()
            if val:
                match_data[key] = val

        matches.append(match_data)

    return matches


def current_participant(pool_id):
    """Return the Participant object for the currently logged-in user in this pool, or None."""
    pid = session.get(f'participant_{pool_id}')
    if pid:
        return db.session.get(Participant, pid)
    return None


# ---- Wrong PIN / password guard: 5 tries, then a pause that doubles (5 min up to 1 hour) ----
MAX_TRIES = 5


def locked_minutes(who):
    """Minutes this participant or admin still has to wait, 0 if they may try."""
    until = who.locked_until
    if until and until > datetime.utcnow():
        return max(1, int((until - datetime.utcnow()).total_seconds() + 59) // 60)
    return 0


def note_wrong_try(who):
    who.failed_pins = (who.failed_pins or 0) + 1
    if who.failed_pins >= MAX_TRIES:
        pause = min(5 * 2 ** (who.failed_pins - MAX_TRIES), 60)
        who.locked_until = datetime.utcnow() + timedelta(minutes=pause)
    db.session.commit()


def note_good_try(who):
    if who.failed_pins or who.locked_until:
        who.failed_pins = 0
        who.locked_until = None
        db.session.commit()


# ---- Admin sign-in. Other code only needs: @admin_required, current_admin(), is_admin() ----
ADMIN_SESSION_DAYS = 30
# Menu of the admin area: (endpoint, label). Append an entry to add a section.
ADMIN_SECTIONS = [
    ('admin_home', 'Pools'),
    ('global_settings', 'Fighters'),
    ('admin_users', 'Admins'),
]


def _admin_key(user):
    """Changes when the password changes, so old sign-ins stop working."""
    return user.password_hash[-16:]


def current_admin():
    """The signed-in AdminUser, or None. Costs one query, and only for admins."""
    if 'admin' in g:
        return g.admin
    g.admin = None
    aid = session.get('admin_id')
    if aid:
        user = db.session.get(AdminUser, aid)
        fresh = session.get('admin_at', 0) > _time.time() - ADMIN_SESSION_DAYS * 86400
        if user and fresh and session.get('admin_key') == _admin_key(user):
            g.admin = user
        else:
            for k in ('admin_id', 'admin_at', 'admin_key'):
                session.pop(k, None)
    return g.admin


def is_admin(role='admin'):
    user = current_admin()
    return bool(user and user.role == role)


def admin_required(view):
    """Route decorator: only for signed-in admins."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if is_admin():
            return view(*args, **kwargs)
        if request.is_json or request.path.endswith('.json'):
            return jsonify({'ok': False, 'error': 'Admin sign-in needed.'}), 403
        nxt = request.full_path.rstrip('?') if request.method == 'GET' else url_for('admin_home')
        return redirect(url_for('admin_login', next=nxt))
    return wrapped


def _signed_in_somewhere():
    """Has this browser joined or created any pool? (Enough to add a fighter to the database.)"""
    return any(k.startswith(('participant_', 'creator_')) for k in session)


AVATAR_COLORS = ['#E3263A', '#2B6BFF', '#8A4FFF', '#E8862B', '#1FA67A', '#B8336A',
                 '#0FA3B1', '#C2A21F', '#6D5DFC', '#D9534F']
BOOKIES_COLOR = '#3A3A44'


def is_pool_manager(pool, me):
    """May this visitor lock / reopen / finish / delete the pool?

    Legacy pools (creator_participant_id is NULL) keep the old behaviour: anyone.
    New pools: the creator's browser (session flag), the creator's participant,
    or - if the creator never joined - the first participant who did.
    """
    cpid = pool.creator_participant_id
    if cpid is None:
        return True
    if session.get(f'creator_{pool.id}'):
        return True
    if is_admin():
        return True
    if me is None:
        return False
    if cpid and me.id == cpid:
        return True
    if not cpid:
        first = min((p.id for p in pool.participants), default=None)
        return first == me.id
    return False


def pool_manager_name(pool):
    cpid = pool.creator_participant_id
    if cpid:
        p = db.session.get(Participant, cpid)
        if p:
            return p.display_name
    return "the pool's creator"


def _lock_text(p, me):
    """'Boost ×2: Hamicha +6.6' for the standings, once that fight walked out (always for yourself)."""
    if not p.pool.boost_enabled:
        return ''
    pred = next((x for x in p.predictions if x.boost), None)
    if not pred or not pred.match:
        return ''
    m = pred.match
    if not (m.picks_visible or (me and me.id == p.id)):
        return ''
    name = (m.participant_a if pred.pick == 'a' else m.participant_b).split(' ')[-1]
    text = f'Boost ×{BOOST_FACTOR}: {name}'
    if m.result:
        text += f' +{pred.points():.1f}' if pred.points() > 0 else ' (lost)'
    return text


def bookies_score(pool):
    """Score of 'The Bookies': a ghost player who always picks the favourite to win by decision."""
    return round(sum(m.potential_score(m.favourite) + (pool.bonus_points(m.potential_score(m.favourite), 'dec')
                                                       if m.result_method == 'dec' else 0)
                     for m in pool.matches if m.favourite and m.result == m.favourite), 1)


def bookies_max(pool):
    return round(sum(m.potential_score(m.favourite) + pool.bonus_points(m.potential_score(m.favourite), 'dec')
                     for m in pool.matches if m.favourite), 1)


def card_stats(pool, participant):
    """Numbers for the 'your card vs the bookies' panel."""
    preds = {p.match_id: p for p in participant.predictions} if participant else {}
    max_points = 0.0
    underdogs = 0
    picked = 0
    boost_match_id = None
    for m in pool.matches:
        pred = preds.get(m.id)
        if not pred:
            continue
        picked += 1
        max_points += pred.max_points()
        if pred.boost:
            boost_match_id = m.id
        if m.favourite and pred.pick != m.favourite:
            underdogs += 1
    return {
        'picked': picked,
        'total': len(pool.matches),
        'max_points': round(max_points, 1),
        'underdogs': underdogs,
        'boost_match_id': boost_match_id,
        'bookies_max': bookies_max(pool),
        'saved': bool(participant and participant.card_saved),
        'ever_saved': bool(participant and participant.submitted_at),
        'open_calls': 0 if not pool.bonuses_on else sum(1 for m in pool.matches if preds.get(m.id) and (
            not preds[m.id].pick_method or (preds[m.id].pick_method == 'ko' and not preds[m.id].pick_round))),
    }


def pool_state_version(pool):
    """Cheap fingerprint of everything that should make open pages refresh."""
    parts = [pool.status, pool.name, str(len(pool.participants)), pool.lock_time_iso, pool.results_by or 'all',
             f'{pool.bonus_dec}{pool.bonus_ko}{pool.bonus_round}{pool.bonus_pct}{pool.boost_on}']
    parts += [f'{p.id}:{p.submitted_sig or ""}' for p in sorted(pool.participants, key=lambda p: p.id)]
    for m in pool.matches:
        parts.append(f"{m.id}:{m.result or '-'}:{m.result_method or '-'}:{m.result_round or '-'}:{1 if m.revealed else 0}:{m.odds_a}:{m.odds_b}:"
                     f"{m.multiplier}:{m.participant_a}:{m.participant_b}:{len(m.predictions)}:{m.starts_at}")
    import hashlib
    return hashlib.sha1('|'.join(parts).encode('utf-8')).hexdigest()[:12]


def populate_match_from_fighter(match, side, fighter):
    """Copy Fighter DB data onto Match's denormalized fields for the given side ('a' or 'b')."""
    record = f"{fighter.wins}-{fighter.losses}-{fighter.draws}" if fighter.wins is not None else None
    flag = country_flag_filter(fighter.nationality_code) or None
    if side == 'a':
        match.participant_a = fighter.name
        match.fighter_a_image = fighter.image_url
        match.fighter_a_record = record
        match.fighter_a_nationality = fighter.nationality
        match.fighter_a_flag = flag
    else:
        match.participant_b = fighter.name
        match.fighter_b_image = fighter.image_url
        match.fighter_b_record = record
        match.fighter_b_nationality = fighter.nationality
        match.fighter_b_flag = flag


def refresh_fighter_from_glory(fighter):
    """For fighters with a glory_id, fetch latest data from the Glory API and update the record."""
    if not fighter or not fighter.glory_id:
        return
    import urllib.request
    import json as _json

    API_BASE = 'https://glory-api.pinkyellow.computer/api/collections/fighters/entries'
    url = f'{API_BASE}/{fighter.glory_id}'
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'PredictionPool/1.0'})
        resp = urllib.request.urlopen(req, timeout=20)
        entry = _json.loads(resp.read()).get('data', {})
    except Exception:
        return

    if not entry:
        return

    apply_glory_entry(fighter, entry)


def apply_glory_entry(fighter, entry):
    """Copy a Glory API fighter entry onto a Fighter row."""
    fighter.name = entry.get('title') or fighter.name
    fighter.first_name = entry.get('first_name') or fighter.first_name
    fighter.last_name = entry.get('last_name') or fighter.last_name
    fighter.wins = entry.get('wins') or fighter.wins or 0
    fighter.losses = entry.get('losses') or fighter.losses or 0
    fighter.draws = entry.get('draws') or fighter.draws or 0
    fighter.kos = entry.get('kos') or fighter.kos or 0

    nat = entry.get('nationality')
    if isinstance(nat, list) and nat:
        fighter.nationality = nat[0].get('label')
        fighter.nationality_code = nat[0].get('key')
    elif isinstance(nat, str):
        fighter.nationality = nat

    img = entry.get('front_image') or entry.get('passport_image')
    if isinstance(img, dict):
        fighter.image_url = img.get('url') or fighter.image_url
    elif isinstance(img, str):
        fighter.image_url = img

    fighter.last_synced = datetime.utcnow()


def glory_fighters_for(glory_ids, refresh=False):
    """Fighter rows for Glory ids -> {glory_id: Fighter}. Unknown fighters are fetched and added;
    with refresh=True known ones get their latest record and photo too."""
    ids = [i for i in dict.fromkeys(glory_ids) if i]
    known = {f.glory_id: f for f in Fighter.query.filter(Fighter.glory_id.in_(ids)).all()} if ids else {}
    to_fetch = ids if refresh else [i for i in ids if i not in known]
    for gid, entry in glory_events.fetch_fighters(to_fetch).items():
        fighter = known.get(gid)
        if not fighter:
            slug = entry.get('slug') or f'glory-{gid}'
            if Fighter.query.filter_by(slug=slug).first():
                slug = f'{slug}-{gid}'
            fighter = Fighter(glory_id=gid, slug=slug, name=entry.get('title') or slug)
            db.session.add(fighter)
            known[gid] = fighter
        apply_glory_entry(fighter, entry)
    db.session.flush()
    return known


def parse_odds(value):
    """'1,85' or '1.85' -> 1.85 (None when empty or not a sensible decimal odd)."""
    try:
        odds = float((value or '').strip().replace(',', '.'))
    except ValueError:
        return None
    return round(odds, 2) if 1.0 < odds <= 100 else None


# ---------------------------------------------------------------------------
# Routes — Home
# ---------------------------------------------------------------------------

@app.route('/')
def home():
    recent_pools = session.get('recent_pools', [])
    # Validate pools still exist and refresh status
    if recent_pools:
        pool_ids = [r['id'] for r in recent_pools]
        existing = {p.id: p for p in Pool.query.filter(Pool.id.in_(pool_ids)).all()}
        recent_pools = [
            {'id': p.id, 'name': p.name, 'status': p.status}
            for r in recent_pools
            if (p := existing.get(r['id']))
        ]
        session['recent_pools'] = recent_pools
    return render_template('home.html', recent_pools=recent_pools)


@app.route('/api/glory/events')
def api_glory_events():
    resp = jsonify({'events': glory_events.list_events()})
    resp.headers['Cache-Control'] = 'max-age=300'
    return resp


@app.route('/create', methods=['POST'])
def create_pool():
    name = request.form.get('name', '').strip()
    event = None
    try:
        event_id = int(request.form.get('glory_event_id') or 0)
    except ValueError:
        event_id = 0
    if event_id:
        event = glory_events.fetch_event(event_id)
        if event and not name:
            name = event['title']
    if not name:
        flash('Please enter a pool name.', 'error')
        return redirect(url_for('home'))
    pool = Pool(name=name[:200], creator_participant_id=0,  # 0 = creator has not joined yet
                bonus_dec=NEW_POOL_BONUS[0], bonus_ko=NEW_POOL_BONUS[1], bonus_round=NEW_POOL_BONUS[2], bonus_pct=1, boost_on=1)
    if event:
        _link_pool_to_event(pool, event)
    db.session.add(pool)
    db.session.commit()
    session[f'creator_{pool.id}'] = True
    if event:
        return redirect(url_for('import_card', pool_id=pool.id))
    flash(f'Pool "{pool.name}" created! Now add some matches.', 'success')
    return redirect(url_for('pool_view', pool_id=pool.id) + '#tab-pool')


# ---------------------------------------------------------------------------
# Routes — Pool View (main page: predictions + leaderboard)
# ---------------------------------------------------------------------------

@app.route('/pool/<pool_id>')
def pool_view(pool_id):
    pool = get_pool_or_404(pool_id)
    try:
        warm_thumbs(pool)
    except Exception:
        db.session.rollback()
    me = current_participant(pool_id)

    # Track this pool in the session for "recent pools" on home page
    recent = session.get('recent_pools', [])
    recent = [r for r in recent if r['id'] != pool.id]
    recent.insert(0, {'id': pool.id, 'name': pool.name, 'status': pool.status})
    session['recent_pools'] = recent[:5]

    standings, colors, has_bookies = build_standings(pool, me)

    # My predictions (Prediction objects, keyed by match id)
    my_preds = {pred.match_id: pred for pred in me.predictions} if me else {}

    # Everyone's picks per match - only for fights whose picks are unlocked
    picks = {}
    for match in pool.matches:
        if match.picks_visible:
            by_side = {'a': [], 'b': []}
            for pred in sorted(match.predictions, key=lambda pr: pr.participant_id):
                if pred.pick in by_side:
                    by_side[pred.pick].append(pred)
            picks[match.id] = by_side

    results_done = sum(1 for m in pool.matches if m.result)
    next_match = next((m for m in pool.matches if not m.result), None)
    winners = [r for r in standings if r['rank'] == 1 and not r['is_bookies']] or \
              [r for r in standings if not r['is_bookies']][:1]

    # End of the night for everyone who did not win: the 'knocked down, not out' moment
    ko = crown = None
    humans = [r for r in standings if not r['is_bookies']]
    if pool.status == 'finished' and me and len(humans) > 1 and pool.matches:
        mine = next((r for r in humans if r['is_me']), None)
        my_rank = 1 + sum(1 for r in humans if mine and r['score'] > mine['score'])
        if mine and my_rank == 1:
            recap = night_recap(pool, me)
            title = ' & '.join(w['name'] for w in winners).upper()
            crown = {'title': title, 'size': int(min(96, 340 / (0.56 * max(len(title), 1)))),
                     'score': mine['score'], 'correct': recap['correct'], 'total': len(pool.matches),
                     'rows': [dict(r, rank=1 + sum(1 for o in humans if o['score'] > r['score'])) for r in humans[:4]]
                             + [r for r in standings if r['is_bookies']],
                     'bits': _confetti(46)}
        if mine and my_rank > 1:
            recap = night_recap(pool, me)
            ko = {'rank': my_rank, 'ordinal': _ordinal(my_rank).upper(), 'score': mine['score'],
                  'correct': recap['correct'], 'total': len(pool.matches), 'marks': recap['marks'],
                  'best': recap['best'],
                  # People first with their place among people (as the big ordinal), the Bookies last
                  'rows': [dict(r, rank=1 + sum(1 for o in humans if o['score'] > r['score'])) for r in humans[:5]]
                          + [r for r in standings if r['is_bookies']]}

    return render_template('pool.html',
                           pool=pool, me=me, standings=standings, colors=colors,
                           my_preds=my_preds, picks=picks,
                           stats=card_stats(pool, me) if me else None,
                           has_bookies=has_bookies,
                           results_done=results_done, next_match=next_match,
                           winners=winners, ko=ko, crown=crown,
                           is_manager=is_pool_manager(pool, me),
                           manager_name=pool_manager_name(pool),
                           can_result=can_enter_results(pool, me),
                           no_odds_count=sum(1 for m in pool.matches if not m.result and not (m.odds_a and m.odds_b)
                                             and not re.search(r'\bwinner\b|\btbd\b', f'{m.participant_a} {m.participant_b}', re.I)),
                           state_version=pool_state_version(pool),
                           odds_api=bool(os.environ.get('ODDS_API_KEY')),
                           has_season=bool(pool.status != 'open' and season_pool_ids(pool)),
                           boost_factor=BOOST_FACTOR, boost_on=pool.boost_enabled,
                           bonus_dec=pool.bonus_label(pool.method_bonus('dec')),
                           bonus_ko=pool.bonus_label(pool.method_bonus('ko')),
                           bonuses_on=pool.bonuses_on, bonus_pct=bool(pool.bonus_pct),
                           method_bonus=pool.bonus_label(max(pool.method_bonus('dec'), pool.method_bonus('ko') + pool.round_bonus)),
                           round_bonus=pool.bonus_label(pool.round_bonus), max_rounds=MAX_ROUNDS)


def build_standings(pool, me=None):
    """Ranked rows for everyone in the pool plus the Bookies ghost player."""
    participants = sorted(pool.participants, key=lambda p: p.id)
    colors = {p.id: AVATAR_COLORS[i % len(AVATAR_COLORS)] for i, p in enumerate(participants)}
    total = len(pool.matches)
    has_bookies = any(m.favourite for m in pool.matches)
    rows = []
    for p in participants:
        n_picked = len(p.predictions)
        rows.append({
            'key': f'p{p.id}', 'name': p.display_name, 'initial': (p.display_name[:1] or '?').upper(),
            'color': colors[p.id], 'score': p.score(), 'is_me': bool(me and me.id == p.id),
            'is_bookies': False, 'picked': n_picked, 'done': total > 0 and n_picked >= total,
            'saved': p.card_saved, 'ever_saved': bool(p.submitted_at),
            'lock': _lock_text(p, me),
        })
    if has_bookies and participants:
        rows.append({
            'key': 'bookies', 'name': 'The Bookies', 'initial': '%', 'color': BOOKIES_COLOR,
            'score': bookies_score(pool), 'is_me': False, 'is_bookies': True,
            'picked': total, 'done': True,
        })
    rows.sort(key=lambda r: (-r['score'], r['is_bookies'], r['name'].lower()))
    rank = 0
    prev_score = None
    for i, row in enumerate(rows):
        if row['score'] != prev_score:
            rank = i + 1
            prev_score = row['score']
        row['rank'] = rank
    return rows, colors, has_bookies


def _confetti(n):
    """Fixed confetti pieces for the winner's moment (same on every visit)."""
    cols = ['#F5C542', '#F5C542', '#E3263A', '#2B6BFF', '#F2F0F7']
    bits = []
    for i in range(n):
        f = (math.sin(i * 12.9898) * 43758.5453) % 1
        g = (math.sin(i * 78.233) * 12345.678) % 1
        bits.append({'x': round(f * 100), 'w': 6 + round(g * 6), 'h': 10 + round(f * 8), 'c': cols[i % 5],
                     'r': round((g - .5) * 900), 'd': f'{2.2 + g * 2:.2f}', 't': f'{2.25 + f * 1.4:.2f}'})
    return bits


def night_recap(pool, me):
    """My night in one dict: marks per fight, number correct, best call and biggest miss."""
    preds = {p.match_id: p for p in me.predictions}
    marks = []  # one per fight, in card order: 'boost' / 'right' / 'wrong' / 'none'
    correct = 0
    best = None
    miss = None
    for m in pool.matches:
        pred = preds.get(m.id)
        if not pred:
            marks.append('none')
            continue
        pts = pred.points()
        if pts > 0:
            correct += 1
            marks.append('boost' if pred.boost else 'right')
            if best is None or pts > best['points']:
                best = {'points': pts, 'match': m, 'winner': m.participant_a if pred.pick == 'a' else m.participant_b,
                        'loser': m.participant_b if pred.pick == 'a' else m.participant_a,
                        'boost': bool(pred.boost), 'bonus': pred.bonus_earned(), 'result_text': m.result_text,
                        'underdog': bool(m.favourite and pred.pick != m.favourite),
                        'odds': m.odds_a if pred.pick == 'a' else m.odds_b}
        else:
            marks.append('wrong')
            lost = pred.max_points()
            if m.result != 'draw' and (miss is None or lost > miss['points']):
                miss = {'points': lost, 'pick': m.participant_a if pred.pick == 'a' else m.participant_b,
                        'winner': m.participant_a if m.result == 'a' else m.participant_b,
                        'boost': bool(pred.boost)}

    if best:
        m = best['match']
        best['alone'] = len(pool.participants) > 1 and sum(1 for p in m.predictions if p.pick == m.result) == 1
    return {'marks': marks, 'correct': correct, 'best': best, 'miss': miss, 'preds': preds}


@app.route('/pool/<pool_id>/wrapped')
def wrapped(pool_id):
    """Fight Night Wrapped: a personal recap once every fight has a result."""
    pool = get_pool_or_404(pool_id)
    me = current_participant(pool_id)
    if not me:
        flash('Sign in to see your Wrapped.', 'error')
        return redirect(url_for('signin', pool_id=pool_id))
    if not pool.matches or not pool.all_results_entered:
        flash('Your Wrapped is ready once every fight has a result.', 'error')
        return redirect(url_for('pool_view', pool_id=pool_id))

    standings, _colors, has_bookies = build_standings(pool, me)
    mine = next(r for r in standings if r['is_me'])
    humans = [r for r in standings if not r['is_bookies']]
    human_rank = 1 + sum(1 for r in humans if r['score'] > mine['score'])
    bookies = next((r for r in standings if r['is_bookies']), None)

    recap = night_recap(pool, me)
    marks, correct, best, miss, preds = recap['marks'], recap['correct'], recap['best'], recap['miss'], recap['preds']

    # The result the pool saw coming the least
    upset = None
    n_humans = len(pool.participants)
    for m in pool.matches:
        if m.result not in ('a', 'b'):
            continue
        right = [p.participant.display_name for p in m.predictions if p.pick == m.result]
        is_dog = bool(m.favourite and m.result != m.favourite)
        key = (len(right), 0 if is_dog else 1)
        if n_humans > 1 and len(right) < n_humans and (upset is None or key < upset['key']):
            upset = {'key': key, 'winner': m.participant_a if m.result == 'a' else m.participant_b,
                     'loser': m.participant_b if m.result == 'a' else m.participant_a,
                     'right': right, 'wrong_count': len(m.predictions) - len(right),
                     'i_was_right': me.display_name in right, 'result_text': m.result_text}

    return render_template('wrapped.html', pool=pool, me=me, mine=mine, rank=human_rank,
                           n_players=len(humans), correct=correct, picked=len(preds),
                           total=len(pool.matches), marks=marks, best=best, miss=miss, upset=upset,
                           bookies=bookies, winner=humans[0] if humans else None)


# ---------------------------------------------------------------------------
# Season table: the same group of friends across several events
# ---------------------------------------------------------------------------

def season_pool_ids(pool):
    """Other pools played by (mostly) the same people, matched on display name.

    There are no accounts, so a 'season' is every pool that shares at least two
    names with this one (or the one name, for a solo pool)."""
    names = {p.display_name.strip().lower() for p in pool.participants}
    if not names:
        return []
    need = min(2, len(names))
    rows = db.session.query(Participant.pool_id, db.func.count(Participant.id)) \
        .filter(db.func.lower(db.func.trim(Participant.display_name)).in_(names), Participant.pool_id != pool.id) \
        .group_by(Participant.pool_id).having(db.func.count(Participant.id) >= need).all()
    return [pid for pid, _ in rows]


def build_season(pool):
    """-> (events, table). Events: this pool plus related pools that have results, oldest first."""
    names = {p.display_name.strip().lower() for p in pool.participants}
    pools = [pool] + [get_pool_or_404(pid) for pid in season_pool_ids(pool)[:15]]
    pools = [p for p in pools if p.status != 'open' and any(m.result for m in p.matches)]
    pools.sort(key=lambda p: (p.event_starts_at or p.created_at.isoformat(), p.created_at))
    events, totals = [], {}
    for p in pools:
        rows, _, _ = build_standings(p)
        final = p.status == 'finished'
        people = [r for r in rows if not r['is_bookies']]
        best = max((r['score'] for r in people), default=0)
        scores = {}
        for r in rows:
            key = 'bookies' if r['is_bookies'] else r['name'].strip().lower()
            if not r['is_bookies'] and key not in names:
                continue  # a guest who is not part of this group
            scores[key] = r['score']
            t = totals.setdefault(key, {'name': r['name'], 'is_bookies': r['is_bookies'], 'points': 0.0,
                                        'events': 0, 'wins': 0, 'best': 0.0})
            t['points'] += r['score']
            t['events'] += 1
            t['best'] = max(t['best'], r['score'])
            if final and not r['is_bookies'] and best > 0 and r['score'] == best:
                t['wins'] += 1
        winners = [r['name'].strip().lower() for r in people if final and best > 0 and r['score'] == best]
        events.append({'pool': p, 'scores': scores, 'winners': winners, 'final': final, 'is_current': p.id == pool.id})
    table = sorted(totals.values(), key=lambda t: (-t['points'], t['is_bookies'], t['name'].lower()))
    rank, prev = 0, None
    for i, t in enumerate(table):
        t['points'] = round(t['points'], 1)
        if t['points'] != prev:
            rank, prev = i + 1, t['points']
        t['rank'] = rank
        t['key'] = 'bookies' if t['is_bookies'] else t['name'].strip().lower()
        t['initial'] = '%' if t['is_bookies'] else (t['name'][:1] or '?').upper()
    for i, t in enumerate([t for t in table if not t['is_bookies']]):
        t['color'] = AVATAR_COLORS[i % len(AVATAR_COLORS)]
    for t in table:
        t.setdefault('color', BOOKIES_COLOR)
    return events, table


@app.route('/pool/<pool_id>/season')
def season(pool_id):
    pool = get_pool_or_404(pool_id)
    me = current_participant(pool_id)
    events, table = build_season(pool)
    return render_template('season.html', pool=pool, me=me, events=events, table=table,
                           my_key=me.display_name.strip().lower() if me else None)


@app.route('/pool/<pool_id>/state.json')
def pool_state(pool_id):
    # Every open phone asks this every few seconds: answer from memory when we can.
    now = _time.monotonic()
    hit = _state_cache.get(pool_id)
    if hit and hit[0] > now:
        payload = hit[1]
    else:
        pool = get_pool_or_404(pool_id)
        payload = {'version': pool_state_version(pool), 'status': pool.status}
        lock = pool.lock_time
        ttl = STATE_CACHE_SECONDS
        if lock:   # never sit on a stale answer across the automatic lock
            ttl = max(0.0, min(ttl, (lock - datetime.utcnow()).total_seconds()))
        _state_cache[pool_id] = (now + ttl, payload)
    resp = jsonify(payload)
    resp.headers['Cache-Control'] = 'no-store'
    return resp


STATE_CACHE_SECONDS = 3
_state_cache = {}


@app.after_request
def _forget_state(resp):
    """Anything that changes a pool makes the next poll look at the database again."""
    if request.method != 'GET':
        pid = (request.view_args or {}).get('pool_id')
        if pid:
            _state_cache.pop(pid, None)
            _screen_cache.pop(pid, None)
    return resp


# ---------------------------------------------------------------------------
# Second screen: a lean-back scoreboard for an iPad or TV next to the fights
# ---------------------------------------------------------------------------
# It shows only what everyone in the pool may see: picks appear at the walkout, never before,
# also not the picks of whoever opened it. The page draws itself from screen.json and keeps
# itself up to date, so nobody has to touch it during the night.

_screen_cache = {}


def screen_payload(pool):
    rows, _colors, _has_bookies = build_standings(pool)
    people = sorted(pool.participants, key=lambda p: p.id)
    humans = [r for r in rows if not r['is_bookies']]
    total = len(pool.matches)
    done = [m for m in pool.matches if m.result]

    right = {}   # fights called right per player (results are public)
    for p in people:
        right[f'p{p.id}'] = sum(1 for pr in p.predictions if pr.match and pr.match.result and pr.pick == pr.match.result)
    bookies_right = sum(1 for m in done if m.favourite and m.result == m.favourite)

    standings = []
    for r in rows:
        human_rank = 1 + sum(1 for o in humans if o['score'] > r['score'])
        standings.append({
            'key': r['key'], 'name': r['name'], 'initial': r['initial'], 'color': r['color'],
            'score': r['score'], 'rank': r['rank'] if r['is_bookies'] else human_rank, 'bookies': r['is_bookies'],
            'picked': r['picked'], 'saved': bool(r.get('saved')), 'boost': r.get('lock') or '',
            'right': bookies_right if r['is_bookies'] else right.get(r['key'], 0),
        })

    by_id = {p.id: r for p, r in ((p, next(x for x in rows if x['key'] == f'p{p.id}')) for p in people)}
    fights = []
    for i, m in enumerate(pool.matches):
        visible = m.picks_visible
        f = {
            'id': m.id, 'n': i + 1, 'a': m.participant_a, 'b': m.participant_b,
            'img_a': thumb_filter(m.fighter_a_image) if m.fighter_a_image else '',
            'img_b': thumb_filter(m.fighter_b_image) if m.fighter_b_image else '',
            'flag_a': m.fighter_a_flag or '', 'flag_b': m.fighter_b_flag or '',
            'rec_a': m.fighter_a_record or '', 'rec_b': m.fighter_b_record or '',
            'odds_a': m.odds_a, 'odds_b': m.odds_b, 'est': m.odds_estimated, 'fav': m.favourite,
            'label': m.card_label or '', 'rounds': m.rounds, 'mult': m.multiplier or 1,
            'time': m.start_hhmm, 'result': m.result, 'result_text': m.result_text,
            'visible': visible, 'late': bool(m.late and m.picks_open), 'n_picks': len(m.predictions),
            'picks': {'a': [], 'b': []}, 'if': None,
        }
        if visible:
            gains = {'a': {}, 'b': {}}
            for pred in sorted(m.predictions, key=lambda pr: pr.participant_id):
                row = by_id.get(pred.participant_id)
                if not row or pred.pick not in ('a', 'b'):
                    continue
                f['picks'][pred.pick].append({
                    'key': row['key'], 'name': row['name'], 'initial': row['initial'], 'color': row['color'],
                    'call': pred.method_text, 'boost': bool(pred.boost and pool.boost_enabled),
                    'base': pred._total(0), 'max': pred.max_points(), 'got': pred.points() if m.result else None,
                })
                gains[pred.pick][row['key']] = pred._total(0)
            if m.favourite and people:
                base = m.potential_score(m.favourite)
                top = round(base + pool.bonus_points(base, 'dec'), 1)
                got = None
                if m.result:
                    got = 0.0 if m.result != m.favourite else (top if m.result_method == 'dec' else base)
                f['picks'][m.favourite].append({
                    'key': 'bookies', 'name': 'The Bookies', 'initial': '%', 'color': BOOKIES_COLOR,
                    'call': METHOD_LABELS['dec'] if pool.method_bonus('dec') else '', 'boost': False,
                    'base': base, 'max': top, 'got': got})
            if not m.result and len(humans) > 1:
                # Who leads the pool if this corner wins (winner points only, a right finish call adds more)
                f['if'] = {}
                for side in ('a', 'b'):
                    totals = {r['key']: round(r['score'] + gains[side].get(r['key'], 0), 1) for r in humans}
                    best = max(totals.values())
                    f['if'][side] = [r['name'] for r in humans if totals[r['key']] == best] if best > 0 else []
        fights.append(f)

    now = next((m for m in pool.matches if not m.result), None)
    best = max((r['score'] for r in humans), default=0)
    return {
        'version': pool_state_version(pool), 'status': pool.status, 'name': pool.name,
        'note': pool.description or '', 'lock_iso': pool.lock_time_iso,
        'total': total, 'done': len(done), 'now_id': now.id if now else None,
        'last_id': done[-1].id if done else None,
        'players': len(people), 'standings': standings, 'fights': fights,
        'champions': [r['name'] for r in humans if r['score'] == best] if pool.status == 'finished' else [],
        'server_now': datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ'),
    }


def _screen_data(pool_id):
    now = _time.monotonic()
    hit = _screen_cache.get(pool_id)
    if hit and hit[0] > now:
        return hit[1]
    pool = get_pool_or_404(pool_id)
    payload = screen_payload(pool)
    ttl = STATE_CACHE_SECONDS
    lock = pool.lock_time
    if lock:
        ttl = max(0.0, min(ttl, (lock - datetime.utcnow()).total_seconds()))
    _screen_cache[pool_id] = (now + ttl, payload)
    return payload


@app.route('/pool/<pool_id>/screen')
def pool_screen(pool_id):
    pool = get_pool_or_404(pool_id)
    try:
        warm_thumbs(pool)
    except Exception:
        db.session.rollback()
    key = screen_key(pool_id)
    share_url = url_for('pool_screen', pool_id=pool_id, k=key, _external=True)
    if not request.host.startswith(('localhost', '127.0.0.1')):
        share_url = share_url.replace('http://', 'https://', 1)
    member = bool(session.get(f'creator_{pool_id}') or current_participant(pool_id) or is_admin())
    resp = Response(render_template('screen.html', pool=pool, payload=screen_payload(pool), member=member,
                                    data_url=url_for('pool_screen_json', pool_id=pool_id, k=request.args.get('k') or None),
                                    share_url=share_url))
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@app.route('/pool/<pool_id>/screen.json')
def pool_screen_json(pool_id):
    resp = jsonify(_screen_data(pool_id))
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@app.route('/healthz')
def healthz():
    """How far away is the database? (No secrets: only the kind of address and timings.)"""
    from sqlalchemy import text
    host = ''
    try:
        host = db.engine.url.host or ''
    except Exception:
        pass
    kind = 'private network' if host.endswith('.railway.internal') else \
           'public proxy' if ('rlwy.net' in host or 'railway.app' in host) else ('local file' if not host else 'other')
    trips = []
    for _ in range(5):
        t0 = _time.perf_counter()
        db.session.execute(text('SELECT 1'))
        trips.append(round(1000 * (_time.perf_counter() - t0), 1))
    resp = jsonify({'ok': True, 'database_address': kind, 'round_trip_ms': trips,
                    'app_region': os.environ.get('RAILWAY_REPLICA_REGION') or os.environ.get('RAILWAY_REGION') or 'unknown'})
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@app.route('/pool/<pool_id>/pick', methods=['POST'])
def save_pick(pool_id):
    """Autosave one pick (and the Boost) from the fight card."""
    pool = get_pool_or_404(pool_id)
    me = current_participant(pool_id)
    if not me:
        return jsonify({'ok': False, 'error': 'Please join the pool first.'}), 403
    data = request.get_json(silent=True) or request.form
    try:
        match_id = int(data.get('match_id'))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': 'Unknown fight.'}), 400
    # The pool is already loaded with its fights and picks: no extra queries needed here.
    match = next((m for m in pool.matches if m.id == match_id), None)
    if not match:
        return jsonify({'ok': False, 'error': 'Unknown fight.'}), 404
    if not match.picks_open:
        return jsonify({'ok': False, 'error': 'Picks are locked.'}), 409

    pred = next((p for p in me.predictions if p.match_id == match.id), None)
    pick = data.get('pick')
    if pick in ('a', 'b'):
        if pred:
            pred.pick = pick
        else:
            pred = Prediction(participant=me, match=match, pick=pick, boost=False)
            db.session.add(pred)

    if 'method' in data and pool.bonuses_on:
        if not pred:
            return jsonify({'ok': False, 'error': 'Pick a fighter first.'}), 400
        method = data.get('method')
        pred.pick_method = method if method in METHOD_LABELS else None
        if pred.pick_method != 'ko':
            pred.pick_round = None
    if 'round' in data:
        if not pred:
            return jsonify({'ok': False, 'error': 'Pick a fighter first.'}), 400
        try:
            rnd = int(data.get('round'))
        except (TypeError, ValueError):
            rnd = None
        pred.pick_round = rnd if (rnd and 1 <= rnd <= match.rounds and pred.pick_method == 'ko') else None

    if 'boost' in data and pool.status == 'open' and pool.boost_enabled:
        want = data.get('boost') in (True, 'true', '1', 1, 'on')
        if want and not pred:
            return jsonify({'ok': False, 'error': 'Pick a fighter first, then boost.'}), 400
        if want:
            for other in me.predictions:
                other.boost = False
            pred.boost = True
        elif pred:
            pred.boost = False

    db.session.commit()
    stats = card_stats(pool, me)
    stats['ok'] = True
    stats['potential'] = {str(p.match_id): p.max_points() for p in me.predictions}
    stats['mine'] = {'method': pred.pick_method, 'round': pred.pick_round} if pred else None
    return jsonify(stats)


@app.route('/pool/<pool_id>/submit', methods=['POST'])
def submit_card(pool_id):
    """'Save my picks': picks already autosave, this is the moment you say you are done
    (the others see it and get an alert)."""
    pool = get_pool_or_404(pool_id)
    me = current_participant(pool_id)
    if not me:
        return jsonify({'ok': False, 'error': 'Please join the pool first.'}), 403
    if pool.status != 'open':
        return jsonify({'ok': False, 'error': 'Picks are locked.'}), 409
    sig = me.picks_sig()
    if not sig:
        return jsonify({'ok': False, 'error': 'Pick at least one fighter first.'}), 400
    first = me.submitted_at is None
    changed = sig != me.submitted_sig
    if first:
        me.submitted_at = datetime.utcnow()
    me.submitted_sig = sig
    db.session.commit()
    if changed:
        total = len(pool.matches)
        n = len(me.predictions)
        verb = 'saved' if first else 'updated'
        notify_pool(pool, f'{me.display_name} {verb} their picks',
                    f'{n} of {total} fights picked. ' + ('Have you saved yours?' if first else 'Picks stay hidden until each walkout.'),
                    skip_participant_id=me.id, anchor=f'#p{me.id}')
    stats = card_stats(pool, me)
    stats['ok'] = True
    return jsonify(stats)


# ---------------------------------------------------------------------------
# Routes — Join Pool
# ---------------------------------------------------------------------------

@app.route('/pool/<pool_id>/join', methods=['GET', 'POST'])
def join_pool(pool_id):
    pool = get_pool_or_404(pool_id)
    me = current_participant(pool_id)
    if me:
        return redirect(url_for('pool_view', pool_id=pool_id))

    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        pin = request.form.get('pin', '').strip()

        if not name:
            flash('Please enter your name.', 'error')
            return render_template('join.html', pool=pool)
        if not pin or len(pin) != 4 or not pin.isdigit():
            flash('PIN must be exactly 4 digits.', 'error')
            return render_template('join.html', pool=pool)

        # Check for duplicate name in this pool
        existing = Participant.query.filter_by(pool_id=pool_id, display_name=name).first()
        if existing:
            flash('That name is already taken in this pool.', 'error')
            return render_template('join.html', pool=pool)

        participant = Participant(
            pool_id=pool_id,
            display_name=name,
            pin_hash=generate_password_hash(pin)
        )
        db.session.add(participant)
        db.session.commit()
        session[f'participant_{pool_id}'] = participant.id
        if pool.creator_participant_id == 0 and session.get(f'creator_{pool_id}'):
            pool.creator_participant_id = participant.id
            db.session.commit()
        notify_pool(pool, f'{name} joined {pool.name}',
                    'Picks open.' if pool.status == 'open' else '', skip_participant_id=participant.id)
        flash(f'Welcome, {name}! Make your predictions below.', 'success')
        return redirect(url_for('pool_view', pool_id=pool_id))

    return render_template('join.html', pool=pool)


# ---------------------------------------------------------------------------
# Routes — Sign back in (re-auth with PIN)
# ---------------------------------------------------------------------------

@app.route('/pool/<pool_id>/signin', methods=['GET', 'POST'])
def signin(pool_id):
    pool = get_pool_or_404(pool_id)

    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        pin = request.form.get('pin', '').strip()

        participant = Participant.query.filter_by(pool_id=pool_id, display_name=name).first()
        wait = locked_minutes(participant) if participant else 0
        if wait:
            flash(f'Too many wrong PINs. Try again in {wait} minute{"s" if wait != 1 else ""}.', 'error')
        elif participant and participant.check_pin(pin):
            note_good_try(participant)
            session[f'participant_{pool_id}'] = participant.id
            flash(f'Welcome back, {name}!', 'success')
            return redirect(url_for('pool_view', pool_id=pool_id))
        else:
            if participant:
                note_wrong_try(participant)
            flash('Name or PIN incorrect.', 'error')

    return render_template('signin.html', pool=pool)


# ---------------------------------------------------------------------------
# Routes — Sign out
# ---------------------------------------------------------------------------

@app.route('/pool/<pool_id>/logout', methods=['POST'])
def logout(pool_id):
    pool = get_pool_or_404(pool_id)
    session.pop(f'participant_{pool_id}', None)
    flash('You have been signed out.', 'success')
    return redirect(url_for('pool_view', pool_id=pool_id))


# ---------------------------------------------------------------------------
# Routes — Save Predictions
# ---------------------------------------------------------------------------

@app.route('/pool/<pool_id>/predict', methods=['POST'])
def save_predictions(pool_id):
    pool = get_pool_or_404(pool_id)
    me = current_participant(pool_id)
    if not me:
        flash('Please join the pool first.', 'error')
        return redirect(url_for('join_pool', pool_id=pool_id))
    if pool.status != 'open':
        flash('This pool is no longer accepting predictions.', 'error')
        return redirect(url_for('pool_view', pool_id=pool_id))

    for match in pool.matches:
        pick = request.form.get(f'match_{match.id}')
        if pick in ('a', 'b'):
            existing = Prediction.query.filter_by(
                participant_id=me.id, match_id=match.id
            ).first()
            if existing:
                existing.pick = pick
            else:
                db.session.add(Prediction(
                    participant_id=me.id, match_id=match.id, pick=pick
                ))

    db.session.commit()
    flash('Predictions saved!', 'success')
    return redirect(url_for('pool_view', pool_id=pool_id))


# ---------------------------------------------------------------------------
# Routes — Pool Settings (manage matches, pool status)
# ---------------------------------------------------------------------------

@app.route('/pool/<pool_id>/settings')
def pool_settings(pool_id):
    # Pool name, note and delete now live in the Manage tab.
    return redirect(url_for('pool_view', pool_id=pool_id) + '#tab-pool')


@app.route('/pool/<pool_id>/match/add', methods=['POST'])
def add_match(pool_id):
    pool = get_pool_or_404(pool_id)
    a = request.form.get('participant_a', '').strip()
    b = request.form.get('participant_b', '').strip()
    multiplier = request.form.get('multiplier', '1').strip()

    if not a or not b:
        flash('Both participant names are required.', 'error')
        return redirect(url_for('pool_view', pool_id=pool_id) + '#tab-pool')

    try:
        multiplier = max(1, int(multiplier))
    except ValueError:
        multiplier = 1

    # Check for linked fighters from autocomplete
    fighter_a_id = request.form.get('fighter_a_id', '').strip()
    fighter_b_id = request.form.get('fighter_b_id', '').strip()
    fighter_a = db.session.get(Fighter, int(fighter_a_id)) if fighter_a_id else None
    fighter_b = db.session.get(Fighter, int(fighter_b_id)) if fighter_b_id else None

    order = len(pool.matches)
    match = Match(pool_id=pool_id, participant_a=a, participant_b=b,
                  multiplier=multiplier, order=order,
                  late=(pool.status == 'locked'),
                  fighter_a_id=int(fighter_a_id) if fighter_a_id else None,
                  fighter_b_id=int(fighter_b_id) if fighter_b_id else None)
    db.session.add(match)
    db.session.flush()  # get match.id before fetching

    # Populate from Fighter DB if linked, else fetch externally
    skip_a = False
    skip_b = False
    if fighter_a:
        populate_match_from_fighter(match, 'a', fighter_a)
        skip_a = True
    if fighter_b:
        populate_match_from_fighter(match, 'b', fighter_b)
        skip_b = True

    not_found = []
    if not skip_a or not skip_b:
        try:
            result = fetch_fighter_data(match, skip_a=skip_a, skip_b=skip_b)
            if not skip_a and not result['found_a']:
                not_found.append(a)
            if not skip_b and not result['found_b']:
                not_found.append(b)
        except Exception:
            if not skip_a:
                not_found.append(a)
            if not skip_b:
                not_found.append(b)

    try:
        fetch_odds_data(match)
    except Exception:
        pass  # graceful fallback — match works without odds

    db.session.commit()

    # Refresh linked fighters from Glory API (background-safe, non-blocking)
    for fighter in (fighter_a, fighter_b):
        if fighter and fighter.glory_id:
            try:
                refresh_fighter_from_glory(fighter)
                db.session.commit()
            except Exception:
                db.session.rollback()

    if match.late:
        notify_pool(pool, f'New fight: {match.participant_a} vs {match.participant_b}',
                    'Pick now. Picks close at the walkout.', anchor=f'#fight-{match.id}')
    flash(f'Match added: {match.participant_a} vs {match.participant_b} (×{multiplier})', 'success')
    if not_found:
        flash(f'Could not find data for: {", ".join(not_found)}. You can enter it manually in the Pool tab.', 'error')
    return redirect(url_for('pool_view', pool_id=pool_id) + '#tab-pool')


MANAGER_ONLY_ENDPOINTS = {
    'add_match', 'delete_match', 'edit_match', 'quick_edit_match', 'estimate_odds', 'update_fighter_data',
    'refetch_fighter_data_route', 'fetch_all_fighter_data', 'update_odds', 'refetch_odds',
    'upload_csv', 'edit_pool', 'set_auto_lock',
}


@app.before_request
def _manage_guard():
    """Editing the card is for the pool's creator (legacy pools without a creator stay open)."""
    if request.endpoint not in MANAGER_ONLY_ENDPOINTS:
        return None
    pool = get_pool_or_404((request.view_args or {}).get('pool_id'))
    if is_pool_manager(pool, current_participant(pool.id)):
        return None
    if request.endpoint in ('quick_edit_match', 'set_auto_lock') or request.is_json:
        return jsonify({'ok': False, 'error': f'Only {pool_manager_name(pool)} can change the card.'}), 403
    flash(f'Only {pool_manager_name(pool)} can change the card.', 'error')
    return redirect(url_for('pool_view', pool_id=pool.id))


@app.route('/pool/<pool_id>/match/<int:match_id>/quick', methods=['POST'])
def quick_edit_match(pool_id, match_id):
    """Autosave odds and multiplier from the Manage list."""
    match = db.session.get(Match, match_id)
    if not match or match.pool_id != pool_id:
        return jsonify({'ok': False, 'error': 'Unknown fight.'}), 404
    data = request.get_json(silent=True) or {}
    for key in ('odds_a', 'odds_b'):
        if key in data:
            raw = str(data.get(key) or '').strip()
            value = parse_odds(raw)
            if raw and value is None:
                return jsonify({'ok': False, 'error': 'Odds look like 1.50 or 2,80.'}), 400
            setattr(match, key, value)
    if 'odds_a' in data or 'odds_b' in data:
        has_odds = bool(match.odds_a or match.odds_b)
        match.odds_source = 'Manual' if has_odds else None
        match.odds_fetched_at = datetime.utcnow() if has_odds else None
    if 'multiplier' in data:
        try:
            match.multiplier = min(10, max(1, int(data.get('multiplier'))))
        except (TypeError, ValueError):
            return jsonify({'ok': False, 'error': 'Multiplier is a number from 1 to 10.'}), 400
    if 'rounds' in data:
        if match.result:
            return jsonify({'ok': False, 'error': 'This fight already has a result.'}), 409
        match.rounds_set = 5 if str(data.get('rounds')) == '5' else 3
        for p in match.predictions:
            if p.pick_round and p.pick_round > match.rounds_set:
                p.pick_round = None
    db.session.commit()
    return jsonify({'ok': True, 'odds_a': match.odds_a, 'odds_b': match.odds_b, 'multiplier': match.multiplier,
                    'rounds': match.rounds})


# --- Estimated odds, for fights no bookmaker lists (a semi-final added during the night) ---
ESTIMATE_MARGIN = 1.06   # bookmakers keep about 6%


def _logit(p):
    p = min(0.97, max(0.03, p))
    return math.log(p / (1 - p))


def _odds_strength(name, skip_id):
    """How the bookmakers rated this fighter in earlier fights (any pool): the average of the
    log-odds of their fair win chance, a little higher for fights they went on to win."""
    key = (name or '').strip().lower()
    if not key:
        return None, []
    rows = (Match.query.filter(Match.id != skip_id, Match.odds_a.isnot(None), Match.odds_b.isnot(None),
                               db.or_(db.func.lower(Match.participant_a) == key, db.func.lower(Match.participant_b) == key))
            .order_by(Match.id.desc()).limit(12).all())
    seen, values, used = set(), [], []
    for m in rows:
        if m.odds_estimated or not (m.odds_a > 1 and m.odds_b > 1):
            continue
        side = 'a' if (m.participant_a or '').strip().lower() == key else 'b'
        mine, other = (m.odds_a, m.odds_b) if side == 'a' else (m.odds_b, m.odds_a)
        opponent = ((m.participant_b if side == 'a' else m.participant_a) or '').strip().lower()
        if (opponent, mine, other) in seen:      # the same fight in another pool
            continue
        seen.add((opponent, mine, other))
        value = _logit((1 / mine) / (1 / mine + 1 / other))
        if m.result == side:
            value += 0.15
        elif m.result in ('a', 'b'):
            value -= 0.15
        values.append(value)
        used.append(mine)
        if len(values) == 4:
            break
    return (sum(values) / len(values) if values else None), used


def _record_strength(record):
    found = re.match(r'\s*(\d+)\s*-\s*(\d+)', record or '')
    if not found:
        return None
    wins, losses = int(found.group(1)), int(found.group(2))
    if wins + losses < 3:
        return None
    return _logit((wins + 3) / (wins + losses + 6))


def estimate_match_odds(match):
    """(odds_a, odds_b, basis) or None when there is nothing to go on."""
    oa, _ = _odds_strength(match.participant_a, match.id)
    ob, _ = _odds_strength(match.participant_b, match.id)
    ra, rb = _record_strength(match.fighter_a_record), _record_strength(match.fighter_b_record)
    if oa is not None and ob is not None:
        # Old prices overstate the gap: whoever got this far beat someone, so pull it towards even.
        # 0.45 reproduces the hand-made estimates of Collision 10 (semi-finals and final).
        diff, basis = 0.45 * (oa - ob), 'earlier odds'
        if ra is not None and rb is not None:
            diff = 0.75 * diff + 0.25 * (ra - rb)
    elif ra is not None and rb is not None:
        diff, basis = 0.8 * (ra - rb), 'records'
    else:
        return None
    p = 1 / (1 + math.exp(-diff))

    def price(chance):
        return min(9.0, max(1.05, round(1 / (chance * ESTIMATE_MARGIN) * 20) / 20))
    return price(p), price(1 - p), basis


@app.route('/pool/<pool_id>/match/<int:match_id>/estimate', methods=['POST'])
def estimate_odds(pool_id, match_id):
    """The manager asks for estimated odds on a fight that has none. Never automatic."""
    match = db.session.get(Match, match_id)
    if not match or match.pool_id != pool_id:
        return jsonify({'ok': False, 'error': 'Unknown fight.'}), 404
    if match.result:
        return jsonify({'ok': False, 'error': 'This fight already has a result.'}), 409
    if (match.odds_a or match.odds_b) and not match.odds_estimated:
        return jsonify({'ok': False, 'error': 'This fight already has odds. Clear them first.'}), 409
    found = estimate_match_odds(match)
    if not found:
        return jsonify({'ok': False, 'error': 'Nothing to go on: no earlier odds or records for both fighters.'}), 422
    match.odds_a, match.odds_b, basis = found
    match.odds_source = f'Estimate: {basis}'
    match.odds_fetched_at = datetime.utcnow()
    db.session.commit()
    return jsonify({'ok': True, 'odds_a': match.odds_a, 'odds_b': match.odds_b, 'basis': basis})


@app.route('/pool/<pool_id>/match/<int:match_id>/delete', methods=['POST'])
def delete_match(pool_id, match_id):
    pool = get_pool_or_404(pool_id)
    match = db.session.get(Match, match_id)
    if match and match.pool_id == pool_id:
        db.session.delete(match)
        db.session.commit()
        flash('Match removed.', 'success')
    return redirect(url_for('pool_view', pool_id=pool_id) + '#tab-pool')


@app.route('/pool/<pool_id>/match/<int:match_id>/edit', methods=['POST'])
def edit_match(pool_id, match_id):
    pool = get_pool_or_404(pool_id)
    match = db.session.get(Match, match_id)
    if not match or match.pool_id != pool_id:
        abort(404)

    a = request.form.get('participant_a', '').strip()
    b = request.form.get('participant_b', '').strip()
    multiplier = request.form.get('multiplier', '1').strip()

    # Handle linked fighters from autocomplete
    fighter_a_id = request.form.get('fighter_a_id', '').strip()
    fighter_b_id = request.form.get('fighter_b_id', '').strip()
    new_fighter_a_id = int(fighter_a_id) if fighter_a_id else None
    new_fighter_b_id = int(fighter_b_id) if fighter_b_id else None
    fighter_a_changed = new_fighter_a_id != match.fighter_a_id
    fighter_b_changed = new_fighter_b_id != match.fighter_b_id
    match.fighter_a_id = new_fighter_a_id
    match.fighter_b_id = new_fighter_b_id

    # Re-populate from Fighter DB if the linked fighter changed
    if fighter_a_changed and new_fighter_a_id:
        fighter_a_obj = db.session.get(Fighter, new_fighter_a_id)
        if fighter_a_obj:
            populate_match_from_fighter(match, 'a', fighter_a_obj)
    if fighter_b_changed and new_fighter_b_id:
        fighter_b_obj = db.session.get(Fighter, new_fighter_b_id)
        if fighter_b_obj:
            populate_match_from_fighter(match, 'b', fighter_b_obj)

    names_changed = False
    if a and a != match.participant_a:
        match.participant_a = a
        names_changed = True
    if b and b != match.participant_b:
        match.participant_b = b
        names_changed = True
    if 'multiplier' in request.form:
        try:
            match.multiplier = max(1, int(multiplier))
        except ValueError:
            pass

    # Odds are only touched when the form carries them (they have their own quick editor)
    odds_a = request.form.get('odds_a', '').strip().replace(',', '.')
    odds_b = request.form.get('odds_b', '').strip().replace(',', '.')
    if 'odds_a' in request.form or 'odds_b' in request.form:
        try:
            match.odds_a = round(float(odds_a), 2) if odds_a else None
        except ValueError:
            match.odds_a = None
        try:
            match.odds_b = round(float(odds_b), 2) if odds_b else None
        except ValueError:
            match.odds_b = None
        if match.odds_a or match.odds_b:
            match.odds_source = 'Manual'
            match.odds_fetched_at = datetime.utcnow()
        else:
            match.odds_source = None
            match.odds_fetched_at = None

    # Handle fighter data fields (unified form)
    for field in ('fighter_a_image', 'fighter_a_record', 'fighter_a_nationality',
                  'fighter_b_image', 'fighter_b_record', 'fighter_b_nationality'):
        val = request.form.get(field)
        if val is not None:
            setattr(match, field, val.strip() or None)

    # Handle _action: re-fetch requests (save + fetch in one submit)
    action = request.form.get('_action', 'save')

    # Re-fetch fighter data + odds if names changed OR explicitly requested
    not_found = []
    if names_changed or action == 'refetch_fighter_data':
        try:
            result = fetch_fighter_data(match)
            if not result['found_a']:
                not_found.append(match.participant_a)
            if not result['found_b']:
                not_found.append(match.participant_b)
        except Exception:
            if action == 'refetch_fighter_data':
                flash('Could not fetch fighter data.', 'error')

    if names_changed or action == 'refetch_odds':
        old_source = match.odds_source
        old_odds_a = match.odds_a
        old_odds_b = match.odds_b
        if action == 'refetch_odds':
            match.odds_source = None  # clear so fetch_odds_data doesn't skip
        try:
            fetch_odds_data(match)
            if action == 'refetch_odds' and not (match.odds_a and match.odds_b):
                match.odds_source = old_source
                flash('No odds found for this matchup — try manual entry.', 'error')
            elif action == 'refetch_odds':
                if match.odds_a == old_odds_a and match.odds_b == old_odds_b:
                    flash('Odds unchanged — retrieved values are the same.', 'success')
                else:
                    old_a = f'{old_odds_a:.2f}' if old_odds_a else '—'
                    old_b = f'{old_odds_b:.2f}' if old_odds_b else '—'
                    new_a = f'{match.odds_a:.2f}' if match.odds_a else '—'
                    new_b = f'{match.odds_b:.2f}' if match.odds_b else '—'
                    flash(f'Odds refreshed: {old_a}/{old_b} → {new_a}/{new_b}', 'success')
        except Exception as e:
            if action == 'refetch_odds':
                match.odds_source = old_source
                flash(f'Could not fetch odds: {e}', 'error')

    db.session.commit()

    # Refresh linked fighters from Glory API
    for fid in (new_fighter_a_id, new_fighter_b_id):
        if fid:
            fighter_obj = db.session.get(Fighter, fid)
            if fighter_obj and fighter_obj.glory_id:
                try:
                    refresh_fighter_from_glory(fighter_obj)
                    db.session.commit()
                except Exception:
                    db.session.rollback()

    if action == 'save':
        flash('Match updated.', 'success')
    if not_found:
        flash(f'Could not find data for: {", ".join(not_found)}. You can enter it manually.', 'error')
    return redirect(url_for('pool_view', pool_id=pool_id) + '#tab-pool')


# ---------------------------------------------------------------------------
# Routes — Fighter Data (manual override + re-fetch)
# ---------------------------------------------------------------------------

@app.route('/pool/<pool_id>/match/<int:match_id>/fighter-data', methods=['POST'])
def update_fighter_data(pool_id, match_id):
    pool = get_pool_or_404(pool_id)
    match = db.session.get(Match, match_id)
    if not match or match.pool_id != pool_id:
        abort(404)

    match.fighter_a_image = request.form.get('fighter_a_image', '').strip() or None
    match.fighter_a_record = request.form.get('fighter_a_record', '').strip() or None
    match.fighter_a_nationality = request.form.get('fighter_a_nationality', '').strip() or None
    match.fighter_b_image = request.form.get('fighter_b_image', '').strip() or None
    match.fighter_b_record = request.form.get('fighter_b_record', '').strip() or None
    match.fighter_b_nationality = request.form.get('fighter_b_nationality', '').strip() or None

    db.session.commit()
    flash('Fighter data updated.', 'success')
    return redirect(url_for('pool_view', pool_id=pool_id) + '#tab-pool')


@app.route('/pool/<pool_id>/match/<int:match_id>/refetch', methods=['POST'])
def refetch_fighter_data_route(pool_id, match_id):
    pool = get_pool_or_404(pool_id)
    match = db.session.get(Match, match_id)
    if not match or match.pool_id != pool_id:
        abort(404)

    try:
        result = fetch_fighter_data(match)
        db.session.commit()

        not_found = []
        if not result['found_a']:
            not_found.append(match.participant_a)
        if not result['found_b']:
            not_found.append(match.participant_b)

        if not not_found:
            flash('Fighter data refreshed.', 'success')
        elif len(not_found) == 2:
            flash(f'No data found for {match.participant_a} or {match.participant_b}.', 'error')
        else:
            flash(f'Data refreshed, but nothing found for {not_found[0]}.', 'error')
    except Exception:
        flash('Could not fetch fighter data.', 'error')

    return redirect(url_for('pool_view', pool_id=pool_id) + '#tab-pool')


@app.route('/pool/<pool_id>/fetch-all-fighter-data', methods=['POST'])
def fetch_all_fighter_data(pool_id):
    pool = get_pool_or_404(pool_id)
    fetched = 0
    not_found = []

    for match in pool.matches:
        # Determine which fighters are missing data
        has_a = bool(match.fighter_a_record or match.fighter_a_image)
        has_b = bool(match.fighter_b_record or match.fighter_b_image)

        if has_a and has_b:
            continue  # both fighters already have data

        try:
            result = fetch_fighter_data(match, skip_a=has_a, skip_b=has_b)
            if not has_a and not result['found_a']:
                not_found.append(match.participant_a)
            if not has_b and not result['found_b']:
                not_found.append(match.participant_b)
            if (not has_a and result['found_a']) or (not has_b and result['found_b']):
                fetched += 1
        except Exception:
            not_found.append(f"{match.participant_a} / {match.participant_b}")

    db.session.commit()

    if fetched == 0 and not not_found:
        flash('All fighters already have data.', 'success')
    elif fetched > 0 and not not_found:
        flash(f'Fighter data fetched for {fetched} match(es).', 'success')
    elif fetched > 0 and not_found:
        flash(f'Data fetched for {fetched} match(es), but nothing found for: {", ".join(not_found)}.', 'error')
    else:
        flash(f'No data found for: {", ".join(not_found)}.', 'error')

    return redirect(url_for('pool_view', pool_id=pool_id) + '#tab-pool')


# ---------------------------------------------------------------------------
# Routes — Odds (manual entry + re-fetch)
# ---------------------------------------------------------------------------

@app.route('/pool/<pool_id>/match/<int:match_id>/odds', methods=['POST'])
def update_odds(pool_id, match_id):
    pool = get_pool_or_404(pool_id)
    match = db.session.get(Match, match_id)
    if not match or match.pool_id != pool_id:
        abort(404)

    odds_a = request.form.get('odds_a', '').strip().replace(',', '.')
    odds_b = request.form.get('odds_b', '').strip().replace(',', '.')

    try:
        match.odds_a = round(float(odds_a), 2) if odds_a else None
    except ValueError:
        match.odds_a = None
    try:
        match.odds_b = round(float(odds_b), 2) if odds_b else None
    except ValueError:
        match.odds_b = None

    if match.odds_a or match.odds_b:
        match.odds_source = 'Manual'
        match.odds_fetched_at = datetime.utcnow()
    else:
        match.odds_source = None
        match.odds_fetched_at = None

    db.session.commit()
    flash('Odds updated.', 'success')
    return redirect(url_for('pool_view', pool_id=pool_id) + '#tab-pool')


@app.route('/pool/<pool_id>/match/<int:match_id>/refetch-odds', methods=['POST'])
def refetch_odds(pool_id, match_id):
    pool = get_pool_or_404(pool_id)
    match = db.session.get(Match, match_id)
    if not match or match.pool_id != pool_id:
        abort(404)

    # Temporarily clear source so fetch_odds_data doesn't skip
    old_source = match.odds_source
    match.odds_source = None
    try:
        fetch_odds_data(match)
        if match.odds_a and match.odds_b:
            db.session.commit()
            flash('Odds refreshed.', 'success')
        else:
            match.odds_source = old_source  # restore
            db.session.commit()
            flash('No odds found — try manual entry.', 'error')
    except Exception:
        match.odds_source = old_source
        db.session.commit()
        flash('Could not fetch odds.', 'error')

    return redirect(url_for('pool_view', pool_id=pool_id) + '#tab-pool')


# ---------------------------------------------------------------------------
# Routes — CSV Upload (bulk import matches)
# ---------------------------------------------------------------------------

@app.route('/pool/<pool_id>/upload-csv', methods=['POST'])
def upload_csv(pool_id):
    pool = get_pool_or_404(pool_id)

    file = request.files.get('csv_file')
    if not file or not file.filename:
        flash('Please select a CSV file.', 'error')
        return redirect(url_for('pool_view', pool_id=pool_id) + '#tab-pool')

    if not file.filename.lower().endswith('.csv'):
        flash('File must be a .csv file.', 'error')
        return redirect(url_for('pool_view', pool_id=pool_id) + '#tab-pool')

    try:
        content = file.read()
        matches_data = parse_csv_matches(content)
    except Exception as e:
        flash(f'Error reading CSV: {e}', 'error')
        return redirect(url_for('pool_view', pool_id=pool_id) + '#tab-pool')

    if not matches_data:
        flash('No valid matches found in CSV. Required columns: fighter_a, fighter_b', 'error')
        return redirect(url_for('pool_view', pool_id=pool_id) + '#tab-pool')

    added = 0
    not_found_fighters = []
    base_order = len(pool.matches)
    for i, md in enumerate(matches_data):
        match = Match(
            pool_id=pool_id,
            participant_a=md['fighter_a'],
            participant_b=md['fighter_b'],
            multiplier=md.get('multiplier', 1),
            order=base_order + i,
        )

        # Set odds from CSV if provided
        if 'odds_a' in md:
            match.odds_a = md['odds_a']
        if 'odds_b' in md:
            match.odds_b = md['odds_b']
        if match.odds_a or match.odds_b:
            match.odds_source = 'CSV'
            match.odds_fetched_at = datetime.utcnow()

        # Set fighter data from CSV if provided
        for field in ('fighter_a_record', 'fighter_a_nationality',
                      'fighter_b_record', 'fighter_b_nationality',
                      'fighter_a_image', 'fighter_b_image'):
            if field in md:
                setattr(match, field, md[field])

        db.session.add(match)
        db.session.flush()

        # Auto-fetch fighter data per-fighter (skip if CSV already provided data)
        has_a_data = match.fighter_a_record or match.fighter_a_image
        has_b_data = match.fighter_b_record or match.fighter_b_image
        try:
            result = fetch_fighter_data(match, skip_a=has_a_data, skip_b=has_b_data)
            if not result['found_a']:
                not_found_fighters.append(md['fighter_a'])
            if not result['found_b']:
                not_found_fighters.append(md['fighter_b'])
        except Exception:
            if not has_a_data:
                not_found_fighters.append(md['fighter_a'])
            if not has_b_data:
                not_found_fighters.append(md['fighter_b'])

        # Auto-fetch odds if not provided in CSV
        if not match.odds_a and not match.odds_b:
            try:
                fetch_odds_data(match)
            except Exception:
                pass

        added += 1

    db.session.commit()
    flash(f'{added} match{"es" if added != 1 else ""} imported from CSV.', 'success')
    if not_found_fighters:
        flash(f'Could not find data for: {", ".join(not_found_fighters)}. You can enter it manually in the Pool tab.', 'error')
    return redirect(url_for('pool_view', pool_id=pool_id) + '#tab-pool')


# ---------------------------------------------------------------------------
# Routes — Import a Glory card
# ---------------------------------------------------------------------------

def _link_pool_to_event(pool, event):
    pool.glory_event_id = event['id']
    pool.event_starts_at = event.get('starts_at')
    started = _parse_utc(pool.event_starts_at)
    if pool.auto_lock is None and started and started <= datetime.utcnow():
        pool.auto_lock = 0   # a card that has already started: never lock by surprise
    if not pool.description:
        place = ', '.join(x for x in (event.get('venue'), event.get('city')) if x)
        pool.description = ' · '.join(x for x in (event.get('date_label'), place) if x)


def _order_by_card(pool, event):
    """Keep the pool in the order of the night, also when fights are added later."""
    card_pos = {f['glory_fight_id']: i for i, f in enumerate(event['fights'])}
    ordered = sorted(Match.query.filter_by(pool_id=pool.id).all(),
                     key=lambda m: (0, card_pos[m.glory_fight_id]) if m.glory_fight_id in card_pos else (1, m.order or 0))
    for i, m in enumerate(ordered):
        m.order = i


def _bracket_feeders(slug):
    """Which fights decide who is in this tournament slot."""
    import re as _re
    if slug == 'final':
        return ['semifinal-1', 'semifinal-2']
    m = _re.match(r'semifinal-(\d+)$', slug or '')
    if m:
        k = int(m.group(1))
        return [f'quarterfinal-{2 * k - 1}', f'quarterfinal-{2 * k}']
    return None


def bracket_ready(pool):
    """Tournament fights whose two fighters are now known from results in this pool.

    -> [(slot fight from the card, winner match A, winner match B)]"""
    if not pool.glory_event_id or pool.status != 'locked':
        return [], None
    event = glory_events.fetch_event(pool.glory_event_id, ttl=300)
    if not event:
        return [], None
    by_slug = {f['type_slug']: f for f in event['fights'] if f.get('type_slug')}
    in_pool = {m.glory_fight_id: m for m in pool.matches if m.glory_fight_id
               and not ('winner' in (m.participant_a or '').lower() and 'winner' in (m.participant_b or '').lower())}
    ready = []
    for slug, slot in by_slug.items():
        feeders = _bracket_feeders(slug)
        if not feeders or not slot['glory_fight_id'] or slot['glory_fight_id'] in in_pool:
            continue
        sources = [in_pool.get(by_slug[f]['glory_fight_id']) if f in by_slug else None for f in feeders]
        if all(m is not None and m.result in ('a', 'b') for m in sources):
            ready.append((slot, sources[0], sources[1]))
    return ready, event


def _winner_name(match):
    return match.participant_a if match.result == 'a' else match.participant_b


def _bracket_placeholders(pool, slot):
    """Hand-made stand-ins for this slot without a result, e.g. 'Quarterfinal 1 Winner' vs 'Quarterfinal 2 Winner'."""
    feeders = [f.replace('-', '') for f in (_bracket_feeders(slot.get('type_slug')) or [])]
    if len(feeders) != 2:
        return []
    f0, f1 = feeders
    found = []
    for m in pool.matches:
        if m.result:
            continue
        a = re.sub(r'[^a-z0-9]', '', (m.participant_a or '').lower())
        b = re.sub(r'[^a-z0-9]', '', (m.participant_b or '').lower())
        if 'winner' in a and 'winner' in b and ((f0 in a and f1 in b) or (f1 in a and f0 in b)):
            found.append(m)
    return found


@app.route('/pool/<pool_id>/bracket.json')
def bracket_json(pool_id):
    pool = get_pool_or_404(pool_id)
    out = []
    if is_pool_manager(pool, current_participant(pool_id)):
        try:
            ready, _ = bracket_ready(pool)
            out = [{'slot': slot['glory_fight_id'], 'label': slot['type_label'],
                    'a': _winner_name(ma), 'b': _winner_name(mb)} for slot, ma, mb in ready]
        except Exception:
            logger.exception('Bracket check failed for pool %s', pool_id)
    resp = jsonify({'ready': out})
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@app.route('/pool/<pool_id>/bracket/add', methods=['POST'])
def bracket_add(pool_id):
    """Add a semi-final or final with the winners of the fights that feed it."""
    pool = get_pool_or_404(pool_id)
    denied = _manager_required(pool)
    if denied:
        return denied
    try:
        slot_id = int(request.form.get('slot') or 0)
    except ValueError:
        slot_id = 0
    ready, event = bracket_ready(pool)
    found = next((r for r in ready if r[0]['glory_fight_id'] == slot_id), None)
    if not found:
        flash('That fight is not ready to add yet.', 'error')
        return redirect(url_for('pool_view', pool_id=pool_id))
    slot, ma, mb = found
    stale = _bracket_placeholders(pool, slot)
    stale += [m for m in pool.matches if m.glory_fight_id == slot_id and not m.result and m not in stale]
    for m in stale:
        pool.matches.remove(m)
        db.session.delete(m)
    match = Match(pool_id=pool.id, participant_a=_winner_name(ma), participant_b=_winner_name(mb),
                  multiplier=2 if slot.get('is_title') else 1, order=len(pool.matches),
                  glory_fight_id=slot_id, card_label=slot['label'] or None, data_fetched=True, late=True)
    for side, src in (('a', ma), ('b', mb)):
        w = src.result
        for field in ('image', 'record', 'nationality', 'flag'):
            setattr(match, f'fighter_{side}_{field}', getattr(src, f'fighter_{w}_{field}'))
        setattr(match, f'fighter_{side}_id', getattr(src, f'fighter_{w}_id'))
    db.session.add(match)
    db.session.flush()
    _order_by_card(pool, event)
    db.session.commit()
    notify_pool(pool, f'New fight: {match.participant_a} vs {match.participant_b}',
                f"{slot['type_label']}. Pick now, picks close at the walkout.", anchor=f'#fight-{match.id}')
    flash(f'Added: {match.participant_a} vs {match.participant_b}. Picks are open until the walkout.', 'success')
    return redirect(url_for('pool_view', pool_id=pool_id) + f'#fight-{match.id}')


@app.route('/pool/<pool_id>/import', methods=['GET', 'POST'])
def import_card(pool_id):
    pool = get_pool_or_404(pool_id)
    denied = _manager_required(pool)
    if denied:
        return denied

    try:
        event_id = int(request.values.get('event') or pool.glory_event_id or 0)
    except ValueError:
        event_id = 0
    if not event_id:
        return render_template('import.html', pool=pool, event=None, fights=[],
                               events=glory_events.list_events())

    event = glory_events.fetch_event(event_id, ttl=600 if pool.status == 'open' else 30)
    if not event:
        flash('Could not load that card from Glory right now. Try again in a minute.', 'error')
        return redirect(url_for('pool_view', pool_id=pool_id) + '#tab-pool')

    already = {m.glory_fight_id for m in pool.matches if m.glory_fight_id}
    posting = request.method == 'POST'
    if pool.status == 'finished':
        flash('This pool is finished.', 'error')
        return redirect(url_for('pool_view', pool_id=pool_id))
    try:
        fighters = glory_fighters_for(
            [gid for f in event['fights'] if not f['tbd'] for gid in (f['a_id'], f['b_id'])],
            refresh=posting)
    except Exception:
        db.session.rollback()
        logger.exception('Could not resolve fighters for event %s', event_id)
        fighters = {}

    fights = []
    for f in event['fights']:
        fa, fb = fighters.get(f['a_id']), fighters.get(f['b_id'])
        fights.append(dict(f, fighter_a=fa, fighter_b=fb,
                           name_a=(fa.name if fa else f['a_name']) or 'TBD',
                           name_b=(fb.name if fb else f['b_name']) or 'TBD',
                           imported=f['glory_fight_id'] in already,
                           default_multiplier=2 if f['is_title'] else 1))

    if not posting:
        db.session.commit()  # keep newly discovered fighters
        return render_template('import.html', pool=pool, event=event, fights=fights, events=[])

    added = 0
    order = max((m.order or 0 for m in pool.matches), default=-1) + 1
    for f in fights:
        fid = f['glory_fight_id']
        if f['tbd'] or f['imported'] or not fid or not request.form.get(f'use_{fid}'):
            continue
        try:
            multiplier = min(10, max(1, int(request.form.get(f'mult_{fid}') or 1)))
        except ValueError:
            multiplier = 1
        match = Match(pool_id=pool.id, participant_a=f['name_a'], participant_b=f['name_b'],
                      multiplier=multiplier, order=order, glory_fight_id=fid,
                      card_label=f['label'] or None, data_fetched=True,
                      late=(pool.status == 'locked'))
        for side, fighter in (('a', f['fighter_a']), ('b', f['fighter_b'])):
            if fighter:
                populate_match_from_fighter(match, side, fighter)
                setattr(match, f'fighter_{side}_id', fighter.id)
        match.odds_a = parse_odds(request.form.get(f'odds_a_{fid}'))
        match.odds_b = parse_odds(request.form.get(f'odds_b_{fid}'))
        if match.odds_a or match.odds_b:
            match.odds_source = 'Manual'
            match.odds_fetched_at = datetime.utcnow()
        db.session.add(match)
        order += 1
        added += 1

    _link_pool_to_event(pool, event)
    db.session.flush()
    _order_by_card(pool, event)
    db.session.commit()
    if added and pool.status == 'locked':
        notify_pool(pool, f'{added} new fight{"s" if added != 1 else ""} to pick',
                    'Fighters are known. Pick now, picks close at the walkout.')
    if added:
        flash(f'{added} fight{"s" if added != 1 else ""} added from {event["title"]}.', 'success')
    else:
        flash('No fights were selected.', 'error')
    return redirect(url_for('pool_view', pool_id=pool_id))


@app.route('/pool/<pool_id>/suggestions.json')
def result_suggestions(pool_id):
    """Results spotted at Glory / Wikipedia for fights that have no result yet.
    Nothing is saved here: someone in the pool confirms each one with a tap."""
    pool = get_pool_or_404(pool_id)
    out = {}
    if pool.status == 'locked' and pool.glory_event_id and \
            (current_participant(pool_id) or session.get(f'creator_{pool_id}')):
        open_matches = [{'id': m.id, 'glory_fight_id': m.glory_fight_id,
                         'a': m.participant_a, 'b': m.participant_b}
                        for m in pool.matches if not m.result]
        if open_matches:
            try:
                out = glory_events.suggest_results(pool.glory_event_id, open_matches)
            except Exception:
                logger.exception('Result suggestions failed for pool %s', pool_id)
    resp = jsonify({'suggestions': {str(k): v for k, v in out.items()}})
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@app.route('/pool/<pool_id>/csv-template')
def csv_template(pool_id):
    """Download an example CSV template."""
    pool = get_pool_or_404(pool_id)

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        'fighter_a', 'fighter_b', 'multiplier',
        'odds_a', 'odds_b',
        'fighter_a_record', 'fighter_a_nationality',
        'fighter_b_record', 'fighter_b_nationality',
    ])
    # Example row
    writer.writerow([
        'Rico Verhoeven', 'Jamal Ben Saddik', '2',
        '1.45', '2.90',
        '77-10-0', 'Netherlands',
        '38-11-0', 'Morocco',
    ])

    from flask import Response
    return Response(
        output.getvalue(),
        mimetype='text/csv',
        headers={'Content-Disposition': 'attachment; filename=matches_template.csv'}
    )


# ---------------------------------------------------------------------------
# Routes — Pool Status Changes
# ---------------------------------------------------------------------------

def _manager_required(pool):
    """Return a redirect response if the visitor may not manage this pool, else None."""
    if is_pool_manager(pool, current_participant(pool.id)):
        return None
    flash(f'Only {pool_manager_name(pool)} can do that.', 'error')
    return redirect(url_for('pool_view', pool_id=pool.id) + '#tab-pool')


@app.route('/pool/<pool_id>/lock', methods=['POST'])
def lock_pool(pool_id):
    pool = get_pool_or_404(pool_id)
    denied = _manager_required(pool)
    if denied:
        return denied
    pool.status = 'locked'
    db.session.commit()
    me = current_participant(pool_id)
    notify_pool(pool, f'{pool.name}: picks are locked', 'Fight night is on. Picks unlock fight by fight.',
                skip_participant_id=me.id if me else None)
    flash('Pool locked. Picks unlock fight by fight.', 'success')
    return redirect(url_for('pool_view', pool_id=pool_id))


@app.route('/pool/<pool_id>/reopen', methods=['POST'])
def reopen_pool(pool_id):
    pool = get_pool_or_404(pool_id)
    denied = _manager_required(pool)
    if denied:
        return denied
    # finished -> locked (fix a result); locked -> open (change picks)
    pool.status = 'locked' if pool.status == 'finished' else 'open'
    if pool.status == 'open':
        planned = _parse_utc(pool.lock_at or pool.event_starts_at)
        if planned and planned <= datetime.utcnow():
            pool.auto_lock = 0   # the planned time has passed: stay open until locked by hand
    db.session.commit()
    if pool.status == 'open':
        me = current_participant(pool_id)
        notify_pool(pool, f'{pool.name}: picks are open again',
                    'You can change your picks for fights that have not walked out yet.',
                    skip_participant_id=me.id if me else None)
        flash('Pool reopened. Picks can be changed again.', 'success')
    else:
        flash('Pool reopened for results.', 'success')
    return redirect(url_for('pool_view', pool_id=pool_id))


@app.route('/pool/<pool_id>/finish', methods=['POST'])
def finish_pool(pool_id):
    pool = get_pool_or_404(pool_id)
    denied = _manager_required(pool)
    if denied:
        return denied
    if not pool.all_results_entered:
        flash('Enter results for all matches before finishing.', 'error')
        return redirect(url_for('pool_view', pool_id=pool_id))
    pool.status = 'finished'
    db.session.commit()
    rows, _, _ = build_standings(pool)
    champs = [r['name'] for r in rows if r['rank'] == 1 and not r['is_bookies']] or \
             [r['name'] for r in rows if not r['is_bookies']][:1]
    me = current_participant(pool_id)
    notify_pool(pool, f'{pool.name}: final standings', f"{' & '.join(champs)} wins the pool. Your Wrapped is ready.",
                skip_participant_id=me.id if me else None)
    flash('Pool finished! Final standings are in.', 'success')
    return redirect(url_for('pool_view', pool_id=pool_id))


# ---------------------------------------------------------------------------
# Routes — Walkout (unlock picks) and Results: anyone in the pool
# ---------------------------------------------------------------------------

def can_enter_results(pool, me):
    """Walkouts and results: anyone in the pool, or only the creator (and admins) when the pool says so."""
    if pool.results_by == 'manager':
        return is_pool_manager(pool, me)
    return bool(me or session.get(f'creator_{pool.id}') or is_admin())


def _result_guard(pool):
    """Results and walkouts are for people in the pool, once picks are locked."""
    me = current_participant(pool.id)
    if not (me or session.get(f'creator_{pool.id}') or is_admin()):
        flash('Sign in to the pool to do that.', 'error')
        return redirect(url_for('signin', pool_id=pool.id))
    if not can_enter_results(pool, me):
        flash(f'Only {pool_manager_name(pool)} enters the results in this pool.', 'error')
        return redirect(url_for('pool_view', pool_id=pool.id))
    if pool.status == 'open':
        flash('Lock the pool first.', 'error')
        return redirect(url_for('pool_view', pool_id=pool.id))
    return None


@app.route('/pool/<pool_id>/reveal/<int:match_id>', methods=['POST'])
def reveal_match(pool_id, match_id):
    pool = get_pool_or_404(pool_id)
    match = db.session.get(Match, match_id)
    if not match or match.pool_id != pool_id:
        abort(404)
    denied = _result_guard(pool)
    if denied:
        return denied
    was_revealed = match.revealed
    match.revealed = True
    db.session.commit()
    if not was_revealed and not match.result:
        me = current_participant(pool_id)
        notify_pool(pool, f'Walkout: {match.participant_a} vs {match.participant_b}',
                    'Picks are unlocked. See who has who.',
                    skip_participant_id=me.id if me else None, anchor=f'#fight-{match.id}',
                    per_participant=lambda p: still_to_pick(pool, p))
    return redirect(url_for('pool_view', pool_id=pool_id) + f'#fight-{match.id}')


@app.route('/pool/<pool_id>/reveal/<int:match_id>/undo', methods=['POST'])
def unreveal_match(pool_id, match_id):
    """Walkout tapped by mistake: seal the picks of this fight again (only while it has no result)."""
    pool = get_pool_or_404(pool_id)
    match = db.session.get(Match, match_id)
    if not match or match.pool_id != pool_id:
        abort(404)
    denied = _result_guard(pool)
    if denied:
        return denied
    if match.result:
        flash('This fight has a result. Clear the result first.', 'error')
    elif match.revealed:
        match.revealed = False
        db.session.commit()
        flash('Picks sealed again.', 'success')
    return redirect(url_for('pool_view', pool_id=pool_id) + f'#fight-{match.id}')


@app.route('/pool/<pool_id>/result/<int:match_id>', methods=['POST'])
def enter_result(pool_id, match_id):
    pool = get_pool_or_404(pool_id)
    match = db.session.get(Match, match_id)
    if not match or match.pool_id != pool_id:
        abort(404)
    denied = _result_guard(pool)
    if denied:
        return denied

    result = request.form.get('result')
    if result in ('a', 'b', 'draw'):
        before = (match.result, match.result_method, match.result_round)
        match.result = result
        match.revealed = True
        method = request.form.get('method')
        match.result_method = method if (result != 'draw' and method in METHOD_LABELS) else None
        try:
            rnd = int(request.form.get('round') or 0)
        except ValueError:
            rnd = 0
        match.result_round = rnd if (match.result_method == 'ko' and 1 <= rnd <= match.rounds) else None
        db.session.commit()
        if before != (match.result, match.result_method, match.result_round):
            _notify_result(pool, match)
    else:
        flash('Invalid result.', 'error')

    return redirect(url_for('pool_view', pool_id=pool_id) + f'#fight-{match.id}')


def _notify_result(pool, match):
    if match.result == 'draw':
        title = f'Draw: {match.participant_a} vs {match.participant_b}'
    else:
        winner = match.participant_a if match.result == 'a' else match.participant_b
        title = f'{winner} wins' + (f' · {match.result_text}' if match.result_text else '')
    rows, _, _ = build_standings(pool)
    rank = {r['key']: r['rank'] for r in rows}
    preds = {p.participant_id: p for p in match.predictions}

    def personal(participant):
        pred = preds.get(participant.id)
        pts = pred.points() if pred else 0
        gain = f'+{pts:.1f} for you.' if pts > 0 else 'No points for you.'
        return f"{gain} You are {_ordinal(rank.get(f'p{participant.id}', 0))}. {still_to_pick(pool, participant)}".strip()

    me = current_participant(pool.id)
    notify_pool(pool, title, '', skip_participant_id=me.id if me else None,
                anchor=f'#fight-{match.id}', per_participant=personal)


@app.route('/pool/<pool_id>/result/<int:match_id>/clear', methods=['POST'])
def clear_result(pool_id, match_id):
    pool = get_pool_or_404(pool_id)
    match = db.session.get(Match, match_id)
    if not match or match.pool_id != pool_id:
        abort(404)
    denied = _result_guard(pool)
    if denied:
        return denied
    match.result = None
    match.result_method = None
    match.result_round = None
    if pool.status == 'finished':
        pool.status = 'locked'
    db.session.commit()
    flash('Result cleared.', 'success')
    return redirect(url_for('pool_view', pool_id=pool_id) + f'#fight-{match.id}')


# ---------------------------------------------------------------------------
# Routes — Pool Delete
# ---------------------------------------------------------------------------

@app.route('/pool/<pool_id>/delete', methods=['POST'])
def delete_pool(pool_id):
    pool = get_pool_or_404(pool_id)
    denied = _manager_required(pool)
    if denied:
        return denied
    db.session.delete(pool)
    db.session.commit()
    flash('Pool deleted.', 'success')
    return redirect(url_for('home'))


# ---------------------------------------------------------------------------
# Routes — Edit Pool Info
# ---------------------------------------------------------------------------

@app.route('/pool/<pool_id>/edit', methods=['POST'])
def edit_pool(pool_id):
    pool = get_pool_or_404(pool_id)
    if request.is_json:
        data = request.get_json(silent=True) or {}
        if 'name' in data:
            name = str(data.get('name') or '').strip()[:200]
            if not name:
                return jsonify({'ok': False, 'error': 'The pool needs a name.'}), 400
            pool.name = name
        if 'description' in data:
            pool.description = str(data.get('description') or '').strip()[:500]
        if 'results_by' in data:
            pool.results_by = 'manager' if data.get('results_by') == 'manager' else None
        if ('bonuses' in data or 'boost' in data) and pool.status != 'open':
            return jsonify({'ok': False, 'error': 'The scoring is fixed once the pool is locked.'}), 409
        if 'bonuses' in data:
            on = bool(data.get('bonuses'))
            pool.bonus_dec, pool.bonus_ko, pool.bonus_round = NEW_POOL_BONUS if on else (0, 0, 0)
            pool.bonus_pct = 1
            if not on:
                for m in pool.matches:
                    for pr in m.predictions:
                        pr.pick_method, pr.pick_round = None, None
        if 'boost' in data:
            pool.boost_on = 1 if data.get('boost') else 0
            if not pool.boost_on:
                for m in pool.matches:
                    for pr in m.predictions:
                        pr.boost = False
        db.session.commit()
        return jsonify({'ok': True, 'name': pool.name, 'description': pool.description or '',
                        'results_by': pool.results_by or 'all', 'bonuses': pool.bonuses_on, 'boost': pool.boost_enabled})
    name = request.form.get('name', '').strip()
    description = request.form.get('description', '').strip()
    if name:
        pool.name = name
    pool.description = description
    db.session.commit()
    flash('Pool updated.', 'success')
    return redirect(url_for('pool_view', pool_id=pool_id) + '#tab-pool')


@app.route('/pool/<pool_id>/autolock', methods=['POST'])
def set_auto_lock(pool_id):
    """Manage tab: switch the automatic lock on or off, or move its time (JSON, saves as you change it)."""
    pool = get_pool_or_404(pool_id)
    data = request.get_json(silent=True) or {}
    if 'at' in data:
        t = _parse_utc(data.get('at'))
        if not t:
            return jsonify({'ok': False, 'error': 'Pick a date and time.'}), 400
        pool.lock_at = t.strftime('%Y-%m-%dT%H:%M:%SZ')
    if 'on' in data:
        if data.get('on') and not (pool.lock_at or pool.event_starts_at):
            return jsonify({'ok': False, 'error': 'Set a time first.'}), 400
        pool.auto_lock = 1 if data.get('on') else 0
    db.session.commit()
    if pool.status == 'open' and pool.lock_time and pool.lock_time <= datetime.utcnow():
        pool.auto_lock = 0
        db.session.commit()
        return jsonify({'ok': False, 'error': 'That time has passed. Pick a later time, or lock now.'}), 400
    return jsonify({'ok': True, 'on': pool.lock_time is not None, 'at': pool.planned_lock_iso})


# ---------------------------------------------------------------------------
# Routes — Global Settings (Fighter Database)
# ---------------------------------------------------------------------------

@app.route('/settings')
@admin_required
def global_settings():
    fighter_count = Fighter.query.count()
    search_query = request.args.get('q', '').strip()
    page = request.args.get('page', 1, type=int)
    per_page = 25

    query = Fighter.query
    if search_query:
        like = f'%{search_query}%'
        query = query.filter(
            db.or_(
                Fighter.first_name.ilike(like),
                Fighter.last_name.ilike(like),
                Fighter.name.ilike(like),
            )
        )
    query = query.order_by(Fighter.last_name.asc(), Fighter.first_name.asc())
    total = query.count()
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(1, min(page, total_pages))
    fighters = query.offset((page - 1) * per_page).limit(per_page).all()

    return render_template('fighters_settings.html',
                           fighter_count=fighter_count,
                           fighters=fighters,
                           page=page,
                           total_pages=total_pages,
                           search_query=search_query)


def _fighter_editor_required():
    """Adding or editing a fighter: admins, or anyone who is in a pool on this device."""
    if is_admin() or _signed_in_somewhere():
        return None
    return redirect(url_for('admin_login', next=url_for('global_settings')))


@app.route('/settings/fighter/new')
def fighter_new():
    denied = _fighter_editor_required()
    if denied:
        return denied
    return render_template('fighter_edit.html', fighter=None,
                           return_pool=request.args.get('return_pool', ''),
                           return_field=request.args.get('return_field', ''),
                           prefill_name=request.args.get('prefill_name', ''))


@app.route('/settings/fighter/<int:fighter_id>')
def fighter_edit(fighter_id):
    denied = _fighter_editor_required()
    if denied:
        return denied
    fighter = db.session.get(Fighter, fighter_id)
    if not fighter:
        abort(404)
    return render_template('fighter_edit.html', fighter=fighter,
                           return_pool='', return_field='', prefill_name='')


@app.route('/settings/fighter/save', methods=['POST'])
def fighter_save():
    denied = _fighter_editor_required()
    if denied:
        return denied
    fighter_id = request.form.get('fighter_id', '').strip()

    if fighter_id:
        fighter = db.session.get(Fighter, int(fighter_id))
        if not fighter:
            abort(404)
    else:
        fighter = Fighter()
        db.session.add(fighter)

    fighter.first_name = request.form.get('first_name', '').strip() or None
    fighter.last_name = request.form.get('last_name', '').strip() or None
    fighter.name = request.form.get('name', '').strip() or f"{fighter.first_name or ''} {fighter.last_name or ''}".strip()
    fighter.nickname = request.form.get('nickname', '').strip() or None
    fighter.nationality = request.form.get('nationality', '').strip() or None
    fighter.nationality_code = request.form.get('nationality_code', '').strip() or None

    for int_field in ('wins', 'losses', 'draws', 'kos'):
        val = request.form.get(int_field, '').strip()
        try:
            setattr(fighter, int_field, int(val) if val else 0)
        except ValueError:
            setattr(fighter, int_field, 0)

    fighter.weight_class = request.form.get('weight_class', '').strip() or None

    for float_field in ('height', 'weight'):
        val = request.form.get(float_field, '').strip().replace(',', '.')
        try:
            setattr(fighter, float_field, float(val) if val else None)
        except ValueError:
            setattr(fighter, float_field, None)

    fighter.image_url = request.form.get('image_url', '').strip() or None
    fighter.ranking = request.form.get('ranking', '').strip() or None
    fighter.retired = request.form.get('retired') == 'on'

    # Generate slug for new fighters
    if not fighter.slug:
        base_slug = fighter.name.lower().replace(' ', '-')
        base_slug = ''.join(c for c in base_slug if c.isalnum() or c == '-')
        slug = base_slug
        counter = 2
        with db.session.no_autoflush:
            while Fighter.query.filter_by(slug=slug).first():
                slug = f'{base_slug}-{counter}'
                counter += 1
        fighter.slug = slug

    db.session.commit()

    # Return-to-pool flow: redirect back to pool with prefill
    return_pool = request.form.get('return_pool', '').strip()
    return_field = request.form.get('return_field', '').strip()
    if return_pool:
        param = 'prefill_a_id' if return_field == 'a' else 'prefill_b_id'
        flash(f'Fighter "{fighter.name}" saved.', 'success')
        return redirect(url_for('pool_view', pool_id=return_pool, **{param: fighter.id}) + '#tab-pool')

    flash(f'Fighter "{fighter.name}" saved.', 'success')
    return redirect(url_for('global_settings') if is_admin() else url_for('home'))


@app.route('/api/fighters/search')
def api_fighters_search():
    q = request.args.get('q', '').strip()
    if len(q) < 2:
        return jsonify([])
    like = f'%{q}%'
    fighters = Fighter.query.filter(
        db.or_(
            Fighter.name.ilike(like),
            Fighter.first_name.ilike(like),
            Fighter.last_name.ilike(like),
        )
    ).order_by(Fighter.name.asc()).limit(10).all()
    return jsonify([{
        'id': f.id,
        'name': f.name,
        'flag': f.nationality_code or '',
        'record': f"{f.wins}-{f.losses}-{f.draws}" if f.wins is not None else '',
        'image_url': f.image_url or '',
    } for f in fighters])


@app.route('/api/fighters/<int:fighter_id>')
def api_fighter_get(fighter_id):
    fighter = db.session.get(Fighter, fighter_id)
    if not fighter:
        return jsonify({'error': 'Not found'}), 404
    return jsonify({
        'id': fighter.id,
        'name': fighter.name,
        'flag': fighter.nationality_code or '',
        'record': f"{fighter.wins}-{fighter.losses}-{fighter.draws}" if fighter.wins is not None else '',
        'image_url': fighter.image_url or '',
    })


@app.route('/settings/fighter/<int:fighter_id>/delete', methods=['POST'])
@admin_required
def fighter_delete(fighter_id):
    fighter = db.session.get(Fighter, fighter_id)
    if not fighter:
        abort(404)
    name = fighter.name
    db.session.delete(fighter)
    db.session.commit()
    flash(f'Fighter "{name}" deleted.', 'success')
    return redirect(url_for('global_settings'))


# ---------------------------------------------------------------------------
# Routes — Admin area (/admin): sign-in, pools, people, admins
# ---------------------------------------------------------------------------
# New admin pages: decorate the route with @admin_required, extend
# templates/admin_base.html and append (endpoint, label) to ADMIN_SECTIONS.

# One-time setup code (only its SHA-256 is stored here). It lets the owner create the
# first admin at /admin/setup and stops working as soon as an admin exists.
ADMIN_SETUP_HASH = '7cce46932ff210f62a968d6fbb696bdd46665c488b171cdd4ab3fb6c9e1e9f5c'
MIN_PASSWORD = 10


@app.context_processor
def _admin_context():
    return {'is_admin': is_admin, 'current_admin': current_admin, 'admin_sections': ADMIN_SECTIONS}


def _setup_code_ok(code):
    import hashlib
    import hmac
    code = (code or '').strip()
    if not code:
        return False
    env_code = os.environ.get('ADMIN_SETUP_CODE', '')
    if env_code and hmac.compare_digest(code, env_code):
        return True
    return hmac.compare_digest(hashlib.sha256(code.encode()).hexdigest(), ADMIN_SETUP_HASH)


def _sign_in_admin(user):
    session['admin_id'] = user.id
    session['admin_at'] = int(_time.time())
    session['admin_key'] = _admin_key(user)
    g.admin = user


def _password_problem(username, password, again):
    if not username or len(username) > 60:
        return 'Choose a user name.'
    if len(password) < MIN_PASSWORD:
        return f'Use a password of at least {MIN_PASSWORD} characters.'
    if password != again:
        return 'The two passwords are not the same.'
    return None


def _safe_next(target):
    """Only follow a 'next' link that stays on this site."""
    if target and target.startswith('/') and not target.startswith('//') and '\\' not in target:
        return target
    return url_for('admin_home')


@app.route('/admin/setup', methods=['GET', 'POST'])
def admin_setup():
    """Create the first admin. Needs the setup code and only works while there is no admin."""
    code = request.values.get('code', '')
    if AdminUser.query.count() or not _setup_code_ok(code):
        abort(404)
    if request.method == 'POST':
        username = request.form.get('username', '').strip().lower()
        password = request.form.get('password', '')
        problem = _password_problem(username, password, request.form.get('password2', ''))
        if problem:
            flash(problem, 'error')
        else:
            user = AdminUser(username=username, password_hash=generate_password_hash(password),
                             role='admin', last_login_at=datetime.utcnow())
            db.session.add(user)
            db.session.commit()
            _sign_in_admin(user)
            flash('Admin account created. You are signed in.', 'success')
            return redirect(url_for('admin_home'))
    return render_template('admin_login.html', setup=True, code=code)


@app.route('/admin/login', methods=['GET', 'POST'])
def admin_login():
    nxt = _safe_next(request.values.get('next', ''))
    if is_admin():
        return redirect(nxt)
    if request.method == 'POST':
        username = request.form.get('username', '').strip().lower()
        password = request.form.get('password', '')
        user = AdminUser.query.filter_by(username=username).first()
        wait = locked_minutes(user) if user else 0
        if wait:
            flash(f'Too many wrong passwords. Try again in {wait} minute{"s" if wait != 1 else ""}.', 'error')
        elif user and check_password_hash(user.password_hash, password):
            user.failed_pins = 0
            user.locked_until = None
            user.last_login_at = datetime.utcnow()
            db.session.commit()
            _sign_in_admin(user)
            return redirect(nxt)
        else:
            if user:
                note_wrong_try(user)
            else:
                # Spend the same time as a real check, so user names cannot be guessed by timing.
                check_password_hash(_DUMMY_HASH, password)
            flash('User name or password incorrect.', 'error')
    return render_template('admin_login.html', setup=False, next=nxt)


_DUMMY_HASH = generate_password_hash('not a real password')


@app.route('/admin/logout', methods=['POST'])
def admin_logout():
    for k in ('admin_id', 'admin_at', 'admin_key'):
        session.pop(k, None)
    flash('Signed out of admin.', 'success')
    return redirect(url_for('home'))


@app.route('/admin')
@admin_required
def admin_home():
    from sqlalchemy import func
    pools = Pool.query.order_by(Pool.created_at.desc()).all()
    people = dict(db.session.query(Participant.pool_id, func.count(Participant.id))
                  .group_by(Participant.pool_id).all())
    fights = dict(db.session.query(Match.pool_id, func.count(Match.id))
                  .group_by(Match.pool_id).all())
    return render_template('admin_home.html', pools=pools, people=people, fights=fights,
                           fighter_count=Fighter.query.count())


@app.route('/admin/pools/<pool_id>')
@admin_required
def admin_pool(pool_id):
    pool = get_pool_or_404(pool_id)
    return render_template('admin_pool.html', pool=pool, locked_minutes=locked_minutes)


def _admin_participant(pool_id, participant_id):
    person = db.session.get(Participant, participant_id)
    if not person or person.pool_id != pool_id:
        abort(404)
    return person


@app.route('/admin/pools/<pool_id>/people/<int:participant_id>/pin', methods=['POST'])
@admin_required
def admin_reset_pin(pool_id, participant_id):
    person = _admin_participant(pool_id, participant_id)
    pin = request.form.get('pin', '').strip()
    if len(pin) != 4 or not pin.isdigit():
        flash('PIN must be exactly 4 digits.', 'error')
    else:
        person.pin_hash = generate_password_hash(pin)
        person.failed_pins = 0
        person.locked_until = None
        db.session.commit()
        flash(f'New PIN set for {person.display_name}.', 'success')
    return redirect(url_for('admin_pool', pool_id=pool_id))


@app.route('/admin/pools/<pool_id>/people/<int:participant_id>/unlock', methods=['POST'])
@admin_required
def admin_unlock(pool_id, participant_id):
    person = _admin_participant(pool_id, participant_id)
    note_good_try(person)
    flash(f'{person.display_name} can sign in again.', 'success')
    return redirect(url_for('admin_pool', pool_id=pool_id))


@app.route('/admin/pools/<pool_id>/people/<int:participant_id>/picks', methods=['GET', 'POST'])
@admin_required
def admin_picks(pool_id, participant_id):
    """See and change one player's picks, also after the pool is locked."""
    pool = get_pool_or_404(pool_id)
    person = next((p for p in pool.participants if p.id == participant_id), None)
    if not person:
        abort(404)
    mine = {p.match_id: p for p in person.predictions}
    if request.method == 'POST':
        boost_id = request.form.get('boost', '')
        for m in pool.matches:
            pick = request.form.get(f'pick_{m.id}', '')
            pred = mine.get(m.id)
            if pick not in ('a', 'b'):
                if pred:
                    db.session.delete(pred)
                continue
            if not pred:
                pred = Prediction(participant=person, match=m, pick=pick)
                db.session.add(pred)
            pred.pick = pick
            method = request.form.get(f'method_{m.id}', '')
            pred.pick_method = method if method in METHOD_LABELS else None
            rnd = request.form.get(f'round_{m.id}', type=int)
            pred.pick_round = rnd if (rnd and 1 <= rnd <= m.rounds and pred.pick_method == 'ko') else None
            pred.boost = boost_id == str(m.id)
        db.session.flush()
        if person.submitted_at:
            db.session.refresh(person)
            person.submitted_sig = person.picks_sig()
        db.session.commit()
        _state_cache.pop(pool_id, None)
        logger.warning('Admin %s changed the picks of %s in pool %s',
                       current_admin().username, person.display_name, pool_id)
        flash(f"Picks of {person.display_name} saved.", 'success')
        return redirect(url_for('admin_picks', pool_id=pool_id, participant_id=participant_id))
    return render_template('admin_picks.html', pool=pool, person=person, mine=mine,
                           methods=METHOD_LABELS)


@app.route('/admin/pools/<pool_id>/people/<int:participant_id>/delete', methods=['POST'])
@admin_required
def admin_delete_participant(pool_id, participant_id):
    person = _admin_participant(pool_id, participant_id)
    pool = db.session.get(Pool, pool_id)
    name = person.display_name
    if pool and pool.creator_participant_id == person.id:
        pool.creator_participant_id = 0
    db.session.delete(person)
    db.session.commit()
    flash(f'{name} and their picks are removed.', 'success')
    return redirect(url_for('admin_pool', pool_id=pool_id))


@app.route('/admin/pools/<pool_id>/delete', methods=['POST'])
@admin_required
def admin_delete_pool(pool_id):
    pool = get_pool_or_404(pool_id)
    name = pool.name
    db.session.delete(pool)
    db.session.commit()
    flash(f'Pool "{name}" deleted.', 'success')
    return redirect(url_for('admin_home'))


@app.route('/admin/users')
@admin_required
def admin_users():
    return render_template('admin_users.html', users=AdminUser.query.order_by(AdminUser.id).all())


@app.route('/admin/users/add', methods=['POST'])
@admin_required
def admin_user_add():
    username = request.form.get('username', '').strip().lower()
    password = request.form.get('password', '')
    problem = _password_problem(username, password, request.form.get('password2', ''))
    if not problem and AdminUser.query.filter_by(username=username).first():
        problem = 'That user name is taken.'
    if problem:
        flash(problem, 'error')
    else:
        db.session.add(AdminUser(username=username, password_hash=generate_password_hash(password), role='admin'))
        db.session.commit()
        flash(f'Admin "{username}" added.', 'success')
    return redirect(url_for('admin_users'))


@app.route('/admin/users/password', methods=['POST'])
@admin_required
def admin_change_password():
    me = current_admin()
    password = request.form.get('password', '')
    if not check_password_hash(me.password_hash, request.form.get('current', '')):
        flash('Your current password is not right.', 'error')
    else:
        problem = _password_problem(me.username, password, request.form.get('password2', ''))
        if problem:
            flash(problem, 'error')
        else:
            me.password_hash = generate_password_hash(password)
            db.session.commit()
            _sign_in_admin(me)  # other devices are signed out, this one stays in
            flash('Password changed. Other devices are signed out.', 'success')
    return redirect(url_for('admin_users'))


@app.route('/admin/users/<int:user_id>/delete', methods=['POST'])
@admin_required
def admin_user_delete(user_id):
    user = db.session.get(AdminUser, user_id)
    if not user:
        abort(404)
    if user.id == current_admin().id:
        flash('You cannot remove yourself.', 'error')
    else:
        db.session.delete(user)
        db.session.commit()
        flash(f'Admin "{user.username}" removed.', 'success')
    return redirect(url_for('admin_users'))


# ---------------------------------------------------------------------------
# Routes — Installable web app (Add to Home Screen)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Fighter photos — small copies
# ---------------------------------------------------------------------------

THUMB_HOSTS = {'glory.pinkyellow.network'}
THUMB_SIZE = (560, 840)
THUMB_MAX_BYTES = 12 * 1024 * 1024
_thumbs_warming = set()


def _thumb_key(url):
    import hashlib
    return hashlib.sha1(url.encode('utf-8')).hexdigest()


def _thumbable(url):
    from urllib.parse import urlparse
    try:
        parts = urlparse(url or '')
    except ValueError:
        return False
    return parts.scheme == 'https' and parts.hostname in THUMB_HOSTS and not parts.port


@app.template_filter('thumb')
def thumb_filter(url):
    """Photo URL for a fight card: our small copy when we can make one, else the original."""
    if _thumbable(url):
        return url_for('fighter_thumb', u=url)
    return url


def _make_thumb(url):
    """Download a photo and shrink it. Returns WebP bytes, or None when anything goes wrong."""
    import io
    import urllib.request
    try:
        from PIL import Image
        req = urllib.request.Request(url, headers={'User-Agent': 'prediction-pool/1.0'})
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read(THUMB_MAX_BYTES + 1)
        if len(raw) > THUMB_MAX_BYTES:
            return None
        img = Image.open(io.BytesIO(raw))
        img = img.convert('RGBA' if img.mode in ('RGBA', 'LA', 'P') else 'RGB')
        img.thumbnail(THUMB_SIZE)
        out = io.BytesIO()
        img.save(out, 'WEBP', quality=78, method=4)
        return out.getvalue()
    except Exception as exc:
        app.logger.warning('Could not shrink photo %s: %s', url, exc)
        return None


def _store_thumb(url):
    """Make and save the small copy if it is not there yet. Returns its bytes or None."""
    key = _thumb_key(url)
    row = db.session.get(FighterThumb, key)
    if row:
        return row.data
    data = _make_thumb(url)
    if not data:
        return None
    try:
        db.session.add(FighterThumb(key=key, url=url, data=data))
        db.session.commit()
    except Exception:
        db.session.rollback()   # another request saved it first
    return data


def warm_thumbs(pool):
    """Prepare the small photos of a pool in the background, so the first phone does not wait."""
    urls = {u for m in pool.matches for u in (m.fighter_a_image, m.fighter_b_image) if _thumbable(u)}
    urls -= _thumbs_warming
    if not urls:
        return
    have = {k for (k,) in db.session.query(FighterThumb.key).filter(
        FighterThumb.key.in_([_thumb_key(u) for u in urls])).all()}
    todo = [u for u in urls if _thumb_key(u) not in have]
    _thumbs_warming.update(urls)
    if not todo:
        return

    def work():
        with app.app_context():
            for u in todo:
                try:
                    _store_thumb(u)
                except Exception:
                    db.session.rollback()
            db.session.remove()
    import threading
    threading.Thread(target=work, daemon=True).start()


@app.route('/thumb')
def fighter_thumb():
    url = request.args.get('u', '')
    if not _thumbable(url):
        abort(404)
    data = _store_thumb(url)
    if not data:
        return redirect(url)   # fall back to the original photo
    resp = Response(data, mimetype='image/webp')
    resp.headers['Cache-Control'] = 'public, max-age=2592000, immutable'
    return resp


@app.route('/sw.js')
def service_worker():
    from flask import Response
    js = """
self.addEventListener('install', function() { self.skipWaiting(); });
self.addEventListener('activate', function(e) { e.waitUntil(self.clients.claim()); });
self.addEventListener('push', function(e) {
    var d = {};
    try { d = e.data.json(); } catch (err) { d = { title: 'Prediction Pool', body: e.data ? e.data.text() : '' }; }
    e.waitUntil(self.registration.showNotification(d.title || 'Prediction Pool', {
        body: d.body || '', icon: '/static/icon-192.png?v=2', badge: '/static/icon-192.png?v=2',
        tag: d.tag, renotify: true, data: { url: d.url || '/' }
    }));
});
self.addEventListener('notificationclick', function(e) {
    e.notification.close();
    var url = (e.notification.data && e.notification.data.url) || '/';
    e.waitUntil(self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(function(list) {
        for (var i = 0; i < list.length; i++) {
            if (list[i].url.indexOf(url.split('#')[0]) !== -1 && 'focus' in list[i]) { list[i].navigate(url); return list[i].focus(); }
        }
        return self.clients.openWindow(url);
    }));
});
"""
    resp = Response(js, mimetype='application/javascript')
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


@app.route('/push/key')
def push_key():
    try:
        _, public = _vapid_keys()
    except Exception:
        logger.exception('Push keys unavailable')
        return jsonify({'key': None}), 503
    return jsonify({'key': public})


@app.route('/pool/<pool_id>/push/subscribe', methods=['POST'])
def push_subscribe(pool_id):
    get_pool_or_404(pool_id)
    me = current_participant(pool_id)
    if not me:
        return jsonify({'ok': False}), 403
    data = request.get_json(silent=True) or {}
    keys = data.get('keys') or {}
    endpoint = data.get('endpoint') or ''
    if not endpoint.startswith('https://') or len(endpoint) > 2000 or not keys.get('p256dh') or not keys.get('auth'):
        return jsonify({'ok': False}), 400
    sub = PushSubscription.query.filter_by(participant_id=me.id, endpoint=endpoint).first()
    if not sub:
        sub = PushSubscription(participant_id=me.id, endpoint=endpoint)
        db.session.add(sub)
    sub.p256dh = keys['p256dh'][:200]
    sub.auth = keys['auth'][:100]
    db.session.commit()
    return jsonify({'ok': True})


@app.route('/pool/<pool_id>/push/unsubscribe', methods=['POST'])
def push_unsubscribe(pool_id):
    me = current_participant(pool_id)
    data = request.get_json(silent=True) or {}
    if me and data.get('endpoint'):
        PushSubscription.query.filter_by(participant_id=me.id, endpoint=data['endpoint']).delete()
        db.session.commit()
    return jsonify({'ok': True})


@app.route('/favicon.ico')
def favicon():
    return app.send_static_file('favicon.ico')


@app.route('/manifest.webmanifest')
def manifest():
    resp = jsonify({
        'name': 'Prediction Pool',
        'short_name': 'Pool',
        'description': 'Fight night predictions with friends',
        'start_url': '/',
        'scope': '/',
        'display': 'standalone',
        'background_color': '#07070A',
        'theme_color': '#07070A',
        'icons': [
            {'src': url_for('static', filename='icon-192.png', v=2), 'sizes': '192x192', 'type': 'image/png'},
            {'src': url_for('static', filename='icon-512.png', v=2), 'sizes': '512x512', 'type': 'image/png'},
            {'src': url_for('static', filename='icon-512.png', v=2), 'sizes': '512x512', 'type': 'image/png',
             'purpose': 'maskable'},
        ],
    })
    resp.headers['Content-Type'] = 'application/manifest+json'
    return resp


# ---------------------------------------------------------------------------
# Admin — upload a running order (programme with handwritten start times)
# ---------------------------------------------------------------------------

ADMIN_SECTIONS.append(('admin_schedule', 'Running order'))


class ScheduleUpload(db.Model):
    """One uploaded running order and what was read from it."""
    __tablename__ = 'schedule_upload'
    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    pool_id = db.Column(db.String(12), nullable=False)          # pool the review compares against
    glory_event_id = db.Column(db.Integer, nullable=True)       # changes go to every pool of this event
    tz = db.Column(db.String(60), default=schedule_import.DEFAULT_TZ)
    source = db.Column(db.String(10), default='photo')          # photo | text
    status = db.Column(db.String(12), default='reading')        # reading | ready | failed | applied
    error = db.Column(db.Text, nullable=True)
    parsed = db.Column(db.Text, nullable=True)                  # JSON from schedule_import
    raw_text = db.Column(db.Text, nullable=True)
    summary = db.Column(db.Text, nullable=True)
    applied_at = db.Column(db.DateTime, nullable=True)

    @property
    def programme(self):
        try:
            return json.loads(self.parsed) if self.parsed else None
        except ValueError:
            return None


class ScheduleFile(db.Model):
    __tablename__ = 'schedule_file'
    id = db.Column(db.Integer, primary_key=True)
    upload_id = db.Column(db.Integer, db.ForeignKey('schedule_upload.id'), nullable=False, index=True)
    filename = db.Column(db.String(200))
    media_type = db.Column(db.String(60), nullable=False)
    data = db.Column(db.LargeBinary, nullable=False)


def _schedule_targets():
    """Pools that can take a programme: one entry per Glory event, plus pools without one."""
    pools = Pool.query.filter(Pool.status != 'finished').order_by(Pool.created_at.desc()).all()
    groups, seen = [], {}
    for p in pools:
        key = f'event:{p.glory_event_id}' if p.glory_event_id else f'pool:{p.id}'
        if key in seen:
            seen[key]['pools'].append(p)
            continue
        seen[key] = {'key': key, 'pools': [p], 'starts_at': p.event_starts_at}
        groups.append(seen[key])
    return groups


def _pools_for(upload):
    if upload.glory_event_id:
        return Pool.query.filter(Pool.glory_event_id == upload.glory_event_id,
                                 Pool.status != 'finished').all()
    pool = db.session.get(Pool, upload.pool_id)
    return [pool] if pool and pool.status != 'finished' else []


def _read_upload_in_background(upload_id):
    def work():
        with app.app_context():
            upload = db.session.get(ScheduleUpload, upload_id)
            if not upload:
                return
            pool = db.session.get(Pool, upload.pool_id)
            files = [{'media_type': f.media_type, 'data': f.data}
                     for f in ScheduleFile.query.filter_by(upload_id=upload_id).order_by(ScheduleFile.id)]
            known = [(m.participant_a, m.participant_b) for m in (pool.matches if pool else [])]
            try:
                programme = schedule_import.read_programme(files, known, pool.name if pool else '')
                upload.parsed = json.dumps(programme)
                upload.status = 'ready' if programme['fights'] else 'failed'
                upload.error = None if programme['fights'] else 'No fights found on this programme.'
            except RuntimeError as e:
                upload.status, upload.error = 'failed', str(e)
            except Exception:
                logger.exception('Reading programme %s failed', upload_id)
                upload.status, upload.error = 'failed', 'Something went wrong while reading. Try again.'
            db.session.commit()
    threading.Thread(target=work, daemon=True).start()


def _review_rows(upload, pool):
    programme = upload.programme or {'fights': []}
    matches = [{'id': m.id, 'a': m.participant_a, 'b': m.participant_b, 'starts_at': m.starts_at,
                'has_result': bool(m.result), 'label': m.card_label,
                'picks': len(m.predictions)} for m in pool.matches]
    return schedule_import.plan_changes(programme, matches)


@app.route('/admin/schedule', methods=['GET', 'POST'])
@admin_required
def admin_schedule():
    targets = _schedule_targets()
    if request.method == 'GET':
        uploads = ScheduleUpload.query.order_by(ScheduleUpload.created_at.desc()).limit(10).all()
        names = {p.id: p.name for t in targets for p in t['pools']}
        return render_template('admin_schedule.html', targets=targets, uploads=uploads, pool_names=names,
                               ai=schedule_import.ai_available(), tz=schedule_import.DEFAULT_TZ)

    target = next((t for t in targets if t['key'] == request.form.get('target')), None)
    if not target:
        flash('Pick the event or pool first.', 'error')
        return redirect(url_for('admin_schedule'))
    ref = max(target['pools'], key=lambda p: len(p.matches))
    upload = ScheduleUpload(pool_id=ref.id, glory_event_id=ref.glory_event_id,
                            tz=(request.form.get('tz') or schedule_import.DEFAULT_TZ)[:60])

    text = (request.form.get('text') or '').strip()
    files = [f for f in request.files.getlist('files') if f and f.filename]
    if text:
        upload.source, upload.raw_text = 'text', text[:20000]
        programme = schedule_import.parse_programme_text(text)
        upload.parsed = json.dumps(programme)
        upload.status = 'ready' if programme['fights'] else 'failed'
        if not programme['fights']:
            upload.error = 'No fights found. Write one fight per line: 19:30 Name vs Name'
        db.session.add(upload)
        db.session.commit()
        return redirect(url_for('admin_schedule_review', upload_id=upload.id))

    if not files:
        flash('Add a photo or PDF of the programme, or type it.', 'error')
        return redirect(url_for('admin_schedule'))
    if not schedule_import.ai_available():
        flash('Reading photos needs ANTHROPIC_API_KEY on the server. Type the programme for now.', 'error')
        return redirect(url_for('admin_schedule'))
    stored, total = [], 0
    for f in files[:6]:
        data = f.read()
        mt = (f.mimetype or '').lower()
        if mt == 'image/jpg':
            mt = 'image/jpeg'
        if mt not in schedule_import.MEDIA_TYPES:
            flash(f'{f.filename}: use a photo (JPG, PNG, WebP) or a PDF.', 'error')
            return redirect(url_for('admin_schedule'))
        total += len(data)
        stored.append(ScheduleFile(filename=f.filename[:200], media_type=mt, data=_shrink_photo(data, mt)))
    if total > schedule_import.MAX_UPLOAD_BYTES:
        flash('That is more than 20 MB. Send fewer or smaller files.', 'error')
        return redirect(url_for('admin_schedule'))
    db.session.add(upload)
    db.session.flush()
    for s in stored:
        s.upload_id = upload.id
        db.session.add(s)
    db.session.commit()
    _read_upload_in_background(upload.id)
    return redirect(url_for('admin_schedule_review', upload_id=upload.id))


def _shrink_photo(data, media_type):
    """Phone photos are often 4-8 MB; Claude reads a 2000 px JPEG just as well."""
    if not media_type.startswith('image/') or len(data) < 1_500_000:
        return data
    try:
        from PIL import Image, ImageOps
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
        img.thumbnail((2000, 2000))
        out = io.BytesIO()
        img.convert('RGB').save(out, 'JPEG', quality=88)
        return out.getvalue()
    except Exception:
        return data


@app.route('/admin/schedule/<int:upload_id>')
@admin_required
def admin_schedule_review(upload_id):
    upload = db.session.get(ScheduleUpload, upload_id) or abort(404)
    pool = get_pool_or_404(upload.pool_id)
    rows = _review_rows(upload, pool) if upload.status in ('ready', 'applied') else []
    for r in rows:
        r['old_time'] = schedule_import.utc_to_local_hhmm(r['match']['starts_at'], upload.tz) if r['match'] else ''
    targets = _pools_for(upload)
    files = db.session.query(ScheduleFile.id, ScheduleFile.filename, ScheduleFile.media_type) \
        .filter_by(upload_id=upload.id).all()
    stuck = upload.status == 'reading' and upload.created_at < datetime.utcnow() - timedelta(minutes=3)
    return render_template('admin_schedule_review.html', upload=upload, pool=pool, rows=rows,
                           targets=targets, files=files, stuck=stuck,
                           programme=upload.programme or {})


@app.route('/admin/schedule/<int:upload_id>/file/<int:file_id>')
@admin_required
def admin_schedule_file(upload_id, file_id):
    f = db.session.get(ScheduleFile, file_id)
    if not f or f.upload_id != upload_id:
        abort(404)
    return Response(f.data, mimetype=f.media_type, headers={'Cache-Control': 'private, max-age=3600'})


@app.route('/admin/schedule/<int:upload_id>/retry', methods=['POST'])
@admin_required
def admin_schedule_retry(upload_id):
    upload = db.session.get(ScheduleUpload, upload_id) or abort(404)
    if upload.source == 'photo' and upload.status != 'applied':
        upload.status, upload.error = 'reading', None
        upload.created_at = datetime.utcnow()
        db.session.commit()
        _read_upload_in_background(upload.id)
    return redirect(url_for('admin_schedule_review', upload_id=upload.id))


def _find_fighter(name):
    """Fighter in the local database with this name (loose match), or None."""
    last = glory_events.norm(name).split()
    if not last:
        return None
    candidates = Fighter.query.filter(Fighter.name.ilike(f'%{last[-1]}%')).limit(25).all()
    exact = [f for f in candidates if glory_events.norm(f.name) == glory_events.norm(name)]
    if exact:
        return exact[0]
    loose = [f for f in candidates if glory_events.same_fighter(f.name, name)]
    return loose[0] if len(loose) == 1 else None


def _set_corner(match, side, name):
    """Put a (new) fighter in one corner and forget what belonged to the old one."""
    for field in ('image', 'record', 'nationality', 'flag'):
        setattr(match, f'fighter_{side}_{field}', None)
    setattr(match, f'fighter_{side}_id', None)
    setattr(match, f'participant_{side}', name)
    fighter = _find_fighter(name)
    if fighter:
        populate_match_from_fighter(match, side, fighter)
        setattr(match, f'fighter_{side}_id', fighter.id)


def _reviewed_rows(form):
    """The rows the admin ticked, with their (possibly corrected) names and times."""
    rows = []
    for i in range(int(form.get('row_count') or 0)):
        if not form.get(f'use_{i}'):
            continue
        rows.append({
            'kind': form.get(f'kind_{i}'),
            'pos': int(form[f'pos_{i}']) if (form.get(f'pos_{i}') or '').isdigit() else None,
            'old_a': form.get(f'old_a_{i}') or '', 'old_b': form.get(f'old_b_{i}') or '',
            'a': ' '.join((form.get(f'a_{i}') or '').split())[:200],
            'b': ' '.join((form.get(f'b_{i}') or '').split())[:200],
            'time': schedule_import.normalise_time(form.get(f'time_{i}')),
            'label': (form.get(f'label_{i}') or '').strip()[:120] or None,
        })
    return rows


def _apply_to_pool(pool, rows, tz, reorder):
    """Apply reviewed rows to one pool. Returns counts and the fights added while locked."""
    counts = {'times': 0, 'changed': 0, 'added': 0, 'removed': 0, 'picks_dropped': 0}
    start = _parse_utc(pool.event_starts_at)
    timed = [r for r in rows if r['pos'] is not None]
    timed.sort(key=lambda r: r['pos'])
    utc = dict(zip((id(r) for r in timed), schedule_import.times_to_utc(
        [r['time'] for r in timed], start, tz)))
    placed, added_late = {}, []
    for r in rows:
        match = None
        if r['kind'] in ('keep', 'swap', 'cancel', 'missing'):
            match = schedule_import.find_match_for(r['old_a'], r['old_b'], pool.matches)
            if not match:
                continue
        if r['kind'] in ('cancel', 'missing'):
            if match.result:
                continue
            counts['picks_dropped'] += len(match.predictions)
            pool.matches.remove(match)
            db.session.delete(match)
            counts['removed'] += 1
            continue
        if r['kind'] == 'add':
            if not r['a'] or not r['b'] or schedule_import.find_match_for(r['a'], r['b'], pool.matches):
                continue
            label = r['label'] or ''
            match = Match(pool_id=pool.id, participant_a=r['a'], participant_b=r['b'],
                          multiplier=2 if re.search(r'title|final', label, re.I) else 1,
                          order=len(pool.matches), card_label=r['label'], data_fetched=True,
                          late=(pool.status == 'locked'))
            _set_corner(match, 'a', r['a'])
            _set_corner(match, 'b', r['b'])
            pool.matches.append(match)
            counts['added'] += 1
            if match.late:
                added_late.append(match)
        elif not match.result:
            # A corner with a new fighter: picks on the old one and the odds no longer hold
            replaced = False
            for old, new in ((r['old_a'], r['a']), (r['old_b'], r['b'])):
                side = _side_of(match, old)
                if not side or not new or glory_events.same_fighter(getattr(match, f'participant_{side}'), new):
                    continue
                for p in [p for p in match.predictions if p.pick == side]:
                    match.predictions.remove(p)
                    db.session.delete(p)
                    counts['picks_dropped'] += 1
                _set_corner(match, side, new)
                replaced = True
            if replaced:
                match.odds_a = match.odds_b = None
                match.odds_source = match.odds_fetched_at = None
                match.glory_fight_id = None
                counts['changed'] += 1
        if r['label'] and not match.card_label:
            match.card_label = r['label']
        new_start = utc.get(id(r))
        if new_start and new_start != match.starts_at:
            match.starts_at = new_start
            counts['times'] += 1
        if r['pos'] is not None:
            placed[match] = r['pos']
    if reorder and placed:
        rest = [m for m in pool.matches if m not in placed]
        ordered = sorted(placed, key=lambda m: placed[m]) + sorted(rest, key=lambda m: m.order or 0)
        for i, m in enumerate(ordered):
            m.order = i
        pool.matches.sort(key=lambda m: m.order)
    return counts, added_late


def _side_of(match, name):
    if glory_events.same_fighter(match.participant_a, name):
        return 'a'
    if glory_events.same_fighter(match.participant_b, name):
        return 'b'
    return None


@app.route('/admin/schedule/<int:upload_id>/apply', methods=['POST'])
@admin_required
def admin_schedule_apply(upload_id):
    upload = db.session.get(ScheduleUpload, upload_id) or abort(404)
    rows = _reviewed_rows(request.form)
    if not rows:
        flash('Nothing ticked, nothing changed.', 'error')
        return redirect(url_for('admin_schedule_review', upload_id=upload.id))
    tz = (request.form.get('tz') or upload.tz or schedule_import.DEFAULT_TZ)[:60]
    reorder = bool(request.form.get('reorder'))
    lines = []
    for pool in _pools_for(upload):
        get_pool_or_404(pool.id)  # loads fights and picks in one go
        counts, added_late = _apply_to_pool(pool, rows, tz, reorder)
        db.session.commit()
        _state_cache.pop(pool.id, None)
        bits = [f'{n} {label}' for n, label in (
            (counts['times'], 'start times'), (counts['changed'], 'changed'),
            (counts['added'], 'added'), (counts['removed'], 'removed'),
            (counts['picks_dropped'], 'picks dropped')) if n]
        lines.append(f"{pool.name}: {', '.join(bits) or 'no changes'}")
        if added_late:
            notify_pool(pool, f'{len(added_late)} new fight{"s" if len(added_late) != 1 else ""} to pick',
                        'The card changed. Pick now, picks close at the walkout.')
    upload.status = 'applied'
    upload.tz = tz
    upload.applied_at = datetime.utcnow()
    upload.summary = '\n'.join(lines)
    db.session.commit()
    flash('Programme applied. ' + ' · '.join(lines), 'success')
    return redirect(url_for('admin_schedule_review', upload_id=upload.id))


# ---------------------------------------------------------------------------
# Init DB
# ---------------------------------------------------------------------------

with app.app_context():
    db.create_all()

    # Migrate: make fighter.glory_id nullable (existing SQLite tables keep old constraint)
    if database_url.startswith('sqlite'):
        try:
            db.session.execute(db.text(
                "CREATE TABLE IF NOT EXISTS fighter_tmp AS SELECT * FROM fighter WHERE 0"
            ))
            db.session.rollback()
        except Exception:
            pass
        # SQLite doesn't support ALTER COLUMN, so check via pragma
        try:
            result = db.session.execute(db.text("PRAGMA table_info(fighter)"))
            cols = {row[1]: row for row in result}
            if 'glory_id' in cols and cols['glory_id'][3] == 1:  # notnull=1
                # Recreate table with nullable glory_id
                db.session.execute(db.text("ALTER TABLE fighter RENAME TO fighter_old"))
                db.create_all()
                db.session.execute(db.text(
                    "INSERT INTO fighter SELECT * FROM fighter_old"
                ))
                db.session.execute(db.text("DROP TABLE fighter_old"))
                db.session.commit()
        except Exception:
            db.session.rollback()

    # Migrate: add fighter_a_id / fighter_b_id to match table
    if database_url.startswith('sqlite'):
        try:
            result = db.session.execute(db.text("PRAGMA table_info(match)"))
            cols = {row[1] for row in result}
            if 'fighter_a_id' not in cols:
                db.session.execute(db.text("ALTER TABLE match RENAME TO match_old"))
                db.create_all()
                # Copy data from old table (new FK columns default to NULL)
                old_cols = ', '.join(c for c in cols)
                db.session.execute(db.text(
                    f"INSERT INTO match ({old_cols}) SELECT {old_cols} FROM match_old"
                ))
                db.session.execute(db.text("DROP TABLE match_old"))
                db.session.commit()
        except Exception:
            db.session.rollback()
    else:
        # PostgreSQL: just add columns if missing
        for col in ('fighter_a_id', 'fighter_b_id'):
            try:
                db.session.execute(db.text(
                    f"ALTER TABLE match ADD COLUMN {col} INTEGER REFERENCES fighter(id)"
                ))
                db.session.commit()
            except Exception:
                db.session.rollback()


def _ensure_column(table, column, ddl_type):
    """Add a column to an existing table if it is missing (SQLite and PostgreSQL)."""
    from sqlalchemy import inspect as _inspect
    try:
        existing = {c['name'] for c in _inspect(db.engine).get_columns(table)}
        if column not in existing:
            db.session.execute(db.text(f'ALTER TABLE "{table}" ADD COLUMN {column} {ddl_type}'))
            db.session.commit()
            logger.info("Added column %s.%s", table, column)
    except Exception:
        db.session.rollback()
        logger.exception("Could not add column %s.%s", table, column)


with app.app_context():
    _ensure_column('prediction', 'boost', 'BOOLEAN DEFAULT FALSE')
    _ensure_column('match', 'revealed', 'BOOLEAN DEFAULT FALSE')
    _ensure_column('pool', 'creator_participant_id', 'INTEGER')
    _ensure_column('prediction', 'pick_method', 'VARCHAR(10)')
    _ensure_column('prediction', 'pick_round', 'INTEGER')
    _ensure_column('match', 'result_method', 'VARCHAR(10)')
    _ensure_column('match', 'result_round', 'INTEGER')
    _ensure_column('pool', 'glory_event_id', 'INTEGER')
    _ensure_column('pool', 'event_starts_at', 'VARCHAR(40)')
    _ensure_column('pool', 'auto_lock', 'INTEGER')
    _ensure_column('participant', 'submitted_at', 'TIMESTAMP')
    _ensure_column('participant', 'submitted_sig', 'VARCHAR(16)')
    _ensure_column('pool', 'lock_at', 'VARCHAR(40)')
    _ensure_column('pool', 'results_by', 'VARCHAR(10)')
    _ensure_column('pool', 'bonus_pct', 'INTEGER')
    _ensure_column('pool', 'bonus_dec', 'INTEGER')
    _ensure_column('pool', 'bonus_ko', 'INTEGER')
    _ensure_column('pool', 'bonus_round', 'INTEGER')
    _ensure_column('pool', 'boost_on', 'INTEGER')
    # Pools made while the percentages were 50/100/100 and that are still open move to 50/75/75.
    try:
        db.session.execute(db.text("UPDATE pool SET bonus_ko = 75, bonus_round = 75 WHERE bonus_pct = 1 "
                                   "AND bonus_ko = 100 AND bonus_round = 100 AND status = 'open'"))
        db.session.commit()
    except Exception:
        db.session.rollback()
    _ensure_column('match', 'glory_fight_id', 'INTEGER')
    _ensure_column('match', 'card_label', 'VARCHAR(120)')
    _ensure_column('match', 'rounds_set', 'INTEGER')
    _ensure_column('match', 'late', 'BOOLEAN DEFAULT FALSE')
    _ensure_column('match', 'starts_at', 'VARCHAR(40)')
    _ensure_column('participant', 'failed_pins', 'INTEGER DEFAULT 0')
    _ensure_column('participant', 'locked_until', 'TIMESTAMP')

    # The server imports this module once and then forks workers (gunicorn --preload):
    # let every worker open its own database connections.
    db.engine.dispose()


if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=int(os.environ.get('PORT', 5000)))
