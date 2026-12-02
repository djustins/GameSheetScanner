-- Team Pittsburgh Ball Hockey — game sheet database schema (PostgreSQL)
--
-- Ported from schema.sql (SQLite). Differences from the SQLite version:
--   - INTEGER PRIMARY KEY AUTOINCREMENT -> id SERIAL PRIMARY KEY
--   - Foreign keys are always enforced by Postgres (no PRAGMA opt-in needed)
-- created_at/deleted_at/game_date etc. stay TEXT, and went_to_shootout/
-- scored stay INTEGER 0/1, to keep the exact semantics the app already
-- reads/writes today.

-- Small durable key/value store for app-level preferences that should
-- survive a restart (e.g. the last-selected Working Division) — scoped to
-- this database, same as everything else here.
CREATE TABLE IF NOT EXISTS app_settings (
    key    TEXT PRIMARY KEY,
    value  TEXT
);

-- A division is one season's instance of an age group, e.g. "2026 Summer
-- Penguin (U10)" — the same age group recurs every season as a new division.
-- Everything else (games, teams, and transitively player rosters) belongs to
-- exactly one division and is fully isolated from every other division.
CREATE TABLE IF NOT EXISTS divisions (
    id          SERIAL PRIMARY KEY,
    year        INTEGER NOT NULL,
    season      TEXT NOT NULL,          -- e.g. "Summer", "Winter", "Fall", "Spring"
    age_group   TEXT NOT NULL,          -- e.g. "Penguin"
    category    TEXT NOT NULL,          -- e.g. "U10"
    deleted_at  TEXT,                   -- set when soft-deleted; purged 30 days later
    UNIQUE(year, season, age_group)
);

CREATE TABLE IF NOT EXISTS games (
    id                  SERIAL PRIMARY KEY,
    game_date           TEXT,           -- as written, e.g. "7/14/26"
    division            TEXT,           -- e.g. "Penguin" (age group only; see division_id)
    division_id         INTEGER REFERENCES divisions(id),  -- which season's division this game belongs to
    home_team           TEXT,
    home_color          TEXT,
    home_final_score    INTEGER,
    away_team           TEXT,
    away_color          TEXT,
    away_final_score    INTEGER,
    went_to_shootout    INTEGER DEFAULT 0,   -- 1/0
    winner              TEXT CHECK(winner IN ('home','away','tie')),  -- final score, or shootout result if tied
    ot_winner           TEXT CHECK(ot_winner IN ('home','away')),  -- set only if decided by shootout
    ot_loser            TEXT CHECK(ot_loser  IN ('home','away')),  -- set only if decided by shootout
    source_file         TEXT,           -- original scan filename
    created_at          TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(game_date, home_team, away_team, source_file)
);

CREATE TABLE IF NOT EXISTS goals (
    id              SERIAL PRIMARY KEY,
    game_id         INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    side            TEXT NOT NULL CHECK(side IN ('home','away')),
    scorer_number   TEXT,           -- player # (text, since sheets sometimes have oddities)
    assist1_number  TEXT,
    assist2_number  TEXT,
    period          TEXT,
    time            TEXT
);

CREATE TABLE IF NOT EXISTS penalties (
    id              SERIAL PRIMARY KEY,
    game_id         INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    side            TEXT NOT NULL CHECK(side IN ('home','away')),
    player_number   TEXT,
    penalty_type    TEXT,
    period          TEXT,
    time            TEXT
);

CREATE TABLE IF NOT EXISTS shootout_attempts (
    id              SERIAL PRIMARY KEY,
    game_id         INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    side            TEXT NOT NULL CHECK(side IN ('home','away')),
    round           INTEGER NOT NULL,
    player_number   TEXT,
    scored          INTEGER NOT NULL DEFAULT 0   -- 1 if circled (goal), 0 if not
);

-- Teams (and, transitively through team_id, rosters) are fully scoped per
-- division — the same team name in a different division/season is a
-- separate row with its own roster, not shared.
CREATE TABLE IF NOT EXISTS teams (
    id          SERIAL PRIMARY KEY,
    division_id INTEGER NOT NULL REFERENCES divisions(id) ON DELETE CASCADE,
    name        TEXT NOT NULL,
    UNIQUE(division_id, name)
);

