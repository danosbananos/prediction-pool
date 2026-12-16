# Prediction Pool — Project Instructions

## Project Overview

A kickboxing fight prediction game built for Glory Kickboxing events. Friends join a pool, predict winners for each match, and compete on a leaderboard. Scoring uses real betting odds: **score = odds x multiplier**.

Built as a server-rendered Flask app — no SPA, no frontend framework, no JavaScript build step. Designed to be simple, mobile-first, and fun.

## Tech Stack

- **Backend:** Flask + SQLAlchemy (single file: `app.py`, ~950 lines)
- **Database:** PostgreSQL in production (Railway), SQLite locally (auto-fallback via `DATABASE_URL` env var)
- **Templates:** Jinja2 (6 templates in `templates/`)
- **Styling:** Custom CSS in `base.html` — fight-night theme (dark background, Oswald/Barlow fonts, crimson/gold palette)
- **Fighter data:** Local Fighter database (synced from Glory API via `sync_fighters.py`), updated per-fighter when selected. Fallback: `fighter_lookup.py` (Glory API -> Wikipedia/Wikidata)
- **Odds data:** The Odds API (optional, needs `ODDS_API_KEY`) + manual entry — see `odds_lookup.py`
- **Deployment:** Railway via GitHub integration (Railpack builder, gunicorn; Python version from `runtime.txt`)
- **Dependencies:** stdlib only for HTTP calls (no requests/beautifulsoup), just Flask + SQLAlchemy + gunicorn + psycopg2-binary

## Key Architecture Decisions

- **Single-file app (`app.py`):** Models, routes, helpers all in one file. Keeps things simple for a small app. Split into sections with comment banners.
- **No migrations (yet):** Uses `db.create_all()` on startup. Works for new deployments but can't add columns to existing tables. Flask-Migrate may be needed as the schema evolves.
- **PIN-based auth:** Participants join with a display name + 4-digit PIN. No accounts, no email. Session-based via Flask's `session`. The `SECRET_KEY` is persisted to `instance/.secret_key` to survive server restarts.
- **Fighter database:** All ~650 Glory fighters are stored locally in the `Fighter` table. Initial bulk load is done via `sync_fighters.py` (run locally against the production DB). Individual fighters are updated from the Glory API when selected for a match. Wikipedia/Wikidata is the fallback for fighters not in the Glory database.
- **PostgreSQL for production:** Railway's ephemeral containers wiped SQLite on every deploy. Switched to Railway PostgreSQL addon. Migration script (`migrate_to_pg.py`) handles one-time data transfer.