-- A team's assigned jersey color (e.g. "Red") — distinct from
-- games.home_color/away_color, which is whatever color a given *game
-- sheet* recorded for that game (occasionally different from the team's
-- usual color). Managed from the Divisions tab, alongside deleted_at, a
-- soft-delete matching players/coaches (no recycle-bin purge timer like
-- divisions get — a team is low-stakes enough not to need one).
ALTER TABLE teams ADD COLUMN IF NOT EXISTS color TEXT;
ALTER TABLE teams ADD COLUMN IF NOT EXISTS deleted_at TEXT;

-- Global player profile — one row per real player, persisting across every
-- division/season they ever play in. Distinct from roster_entries below,
-- which is the per-team jersey-number row auto-extracted from game sheets;
-- a roster entry is linked to a player profile once someone identifies who
-- it is. "Which divisions this player played in" is derived by joining
-- roster_entries -> teams -> divisions rather than tracked as its own table,
-- so it can't drift out of sync with the actual rosters.
CREATE TABLE IF NOT EXISTS players (
    id                   SERIAL PRIMARY KEY,
    name                 TEXT NOT NULL,
    birth_date           TEXT,
    current_division_id  INTEGER REFERENCES divisions(id),
    contact_first_name   TEXT,
    contact_last_name    TEXT,
    contact_phone        TEXT,
    contact_email        TEXT,
    deleted_at           TEXT,
    created_at           TEXT DEFAULT CURRENT_TIMESTAMP
);

-- The player's own first/last name, plus an optional nickname ("known as")
-- shown alongside it — replaces the single `name` column above. Added via
-- ALTER (not the CREATE TABLE, whose `name` column predates this and still
-- has data in it) so it reaches an already-existing table the same way a
-- fresh one gets it; game_sheet_core._migrate_legacy_names() does the
-- one-time backfill from `name` into these and then drops it.
ALTER TABLE players ADD COLUMN IF NOT EXISTS first_name TEXT;
ALTER TABLE players ADD COLUMN IF NOT EXISTS last_name TEXT;
ALTER TABLE players ADD COLUMN IF NOT EXISTS nickname TEXT;

-- A player's parent/guardian as a shared entity multiple children can
-- link to, so "siblings" is simply "players who share a parent" instead
-- of a pairwise link that gets awkward past two kids. Separate from
-- players.contact_* above (left as-is -- a lighter "who to call about
-- this player" field, still per-player): parent_id exists specifically
-- for grouping siblings (e.g. so the draft keeps them on one team).
-- Auto-matched by contact info on import/backfill, not trusted blindly --
-- verified/correctable from the player's own profile.
CREATE TABLE IF NOT EXISTS parents (
    id          SERIAL PRIMARY KEY,
    first_name  TEXT,
    last_name   TEXT,
    phone       TEXT,
    email       TEXT,
    created_at  TEXT DEFAULT CURRENT_TIMESTAMP
);

ALTER TABLE players ADD COLUMN IF NOT EXISTS parent_id INTEGER REFERENCES parents(id) ON DELETE SET NULL;

-- The player's membership ID with USA Ball Hockey (the sport's national
-- governing body) -- an identifier from outside this app, kept as free
-- text (not numeric) since it may include letters or leading zeros.
ALTER TABLE players ADD COLUMN IF NOT EXISTS usa_ball_hockey_id TEXT;

-- Per-team jersey-number roster row, auto-extracted from game sheets and
-- used to attribute goals/assists/penalties by number. Optionally linked to
-- a global player profile once identified.
CREATE TABLE IF NOT EXISTS roster_entries (
    id         SERIAL PRIMARY KEY,
    team_id    INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    number     TEXT NOT NULL,
    name       TEXT NOT NULL,
    player_id  INTEGER REFERENCES players(id) ON DELETE SET NULL,
    UNIQUE(team_id, number)
);

-- Global coach profile — persists across every team/division they coach.
CREATE TABLE IF NOT EXISTS coaches (
    id          SERIAL PRIMARY KEY,
    name        TEXT NOT NULL,
    deleted_at  TEXT,
    created_at  TEXT DEFAULT CURRENT_TIMESTAMP
);

-- First/last name plus an optional nickname (mirrors players' first_name/
-- last_name/nickname above, and is migrated off the legacy `name` column
-- the same way — see game_sheet_core._migrate_legacy_names()), and the
-- coach's own contact info. Unlike players.contact_* (which names a third
-- party — the player's parent/guardian), a coach IS the contact, so these
-- are plain phone/email fields rather than a contact_* pair.
ALTER TABLE coaches ADD COLUMN IF NOT EXISTS first_name TEXT;
ALTER TABLE coaches ADD COLUMN IF NOT EXISTS last_name TEXT;
ALTER TABLE coaches ADD COLUMN IF NOT EXISTS nickname TEXT;
ALTER TABLE coaches ADD COLUMN IF NOT EXISTS phone TEXT;
ALTER TABLE coaches ADD COLUMN IF NOT EXISTS email TEXT;

-- Which coach(es) are assigned to which team. The team already ties this to
-- one division (teams.division_id) and one roster (roster_entries.team_id),
-- so this single join relates a coach to a division and to that division's
-- players. A coach can coach only one team per division (enforced in
-- game_sheet_core.assign_coach_to_team, not here — Postgres has no native
-- "unique per team_id's division_id" constraint without a second table or a
-- trigger), but that's multiple teams across a season's different divisions
-- (e.g. U10 Summer and U13 Summer) or across different seasons entirely.
-- Since teams are scoped one-per-season (a returning coach gets a new row
-- here each season rather than reusing last season's team_id), this table
-- also doubles as that coach's full multi-season coaching history — nothing
-- else needs to track "teams coached" separately.
CREATE TABLE IF NOT EXISTS team_coaches (
    team_id   INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    coach_id  INTEGER NOT NULL REFERENCES coaches(id) ON DELETE CASCADE,
    PRIMARY KEY (team_id, coach_id)
);

-- Explicit link from a coach to their own registered child/children (a
-- player row) — lets "does this coach have kids registered" and "which
-- ones" be answered directly, the same way roster_entries.player_id links a
-- roster row to a player profile explicitly rather than guessing from a
-- name/contact-info match.
CREATE TABLE IF NOT EXISTS coach_children (
    coach_id   INTEGER NOT NULL REFERENCES coaches(id) ON DELETE CASCADE,
    player_id  INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    PRIMARY KEY (coach_id, player_id)
);

-- A player's request to play with another specific player next
-- draft/season — a deliberate, one-directional "friend request", unlike
-- Siblings (players.parent_id): a sibling link is a symmetric family
-- relationship, usually auto-matched from shared contact info, and always
-- a *hard* placement in auto_draft; a play-with request is entered by
-- hand or from a registration import, and by default treated as a *soft*
-- preference there (honored when it doesn't
-- unbalance teams, skipped with a warning otherwise). Shown on both
-- players' profiles regardless of who made it (see
-- game_sheet_core.list_player_requests) rather than only the requester's.
CREATE TABLE IF NOT EXISTS player_requests (
    id                   SERIAL PRIMARY KEY,
    player_id            INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    requested_player_id  INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    note                 TEXT,
    created_at           TEXT DEFAULT CURRENT_TIMESTAMP,
    CHECK (player_id != requested_player_id),
    UNIQUE (player_id, requested_player_id)
);
-- Soft (the default) vs. hard: a hard request is placed like a sibling --
-- always on the same team in auto_draft, balance or not.
ALTER TABLE player_requests ADD COLUMN IF NOT EXISTS hard BOOLEAN NOT NULL DEFAULT FALSE;
-- "Do not play with": the opposite ask -- keep the two on different teams.
-- auto_draft never puts them together unless a hard link forces it (and
-- warns); trade_players refuses a trade that would. hard doesn't apply.
ALTER TABLE player_requests ADD COLUMN IF NOT EXISTS avoid BOOLEAN NOT NULL DEFAULT FALSE;

-- Every division a player is currently registered in. Usually one, but a
-- player can play in two age groups at once -- always within the same
-- season (game_sheet_core.register_player_in_division drops registrations
-- from any other season). players.current_division_id stays as the
-- player's main division and is always one of these.
CREATE TABLE IF NOT EXISTS player_divisions (
    player_id    INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    division_id  INTEGER NOT NULL REFERENCES divisions(id) ON DELETE CASCADE,
    PRIMARY KEY (player_id, division_id)
);
INSERT INTO player_divisions (player_id, division_id)
    SELECT id, current_division_id FROM players WHERE current_division_id IS NOT NULL
    ON CONFLICT DO NOTHING;