- **Hidden picks + live mode:** `Match.revealed` unlocks everyone's picks per fight ("walkout"); entering a result also reveals. `Prediction.boost` is the Boost (×2, one per participant per pool; the UI calls it 'Boost' everywhere, never 'lock'). "The Bookies" is a computed ghost player (always the favourite), not a DB row. Open pool pages poll `/pool/<id>/state.json` and reload when the version changes; animations replay from a `sessionStorage` snapshot.
- **Pool creator:** `Pool.creator_participant_id` (NULL = legacy pool, anyone can manage; 0 = creator not joined yet). Only the creator can lock/reopen/finish/delete. Results: any signed-in participant.
- **Bonus scoring:** `Prediction.pick_method` / `pick_round` vs `Match.result_method` / `result_round`. Bonuses are per pool: `Pool.bonus_dec`, `bonus_ko`, `bonus_round` (NULL = classic flat 2/2/3 points for old pools; all 0 = bonuses off). New pools get `NEW_POOL_BONUS` = 50/75/75 with `Pool.bonus_pct` = 1: percentages of the pick's own points (odds x multiplier), so the bonus grows with the odds. In percentage pools the round bonus grows with the number of rounds (`pool.round_bonus_for(rounds)`: 75% in three rounds, 125% in five). Always compute through `pool.bonus_points(base, method, with_round, rounds)` and show through `pool.bonus_label()`. The finish call is one tap: a grid of `.call-chip` buttons (Decision, KO R1..Rn) that each show the points you get if right; tapping the chosen one again clears it. `Pool.boost_on` (0 = no boost). The creator switches both in Manage > This pool until the lock. Points = (odds x multiplier + bonuses) x 2 if boosted. The Bookies pick the favourite by decision.
- **Glory card import + result suggestions:** `Pool.glory_event_id` links a pool to a Glory event; `Match.glory_fight_id` links a fight. `/pool/<id>/import` previews the card (TBD tournament slots are skipped and can be imported later). `/pool/<id>/suggestions.json` returns results spotted at Glory (post-fight stats) or Wikipedia; they are never saved automatically, someone in the pool confirms with one tap.
- **Late fights:** a match added while the pool is locked gets `Match.late`; its picks stay open (`Match.picks_open`) until its walkout or result. Used for Grand Prix semi-finals and finals. No boost changes after lock.
- **Tournament bracket:** `bracket_ready()` spots semi-finals/finals whose feeding fights (quarterfinal-1+2 -> semifinal-1, etc., from the Glory card's fight types) have results in the pool; the manager gets an 'Add fight' card (`/pool/<id>/bracket.json`, `/bracket/add`) that creates the late fight with the two winners.
- **Link previews:** Open Graph tags in `base.html` (`og` block, overridden per pool) with `static/og.jpg`.
- **Push alerts:** Web Push via `pywebpush` (the one non-stdlib HTTP dependency). VAPID keys are generated once and stored in `AppSetting`; browsers subscribe per participant (`PushSubscription`), service worker at `/sw.js`. `notify_pool()` sends in a background thread on lock, walkout, result, late fights and finish, and never blocks or breaks a request. iPhones only get alerts when the app is added to the Home Screen.
- **Performance:** gunicorn runs `--preload --workers 2 --threads 8` (Procfile, nixpacks.toml and railway.json) so one slow request never blocks the rest. `get_pool_or_404()` eager-loads fights, players and picks (about 5 queries per page). Sessions use `expire_on_commit=False`. Every response has a `Server-Timing` header (total ms, DB ms, query count) and requests over 400 ms are logged as `SLOW`.
- **Season table:** `/pool/<id>/season` adds up every pool that shares at least two display names with this pool (there are no accounts). Guests who are not in the current pool are left out.
- **Managing a pool:** the Manage tab is only shown to the pool creator (`_manage_guard()` blocks the card-editing routes for everyone else; legacy pools without a creator stay open). Odds and multiplier save as you type via `POST /pool/<id>/match/<mid>/quick` (JSON); the per-fight form only holds names and fighter details. Walkout is a big button on the up-next fight only; other fights have it inside 'Walkout or result'.
- **Pool page states:** while open, fights are `.fight.compact` (short corners with the photo; method, round and boost open after a pick via the `.how-btn`). While locked, the list is `.fight-list.live`: the up-next fight is the 'Now' card on top with walkout and the result form inline, the rest are `.fight.slim`, reordered with CSS `order` (Now, Still to come, Done with the last result on top via an inline `order`) so the DOM stays in card order. Only the last fight done and the first one still to come are shown as cards; the others get `.fight.mini`, a one-line `.mini-row` that opens on tap (`.mini-close` folds it again, remembered in `sessionStorage` `pp-rows-<pool>` so the automatic refresh keeps it). Fights that still need your pick are never mini.
- **Auto-lock:** `Pool.auto_lock` (NULL = on when a start time is known, 0 = off) and `Pool.lock_at` (default: the event's `starts_at`). `_auto_lock()` runs in `get_pool_or_404()`, so the first request after the time locks the pool (no scheduler). Everyone sees a countdown; the creator changes it in Manage (`POST /pool/<id>/autolock`). Pool name, note and delete are in Manage too (`/pool/<id>/settings` redirects there).
- **Fighter photos:** Glory's originals are 1-2 MB each. Fight cards use the `thumb` template filter, which points at `/thumb?u=<url>` for allowed hosts (`THUMB_HOSTS`): a 560 px WebP made with Pillow, stored in the `FighterThumb` table and cached by browsers for 30 days. `warm_thumbs()` prepares a pool's photos in the background on page view. If shrinking fails the route redirects to the original.
- **Round trips:** on Railway every query to the database measured about 150 ms (12 Dec 2026), so the number of queries is what makes the app slow. `get_pool_or_404()` loads the whole pool in 2 queries (joined loads), `save_pick` reuses those objects, and `/pool/<id>/state.json` answers from a 3-second in-memory cache that any non-GET request for the pool clears. `/healthz` shows the database round-trip time and whether the private network is used. Keep new code free of extra queries per request.
- **Feedback:** `base.html` shows a top progress bar and a spinner on the pressed button for every form submit and page link. Picks, method, round and boost paint at once and save through a queue (`postPick`), with 'Saving / Saved' in the sticky card. Picked fights without a finish call get a dashed gold `.how-btn.todo` and a counter button in the sticky card (`refreshCalls()`).
- **Admin area:** `/admin` with user name + password (`AdminUser` table, `role` column, today only 'admin'). Use `@admin_required`, `current_admin()` or `is_admin()`; new pages extend `templates/admin_base.html` and get a menu entry via `ADMIN_SECTIONS`. Admins pass `is_pool_manager()` for every pool, can reset a player's PIN, remove players, delete pools (from the list or the pool's page) and see or change any player's picks at any time, also after lock or a result (`/admin/pools/<id>/people/<pid>/picks`, logged as a warning). The first admin is made at `/admin/setup?code=...` (only the code's SHA-256 is in `app.py`, or set `ADMIN_SETUP_CODE`); the page is gone once an admin exists. The fighter list (`/settings`) and deleting fighters are admin-only; adding or editing a fighter needs an admin or a browser that is in some pool.
- **Data protection basics:** 5 wrong PINs or passwords lock that player or admin for 5 minutes, doubling up to an hour (`note_wrong_try()`; devices that are already signed in keep working). Non-GET requests with an `Origin` from another site get 403 (`_same_origin_posts()`), so no CSRF tokens. Pool, admin and settings pages send `X-Robots-Tag: noindex`, plus `/robots.txt`; `Referrer-Policy: same-origin` because the pool link is the key. The session cookie is `Secure` on Railway.
- **Running order upload (admin):** `/admin/schedule` takes a photo/PDF of Glory's internal programme (read by Claude via `schedule_import.read_programme`, needs `ANTHROPIC_API_KEY`, runs in a background thread) or typed lines (`parse_programme_text`). `plan_changes()` compares it with the pool by fighter names; the admin ticks/corrects rows on `/admin/schedule/<id>` and applies them to every non-finished pool of that Glory event: start times (`Match.starts_at`, ISO UTC, shown as Amsterdam time), new opponent (picks on the old corner and odds cleared), new fights (late when locked), removals. Fights with a result are never touched. Uploads are kept in `schedule_upload` / `schedule_file`.
- **Rounds:** `Match.rounds` is 3, or 5 for title fights (`card_label` contains 'title' or 'championship'). A Grand Prix final is 3 rounds unless it is also for a title; Glory's card does not say so, which is why the manager can set it per fight in Manage (`Match.rounds_set`, saved through the `/quick` route, only before the result). Round chips and round validation for picks and results use it; `MAX_ROUNDS` is only the upper bound.
- **Save my picks:** picks still autosave, but the sticky card has a 'Save my picks' button (`POST /pool/<id>/submit`) that stores `Participant.submitted_at` and `submitted_sig` (fingerprint of the picks). `card_saved` is true while the picks match the fingerprint; changing a pick turns the button into 'Save changes'. It warns first about fights without a pick or finish call. Saving alerts the others (push 'X saved/updated their picks', and an in-app toast on their next refresh); the pills in 'In the pool' show 'picks saved'.
- **Members only:** `_members_only()` (before_request) sends anyone who is not a player of the pool, its creator's browser or an admin to the join page (JSON and POST routes answer 403). Only `join_pool`, `signin` and `logout` are open (`POOL_OPEN_ENDPOINTS`). The join page shows just the pool's name and number of fights, and carries the link-preview tags.
- **Who enters results:** `Pool.results_by` (NULL/'all' = anyone in the pool, 'manager' = creator + admins), switch in Manage > This pool; checked by `can_enter_results()` in `_result_guard()`. A walkout tapped by mistake can be undone (`POST /pool/<id>/reveal/<mid>/undo`, only while the fight has no result).
- **End-of-night moments:** when a pool is finished, the winner(s) get a full-screen crown + belt moment (`#crown-moment`, CSS `.cr-*`) and everyone else a 'screen collapses / Knocked down. Not out.' moment (`#ko-moment`, CSS `.ko-*`). Built from `pool_view` (`crown` / `ko` context, `night_recap()` shared with Wrapped). Plays once per device (localStorage), a tap skips to the end, the winner banner has 'Replay the end of my night'. Designs: claude.ai/artifact/JnMMf6pqGQULpL8wozjWvw.
- **Estimated odds:** never automatic. In Manage a fight without odds has an 'Estimate odds' button (`POST /pool/<id>/match/<mid>/estimate`, manager only). `estimate_match_odds()` compares how bookmakers priced both fighters in earlier fights (any pool, by name, estimates skipped; the gap is scaled by 0.45, tuned on the hand-made Collision 10 estimates), or their records when there are no earlier odds, adds a 6% margin and rounds to 0.05. With nothing to go on it refuses. The fight gets `odds_source = 'Estimate: ...'` (`Match.odds_estimated`): an 'Odds estimated' chip and ≈ before the odds. Typing odds makes them 'Manual' again, and estimates are never used as input for other estimates.
- **Second screen:** `/pool/<id>/screen` (`templates/screen.html`, standalone, does not extend `base.html`) is a lean-back scoreboard for an iPad or TV: the fight in the ring with everyone's picks, what each corner winning does to the lead, standings that re-order and count up, the card, a result moment (14 s) and the champion at the end. It only shows what the whole pool may see (picks from the walkout on, never the viewer's own hidden picks). The page draws itself from `/pool/<id>/screen.json` (`screen_payload()`, 3-second cache like `state.json`, polled every 4 s, no reloads) and keeps the display awake (Wake Lock). Members open it from the pool page; 'Send to iPad or TV' shares a link with `?k=<screen_key(pool_id)>` (HMAC of the pool id), which lets `_members_only()` pass for the two screen endpoints only, so the iPad needs no PIN.
- **Schema changes:** add columns with `_ensure_column()` at the bottom of `app.py` (works on SQLite and PostgreSQL).