-- The position the player asked for when registering (e.g. "Goalie",
-- "Forward or Defense") -- known before they're on a team, unlike
-- player_positions. Auto-draft uses it to give each team one goalie.
ALTER TABLE player_divisions ADD COLUMN IF NOT EXISTS position TEXT;

-- A single evaluation of a player for a given division/team.
CREATE TABLE IF NOT EXISTS evaluations (
    id           SERIAL PRIMARY KEY,
    player_id    INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    division_id  INTEGER NOT NULL REFERENCES divisions(id) ON DELETE CASCADE,
    team_id      INTEGER REFERENCES teams(id) ON DELETE SET NULL,
    grade        TEXT,
    created_at   TEXT DEFAULT CURRENT_TIMESTAMP
);

-- A player's current position on one team for one division — unlike
-- evaluations, this has no history; setting it just overwrites the row for
-- that (player, division, team).
CREATE TABLE IF NOT EXISTS player_positions (
    player_id    INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    division_id  INTEGER NOT NULL REFERENCES divisions(id) ON DELETE CASCADE,
    team_id      INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    position     TEXT,
    PRIMARY KEY (player_id, division_id, team_id)
);

-- One row per post-draft move. move_player_to_team (Team Rosters, and each
-- player in a trade) writes a row here whenever a player goes to a different
-- team in the same division, with the reason in `note` when one was given
-- -- history, not a single overwritable note, since a player can be moved
-- more than once in a season. Rows from before October 2026 exist only for
-- moves that had a reason. Admin-only in
-- the UI (see list_player_move_notes) -- coaches can move a player but
-- don't see why past moves happened.
CREATE TABLE IF NOT EXISTS player_move_notes (
    id            SERIAL PRIMARY KEY,
    player_id     INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    division_id   INTEGER NOT NULL REFERENCES divisions(id) ON DELETE CASCADE,
    from_team_id  INTEGER REFERENCES teams(id) ON DELETE SET NULL,
    to_team_id    INTEGER REFERENCES teams(id) ON DELETE SET NULL,
    note          TEXT,
    created_at    TEXT DEFAULT CURRENT_TIMESTAMP
);

-- ---------------------------------------------------------------------------
-- Player draft — a live, snake-order draft of a division's registered-but-
-- unrostered players onto its teams. Only one draft per division at a time
-- (UNIQUE(division_id) below) — delete it to start over.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS drafts (
    id                   SERIAL PRIMARY KEY,
    division_id          INTEGER NOT NULL REFERENCES divisions(id) ON DELETE CASCADE,
    status               TEXT NOT NULL DEFAULT 'in_progress' CHECK (status IN ('in_progress', 'completed')),
    current_pick_number  INTEGER NOT NULL DEFAULT 1,
    created_at           TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(division_id)
);

-- A division can have one real draft and, alongside it, one mock draft: a
-- practice run whose picks never touch a roster (see is_mock in
-- game_sheet_core.submit_draft_pick). settings holds this draft's own rules
-- (game_sheet_core.DRAFT_SETTING_DEFAULTS); pick_started_at is when the
-- current pick went on the clock.
ALTER TABLE drafts ADD COLUMN IF NOT EXISTS is_mock BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE drafts ADD COLUMN IF NOT EXISTS settings JSONB NOT NULL DEFAULT '{}';
ALTER TABLE drafts ADD COLUMN IF NOT EXISTS pick_started_at TIMESTAMPTZ NOT NULL DEFAULT now();
ALTER TABLE drafts DROP CONSTRAINT IF EXISTS drafts_division_id_key;
CREATE UNIQUE INDEX IF NOT EXISTS drafts_division_mock ON drafts (division_id, is_mock);

-- Round-1 draft order (1-based slot per team); whose turn a given overall
-- pick number is follows from this plus snake logic (odd rounds go
-- slot 1..N, even rounds go N..1) — computed in game_sheet_core's draft
-- functions rather than materialized here.
CREATE TABLE IF NOT EXISTS draft_order (
    draft_id  INTEGER NOT NULL REFERENCES drafts(id) ON DELETE CASCADE,
    team_id   INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    slot      INTEGER NOT NULL,
    PRIMARY KEY (draft_id, team_id),
    UNIQUE(draft_id, slot)
);