## File Structure

| File | Purpose |
|------|---------|
| `app.py` | Main app: models (Pool, Match, Participant, Prediction, Fighter), all routes, helpers |
| `fighter_lookup.py` | Fighter data lookup: Glory API -> Wikidata -> Wikipedia fallback chain |
| `glory_events.py` | Glory events: upcoming cards, fight lists, result suggestions (Glory API events collection + Wikipedia "<year> in Glory") |
| `templates/import.html` | Import a Glory card: event chooser + editable preview (tick fights, odds, multiplier) |
| `schedule_import.py` | Running order upload: Claude reading, typed-text parser, comparison with a pool, local time -> UTC |
| `odds_lookup.py` | Odds auto-fetch via The Odds API (free tier, 500 req/month) |
| `sync_fighters.py` | Standalone script: bulk-sync all Glory fighters into the database (run locally with `DATABASE_URL`) |
| `migrate_to_pg.py` | One-time SQLite -> PostgreSQL migration script |
| `templates/base.html` | Layout + all CSS + toast notification system |
| `templates/pool.html` | Main pool view: match cards, predictions, leaderboard |
| `templates/fighters_settings.html` | Global settings: fighter database browser, search, add/edit fighters |
| `templates/fighter_edit.html` | Add/edit individual fighter |
| `templates/home.html` | Homepage: create pool |
| `templates/screen.html` | Second screen for iPad/TV: live scoreboard drawn from `screen.json` |
| `templates/wrapped.html` | Fight Night Wrapped: recap slides + share poster |
| `static/` | App icons for Add to Home Screen |
| `templates/join.html` | Join pool form |
| `templates/signin.html` | Sign back in form |
| `product-backlog.md` | Roadmap, backlog, and known bugs |
| `ux-overhaul-plan.md` | Technical spec for the UX overhaul (temporary — delete after implementation) |
| `CLAUDE.md` | This file — project instructions for Claude |