-- The draft's own pick history — also what "has this player already been
-- drafted" checks against. Drafting a player also creates a roster_entries
-- row for them (see game_sheet_core.submit_draft_pick); roster_entry_id
-- lets undo_last_pick find and remove exactly that row, and is nulled
-- (rather than the pick itself disappearing) if that roster row is later
-- deleted independently.
CREATE TABLE IF NOT EXISTS draft_picks (
    id               SERIAL PRIMARY KEY,
    draft_id         INTEGER NOT NULL REFERENCES drafts(id) ON DELETE CASCADE,
    pick_number      INTEGER NOT NULL,
    round            INTEGER NOT NULL,
    team_id          INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    player_id        INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    roster_entry_id  INTEGER REFERENCES roster_entries(id) ON DELETE SET NULL,
    picked_at        TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(draft_id, pick_number),
    UNIQUE(draft_id, player_id)
);

-- Records exactly what one run of game_sheet_core.auto_draft() created (its
-- roster rows and any coach-follows-kid team_coaches assignments), so
-- undo_auto_draft() can reverse precisely that and nothing a person did
-- manually afterward. One row per division at a time -- running auto_draft
-- again first undoes whatever's here (see auto_draft's docstring), so
-- "re-draft" is just calling it a second time rather than a separate step.
CREATE TABLE IF NOT EXISTS auto_draft_runs (
    id                  SERIAL PRIMARY KEY,
    division_id         INTEGER NOT NULL UNIQUE REFERENCES divisions(id) ON DELETE CASCADE,
    roster_entry_ids    TEXT NOT NULL,  -- JSON list of roster_entries.id
    coach_assignments   TEXT NOT NULL,  -- JSON list of {"team_id": .., "coach_id": ..}
    created_at          TEXT DEFAULT CURRENT_TIMESTAMP
);
ALTER TABLE auto_draft_runs ADD COLUMN IF NOT EXISTS warnings TEXT;  -- JSON list of the run's warnings
-- Set once the run is stored (game_sheet_core.store_auto_draft): from then
-- on it can't be undone or re-run, so the teams can't change by accident.
ALTER TABLE auto_draft_runs ADD COLUMN IF NOT EXISTS stored_at TEXT;

-- Official season schedule, uploaded as a CSV and persisted here so it
-- survives a restart and stays comparable against stored games without
-- re-uploading. Scoped per division like teams/games. Re-uploading the same
-- schedule updates times/round/location for a (division, date, home, away)
-- match instead of creating a duplicate row, since schedules do get revised.
-- Whether a row is "accounted for" is never stored here — it's re-evaluated
-- live against the games table on every read, so it can't go stale.
CREATE TABLE IF NOT EXISTS schedule_games (
    id           SERIAL PRIMARY KEY,
    division_id  INTEGER NOT NULL REFERENCES divisions(id) ON DELETE CASCADE,
    order_num    INTEGER,
    round        TEXT,
    game_date    TEXT NOT NULL,        -- ISO 'YYYY-MM-DD'
    home_team    TEXT NOT NULL,
    away_team    TEXT NOT NULL,
    start_time   TEXT,
    end_time     TEXT,
    location     TEXT,
    field        TEXT,
    UNIQUE(division_id, game_date, home_team, away_team)
);