## Git Workflow

- New features / feature bundles go on a `feature/<name>` branch.
- Bugfixes go on a `bugfix/<name>` branch.
- Always ask before committing and before pushing.
- After pushing, automatically create a PR. Always ask before merging to main.
- Note: this repo uses a git worktree. `git checkout main` fails because main is checked out in the primary worktree. PR merges succeed on GitHub but the local checkout step errors — this is expected, verify with `gh api`.

## Environment Variables

| Variable | Required | Description |
|----------|----------|-------------|
| `DATABASE_URL` | Production | PostgreSQL connection string. Omit for local SQLite. Railway sets this automatically. |
| `SECRET_KEY` | Production | Flask session signing key. If unset, auto-generated and persisted to `instance/.secret_key`. **Must be set explicitly in Railway** since the filesystem is ephemeral — without it, user sessions are lost on every deploy. Set to any long random string (e.g. `python3 -c "import secrets; print(secrets.token_hex(32))"`). |
| `ANTHROPIC_API_KEY` | Optional | Claude API key, used to read uploaded running orders (photos/PDF). Without it the admin can still type the programme. |
| `ODDS_API_KEY` | Optional | API key for The Odds API (auto-fetch betting odds). Free tier: 500 requests/month. |
| `PORT` | Optional | Server port. Defaults to 5000. Use `PORT=5050` locally to avoid macOS AirPlay conflict. |

## Getting Up to Speed

When resuming work on this project:
1. Check `git status` and `git log --oneline -5` to see where things left off
2. Check `product-backlog.md` for the backlog and known bugs
3. Run `PORT=5050 python3 app.py` to start locally
4. The GitHub repo is `danosbananos/prediction-pool` — use `gh` CLI for PRs

## Style & Preferences

- **Language:** The developer communicates in English and occasionally Dutch. UI is English.
- **Approach:** Pragmatic, ship fast, iterate. No over-engineering. Prefer fixing bugs and adding features over refactoring.
- **Testing:** Manual testing via browser. No test suite. Run locally with `PORT=5050 python3 app.py`.
- **Tone of flash messages:** Short, friendly. Success auto-dismisses (4s), errors persist until dismissed.
- **Design:** Dark, fight-night aesthetic. Mobile-first. No frameworks — all custom CSS.

## Running Locally

```bash
PORT=5050 python3 app.py
# Opens at http://localhost:5050
# Uses SQLite by default (instance/pool.db)
# Set DATABASE_URL for PostgreSQL
```

## Roadmap

See `product-backlog.md` for the full backlog. Priority items:
1. Settings UX overhaul (two-tab layout, unified match editor) — see `ux-overhaul-plan.md`
2. Odds auto-fetch investigation
4. Hide predictions from others until pool is locked
5. Accept commas as decimal separators in odds fields
6. Add favicon