-- App users, authenticated by email + password (bcrypt hash) — who can log
-- into the app itself, distinct from players/coaches (who's on a roster).
-- is_admin bypasses per-page permission checks entirely: admins always see
-- every tab, including User Management, regardless of role. Non-admins get
-- whatever pages their assigned role carries (role_id NULL = no pages).
CREATE TABLE IF NOT EXISTS users (
    id             SERIAL PRIMARY KEY,
    email          TEXT NOT NULL UNIQUE,
    password_hash  TEXT NOT NULL,
    display_name   TEXT,
    is_admin       INTEGER NOT NULL DEFAULT 0,   -- 1/0
    -- role_id added below via ALTER TABLE, once the roles table it
    -- references exists (also how it's added to a pre-existing database).
    deleted_at     TEXT,                          -- deactivated; can no longer log in
    created_at     TEXT DEFAULT CURRENT_TIMESTAMP
);

-- Links a login to the coach identity it represents, so the app can tell
-- "is this signed-in user this team's coach" (the Draft page uses it to
-- gate who may submit a pick for a team). Optional — a user need not be
-- tied to a coach profile at all (e.g. an admin who never coaches). Added
-- via ALTER, once both users and coaches exist, the same way it reaches an
-- already-existing users table.
ALTER TABLE users ADD COLUMN IF NOT EXISTS coach_id INTEGER REFERENCES coaches(id) ON DELETE SET NULL;

-- A long-lived credential for api.py, as an alternative to sending a
-- user's actual email/password on every request -- e.g. for a script or
-- integration that shouldn't have to hold a real login. Only token_hash is
-- stored (see game_sheet_core.create_api_token/verify_api_token); the raw
-- token is shown to whoever created it exactly once and can't be recovered
-- afterward, only revoked (revoked_at set) and replaced with a new one.
-- Carries the same access as the user it belongs to.
CREATE TABLE IF NOT EXISTS api_tokens (
    id            SERIAL PRIMARY KEY,
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name          TEXT NOT NULL,
    token_hash    TEXT NOT NULL UNIQUE,
    created_at    TEXT DEFAULT CURRENT_TIMESTAMP,
    last_used_at  TEXT,
    revoked_at    TEXT
);

-- The user agreement each person accepts the first time they use the app
-- (game_sheet_core.TERMS_VERSION; the wording is in the React app's
-- TermsGate). terms_version is the version they accepted, so changing the
-- agreement and bumping the version asks everyone again.
ALTER TABLE users ADD COLUMN IF NOT EXISTS terms_version INTEGER;
ALTER TABLE users ADD COLUMN IF NOT EXISTS terms_accepted_at TIMESTAMPTZ;

-- Everything the app has emailed (see mailer.py): one row per send, whether
-- it worked or not. recipients is the list of addresses; body is the text as
-- written (the API hides it for account emails, whose text holds a sign-in link).
CREATE TABLE IF NOT EXISTS email_log (
    id           SERIAL PRIMARY KEY,
    kind         TEXT NOT NULL,   -- message / test / invite / password_reset / notice
    sent_by      INTEGER REFERENCES users(id) ON DELETE SET NULL,
    subject      TEXT NOT NULL,
    body         TEXT NOT NULL,
    division_id  INTEGER REFERENCES divisions(id) ON DELETE SET NULL,
    audience     TEXT,
    recipients   JSONB NOT NULL DEFAULT '[]',
    sent         INTEGER NOT NULL DEFAULT 0,
    failed       INTEGER NOT NULL DEFAULT 0,
    error        TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- One-time links for setting a password: an invitation to a new account, or
-- a reset of a forgotten one. Only the token's hash is stored.
CREATE TABLE IF NOT EXISTS password_tokens (
    id          SERIAL PRIMARY KEY,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash  TEXT NOT NULL UNIQUE,
    purpose     TEXT NOT NULL CHECK (purpose IN ('reset', 'invite')),
    expires_at  TIMESTAMPTZ NOT NULL,
    used_at     TIMESTAMPTZ,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- One photo per player, stored already shrunk (the React app scales it to
-- 400px and re-encodes it as a JPEG before uploading), so a row is a few
-- tens of kilobytes. updated_at doubles as the photo's version: clients
-- re-fetch the image only when it changes.
CREATE TABLE IF NOT EXISTS player_photos (
    player_id     INTEGER PRIMARY KEY REFERENCES players(id) ON DELETE CASCADE,
    content_type  TEXT NOT NULL,
    data          BYTEA NOT NULL,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Who used the React app and what they opened: one row per sign-in
-- ('login') and per page opened ('page'), recorded by the API itself so the
-- counts don't depend on anything running in the browser. path is the page's
-- route with ids collapsed ("/teams/:id"), NULL for a login.
CREATE TABLE IF NOT EXISTS usage_events (
    id          SERIAL PRIMARY KEY,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL CHECK(kind IN ('login', 'page')),
    path        TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS usage_events_created_at ON usage_events (created_at);

-- A named bundle of page access (e.g. "Coach", "Scorer") — assigned to
-- users so an admin configures pages once per role instead of once per
-- person. Replaces the earlier per-user user_pages table: individual page
-- overrides per user turned out to be more bookkeeping than this app's
-- small, role-shaped user base actually needed.
CREATE TABLE IF NOT EXISTS roles (
    id          SERIAL PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    created_at  TEXT DEFAULT CURRENT_TIMESTAMP
);

-- 1/0: a read-only role's users can view their granted pages but can't
-- save/create/delete anything. Added via ALTER (not the CREATE TABLE
-- above) so it reaches an already-existing roles table the same way a
-- fresh one gets it.
ALTER TABLE roles ADD COLUMN IF NOT EXISTS read_only INTEGER NOT NULL DEFAULT 0;

-- 1/0: a role with this set can still see a player's parent contact NAME
-- (first/last) wherever it's shown, but not their phone/email — e.g. a
-- Coach role that should be able to identify whose parent is whose without
-- seeing everyone's personal contact details.
ALTER TABLE roles ADD COLUMN IF NOT EXISTS hide_contact_details INTEGER NOT NULL DEFAULT 0;

-- Which tabs (page keys defined in game_sheet_core.PAGES) a role grants.
CREATE TABLE IF NOT EXISTS role_pages (
    role_id  INTEGER NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
    page     TEXT NOT NULL,
    PRIMARY KEY (role_id, page)
);

-- Deleting a role clears role_id on any user who had it (they simply lose
-- page access until reassigned) rather than blocking the delete.
ALTER TABLE users ADD COLUMN IF NOT EXISTS role_id INTEGER REFERENCES roles(id) ON DELETE SET NULL;

-- Superseded by roles/role_pages (see above) — dropped, not just left
-- unused, so the schema doesn't carry a second, no-longer-read source of
-- truth for page access.
DROP TABLE IF EXISTS user_pages;

-- Handy views for stat lookups

CREATE OR REPLACE VIEW player_goal_stats AS
SELECT
    g.id AS game_id,
    g.side,
    g.scorer_number AS player_number,
    COUNT(*) AS goals
FROM goals g
WHERE g.scorer_number IS NOT NULL AND g.scorer_number <> ''
GROUP BY g.id, g.side, g.scorer_number;

CREATE OR REPLACE VIEW player_assist_stats AS
SELECT game_id, side, player_number, SUM(cnt) AS assists FROM (
    SELECT game_id, side, assist1_number AS player_number, COUNT(*) AS cnt
    FROM goals WHERE assist1_number IS NOT NULL AND assist1_number <> ''
    GROUP BY game_id, side, assist1_number
    UNION ALL
    SELECT game_id, side, assist2_number AS player_number, COUNT(*) AS cnt
    FROM goals WHERE assist2_number IS NOT NULL AND assist2_number <> ''
    GROUP BY game_id, side, assist2_number
) sub
GROUP BY game_id, side, player_number;

-- Standings (points, W/L/OT-W/OT-L, head-to-head tiebreakers) are computed in
-- game_sheet_core.get_standings() rather than a view, since the tiebreak
-- chain needs pairwise comparisons a flat SQL query can't express cleanly.

-- ---------------------------------------------------------------------------
-- Coach ratings -- coaches grade their own players (A-D) on four skills from
-- a texted, no-login link (see game_sheet_core.get_rating_division). The link
-- is a division's rating_token: anyone holding it can pick a team in that
-- division and rate its roster, so it's long and random, and an admin can
-- regenerate or turn it off (NULL). Separate from evaluations, which are an
-- admin's single grade per player with history; these are overwritten in
-- place, one row per (player, division).
-- ---------------------------------------------------------------------------
ALTER TABLE divisions ADD COLUMN IF NOT EXISTS rating_token TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS divisions_rating_token ON divisions (rating_token);

CREATE TABLE IF NOT EXISTS coach_ratings (
    player_id    INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    division_id  INTEGER NOT NULL REFERENCES divisions(id) ON DELETE CASCADE,
    team_id      INTEGER REFERENCES teams(id) ON DELETE SET NULL,
    offense      TEXT CHECK (offense IN ('A', 'B', 'C', 'D')),
    defense      TEXT CHECK (defense IN ('A', 'B', 'C', 'D')),
    speed        TEXT CHECK (speed IN ('A', 'B', 'C', 'D')),
    aggression   TEXT CHECK (aggression IN ('A', 'B', 'C', 'D')),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (player_id, division_id)
);

-- A team's ratings are "submitted" (shown locked, with an Edit button) once
-- its coach presses Submit; Edit clears this row until they submit again.
CREATE TABLE IF NOT EXISTS coach_rating_submissions (
    team_id       INTEGER PRIMARY KEY REFERENCES teams(id) ON DELETE CASCADE,
    submitted_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Goaltending: added after the first four skills, so it's an ALTER here.
ALTER TABLE coach_ratings ADD COLUMN IF NOT EXISTS goaltending TEXT CHECK (goaltending IN ('A', 'B', 'C', 'D'));
