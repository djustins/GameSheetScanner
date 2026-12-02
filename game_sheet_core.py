#!/usr/bin/env python3
"""
game_sheet_core.py

Framework-agnostic core for the Team Pittsburgh Ball Hockey game sheet
pipeline: calling Claude for handwriting extraction, computing the game
winner, splitting multi-page PDFs, and reading/writing the PostgreSQL
database.

Nothing here depends on a CLI (argparse/input/print), a GUI (tkinter), or a
web framework (Streamlit/Flask) — it's the shared logic that every front end
(terminal scripts today, a Streamlit app now, a Flask app later) builds on.
"""

import base64
import difflib
import functools
import hashlib
import json
import mimetypes
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

import anthropic
import bcrypt
import psycopg2
from dotenv import load_dotenv
from pypdf import PdfReader, PdfWriter

# Load variables from a local .env file (e.g. DATABASE_URL, ANTHROPIC_API_KEY)
# into the process environment, so every front end that imports this module
# (app.py, process_game_sheet.py, edit_game.py, scripts/migrate_*.py) picks
# them up without each having to remember to load it separately. Never
# overrides a variable that's already set in the real environment (e.g. one
# exported by the shell or set by a deployment platform), so .env is purely
# a local-dev convenience and production config always wins.
load_dotenv()

# Type-hint alias only (a plain psycopg2 connection, wrapped by _ConnWrapper
# below at runtime) — kept as a string so this module doesn't need
# psycopg2.extensions imported just for annotations.
PGConnection = "psycopg2.extensions.connection"

SCHEMA_PATH = Path(__file__).parent / "schema_postgres.sql"
MODEL = "claude-sonnet-4-6"
SUPPORTED_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".gif"}


def _utcnow() -> datetime:
    """The current UTC time, as a naive datetime — every deleted_at/
    created_at timestamp in this file is stored (as TEXT) and compared
    without a timezone suffix, so this stays consistent with every existing
    stored value rather than switching format for new ones only.
    datetime.utcnow() itself is deprecated; this is the replacement its own
    deprecation warning points to, minus the tzinfo this file doesn't use."""
    return datetime.now(timezone.utc).replace(tzinfo=None)

# Canonical age groups and their category, independent of season/year.
AGE_GROUPS = {
    "Chipmunk": "U8",
    "Penguin": "U10",
    "Beaver": "U12",
    "Cadet": "U15",
    "Super Cadet": "U20",
    "Freshman": "U20",
}

EXTRACTION_PROMPT = """You are transcribing a handwritten "Team Pittsburgh Ball Hockey Game Sheet".

Read the image carefully and return ONLY a JSON object (no markdown fences, no commentary)
matching this exact structure:

{
  "game_date": "string as written, e.g. 7/14/26",
  "division": "string",
  "home_team": "string",
  "home_color": "string",
  "home_final_score": integer or null,
  "away_team": "string",
  "away_color": "string",
  "away_final_score": integer or null,
  "goals": [
    {"side": "home"|"away", "scorer_number": "string", "assist1_number": "string or null",
     "assist2_number": "string or null", "period": "string or null", "time": "string or null"}
  ],
  "penalties": [
    {"side": "home"|"away", "player_number": "string", "penalty_type": "string",
     "period": "string or null", "time": "string or null"}
  ],
  "shootout_attempts": [
    {"side": "home"|"away", "round": integer, "player_number": "string", "scored": true|false}
  ]
}

Rules:
- Only include rows that actually have handwritten data. Skip blank rows entirely.
- In the Shootout section, a CIRCLED player number means that attempt SCORED (scored: true).
  An un-circled number in that grid means the attempt did NOT score (scored: false).
- Player numbers, scores, and times should be transcribed exactly as written, digit by digit.
  If a character is truly illegible, use "?" for that field rather than guessing.
- "home_final_score" and "away_final_score" come from the "Final Score" boxes at the top.
- Return valid JSON only.
"""

# Identity fields (team names, player names, division) are stored lowercase so
# handwriting-recognition case variants ("BLUes" vs "Blues") are always the
# same identity instead of silently becoming a second team/player. They're
# title-cased back for display — see normalize_text()/display_text() below.


def normalize_text(s: str | None) -> str | None:
    """Storage form for an identity field: trimmed and lowercased."""
    if s is None:
        return None
    s = s.strip()
    return s.lower() if s else s


_MC_PREFIX_RE = re.compile(r"\bMc([a-z])")


def average_age(birth_dates: list[str | None], as_of: date | None = None) -> tuple[int, int, int] | None:
    """Average age of the people with these (ISO) birth dates, as of
    `as_of` (default today), to the day: (years, months, days) from their
    average birth date. Blank or unparseable dates are left out; None if
    none are usable."""
    ordinals = []
    for birth_date in birth_dates:
        try:
            ordinals.append(date.fromisoformat(normalize_date(birth_date) or "").toordinal())
        except ValueError:
            continue
    if not ordinals:
        return None
    born = date.fromordinal(round(sum(ordinals) / len(ordinals)))
    as_of = as_of or date.today()
    months = (as_of.year - born.year) * 12 + as_of.month - born.month
    if as_of.day < born.day:
        months -= 1
    # Day count from the last "monthly birthday" on or before as_of; a birth
    # day past the end of that month (e.g. the 31st) falls on its last day.
    anchor_year, anchor_month = divmod(born.year * 12 + born.month - 1 + months, 12)
    anchor_month += 1
    last_day = (date(anchor_year + anchor_month // 12, anchor_month % 12 + 1, 1) - timedelta(days=1)).day
    anchor = date(anchor_year, anchor_month, min(born.day, last_day))
    return months // 12, months % 12, (as_of - anchor).days


def format_age(age: tuple[int, int, int] | None) -> str:
    """An average_age result as shown, e.g. "9y 4m 12d"."""
    return "—" if age is None else f"{age[0]}y {age[1]}m {age[2]}d"


def display_text(s: str | None) -> str | None:
    """Presentation form for an identity field: title-cased for display,
    with one correction str.title() alone gets wrong: a "Mc" surname
    prefix (McDavid, McDonald, McGregor) only gets its own first letter
    capitalized by title() — it treats a contiguous run of letters as one
    word, so "mcdavid" comes out "Mcdavid", not "McDavid". This
    re-capitalizes the letter right after "Mc" to fix that specific,
    reliably-a-name-prefix pattern.

    Deliberately doesn't attempt the same for "Mac": unlike "Mc", "Mac" is
    also the start of plenty of ordinary words/names (Macy, Mack, Macomb,
    machine), so guessing there would trade this one predictable wrong
    capitalization for a different, less predictable one — no fix, rather
    than a worse one."""
    if not s:
        return s
    return _MC_PREFIX_RE.sub(lambda m: "Mc" + m.group(1).upper(), s.title())


# Game dates are stored as ISO 'YYYY-MM-DD' so they sort/compare correctly
# (a plain "7/14/26" string doesn't), and shown back as M/D/YYYY.
_DATE_INPUT_FORMATS = [
    "%m/%d/%y", "%m/%d/%Y", "%Y-%m-%d", "%m-%d-%y", "%m-%d-%Y", "%m.%d.%y", "%m.%d.%Y",
]


def normalize_date(s: str | None) -> str | None:
    """Storage form for game_date: ISO 'YYYY-MM-DD'. Falls back to the
    trimmed original string if it doesn't match a recognized format, rather
    than losing/corrupting unusual handwriting-extraction results.

    A spreadsheet date cell (birth date, an imported schedule's date
    column) often round-trips through pandas/openpyxl as a full timestamp
    string ("2015-08-11 00:00:00" or "2015-08-11T00:00:00") even when only
    the date matters — the time-of-day component, always midnight for a
    plain date cell, is dropped before matching against the formats above
    rather than making the whole value fail to parse and fall through
    unchanged."""
    if not s:
        return s
    s = s.strip()
    date_part = re.split(r"[ T]", s, maxsplit=1)[0]
    # Tries the date-only portion first (the common case for a spreadsheet
    # timestamp), then the untouched original -- redundant work when there
    # was nothing to split off, but harmless, and simpler than special-
    # casing "nothing to split" separately.
    for candidate in (date_part, s):
        for fmt in _DATE_INPUT_FORMATS:
            try:
                return datetime.strptime(candidate, fmt).strftime("%Y-%m-%d")
            except ValueError:
                continue
    return s


def display_date(s: str | None) -> str | None:
    """Presentation form for game_date: zero-padded MM/DD/YY (e.g.
    "08/29/26"). Passes through unchanged if it isn't in the ISO storage
    format (e.g. an unparsed fallback)."""
    if not s:
        return s
    try:
        d = datetime.strptime(s, "%Y-%m-%d")
        return d.strftime("%m/%d/%y")
    except ValueError:
        return s


def _symmetric_ratio(a: str, b: str) -> float:
    """difflib's SequenceMatcher.ratio() is order-dependent in edge cases —
    e.g. "perun" vs "penguin" scores 0.5 one way and 0.67 the other — because
    its matching-block search seeds from whichever string is passed as seq2.
    Taking the max of both orderings gives a stable similarity score."""
    return max(
        difflib.SequenceMatcher(None, a, b).ratio(),
        difflib.SequenceMatcher(None, b, a).ratio(),
    )


def _best_fuzzy_match(value: str, candidates: list[str], cutoff: float = 0.6) -> str | None:
    """The candidate closest to value by symmetric ratio, or None if nothing
    clears cutoff."""
    scored = [(c, _symmetric_ratio(value.lower(), c.lower())) for c in candidates]
    best = max(scored, key=lambda cs: cs[1], default=None)
    return best[0] if best and best[1] >= cutoff else None


def match_age_group(value: str | None) -> str | None:
    """Best-effort match of free text (extraction/typos/case) to a known age
    group name from AGE_GROUPS, e.g. "Pegin" -> "Penguin". Returns None if
    nothing is a close enough match — callers should keep the original text
    in that case rather than lose it."""
    if not value or not value.strip():
        return None
    value = value.strip()
    names = list(AGE_GROUPS)
    exact = next((n for n in names if n.lower() == value.lower()), None)
    if exact:
        return exact
    return _best_fuzzy_match(value, names)


def normalize_division(value: str | None) -> str | None:
    """Storage form for the division field: auto-corrected to the closest
    known age group (e.g. "Pegin" -> "penguin") when there's a confident
    match, else just lowercased/trimmed like any other identity field so
    unrecognized text isn't lost."""
    matched = match_age_group(value)
    return normalize_text(matched) if matched else normalize_text(value)


def match_team_name(
    conn: PGConnection, division_id: int, value: str | None, existing_teams: list[str] | None = None,
) -> str | None:
    """Best-effort match of free text (extraction/typos) to a team already in
    this division, e.g. "Avachale" -> "Avalanche". Returns None if there's no
    confident match (including when this division has no teams yet).

    `existing_teams` lets a caller matching many values against the same
    division (e.g. list_schedule, once per scheduled game) pass the team
    list in once instead of this re-querying it — unchanging within that
    caller — on every single call."""
    if not value or not value.strip():
        return None
    value = value.strip()
    if existing_teams is None:
        existing_teams = [
            row[0] for row in conn.execute(
                "SELECT name FROM teams WHERE division_id = %s", (division_id,)
            ).fetchall()
        ]
    if not existing_teams:
        return None
    exact = next((n for n in existing_teams if n.lower() == value.lower()), None)
    if exact:
        return display_text(exact)
    match = _best_fuzzy_match(value, existing_teams)
    return display_text(match) if match else None


def normalize_team_name(
    conn: PGConnection, division_id: int, value: str | None, existing_teams: list[str] | None = None,
) -> str | None:
    """Storage form for a team name field: auto-corrected to an existing team
    in this division (fuzzy-matched) when there's a confident match, else
    just lowercased/trimmed like any other identity field so unrecognized
    text (e.g. a genuinely new team) isn't lost. `existing_teams` is passed
    straight through to match_team_name — see its docstring."""
    matched = match_team_name(conn, division_id, value, existing_teams=existing_teams)
    return normalize_text(matched) if matched else normalize_text(value)


# ---------------------------------------------------------------------------
# Claude extraction
# ---------------------------------------------------------------------------

def guess_mime(filename: str) -> str | None:
    mime, _ = mimetypes.guess_type(filename)
    return mime


_EXIF_ORIENTATION_TAG = 0x0112


def normalize_image_orientation(data: bytes, mime: str | None) -> bytes:
    """Bake a photo's EXIF orientation tag into its actual pixel data. Phone
    cameras commonly save a sideways/upside-down sensor image plus an EXIF
    tag saying how to rotate it for display — a phone gallery or browser
    applies that automatically, but Claude's vision only sees the raw,
    un-rotated pixels, which makes handwriting much harder to read. Passes
    everything else (PDFs, images with no orientation tag) through
    unchanged, and never raises — a rotation nicety shouldn't block
    extraction if something about the image is unusual."""
    if mime not in ("image/jpeg", "image/png", "image/webp"):
        return data
    try:
        from PIL import Image, ImageOps

        img = Image.open(BytesIO(data))
        if img.getexif().get(_EXIF_ORIENTATION_TAG, 1) == 1:
            return data
        transposed = ImageOps.exif_transpose(img)
        buf = BytesIO()
        transposed.save(buf, format=img.format)
        return buf.getvalue()
    except Exception:
        return data


def build_content_block(data: bytes, mime: str | None) -> dict:
    """Build an Anthropic API content block (image or document) from raw bytes."""
    if mime in ("image/png", "image/jpeg", "image/webp"):
        data = normalize_image_orientation(data, mime)
    b64 = base64.standard_b64encode(data).decode("utf-8")
    if mime == "application/pdf":
        return {"type": "document", "source": {"type": "base64", "media_type": mime, "data": b64}}
    elif mime in ("image/png", "image/jpeg", "image/webp", "image/gif"):
        return {"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}}
    else:
        raise ValueError(f"Unsupported file type (mime={mime}). Use PDF, PNG, or JPG.")


def load_file_as_content_block(path: Path) -> dict:
    """Convenience wrapper for on-disk files."""
    return build_content_block(path.read_bytes(), guess_mime(str(path)))


def extract_game_sheet(client: anthropic.Anthropic, content_block: dict) -> dict:
    response = client.messages.create(
        model=MODEL,
        max_tokens=4000,
        messages=[
            {
                "role": "user",
                "content": [
                    content_block,
                    {"type": "text", "text": EXTRACTION_PROMPT},
                ],
            }
        ],
    )
    text = "".join(block.text for block in response.content if block.type == "text").strip()
    # Strip stray markdown fences if the model adds them despite instructions
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:]
    return json.loads(text)


# ---------------------------------------------------------------------------
# Game logic
# ---------------------------------------------------------------------------

def shootout_winner(shootout_attempts: list[dict]) -> str | None:
    """'home'/'away' if the shootout has a decisive winner (more scored
    attempts on that side), else None — no attempts, or the recorded
    attempts are themselves tied (incomplete/not fully transcribed)."""
    home_so = sum(1 for s in shootout_attempts if s.get("side") == "home" and s.get("scored"))
    away_so = sum(1 for s in shootout_attempts if s.get("side") == "away" and s.get("scored"))
    if home_so > away_so:
        return "home"
    if away_so > home_so:
        return "away"
    return None


def compute_winner(data: dict) -> str | None:
    """Determine the game winner: 'home', 'away', or 'tie'. If there are
    shootout attempts, the shootout decides it whenever the final score is
    consistent with that: either a true regulation tie (shootout tracked
    entirely separately), or the shootout winner's score exactly one goal
    ahead — the common real-world box-score convention of showing a
    shootout winner as e.g. "5-4" rather than the true 4-4 tie. Otherwise
    falls back to a plain score comparison. Returns None if scores aren't
    both known yet."""
    home = data.get("home_final_score")
    away = data.get("away_final_score")
    if home is None or away is None:
        return None

    shootout = data.get("shootout_attempts") or []
    if shootout:
        so_winner = shootout_winner(shootout)
        if so_winner == "home" and home - away in (0, 1):
            return "home"
        if so_winner == "away" and away - home in (0, 1):
            return "away"

    if home > away:
        return "home"
    if away > home:
        return "away"
    return "tie"


def resolve_winner(data: dict) -> str | None:
    """The winner to actually store: an explicit override in data["winner"] takes
    precedence (e.g. a manual correction), otherwise it's computed from scores."""
    winner = data.get("winner")
    if winner in ("home", "away", "tie"):
        return winner
    return compute_winner(data)


def validate_shootout(data: dict):
    """Raise ValueError if shootout attempts are recorded but don't
    reconcile with the score: either regulation must have actually ended
    tied, or the score must show the shootout winner exactly one goal
    ahead (the standard box-score convention, e.g. "5-4" for a game that
    was really 4-4 before the shootout) — and the shootout itself must
    actually have a winner. Without this check, a real mismatch (e.g. a
    typo in the score, or shootout rows left over from correcting a game
    that used to be tied) would silently fall through compute_ot_result()
    as "no shootout decided this", counting it as a plain regulation
    win/loss instead of the separate shootout win/loss it actually is."""
    shootout = data.get("shootout_attempts") or []
    if not shootout:
        return
    home = data.get("home_final_score")
    away = data.get("away_final_score")
    if home is not None and away is not None and abs(home - away) > 1:
        raise ValueError(
            "Shootout attempts are recorded, but the score is more than one goal apart — "
            "a shootout only happens after a tied game (the final score may show the "
            "winner with one bonus goal added, e.g. 5-4, but not more than that). Fix the "
            "score, or remove the shootout attempts if this game wasn't actually decided by one."
        )
    if shootout_winner(shootout) is None:
        raise ValueError(
            "Shootout attempts are recorded, but the shootout itself doesn't show a winner — "
            "check which attempts were marked as scored before saving."
        )


def compute_ot_result(data: dict) -> tuple[str | None, str | None]:
    """Return (ot_winner, ot_loser) — 'home'/'away' each — if the game was
    decided by a shootout (the score is consistent with a tie, per
    compute_winner()'s rules, and there are shootout attempts), else
    (None, None). Used to award shootout-loss points distinctly from a
    regulation loss."""
    winner = resolve_winner(data)
    if winner not in ("home", "away"):
        return None, None
    shootout = data.get("shootout_attempts") or []
    if not shootout:
        return None, None
    home = data.get("home_final_score") or 0
    away = data.get("away_final_score") or 0
    if abs(home - away) > 1:
        return None, None
    loser = "away" if winner == "home" else "home"
    return winner, loser


# ---------------------------------------------------------------------------
# PDF splitting
# ---------------------------------------------------------------------------

def split_pdf_bytes(data: bytes) -> list[bytes]:
    """Split multi-page PDF bytes into single-page PDF byte blobs. Returns
    [data] unchanged if it's already a single page."""
    reader = PdfReader(BytesIO(data))
    if len(reader.pages) <= 1:
        return [data]

    pages = []
    for page in reader.pages:
        writer = PdfWriter()
        writer.add_page(page)
        buf = BytesIO()
        writer.write(buf)
        pages.append(buf.getvalue())
    return pages


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------


class _ConnWrapper:
    """Wraps a psycopg2 connection with the sqlite3-style `conn.execute(...)`
    shortcut (opening a fresh cursor per call and returning it so
    `.fetchall()`/`.fetchone()` can be chained directly) that every query in
    this file is already written against. Ported from sqlite3, where that
    shortcut is built in — psycopg2 requires an explicit cursor. This keeps
    the ~130 query call sites in this file unchanged in shape; only their
    `?` placeholders become `%s` and a handful of call sites that relied on
    sqlite3-only features (`cur.lastrowid`, `conn.total_changes`) are
    rewritten to use `RETURNING` instead."""

    def __init__(self, pg_conn):
        # psycopg2 defaults to autocommit=False, so even a plain SELECT
        # opens an implicit transaction that stays open ("idle in
        # transaction") until something calls commit() — which read-only
        # functions in this file never do. Since one connection is cached
        # per browser session and reused for the session's whole lifetime,
        # that left sessions sitting idle-in-transaction for hours between
        # writes, which can block schema-changing DDL (ALTER TABLE, etc.)
        # from ever acquiring its lock. Autocommit makes every statement
        # its own transaction, closing that gap; nothing here relies on
        # rolling back a multi-statement batch (see .rollback() below —
        # it's never actually called anywhere in this codebase).
        pg_conn.autocommit = True
        self._conn = pg_conn

    def execute(self, sql: str, params=()):
        cur = self._conn.cursor()
        cur.execute(sql, params)
        return cur

    def cursor(self):
        return self._conn.cursor()

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()


def _apply_schema(conn: _ConnWrapper):
    """Run schema_postgres.sql's CREATE TABLE/VIEW IF NOT EXISTS statements.
    psycopg2 has no equivalent of sqlite3's executescript() (multi-statement
    exec in one call), so this strips `--` line comments (several of which
    contain a literal ';', e.g. "soft-deleted; purged 30 days later" — left
    in, a naive split would break a CREATE TABLE mid-statement there) and
    then splits what's left on top-level `;` — safe here since the schema
    file has no semicolons inside string literals or function bodies."""
    lines = []
    for line in SCHEMA_PATH.read_text().splitlines():
        comment_at = line.find("--")
        lines.append(line[:comment_at] if comment_at != -1 else line)
    for statement in "\n".join(lines).split(";"):
        statement = statement.strip()
        if statement:
            conn.execute(statement)
    conn.commit()


def _apply_evaluation_audit(conn: _ConnWrapper):
    """A database-level audit trail for evaluations: every UPDATE or DELETE
    (from either app, the API, a one-off script, or a cascade -- e.g. a
    purged division or player) copies the row's previous values into
    evaluations_audit first, so a grade can never be silently lost again.
    Set up here rather than in schema_postgres.sql because _apply_schema
    splits on ';', which a function body contains. Idempotent."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS evaluations_audit (
            audit_id      SERIAL PRIMARY KEY,
            action        TEXT NOT NULL,              -- UPDATE | DELETE
            changed_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
            evaluation_id INTEGER NOT NULL,
            player_id     INTEGER,
            division_id   INTEGER,
            team_id       INTEGER,
            grade         TEXT,                       -- the value before the change
            new_grade     TEXT,                       -- after, for an UPDATE
            created_at    TEXT
        )""")
    conn.execute("""
        CREATE OR REPLACE FUNCTION evaluations_audit_fn() RETURNS trigger AS $$
        BEGIN
            INSERT INTO evaluations_audit
                (action, evaluation_id, player_id, division_id, team_id, grade, new_grade, created_at)
            VALUES (TG_OP, OLD.id, OLD.player_id, OLD.division_id, OLD.team_id, OLD.grade,
                    CASE WHEN TG_OP = 'UPDATE' THEN NEW.grade END, OLD.created_at);
            RETURN NULL;
        END;
        $$ LANGUAGE plpgsql""")
    conn.execute("DROP TRIGGER IF EXISTS evaluations_audit_trg ON evaluations")
    conn.execute(
        "CREATE TRIGGER evaluations_audit_trg AFTER UPDATE OR DELETE ON evaluations "
        "FOR EACH ROW EXECUTE FUNCTION evaluations_audit_fn()"
    )
    conn.commit()


def list_evaluation_audit(conn: PGConnection, player_id: int | None = None) -> list[dict]:
    """Erased or overwritten evaluations, newest first (see
    _apply_evaluation_audit), optionally for one player."""
    where = "WHERE a.player_id = %s" if player_id is not None else ""
    rows = conn.execute(
        f"""SELECT a.audit_id, a.action, a.changed_at, a.evaluation_id, a.player_id,
                   p.first_name, p.last_name, a.division_id, a.grade, a.new_grade, a.created_at
            FROM evaluations_audit a LEFT JOIN players p ON p.id = a.player_id
            {where} ORDER BY a.changed_at DESC, a.audit_id DESC""",
        (player_id,) if player_id is not None else (),
    ).fetchall()
    cols = ["audit_id", "action", "changed_at", "evaluation_id", "player_id", "first_name", "last_name",
            "division_id", "grade", "new_grade", "created_at"]
    return [dict(zip(cols, r)) for r in rows]


def full_name(first_name: str | None, last_name: str | None) -> str:
    """Display name from first/last, e.g. for players/coaches — skips a
    missing last name rather than leaving a trailing space."""
    return " ".join(part for part in (first_name, last_name) if part)


def split_full_name(name: str | None) -> tuple[str, str | None]:
    """Best-effort split of a single "Full Name" string into (first, last),
    on the first space — used for one-time data migration (see
    _migrate_legacy_names) and by scripts/import_summer_player_list.py,
    whose source spreadsheet only has one name column per player/coach."""
    parts = (name or "").strip().split(None, 1)
    if not parts:
        return "", None
    if len(parts) == 1:
        return parts[0], None
    return parts[0], parts[1]


def _column_exists(conn: PGConnection, table: str, column: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM information_schema.columns WHERE table_name = %s AND column_name = %s",
        (table, column),
    ).fetchone()
    return row is not None


def _migrate_legacy_names(conn: PGConnection):
    """One-time backfill: players and coaches used to store a single `name`
    column; first_name/last_name/nickname (see schema_postgres.sql) replaced
    it. Splits any not-yet-migrated `name` value into first_name/last_name
    and drops the column once every row is converted. Safe to call on every
    startup — a no-op as soon as `name` is gone, which the raw schema file
    can't express on its own (its statement-splitter can't handle the
    conditional logic a real migration needs — see _apply_schema)."""
    for table in ("players", "coaches"):
        if not _column_exists(conn, table, "name"):
            continue
        rows = conn.execute(f"SELECT id, name FROM {table} WHERE first_name IS NULL").fetchall()
        for row_id, name in rows:
            first, last = split_full_name(name)
            conn.execute(
                f"UPDATE {table} SET first_name = %s, last_name = %s WHERE id = %s", (first, last, row_id)
            )
        conn.execute(f"ALTER TABLE {table} DROP COLUMN name")
        conn.commit()


def init_db(dsn: str) -> _ConnWrapper:
    """Connect to the Postgres database identified by dsn (a full connection
    string / DSN, e.g. "postgresql://user:pass@host:port/dbname?sslmode=require"),
    ensure the schema exists, and purge any long-expired soft-deleted
    divisions (see purge_expired_divisions)."""
    conn = _ConnWrapper(psycopg2.connect(dsn))
    _apply_schema(conn)
    _apply_evaluation_audit(conn)
    _migrate_legacy_names(conn)
    backfill_player_parents(conn)
    purge_expired_divisions(conn)
    return conn


def connect(dsn: str) -> _ConnWrapper:
    """A plain connection with none of init_db's one-time setup (schema
    creation, migrations, backfill, purge) — for a caller that opens many
    short-lived connections against a database some other caller has
    already run init_db against at least once (e.g. api.py, opening one
    connection per request), where repeating that setup on every single
    connection would be wasted work rather than a one-time cost."""
    return _ConnWrapper(psycopg2.connect(dsn))


def get_setting(conn: PGConnection, key: str) -> str | None:
    """A durable (survives a restart) app-level preference, e.g. the
    last-selected Working Division — stored in the database itself rather
    than session state, which resets every new browser session."""
    row = conn.execute("SELECT value FROM app_settings WHERE key = %s", (key,)).fetchone()
    return row[0] if row else None


def set_setting(conn: PGConnection, key: str, value: str):
    conn.execute(
        "INSERT INTO app_settings (key, value) VALUES (%s, %s) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Roles, users & per-page permissions (who can log into the app — distinct
# from players/coaches, who's on a roster)
# ---------------------------------------------------------------------------

# Every page/tab a user could be granted access to (via a role), keyed the
# same way the app's tabs are. Kept here (not just in app.py) so CLI tooling
# (scripts/manage_users.py) validates against the same set without
# duplicating it, and so it can't silently drift out of sync with app.py.
PAGES = {
    "process": "Games → Import Scoresheets",
    "edit": "Games → Manage Games",
    "schedule": "Games → Schedule & Results",
    "standings": "Stats & Standings → Standings",
    "stats": "Stats & Standings → Player Stats",
    "rosters": "Teams → Team Rosters",
    "teams": "Teams → Teams",
    "players": "All Players",
    "coaches": "Coaches",
    "divisions": "Divisions",
    "draft": "Teams → Draft",
    "parents": "All Parents",
}


def _hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("ascii")


def _check_password(password: str, password_hash: str) -> bool:
    return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))


# --- Roles: a named bundle of page access, assigned to users -----------------

def list_role_pages(conn: PGConnection, role_id: int | None) -> list[str]:
    if role_id is None:
        return []
    rows = conn.execute("SELECT page FROM role_pages WHERE role_id = %s", (role_id,)).fetchall()
    return [r[0] for r in rows]


def set_role_pages(conn: PGConnection, role_id: int, pages: list[str]):
    conn.execute("DELETE FROM role_pages WHERE role_id = %s", (role_id,))
    for page in pages:
        conn.execute("INSERT INTO role_pages (role_id, page) VALUES (%s, %s)", (role_id, page))
    conn.commit()


def list_roles(conn: PGConnection) -> list[dict]:
    rows = conn.execute("SELECT id, name, read_only, hide_contact_details FROM roles ORDER BY name").fetchall()
    roles = [
        {"id": r[0], "name": r[1], "read_only": bool(r[2]), "hide_contact_details": bool(r[3])} for r in rows
    ]
    for role in roles:
        role["pages"] = list_role_pages(conn, role["id"])
    return roles


def get_role(conn: PGConnection, role_id: int) -> dict | None:
    row = conn.execute(
        "SELECT id, name, read_only, hide_contact_details FROM roles WHERE id = %s", (role_id,)
    ).fetchone()
    if not row:
        return None
    return {
        "id": row[0], "name": row[1], "read_only": bool(row[2]), "hide_contact_details": bool(row[3]),
        "pages": list_role_pages(conn, row[0]),
    }


def add_role(
    conn: PGConnection, name: str, pages: list[str] | None = None,
    read_only: bool = False, hide_contact_details: bool = False,
) -> int:
    cur = conn.execute(
        "INSERT INTO roles (name, read_only, hide_contact_details) VALUES (%s, %s, %s) RETURNING id",
        (name.strip(), int(read_only), int(hide_contact_details)),
    )
    role_id = cur.fetchone()[0]
    conn.commit()
    if pages:
        set_role_pages(conn, role_id, pages)
    return role_id


def update_role(
    conn: PGConnection, role_id: int, name: str | None = None, pages: list[str] | None = None,
    read_only: bool | None = None, hide_contact_details: bool | None = None,
):
    if name is not None:
        conn.execute("UPDATE roles SET name = %s WHERE id = %s", (name.strip(), role_id))
        conn.commit()
    if read_only is not None:
        conn.execute("UPDATE roles SET read_only = %s WHERE id = %s", (int(read_only), role_id))
        conn.commit()
    if hide_contact_details is not None:
        conn.execute("UPDATE roles SET hide_contact_details = %s WHERE id = %s", (int(hide_contact_details), role_id))
        conn.commit()
    if pages is not None:
        set_role_pages(conn, role_id, pages)


def delete_role(conn: PGConnection, role_id: int):
    # Any user with this role loses it (role_id -> NULL, ON DELETE SET NULL)
    # rather than the delete being blocked.
    conn.execute("DELETE FROM roles WHERE id = %s", (role_id,))
    conn.commit()


# --- Users --------------------------------------------------------------

def _get_role_flags(conn: PGConnection, role_id: int | None) -> tuple[bool, bool]:
    """(read_only, hide_contact_details) for a role, or (False, False) if
    role_id is None — the defaults for a user with no role assigned."""
    if role_id is None:
        return False, False
    row = conn.execute(
        "SELECT read_only, hide_contact_details FROM roles WHERE id = %s", (role_id,)
    ).fetchone()
    return (bool(row[0]), bool(row[1])) if row else (False, False)


# The user agreement's version. Bump it when the agreement's wording changes
# in a way people should agree to again (the text lives in the React app's
# TermsGate component): everyone is then asked once more.
TERMS_VERSION = 1


def accept_terms(conn: PGConnection, user_id: int) -> None:
    """Records that this user agreed to the current user agreement, now."""
    conn.execute(
        "UPDATE users SET terms_version = %s, terms_accepted_at = now() WHERE id = %s", (TERMS_VERSION, user_id)
    )
    conn.commit()


def list_users(conn: PGConnection, include_deleted: bool = False) -> list[dict]:
    where = "" if include_deleted else "WHERE deleted_at IS NULL"
    rows = conn.execute(
        f"""SELECT id, email, display_name, is_admin, role_id, coach_id, deleted_at, terms_version, terms_accepted_at
            FROM users {where} ORDER BY email"""
    ).fetchall()
    # "terms_accepted": whether they've agreed to the *current* user agreement.
    users = [
        {
            "id": r[0], "email": r[1], "display_name": r[2], "is_admin": bool(r[3]),
            "role_id": r[4], "coach_id": r[5], "deleted_at": r[6],
            "terms_accepted": r[7] == TERMS_VERSION,
            "terms_accepted_at": r[8].isoformat() if r[8] else None,
        }
        for r in rows
    ]
    for u in users:
        u["pages"] = list_role_pages(conn, u["role_id"])
        u["read_only"], u["hide_contact_details"] = _get_role_flags(conn, u["role_id"])
    return users


# --- Usage log: who signed in to the React app and which pages they opened ---

def record_usage(conn: PGConnection, user_id: int, kind: str, path: str | None = None) -> None:
    """Logs one sign-in (kind "login") or one page opened (kind "page").
    A page's path is stored as its route, without the query string and with
    ids collapsed ("/teams/12?division=3" -> "/teams/:id"), so every team's
    roster page counts as the same page."""
    if path is not None:
        path = re.sub(r"/\d+(?=/|$)", "/:id", path.split("?", 1)[0].split("#", 1)[0]).rstrip("/") or "/"
        path = path[:200]
    conn.execute("INSERT INTO usage_events (user_id, kind, path) VALUES (%s, %s, %s)", (user_id, kind, path))
    conn.commit()


def usage_summary(conn: PGConnection, days: int = 30) -> dict:
    """The last `days` days of the usage log, three ways: per user (sign-ins,
    pages opened, days active, last seen), per page (times opened, by how
    many different people), and per day (people active, pages opened). Days
    are Pittsburgh's, not UTC's, so an evening's use isn't split in two."""
    since = "created_at >= now() - make_interval(days => %s)"
    local_day = "(created_at AT TIME ZONE 'America/New_York')::date"
    users = conn.execute(
        f"""SELECT u.id, u.email, u.display_name,
                   COUNT(*) FILTER (WHERE e.kind = 'login'),
                   COUNT(*) FILTER (WHERE e.kind = 'page'),
                   COUNT(DISTINCT {local_day.replace("created_at", "e.created_at")}),
                   MAX(e.created_at)
            FROM usage_events e JOIN users u ON u.id = e.user_id
            WHERE {since.replace("created_at", "e.created_at")}
            GROUP BY u.id, u.email, u.display_name
            ORDER BY MAX(e.created_at) DESC""",
        (days,),
    ).fetchall()
    pages = conn.execute(
        f"""SELECT path, COUNT(*), COUNT(DISTINCT user_id) FROM usage_events
            WHERE kind = 'page' AND {since} GROUP BY path ORDER BY COUNT(*) DESC, path""",
        (days,),
    ).fetchall()
    by_day = conn.execute(
        f"""SELECT {local_day}, COUNT(DISTINCT user_id), COUNT(*) FILTER (WHERE kind = 'page'),
                   COUNT(*) FILTER (WHERE kind = 'login')
            FROM usage_events WHERE {since} GROUP BY 1 ORDER BY 1 DESC""",
        (days,),
    ).fetchall()
    return {
        "days": days,
        "users": [
            {
                "user_id": r[0], "email": r[1], "display_name": r[2], "logins": r[3], "page_views": r[4],
                "days_active": r[5], "last_seen": r[6].isoformat(),
            }
            for r in users
        ],
        "pages": [{"path": r[0], "views": r[1], "users": r[2]} for r in pages],
        "by_day": [
            {"date": r[0].isoformat(), "users": r[1], "page_views": r[2], "logins": r[3]} for r in by_day
        ],
    }


def get_user_by_email(conn: PGConnection, email: str) -> dict | None:
    row = conn.execute(
        "SELECT id, email, password_hash, display_name, is_admin, role_id, coach_id, deleted_at, "
        "terms_version, terms_accepted_at FROM users WHERE email = %s",
        (email.strip().lower(),),
    ).fetchone()
    if not row:
        return None
    return {
        "id": row[0], "email": row[1], "password_hash": row[2], "display_name": row[3],
        "is_admin": bool(row[4]), "role_id": row[5], "coach_id": row[6], "deleted_at": row[7],
        "terms_accepted": row[8] == TERMS_VERSION, "terms_accepted_at": row[9].isoformat() if row[9] else None,
    }


def verify_login(conn: PGConnection, email: str, password: str) -> dict | None:
    """Returns the user dict (password hash stripped) plus their permitted
    pages, read_only, and hide_contact_details flags (all derived from
    their role; the defaults below if they have none) if email/password
    match an active account, else None. Deliberately doesn't tell the
    caller whether the email exists vs. the password was wrong — same
    generic failure either way, so a login form can't be used to enumerate
    registered emails."""
    user = get_user_by_email(conn, email)
    if not user or user["deleted_at"] is not None:
        return None
    if not _check_password(password, user["password_hash"]):
        return None
    user.pop("password_hash")
    user["pages"] = list_role_pages(conn, user["role_id"])
    user["read_only"], user["hide_contact_details"] = _get_role_flags(conn, user["role_id"])
    return user


def get_user(conn: PGConnection, user_id: int) -> dict | None:
    return {u["id"]: u for u in list_users(conn, include_deleted=True)}.get(user_id)


def _user_auth_context(conn: PGConnection, user_id: int) -> dict | None:
    """The same shape verify_login returns (password hash never included),
    for an already-known, still-active user id — used by verify_api_token
    once a token's owner is looked up, so a token carries exactly the same
    pages/read_only/hide_contact_details/is_admin a password login would."""
    user = get_user(conn, user_id)
    if not user or user["deleted_at"] is not None:
        return None
    user = dict(user)
    user["pages"] = list_role_pages(conn, user["role_id"])
    user["read_only"], user["hide_contact_details"] = _get_role_flags(conn, user["role_id"])
    return user


def _hash_api_token(raw_token: str) -> str:
    """API tokens are long, high-entropy random strings (unlike a
    user-chosen password), so a fast SHA-256 hash is enough to keep the raw
    value unrecoverable from a DB leak — no need for bcrypt's deliberately
    slow cost here."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def create_api_token(conn: PGConnection, user_id: int, name: str) -> tuple[int, str]:
    """Creates a new API token for this user and returns (token_id,
    raw_token). The raw value is only ever available here, at creation —
    only its hash is stored (see verify_api_token), so losing it means
    creating a replacement and revoking this one, not recovering it."""
    raw_token = "gst_" + secrets.token_urlsafe(32)
    cur = conn.execute(
        "INSERT INTO api_tokens (user_id, name, token_hash) VALUES (%s, %s, %s) RETURNING id",
        (user_id, name.strip(), _hash_api_token(raw_token)),
    )
    token_id = cur.fetchone()[0]
    conn.commit()
    return token_id, raw_token


def verify_api_token(conn: PGConnection, raw_token: str) -> dict | None:
    """The same dict shape verify_login returns, for a valid, non-revoked
    API token whose owner is still an active user — None otherwise.
    Records last_used_at on success (see list_api_tokens)."""
    row = conn.execute(
        "SELECT id, user_id FROM api_tokens WHERE token_hash = %s AND revoked_at IS NULL",
        (_hash_api_token(raw_token),),
    ).fetchone()
    if row is None:
        return None
    token_id, user_id = row
    user = _user_auth_context(conn, user_id)
    if user is None:
        return None
    conn.execute(
        "UPDATE api_tokens SET last_used_at = %s WHERE id = %s", (_utcnow().isoformat(timespec="seconds"), token_id)
    )
    conn.commit()
    return user


def list_api_tokens(conn: PGConnection, user_id: int) -> list[dict]:
    """This user's own tokens (never the raw value or hash — only
    create_api_token's return value ever carries the raw token), newest
    first, including revoked ones (flagged via revoked_at) so a user can
    see their token history, not just what's currently active."""
    rows = conn.execute(
        """SELECT id, name, created_at, last_used_at, revoked_at FROM api_tokens
           WHERE user_id = %s ORDER BY created_at DESC, id DESC""",
        (user_id,),
    ).fetchall()
    cols = ["id", "name", "created_at", "last_used_at", "revoked_at"]
    return [dict(zip(cols, r)) for r in rows]


def revoke_api_token(conn: PGConnection, token_id: int, user_id: int):
    """Revokes one of this user's own tokens (scoped to user_id so one
    user can never revoke another's by guessing an id)."""
    conn.execute(
        "UPDATE api_tokens SET revoked_at = %s WHERE id = %s AND user_id = %s",
        (_utcnow().isoformat(timespec="seconds"), token_id, user_id),
    )
    conn.commit()


def add_user(
    conn: PGConnection, email: str, password: str, display_name: str | None = None,
    is_admin: bool = False, role_id: int | None = None,
) -> int:
    cur = conn.execute(
        "INSERT INTO users (email, password_hash, display_name, is_admin, role_id) "
        "VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (
            email.strip().lower(), _hash_password(password), (display_name or "").strip() or None,
            int(is_admin), role_id,
        ),
    )
    user_id = cur.fetchone()[0]
    conn.commit()
    return user_id


def update_user(
    conn: PGConnection, user_id: int, display_name: str | None = None, is_admin: bool | None = None,
):
    if display_name is not None:
        conn.execute("UPDATE users SET display_name = %s WHERE id = %s", (display_name.strip() or None, user_id))
    if is_admin is not None:
        conn.execute("UPDATE users SET is_admin = %s WHERE id = %s", (int(is_admin), user_id))
    conn.commit()


def set_user_role(conn: PGConnection, user_id: int, role_id: int | None):
    conn.execute("UPDATE users SET role_id = %s WHERE id = %s", (role_id, user_id))
    conn.commit()


def set_user_coach(conn: PGConnection, user_id: int, coach_id: int | None):
    """Link (or clear) which coach profile this login represents — lets the
    Draft page tell whether a signed-in user is a given team's coach."""
    conn.execute("UPDATE users SET coach_id = %s WHERE id = %s", (coach_id, user_id))
    conn.commit()


def set_user_password(conn: PGConnection, user_id: int, new_password: str):
    conn.execute("UPDATE users SET password_hash = %s WHERE id = %s", (_hash_password(new_password), user_id))
    conn.commit()


def soft_delete_user(conn: PGConnection, user_id: int):
    conn.execute(
        "UPDATE users SET deleted_at = %s WHERE id = %s",
        (_utcnow().isoformat(timespec="seconds"), user_id),
    )
    conn.commit()


def restore_user(conn: PGConnection, user_id: int):
    conn.execute("UPDATE users SET deleted_at = NULL WHERE id = %s", (user_id,))
    conn.commit()


def _merge_duplicate_teams(conn: PGConnection):
    """If case variants (e.g. "Blues" and "BLUes") already created separate
    team rows *within the same division* before storage was normalized, merge
    them into one canonical (lowest id) team so lowercasing teams.name below
    doesn't hit its UNIQUE constraint. Players under a merged-away duplicate
    move to the canonical team; a player number that already exists there is
    dropped rather than kept twice. The same name in a *different* division
    is a different team and is left alone.

    A one-time data-quality pass, not a Postgres/SQLite-specific concern —
    called from the migrate-data-into-Postgres script (see
    scripts/migrate_sqlite_to_postgres.py), not on every app connect."""
    rows = conn.execute("SELECT id, division_id, name FROM teams ORDER BY id").fetchall()
    groups: dict[tuple[int, str], list[int]] = {}
    for team_id, division_id, name in rows:
        groups.setdefault((division_id, (name or "").strip().lower()), []).append(team_id)

    for ids in groups.values():
        if len(ids) <= 1:
            continue
        canonical_id, *duplicate_ids = ids
        for dup_id in duplicate_ids:
            for entry_id, number in conn.execute(
                "SELECT id, number FROM roster_entries WHERE team_id = %s", (dup_id,)
            ).fetchall():
                clash = conn.execute(
                    "SELECT 1 FROM roster_entries WHERE team_id = %s AND number = %s", (canonical_id, number),
                ).fetchone()
                if clash:
                    conn.execute("DELETE FROM roster_entries WHERE id = %s", (entry_id,))
                else:
                    conn.execute("UPDATE roster_entries SET team_id = %s WHERE id = %s", (canonical_id, entry_id))
            conn.execute("DELETE FROM teams WHERE id = %s", (dup_id,))


def _normalize_identity_case(conn: PGConnection):
    """One-time (idempotent) lowercase normalization of identity fields
    already in the database, for rows written before this existed. See
    _merge_duplicate_teams — same "run once during data migration" note."""
    conn.execute("UPDATE games SET home_team = LOWER(TRIM(home_team)) WHERE home_team IS NOT NULL")
    conn.execute("UPDATE games SET away_team = LOWER(TRIM(away_team)) WHERE away_team IS NOT NULL")
    conn.execute("UPDATE games SET division = LOWER(TRIM(division)) WHERE division IS NOT NULL")
    conn.execute("UPDATE teams SET name = LOWER(TRIM(name)) WHERE name IS NOT NULL")
    conn.execute("UPDATE roster_entries SET name = LOWER(TRIM(name)) WHERE name IS NOT NULL")


def _normalize_dates(conn: PGConnection):
    """One-time (idempotent) conversion of existing game_date values to the
    ISO storage format, for rows written before this existed."""
    rows = conn.execute("SELECT id, game_date FROM games WHERE game_date IS NOT NULL").fetchall()
    for game_id, game_date in rows:
        normalized = normalize_date(game_date)
        if normalized != game_date:
            conn.execute("UPDATE games SET game_date = %s WHERE id = %s", (normalized, game_id))


def _fix_division_typos(conn: PGConnection):
    """One-time (idempotent) auto-correction of existing games.division
    values against the known age group list, for rows written before this
    existed (or before the corresponding form field validated it)."""
    rows = conn.execute("SELECT id, division FROM games WHERE division IS NOT NULL").fetchall()
    for row_id, division in rows:
        fixed = normalize_division(division)
        if fixed != division:
            conn.execute("UPDATE games SET division = %s WHERE id = %s", (fixed, row_id))


def _collect_numbers_by_side(data: dict) -> dict[str, set[str]]:
    """Every jersey number appearing in this game's goals/penalties/shootout
    attempts, grouped by 'home'/'away'."""
    numbers: dict[str, set[str]] = {"home": set(), "away": set()}
    for g in data.get("goals", []):
        side = g.get("side")
        if side not in numbers:
            continue
        for key in ("scorer_number", "assist1_number", "assist2_number"):
            n = (g.get(key) or "").strip()
            if n and n != "?":
                numbers[side].add(n)
    for p in data.get("penalties", []):
        side = p.get("side")
        n = (p.get("player_number") or "").strip()
        if side in numbers and n and n != "?":
            numbers[side].add(n)
    for s in data.get("shootout_attempts", []):
        side = s.get("side")
        n = (s.get("player_number") or "").strip()
        if side in numbers and n and n != "?":
            numbers[side].add(n)
    return numbers


def register_players_from_game(conn: PGConnection, data: dict, division_id: int):
    """Auto-add a roster entry (placeholder name "#<number>") for any jersey
    number that shows up in this game's stats but isn't on the roster yet.
    Existing roster entries (and their names) are left untouched. This is a
    roster_entries row only — it isn't linked to a global player profile
    until someone identifies who it is (see link_roster_entry_to_player)."""
    numbers = _collect_numbers_by_side(data)
    for side, team_field in (("home", "home_team"), ("away", "away_team")):
        team_name = data.get(team_field)
        if not team_name or not numbers[side]:
            continue
        team_id = add_team(conn, division_id, team_name)
        for number in numbers[side]:
            conn.execute(
                "INSERT INTO roster_entries (team_id, number, name) VALUES (%s, %s, %s) "
                "ON CONFLICT (team_id, number) DO NOTHING",
                (team_id, number, f"#{number}"),
            )
    conn.commit()


def insert_stat_rows(conn: PGConnection, game_id: int, data: dict):
    """Insert the goals/penalties/shootout_attempts rows for a game. Does not
    commit or touch the games row itself."""
    for g in data.get("goals", []):
        conn.execute(
            """INSERT INTO goals (game_id, side, scorer_number, assist1_number,
                                   assist2_number, period, time)
               VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            (game_id, g.get("side"), g.get("scorer_number"), g.get("assist1_number"),
             g.get("assist2_number"), g.get("period"), g.get("time")),
        )

    for p in data.get("penalties", []):
        conn.execute(
            """INSERT INTO penalties (game_id, side, player_number, penalty_type, period, time)
               VALUES (%s, %s, %s, %s, %s, %s)""",
            (game_id, p.get("side"), p.get("player_number"), p.get("penalty_type"),
             p.get("period"), p.get("time")),
        )

    for s in data.get("shootout_attempts", []):
        conn.execute(
            """INSERT INTO shootout_attempts (game_id, side, round, player_number, scored)
               VALUES (%s, %s, %s, %s, %s)""",
            (game_id, s.get("side"), s.get("round"), s.get("player_number"),
             1 if s.get("scored") else 0),
        )


def insert_game(conn: PGConnection, data: dict, source_file: str, working_division_id: int) -> tuple[int, bool]:
    """Insert a game and its stats. Returns (game_id, already_existed).
    Raises ValueError if the game resolves to a tie — this league always
    resolves a regulation tie with a shootout, so a stored game must have a
    winner. working_division_id anchors the game's year/season; its own
    division/age-group text (which may differ, e.g. a Beaver sheet scanned
    while Penguin is the working division) resolves to that year+season's
    matching division, auto-creating it if needed."""
    division_text = normalize_division(data.get("division"))
    division_id = resolve_division_id(conn, working_division_id, division_text)
    data = {
        **data,
        "game_date": normalize_date(data.get("game_date")),
        "home_team": normalize_team_name(conn, division_id, data.get("home_team")),
        "away_team": normalize_team_name(conn, division_id, data.get("away_team")),
        "division": division_text,
    }
    went_to_shootout = 1 if data.get("shootout_attempts") else 0
    winner = resolve_winner(data)
    if winner == "tie":
        raise ValueError("Games can't end in a tie — add shootout results or correct the score.")
    validate_shootout(data)
    ot_winner, ot_loser = compute_ot_result(data)
    cur = conn.execute(
        """INSERT INTO games
           (game_date, division, division_id, home_team, home_color, home_final_score,
            away_team, away_color, away_final_score, went_to_shootout, winner,
            ot_winner, ot_loser, source_file)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (game_date, home_team, away_team, source_file) DO NOTHING
           RETURNING id""",
        (
            data.get("game_date"), data.get("division"), division_id,
            data.get("home_team"), data.get("home_color"), data.get("home_final_score"),
            data.get("away_team"), data.get("away_color"), data.get("away_final_score"),
            went_to_shootout, winner, ot_winner, ot_loser, source_file,
        ),
    )
    inserted = cur.fetchone()
    already_existed = inserted is None
    if already_existed:
        row = conn.execute(
            "SELECT id FROM games WHERE game_date=%s AND home_team=%s AND away_team=%s AND source_file=%s",
            (data.get("game_date"), data.get("home_team"), data.get("away_team"), source_file),
        ).fetchone()
        game_id = row[0]
    else:
        game_id = inserted[0]

    insert_stat_rows(conn, game_id, data)
    conn.commit()
    register_players_from_game(conn, data, division_id)
    return game_id, already_existed


def list_games(conn: PGConnection, division_id: int) -> list[dict]:
    cols = ["id", "game_date", "division", "home_team", "home_final_score",
            "away_team", "away_final_score", "winner", "ot_winner", "ot_loser", "source_file"]
    rows = conn.execute(
        f"SELECT {', '.join(cols)} FROM games WHERE division_id = %s ORDER BY id", (division_id,)
    ).fetchall()
    games = [dict(zip(cols, row)) for row in rows]
    for g in games:
        g["game_date"] = display_date(g["game_date"])
        g["division"] = display_text(g["division"])
        g["home_team"] = display_text(g["home_team"])
        g["away_team"] = display_text(g["away_team"])
    return games


def find_game_by_source_file(conn: PGConnection, source_file: str) -> dict | None:
    """Return the existing game whose source_file matches, or None. Used to
    warn before re-processing a file that's already been imported."""
    cols = ["id", "game_date", "division", "home_team", "away_team",
            "home_final_score", "away_final_score"]
    row = conn.execute(
        f"SELECT {', '.join(cols)} FROM games WHERE source_file = %s", (source_file,)
    ).fetchone()
    if row is None:
        return None
    g = dict(zip(cols, row))
    g["game_date"] = display_date(g["game_date"])
    g["division"] = display_text(g["division"])
    g["home_team"] = display_text(g["home_team"])
    g["away_team"] = display_text(g["away_team"])
    return g


def import_schedule(conn: PGConnection, division_id: int, schedule_rows: list[dict]) -> int:
    """Persist an uploaded season schedule for this division. Each row needs
    at least "game_date", "home_team", "away_team"; "order", "round",
    "start_time", "end_time", "location", "field" are optional. Upserted by
    (division_id, date, home, away) so re-uploading a corrected CSV updates
    round/time/location in place instead of creating duplicate rows —
    schedules do get revised mid-season. Rows missing date/home/away are
    skipped. Returns how many rows were saved."""
    saved = 0
    for row in schedule_rows:
        date = normalize_date(row.get("game_date"))
        home = normalize_text(row.get("home_team"))
        away = normalize_text(row.get("away_team"))
        if not date or not home or not away:
            continue
        conn.execute(
            """INSERT INTO schedule_games
               (division_id, order_num, round, game_date, home_team, away_team,
                start_time, end_time, location, field)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT(division_id, game_date, home_team, away_team) DO UPDATE SET
                   order_num = excluded.order_num, round = excluded.round,
                   start_time = excluded.start_time, end_time = excluded.end_time,
                   location = excluded.location, field = excluded.field""",
            (
                division_id, row.get("order"), row.get("round"), date, home, away,
                row.get("start_time"), row.get("end_time"), row.get("location"), row.get("field"),
            ),
        )
        saved += 1
    conn.commit()
    return saved


def list_schedule(conn: PGConnection, division_id: int) -> list[dict]:
    """The division's persisted schedule, each row annotated with
    "accounted_for" — whether a stored game shares its date and its two
    teams (regardless of which side is home/away, since a transcribed sheet
    occasionally has them swapped relative to the official schedule).
    Computed fresh against the current games table on every call — no
    caching anywhere in this path — so inserting, editing (including a
    home/away swap), or deleting a game is reflected the moment this is
    called again, without re-uploading the schedule.

    Team names are resolved through the same fuzzy match used for every
    other team-name field (normalize_team_name) before comparing, not
    compared as literal text — the schedule's spelling for a team (e.g.
    "Kings" from the CSV) can otherwise differ just enough from that team's
    actual stored spelling (a first-sheet typo that became canonical, extra
    whitespace, etc.) that an exact-string match silently never fires even
    though the game is plainly right there in the Games tab.

    An unaccounted row also gets "possible_matches": stored games between
    those same two teams whose date doesn't correspond to *any* scheduled
    date for that matchup — i.e. a game that's plainly for this matchup but
    filed under the wrong date (most often a mis-transcribed year), not a
    same-teams rematch that's simply scheduled for later. Surfaced so a
    date-entry typo can be found and fixed rather than guessed at
    automatically — silently declaring two different-year games "the same"
    would risk masking an actual gap.

    An accounted-for row also gets "result": the matching stored game's id,
    home/away teams (as actually recorded, which may be swapped relative to
    the schedule's designation), and final scores — so the schedule view can
    show results inline instead of just a yes/no "accounted for"."""
    stored = conn.execute(
        """SELECT id, game_date, home_team, away_team, home_final_score, away_final_score
           FROM games WHERE division_id = %s""",
        (division_id,),
    ).fetchall()
    played = {(date, frozenset((home, away))) for _id, date, home, away, _hs, _as in stored}
    results_by_key = {
        (date, frozenset((home, away))): {
            "game_id": game_id, "home_team": display_text(home), "away_team": display_text(away),
            "home_score": home_score, "away_score": away_score,
        }
        for game_id, date, home, away, home_score, away_score in stored
    }

    rows = conn.execute(
        """SELECT id, order_num, round, game_date, home_team, away_team,
                  start_time, end_time, location, field
           FROM schedule_games WHERE division_id = %s
           ORDER BY game_date, order_num""",
        (division_id,),
    ).fetchall()
    # Fetched once and reused for every row below — this division's team
    # list doesn't change mid-call, so re-querying it per scheduled game
    # (as match_team_name does by default) was one extra round trip per
    # game, twice over (home and away), for no different a result.
    existing_teams = [
        row[0] for row in conn.execute("SELECT name FROM teams WHERE division_id = %s", (division_id,)).fetchall()
    ]
    cols = ["id", "order_num", "round", "game_date", "home_team", "away_team",
            "start_time", "end_time", "location", "field"]

    # Pass 1: normalize every row's teams once, and note every date each
    # matchup is scheduled for anywhere in the season (not just this row) —
    # needed below to tell "a rematch scheduled for a different day" apart
    # from "the same game filed under a typo'd date".
    parsed = []
    scheduled_dates_by_teams: dict[frozenset, set[str]] = {}
    for values in rows:
        r = dict(zip(cols, values))
        home_key = normalize_team_name(conn, division_id, r["home_team"], existing_teams=existing_teams)
        away_key = normalize_team_name(conn, division_id, r["away_team"], existing_teams=existing_teams)
        r["_teams"] = frozenset((home_key, away_key))
        parsed.append(r)
        scheduled_dates_by_teams.setdefault(r["_teams"], set()).add(r["game_date"])

    # Pass 2: any stored game whose date isn't one of its matchup's
    # scheduled dates is an "orphan" — a candidate for being an unaccounted
    # row's actual game, just filed under the wrong date.
    orphans_by_teams: dict[frozenset, list[dict]] = {}
    for game_id, date, home, away, _hs, _as in stored:
        teams = frozenset((home, away))
        if date not in scheduled_dates_by_teams.get(teams, set()):
            orphans_by_teams.setdefault(teams, []).append({"id": game_id, "game_date": display_date(date)})

    result = []
    for r in parsed:
        key = (r["game_date"], r["_teams"])
        r["accounted_for"] = key in played
        r["possible_matches"] = [] if r["accounted_for"] else orphans_by_teams.get(r["_teams"], [])
        r["result"] = results_by_key.get(key) if r["accounted_for"] else None
        del r["_teams"]
        r["game_date"] = display_date(r["game_date"])
        r["home_team"] = display_text(r["home_team"])
        r["away_team"] = display_text(r["away_team"])
        result.append(r)
    return result


def clear_schedule(conn: PGConnection, division_id: int):
    """Delete the division's entire persisted schedule (e.g. the wrong CSV
    was uploaded) so a corrected one can be uploaded clean."""
    conn.execute("DELETE FROM schedule_games WHERE division_id = %s", (division_id,))
    conn.commit()


def load_game(conn: PGConnection, game_id: int) -> tuple[dict | None, str | None]:
    """Return (data, source_file) for the given game id, matching the same
    structure extract_game_sheet() produces (plus the stored "winner"), or
    (None, None) if not found."""
    row = conn.execute(
        """SELECT game_date, division, home_team, home_color, home_final_score,
                  away_team, away_color, away_final_score, winner, source_file
           FROM games WHERE id = %s""",
        (game_id,),
    ).fetchone()
    if row is None:
        return None, None

    (game_date, division, home_team, home_color, home_final_score,
     away_team, away_color, away_final_score, winner, source_file) = row

    goals = [
        dict(zip(("side", "scorer_number", "assist1_number", "assist2_number", "period", "time"), r))
        for r in conn.execute(
            """SELECT side, scorer_number, assist1_number, assist2_number, period, time
               FROM goals WHERE game_id = %s ORDER BY id""",
            (game_id,),
        ).fetchall()
    ]
    penalties = [
        dict(zip(("side", "player_number", "penalty_type", "period", "time"), r))
        for r in conn.execute(
            """SELECT side, player_number, penalty_type, period, time
               FROM penalties WHERE game_id = %s ORDER BY id""",
            (game_id,),
        ).fetchall()
    ]
    shootout_attempts = [
        {"side": side, "round": round_, "player_number": player_number, "scored": bool(scored)}
        for side, round_, player_number, scored in conn.execute(
            """SELECT side, round, player_number, scored
               FROM shootout_attempts WHERE game_id = %s ORDER BY round, id""",
            (game_id,),
        ).fetchall()
    ]

    data = {
        "game_date": display_date(game_date),
        "division": display_text(division),
        "home_team": display_text(home_team),
        "home_color": home_color,
        "home_final_score": home_final_score,
        "away_team": display_text(away_team),
        "away_color": away_color,
        "away_final_score": away_final_score,
        "winner": winner,
        "goals": goals,
        "penalties": penalties,
        "shootout_attempts": shootout_attempts,
    }
    return data, source_file


def update_game(conn: PGConnection, game_id: int, data: dict, working_division_id: int):
    """Raises ValueError if the game resolves to a tie — see insert_game()."""
    division_text = normalize_division(data.get("division"))
    division_id = resolve_division_id(conn, working_division_id, division_text)
    data = {
        **data,
        "game_date": normalize_date(data.get("game_date")),
        "home_team": normalize_team_name(conn, division_id, data.get("home_team")),
        "away_team": normalize_team_name(conn, division_id, data.get("away_team")),
        "division": division_text,
    }
    went_to_shootout = 1 if data.get("shootout_attempts") else 0
    winner = resolve_winner(data)
    if winner == "tie":
        raise ValueError("Games can't end in a tie — add shootout results or correct the score.")
    validate_shootout(data)
    ot_winner, ot_loser = compute_ot_result(data)

    conn.execute(
        """UPDATE games SET
               game_date = %s, division = %s, division_id = %s, home_team = %s, home_color = %s,
               home_final_score = %s, away_team = %s, away_color = %s,
               away_final_score = %s, went_to_shootout = %s, winner = %s,
               ot_winner = %s, ot_loser = %s
           WHERE id = %s""",
        (
            data.get("game_date"), data.get("division"), division_id,
            data.get("home_team"), data.get("home_color"), data.get("home_final_score"),
            data.get("away_team"), data.get("away_color"), data.get("away_final_score"),
            went_to_shootout, winner, ot_winner, ot_loser, game_id,
        ),
    )

    conn.execute("DELETE FROM goals WHERE game_id = %s", (game_id,))
    conn.execute("DELETE FROM penalties WHERE game_id = %s", (game_id,))
    conn.execute("DELETE FROM shootout_attempts WHERE game_id = %s", (game_id,))
    insert_stat_rows(conn, game_id, data)

    conn.commit()
    register_players_from_game(conn, data, division_id)


def delete_game(conn: PGConnection, game_id: int):
    """Permanently remove a game and its goals/penalties/shootout_attempts
    (cascaded via foreign keys — see schema_postgres.sql). Games aren't
    soft-deleted/recycled like divisions: a single mis-entered game is easy
    enough to re-process from its sheet if removed by mistake, so a
    straight delete keeps this simple."""
    conn.execute("DELETE FROM games WHERE id = %s", (game_id,))
    conn.commit()


# ---------------------------------------------------------------------------
# Divisions (season + year + age group)
# ---------------------------------------------------------------------------

def list_divisions(conn: PGConnection) -> list[dict]:
    """Active (not-deleted) divisions — what dropdowns and the main Divisions
    table should show. See list_deleted_divisions() for the recycle bin."""
    rows = conn.execute(
        """SELECT id, year, season, age_group, category FROM divisions
           WHERE deleted_at IS NULL
           ORDER BY year DESC, season, age_group"""
    ).fetchall()
    return [
        {"id": r[0], "year": r[1], "season": display_text(r[2]), "age_group": r[3], "category": r[4]}
        for r in rows
    ]


def add_division(conn: PGConnection, year: int, season: str, age_group: str,
                  category: str | None = None) -> int:
    season = normalize_text(season)
    age_group = match_age_group(age_group) or age_group.strip()
    category = category or AGE_GROUPS.get(age_group, "")
    conn.execute(
        "INSERT INTO divisions (year, season, age_group, category) VALUES (%s, %s, %s, %s) "
        "ON CONFLICT (year, season, age_group) DO NOTHING",
        (year, season, age_group, category),
    )
    conn.commit()
    return conn.execute(
        "SELECT id FROM divisions WHERE year = %s AND season = %s AND age_group = %s",
        (year, season, age_group),
    ).fetchone()[0]


_SEASON_ORDER = {"spring": 0, "summer": 1, "fall": 2, "winter": 3}


def find_previous_division(conn: PGConnection, division_id: int) -> dict | None:
    """The most recent *other* division with the same age group that comes
    chronologically before this one (by year, then season within a year —
    Spring < Summer < Fall < Winter) — this age group's prior division, for
    carrying its coaches forward (see the Divisions page's "Assign Coaches
    From Last Division"). None if this is the earliest division on record
    for this age group."""
    current = conn.execute(
        "SELECT year, season, age_group FROM divisions WHERE id = %s", (division_id,)
    ).fetchone()
    if current is None:
        return None
    year, season, age_group = current
    current_key = (year, _SEASON_ORDER.get((season or "").lower(), 99))

    best, best_key = None, None
    for row in conn.execute(
        "SELECT id, year, season, age_group, category FROM divisions "
        "WHERE age_group = %s AND id != %s AND deleted_at IS NULL",
        (age_group, division_id),
    ).fetchall():
        key = (row[1], _SEASON_ORDER.get((row[2] or "").lower(), 99))
        if key < current_key and (best_key is None or key > best_key):
            best, best_key = row, key

    if best is None:
        return None
    return {"id": best[0], "year": best[1], "season": display_text(best[2]), "age_group": best[3], "category": best[4]}


_SEASON_CYCLE = sorted(_SEASON_ORDER, key=_SEASON_ORDER.get)  # ["spring", "summer", "fall", "winter"]


def _previous_season(year: int, season: str) -> tuple[int, str]:
    """(year, season) immediately before the given one, cycling backwards
    through Spring -> Summer -> Fall -> Winter (wrapping to the prior
    year's Winter before Spring)."""
    idx = _SEASON_ORDER.get((season or "").lower(), 0)
    return (year - 1, _SEASON_CYCLE[-1]) if idx == 0 else (year, _SEASON_CYCLE[idx - 1])


def _one_age_group_down(age_group: str) -> str | None:
    """The next younger age group in AGE_GROUPS's fixed order, or None for
    the youngest one (nothing below it) or an unrecognized name."""
    names = list(AGE_GROUPS)
    if age_group not in names:
        return None
    idx = names.index(age_group)
    return names[idx - 1] if idx > 0 else None


def _find_division_id(conn: PGConnection, year: int, season: str, age_group: str) -> int | None:
    row = conn.execute(
        "SELECT id FROM divisions WHERE year = %s AND season = %s AND age_group = %s AND deleted_at IS NULL",
        (year, season, age_group),
    ).fetchone()
    return row[0] if row else None


def player_experience_notes(conn: PGConnection, division_id: int, player_ids: list[int]) -> dict[int, str]:
    """A short note about each player's playing history relative to this
    division, based on player_division_histories (i.e. actually rostered
    on a team, not just registered) — every id in player_ids gets exactly
    one of the following (never omitted):

    - "Moved Up": didn't play this same age group last season, but did
      play the division one age group down last season — the normal
      graduation pattern (e.g. last season's Chipmunk player showing up
      in Penguin this season).
    - "Has Experience": two or more *other* divisions of history, when
      "Moved Up" doesn't apply.
    - "Played Before": exactly one other division of history, when
      neither of the above applies.
    - "Returning": played this same age group last season — the
      ordinary, expected continuing case.
    - "New": no history in any other division at all."""
    notes: dict[int, str] = {}
    if not player_ids:
        return notes
    current = conn.execute(
        "SELECT year, season, age_group FROM divisions WHERE id = %s", (division_id,)
    ).fetchone()
    if current is None:
        return {player_id: "New" for player_id in player_ids}
    year, season, age_group = current
    prev_year, prev_season = _previous_season(year, season)

    same_age_last_season_id = _find_division_id(conn, prev_year, prev_season, age_group)
    lower_age_group = _one_age_group_down(age_group)
    lower_division_id = (
        _find_division_id(conn, prev_year, prev_season, lower_age_group) if lower_age_group else None
    )

    histories = player_division_histories(conn, player_ids)
    for player_id in player_ids:
        other_ids = {h["division_id"] for h in histories.get(player_id, []) if h["division_id"] != division_id}
        if not other_ids:
            notes[player_id] = "New"
        elif same_age_last_season_id is not None and same_age_last_season_id in other_ids:
            notes[player_id] = "Returning"
        elif lower_division_id is not None and lower_division_id in other_ids:
            notes[player_id] = "Moved Up"
        elif len(other_ids) >= 2:
            notes[player_id] = "Has Experience"
        else:
            notes[player_id] = "Played Before"
    return notes


def resolve_division_id(conn: PGConnection, working_division_id: int, age_group: str | None) -> int:
    """Find-or-create the division that a game actually belongs to: the same
    year/season as the working division, but this game's own age group
    (which is usually the working division's age group, but may differ if
    this particular sheet is for a different age group)."""
    row = conn.execute(
        "SELECT year, season, age_group FROM divisions WHERE id = %s", (working_division_id,)
    ).fetchone()
    if row is None:
        raise ValueError("No working division selected.")
    year, season, working_age_group = row
    resolved_age_group = match_age_group(age_group) or age_group or working_age_group
    return add_division(conn, year, season, resolved_age_group)


def soft_delete_division(conn: PGConnection, division_id: int):
    """Move a division to the recycle bin — it's purged for good 30 days
    later (see purge_expired_divisions), or can be restored before then."""
    conn.execute(
        "UPDATE divisions SET deleted_at = %s WHERE id = %s",
        (_utcnow().isoformat(timespec="seconds"), division_id),
    )
    conn.commit()


def restore_division(conn: PGConnection, division_id: int):
    conn.execute("UPDATE divisions SET deleted_at = NULL WHERE id = %s", (division_id,))
    conn.commit()


def list_deleted_divisions(conn: PGConnection) -> list[dict]:
    """The recycle bin: divisions soft-deleted but not yet purged, with how
    many days remain before they're gone for good."""
    rows = conn.execute(
        """SELECT id, year, season, age_group, category, deleted_at FROM divisions
           WHERE deleted_at IS NOT NULL
           ORDER BY deleted_at DESC"""
    ).fetchall()
    result = []
    for r in rows:
        deleted_at = datetime.fromisoformat(r[5])
        days_left = max(0, 30 - (_utcnow() - deleted_at).days)
        result.append({
            "id": r[0], "year": r[1], "season": display_text(r[2]), "age_group": r[3],
            "category": r[4], "deleted_at": r[5], "days_left": days_left,
        })
    return result


def purge_expired_divisions(conn: PGConnection, days: int = 30):
    """Permanently delete divisions that have been in the recycle bin more
    than `days` days. Called automatically on every init_db()."""
    cutoff = (_utcnow() - timedelta(days=days)).isoformat(timespec="seconds")
    conn.execute("DELETE FROM divisions WHERE deleted_at IS NOT NULL AND deleted_at <= %s", (cutoff,))
    conn.commit()


def remove_all_players_from_division(conn: PGConnection, division_id: int) -> int:
    """Strips every player's link to this division -- e.g. to undo a bad
    import before trying again. Removes every registration here (a player
    registered in another age group too keeps that one), and deletes this division's roster entries (on its
    teams), evaluations, positions, and move notes -- but never touches
    the player record itself, so a player who's also registered or
    rostered in some *other* division keeps that history untouched.
    Games/schedule data isn't division-player-scoped and is left alone;
    use delete_draft/undo_auto_draft separately to reset a draft.
    Returns how many distinct players were affected."""
    player_ids = {p["id"] for p in list_players_in_division(conn, division_id)}
    if not player_ids:
        return 0
    conn.execute(
        "DELETE FROM roster_entries WHERE team_id IN (SELECT id FROM teams WHERE division_id = %s)",
        (division_id,),
    )
    conn.execute("DELETE FROM evaluations WHERE division_id = %s", (division_id,))
    conn.execute("DELETE FROM coach_ratings WHERE division_id = %s", (division_id,))
    conn.execute("DELETE FROM player_positions WHERE division_id = %s", (division_id,))
    conn.execute("DELETE FROM player_move_notes WHERE division_id = %s", (division_id,))
    registered_ids = [r[0] for r in conn.execute(
        "DELETE FROM player_divisions WHERE division_id = %s RETURNING player_id", (division_id,)
    ).fetchall()]
    conn.commit()
    for player_id in registered_ids:
        _refresh_main_division(conn, player_id)
    return len(player_ids)


# ---------------------------------------------------------------------------
# Team rosters
# ---------------------------------------------------------------------------

def list_teams(conn: PGConnection, division_id: int, include_deleted: bool = False) -> list[dict]:
    where = "WHERE division_id = %s" + ("" if include_deleted else " AND deleted_at IS NULL")
    rows = conn.execute(
        f"SELECT id, name, color, deleted_at FROM teams {where} ORDER BY name", (division_id,)
    ).fetchall()
    return [{"id": r[0], "name": display_text(r[1]), "color": r[2], "deleted_at": r[3]} for r in rows]


def add_team(conn: PGConnection, division_id: int, name: str) -> int:
    name = normalize_text(name)
    conn.execute(
        "INSERT INTO teams (division_id, name) VALUES (%s, %s) "
        "ON CONFLICT (division_id, name) DO NOTHING",
        (division_id, name),
    )
    conn.commit()
    return conn.execute(
        "SELECT id FROM teams WHERE division_id = %s AND name = %s", (division_id, name)
    ).fetchone()[0]


def update_team(conn: PGConnection, team_id: int, **fields):
    """Update a team's editable fields (name, color), e.g.
    update_team(conn, 5, color="Red"). Raises ValueError if renaming would
    collide with another team already in the same division."""
    allowed = {"name", "color"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return
    if "name" in updates:
        updates["name"] = normalize_text(updates["name"])
        row = conn.execute("SELECT division_id FROM teams WHERE id = %s", (team_id,)).fetchone()
        if row is None:
            raise ValueError("Team not found.")
        conflict = conn.execute(
            "SELECT id FROM teams WHERE division_id = %s AND name = %s AND id != %s",
            (row[0], updates["name"], team_id),
        ).fetchone()
        if conflict:
            raise ValueError(f"A team named {display_text(updates['name'])!r} already exists in this division.")
    set_clause = ", ".join(f"{k} = %s" for k in updates)
    conn.execute(f"UPDATE teams SET {set_clause} WHERE id = %s", (*updates.values(), team_id))
    conn.commit()


def soft_delete_team(conn: PGConnection, team_id: int):
    conn.execute(
        "UPDATE teams SET deleted_at = %s WHERE id = %s",
        (_utcnow().isoformat(timespec="seconds"), team_id),
    )
    conn.commit()


def restore_team(conn: PGConnection, team_id: int):
    conn.execute("UPDATE teams SET deleted_at = NULL WHERE id = %s", (team_id,))
    conn.commit()


def list_deleted_teams(conn: PGConnection) -> list[dict]:
    """Every soft-deleted team, across every division, with enough division
    context (year/season/age_group) to show which one it belonged to —
    used by the Divisions tab's recycle bin."""
    rows = conn.execute(
        """SELECT t.id, t.name, t.color, t.deleted_at, t.division_id, d.year, d.season, d.age_group
           FROM teams t JOIN divisions d ON d.id = t.division_id
           WHERE t.deleted_at IS NOT NULL
           ORDER BY t.deleted_at DESC"""
    ).fetchall()
    cols = ["id", "name", "color", "deleted_at", "division_id", "year", "season", "age_group"]
    teams = [dict(zip(cols, r)) for r in rows]
    for t in teams:
        t["name"] = display_text(t["name"])
    return teams


# A jersey number is usually numeric but can be a placeholder like "G" or
# "?" for oddities on a scanned sheet. SQLite's CAST(x AS INTEGER) silently
# returns 0 for non-numeric text, so ordering by it was always safe;
# Postgres's CAST raises on non-numeric input, so ordering guards with a
# regex check first and falls back to NULL (sorted last) for non-numeric
# values instead of erroring the whole query.
_NUMERIC_SORT_KEY = "CASE WHEN {col} ~ '^[0-9]+$' THEN CAST({col} AS INTEGER) END"


def _roster_name_key(first_name: str | None, last_name: str | None, scanned_name: str | None) -> tuple[str, str]:
    """Sort key putting a roster in last-name, then first-name order. A row
    not linked to a player profile only has the one scanned name, so that's
    split best-effort (split_full_name)."""
    if not (first_name or last_name):
        first_name, last_name = split_full_name(scanned_name)
    return ((last_name or "").strip().lower(), (first_name or "").strip().lower())


def list_roster(conn: PGConnection, team_id: int) -> list[dict]:
    """A team's roster, by last then first name. Once a row is linked to a global player profile,
    its name is taken from that profile (kept live if the player is later
    renamed) rather than the name originally auto-extracted from the game
    sheet into roster_entries.name. A row whose linked player has been
    soft-deleted reverts to unlinked (player_id None, original scanned
    name) until that player is restored or a new one is linked — the
    roster_entries.player_id FK itself is left alone, so restoring the
    player re-links it automatically."""
    sort_key = _NUMERIC_SORT_KEY.format(col="re.number")
    photo_version = _PHOTO_VERSION_SQL.format("p.id")
    rows = conn.execute(
        f"""SELECT re.id, re.number,
                   COALESCE(NULLIF(TRIM(CONCAT_WS(' ', p.first_name, p.last_name)), ''), re.name), p.id,
                   p.first_name, p.last_name, re.name, {photo_version}
           FROM roster_entries re
           LEFT JOIN players p ON p.id = re.player_id AND p.deleted_at IS NULL
           WHERE re.team_id = %s ORDER BY {sort_key}, re.number""",
        (team_id,),
    ).fetchall()
    rows.sort(key=lambda r: _roster_name_key(r[4], r[5], r[6]))  # stable: ties stay in number order
    return [
        {"id": r[0], "number": r[1], "name": display_text(r[2]), "player_id": r[3], "photo_version": r[7]}
        for r in rows
    ]


def replace_roster(conn: PGConnection, team_id: int, entries: list[dict]):
    """Replace a team's whole roster with the given (number, name) rows.
    The roster editor doesn't expose player_id, so a row's link to a global
    player profile is carried over by matching its name to the roster as it
    was shown (so swapping two players' numbers in the grid moves the
    numbers, not the players), else by jersey number (a row renamed in
    place keeps its link)."""
    existing = list_roster(conn, team_id)
    by_number = {e["number"]: e["player_id"] for e in existing}
    names = [normalize_text(e["name"]) for e in existing]
    by_name = {
        normalize_text(e["name"]): e["player_id"] for e in existing if names.count(normalize_text(e["name"])) == 1
    }
    rows = []
    for p in entries:
        number = (p.get("number") or "").strip()
        name = normalize_text(p.get("name")) or ""
        if number or name:
            rows.append((number, name))
    # Name matches claim their player first, so a number fallback can't
    # hand the same player to a second row.
    linked = {i: by_name[name] for i, (_, name) in enumerate(rows) if by_name.get(name) is not None}
    used = set(linked.values())
    conn.execute("DELETE FROM roster_entries WHERE team_id = %s", (team_id,))
    for i, (number, name) in enumerate(rows):
        player_id = linked.get(i)
        if player_id is None and name not in by_name and by_number.get(number) not in used:
            player_id = by_number.get(number)
            used.add(player_id)
        conn.execute(
            "INSERT INTO roster_entries (team_id, number, name, player_id) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (team_id, number) DO NOTHING",
            (team_id, number, name, player_id),
        )
    conn.commit()


def link_roster_entry_to_player(conn: PGConnection, roster_entry_id: int, player_id: int):
    """Identify a roster entry (a jersey number seen on a game sheet) as a
    specific global player profile."""
    conn.execute(
        "UPDATE roster_entries SET player_id = %s WHERE id = %s", (player_id, roster_entry_id)
    )
    conn.commit()


def add_roster_entry(conn: PGConnection, team_id: int, number: str, name: str, player_id: int | None = None) -> int:
    """A single new roster row — unlike replace_roster (which replaces a
    team's whole roster from the editor grid), this adds just one, e.g. for
    a drafted player."""
    cur = conn.execute(
        "INSERT INTO roster_entries (team_id, number, name, player_id) VALUES (%s, %s, %s, %s) RETURNING id",
        (team_id, number.strip(), normalize_text(name) or "", player_id),
    )
    entry_id = cur.fetchone()[0]
    conn.commit()
    return entry_id


def update_roster_entry(conn: PGConnection, roster_entry_id: int, swap_numbers: bool = False, **fields) -> None:
    """Update a roster entry's number and/or name directly, e.g. replacing
    a draft's placeholder jersey number ("TBD3"/"AUTO3") with the coach's
    real one, without resending the team's whole roster via replace_roster.
    Raises ValueError if the new number is already taken by a *different*
    entry on the same team (roster_entries has UNIQUE(team_id, number)) --
    unless swap_numbers is set, in which case the two entries trade numbers."""
    allowed = {"number", "name"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return
    swapped = None  # (other entry's id, the number it takes over)
    if "number" in updates:
        updates["number"] = updates["number"].strip()
        row = conn.execute("SELECT team_id, number FROM roster_entries WHERE id = %s", (roster_entry_id,)).fetchone()
        if row is None:
            raise ValueError("Roster entry not found.")
        conflict = conn.execute(
            "SELECT id FROM roster_entries WHERE team_id = %s AND number = %s AND id != %s",
            (row[0], updates["number"], roster_entry_id),
        ).fetchone()
        if conflict and not swap_numbers:
            raise ValueError(f"Number {updates['number']!r} is already taken on this team.")
        if conflict:
            # Park the other entry on a placeholder so neither UPDATE trips the UNIQUE.
            swapped = (conflict[0], row[1])
            conn.execute("UPDATE roster_entries SET number = %s WHERE id = %s", (f"__swap_{conflict[0]}__", conflict[0]))
    if "name" in updates:
        updates["name"] = normalize_text(updates["name"]) or ""
    set_clause = ", ".join(f"{k} = %s" for k in updates)
    conn.execute(f"UPDATE roster_entries SET {set_clause} WHERE id = %s", (*updates.values(), roster_entry_id))
    if swapped:
        conn.execute("UPDATE roster_entries SET number = %s WHERE id = %s", (swapped[1], swapped[0]))
    conn.commit()


def remove_roster_entry(conn: PGConnection, roster_entry_id: int) -> None:
    """Removes a single roster row — e.g. a mis-scanned or duplicate entry
    that shouldn't be on the roster at all. If it's linked to a global
    player profile, only this roster spot goes away; the player record
    itself is untouched. A no-op if the id doesn't exist."""
    conn.execute("DELETE FROM roster_entries WHERE id = %s", (roster_entry_id,))
    conn.commit()


def move_player_to_team(
    conn: PGConnection, player_id: int, division_id: int, new_team_id: int, note: str | None = None
) -> None:
    """Moves a rostered player to a different team within the same
    division — e.g. rebalancing after the draft. Their jersey number stays
    as-is on the new team (editable afterward like any other roster row),
    unless it's already taken there -- then they get the next free
    placeholder number.
    A no-op if they're already on new_team_id.

    Every move is logged in player_move_notes, with `note` as its reason
    when one is given (see list_player_move_notes, list_division_moves) —
    admin-only in the UI, since a coach can move a player but isn't shown
    why past moves happened. Raises
    ValueError if the player has no roster row in this division, or if
    new_team_id isn't a team in it."""
    entry = conn.execute(
        """SELECT re.id, re.team_id FROM roster_entries re
           JOIN teams t ON t.id = re.team_id
           WHERE re.player_id = %s AND t.division_id = %s""",
        (player_id, division_id),
    ).fetchone()
    if entry is None:
        raise ValueError("This player isn't on a roster in this division yet.")
    new_team_division = conn.execute(
        "SELECT division_id FROM teams WHERE id = %s", (new_team_id,)
    ).fetchone()
    if new_team_division is None or new_team_division[0] != division_id:
        raise ValueError("That team isn't in this division.")

    roster_entry_id, from_team_id = entry
    if from_team_id == new_team_id:
        return
    # A jersey number is unique per team: if theirs is taken on the new
    # team (e.g. both have an auto-draft "AUTO7"), they get the next free
    # placeholder -- AUTO<n> for an auto-draft number, else TBD<n>.
    number = conn.execute("SELECT number FROM roster_entries WHERE id = %s", (roster_entry_id,)).fetchone()[0]
    taken = {r[0] for r in conn.execute("SELECT number FROM roster_entries WHERE team_id = %s", (new_team_id,)).fetchall()}
    if number in taken:
        prefix = "AUTO" if re.fullmatch(r"AUTO\d+", number or "") else "TBD"
        n = 1
        while f"{prefix}{n}" in taken:
            n += 1
        number = f"{prefix}{n}"
    # Team and number together: the new number is only free on the new team.
    conn.execute(
        "UPDATE roster_entries SET team_id = %s, number = %s WHERE id = %s", (new_team_id, number, roster_entry_id)
    )
    conn.execute(
        "INSERT INTO player_move_notes (player_id, division_id, from_team_id, to_team_id, note) "
        "VALUES (%s, %s, %s, %s, %s)",
        (player_id, division_id, from_team_id, new_team_id, (note or "").strip() or None),
    )
    conn.commit()


def team_balance(conn: PGConnection, division_id: int, moves: dict[int, int] | None = None) -> dict[int, dict]:
    """Each of the division's teams as it stands -- or as it would with
    `moves` (player_id -> new team_id) applied: {name, players, skill (the
    auto-draft points: A 4, B 3, C 2, D/New 1), avg_skill, goalies,
    avg_age (see average_age), player_ids}."""
    moves = moves or {}
    teams = list_teams(conn, division_id)
    rostered = conn.execute(
        """SELECT re.player_id, re.team_id, p.birth_date FROM roster_entries re
           JOIN teams t ON t.id = re.team_id JOIN players p ON p.id = re.player_id
           WHERE t.division_id = %s AND re.player_id IS NOT NULL""",
        (division_id,),
    ).fetchall()
    grades = get_latest_grades_with_source(conn, division_id, [r[0] for r in rostered])
    goalie_ids = {
        r[0] for r in conn.execute(
            """SELECT player_id, position FROM player_positions WHERE division_id = %s
               UNION ALL SELECT player_id, position FROM player_divisions WHERE division_id = %s""",
            (division_id, division_id),
        ).fetchall() if is_goalie(r[1])
    }
    balance = {
        t["id"]: {"name": t["name"], "player_ids": [], "birth_dates": [], "skill": 0, "goalies": 0} for t in teams
    }
    for player_id, team_id, birth_date in rostered:
        team = balance.get(moves.get(player_id, team_id))
        if team is None:
            continue
        team["player_ids"].append(player_id)
        team["birth_dates"].append(birth_date)
        team["skill"] += _AUTO_DRAFT_TIER_SKILL[_draft_tier_rank(grades.get(player_id))]
        team["goalies"] += player_id in goalie_ids
    for team in balance.values():
        team["players"] = len(team["player_ids"])
        team["avg_skill"] = round(team["skill"] / team["players"], 2) if team["players"] else None
        team["avg_age"] = average_age(team.pop("birth_dates"))
    return balance


def teams_overview(conn: PGConnection, division_id: int) -> list[dict]:
    """The Teams page's per-team summary, for any client: {team_id, name,
    color, coaches, players, graded, grades (this age group's own A-D
    counts), move_up_grades (A*-D* counts -- grades from a different age
    group), average (A 4 ... D 1, a move-up weighted as a D), goalies,
    avg_age ([years, months, days] or None)}."""
    teams = list_teams(conn, division_id)
    coaches = list_team_coaches_for_division(conn, division_id)
    rosters = {t["id"]: [e for e in list_roster(conn, t["id"])] for t in teams}
    player_ids = [e["player_id"] for r in rosters.values() for e in r if e["player_id"]]
    grades = get_latest_grades_with_source(conn, division_id, player_ids)
    balance = team_balance(conn, division_id)
    values = {"A": 4, "B": 3, "C": 2, "D": 1}
    result = []
    for t in teams:
        own: dict[str, int] = {}
        move_up: dict[str, int] = {}
        for e in rosters[t["id"]]:
            info = grades.get(e["player_id"]) if e["player_id"] else None
            grade = ((info or {}).get("grade") or "").strip().upper()
            if grade in values:
                bucket = own if info["same_age_group"] else move_up
                bucket[grade] = bucket.get(grade, 0) + 1
        weighted = [values[g] for g, n in own.items() for _ in range(n)] + [1] * sum(move_up.values())
        b = balance.get(t["id"], {})
        result.append({
            "team_id": t["id"], "name": t["name"], "color": t.get("color"),
            "coaches": [c["name"] for c in coaches.get(t["id"], [])],
            "players": len(rosters[t["id"]]), "graded": len(weighted),
            "grades": own, "move_up_grades": move_up,
            "average": round(sum(weighted) / len(weighted), 2) if weighted else None,
            "goalies": b.get("goalies", 0),
            "avg_age": list(b["avg_age"]) if b.get("avg_age") else None,
        })
    return result


def trade_effects(conn: PGConnection, division_id: int, moves: dict[int, int]) -> list[dict]:
    """Play-with requests and sibling pairs (both rostered in this division)
    whose together/apart status the moves would change: [{name, other_name,
    kind ("sibling" / "hard" / "soft" / "avoid" -- do not play with),
    joined (True: now together, False: now split)}]. Siblings and hard
    requests being split, and an avoid pair being joined, are what
    trade_players refuses unless told to anyway (see trade_blockers)."""
    team_of = dict(conn.execute(
        """SELECT re.player_id, re.team_id FROM roster_entries re JOIN teams t ON t.id = re.team_id
           WHERE t.division_id = %s AND re.player_id IS NOT NULL""",
        (division_id,),
    ).fetchall())
    after = {**team_of, **moves}
    names = {p["id"]: p["name"] for p in list_players(conn) if p["id"] in team_of}
    pairs: dict[frozenset, str] = {}
    for a, b, hard, avoid in conn.execute(
        "SELECT player_id, requested_player_id, hard, avoid FROM player_requests WHERE player_id = ANY(%s)",
        (list(team_of),),
    ).fetchall():
        if b in team_of:
            pairs[frozenset((a, b))] = "avoid" if avoid else "hard" if hard else "soft"
    by_parent: dict[int, list[int]] = {}
    for player_id, parent_id in conn.execute(
        "SELECT id, parent_id FROM players WHERE id = ANY(%s) AND parent_id IS NOT NULL", (list(team_of),)
    ).fetchall():
        by_parent.setdefault(parent_id, []).append(player_id)
    for kids in by_parent.values():
        for i, a in enumerate(kids):
            for b in kids[i + 1:]:
                pairs[frozenset((a, b))] = "sibling"
    effects = []
    for pair, kind in pairs.items():
        a, b = sorted(pair)
        before, now = team_of[a] == team_of[b], after[a] == after[b]
        if before != now:
            effects.append({"name": names[a], "other_name": names[b], "kind": kind, "joined": now})
    return sorted(effects, key=lambda e: (e["joined"], e["kind"] != "sibling", e["kind"] != "hard", e["name"]))


def trade_blockers(effects: list[dict]) -> list[dict]:
    """The trade_effects entries a trade shouldn't do without an explicit
    "anyway": splitting siblings or a hard request, or putting a "do not
    play with" pair on the same team."""
    return [
        e for e in effects
        if (not e["joined"] and e["kind"] in ("sibling", "hard")) or (e["joined"] and e["kind"] == "avoid")
    ]


def trade_players(
    conn: PGConnection, division_id: int, team_a: int, from_a: list[int], team_b: int, from_b: list[int],
    note: str | None = None, allow_split: bool = False,
) -> None:
    """Swaps players between two teams in one division in one step:
    everyone in from_a (on team_a) goes to team_b and everyone in from_b
    (on team_b) goes to team_a -- either side may be empty, for a one-way
    transfer. Each move is logged (see move_player_to_team) with a note
    naming the whole trade plus any reason given. Raises ValueError for
    anything off (a player not on the team named, a team outside the
    division), or if it would split siblings or a hard request or put a
    "do not play with" pair together (see trade_blockers), unless
    allow_split."""
    if team_a == team_b:
        raise ValueError("Pick two different teams.")
    if not from_a and not from_b:
        raise ValueError("Pick at least one player to trade.")
    team_names = {t["id"]: t["name"] for t in list_teams(conn, division_id)}
    if team_a not in team_names or team_b not in team_names:
        raise ValueError("Both teams must be in this division.")
    team_of = dict(conn.execute(
        """SELECT re.player_id, re.team_id FROM roster_entries re JOIN teams t ON t.id = re.team_id
           WHERE t.division_id = %s AND re.player_id IS NOT NULL""",
        (division_id,),
    ).fetchall())
    for player_ids, team_id in ((from_a, team_a), (from_b, team_b)):
        for player_id in player_ids:
            if team_of.get(player_id) != team_id:
                raise ValueError(f"{get_player(conn, player_id)['name']} isn't on {team_names[team_id]}.")
    moves = {**{p: team_b for p in from_a}, **{p: team_a for p in from_b}}
    blockers = trade_blockers(trade_effects(conn, division_id, moves))
    if blockers and not allow_split:
        raise ValueError(
            "This trade " + "; ".join(
                f"puts {e['name']} and {e['other_name']} together (do not play with)" if e["kind"] == "avoid"
                else f"splits {e['name']} and {e['other_name']} ({e['kind']})"
                for e in blockers
            ) + " — change the trade, or do it anyway."
        )
    names = {p["id"]: p["name"] for p in list_players(conn) if p["id"] in moves}
    summary = (
        f"Trade {team_names[team_a]} ↔ {team_names[team_b]}: "
        f"{', '.join(names[p] for p in from_a) or 'nobody'} for {', '.join(names[p] for p in from_b) or 'nobody'}"
    )
    full_note = summary + (f" — {note.strip()}" if note and note.strip() else "")
    for player_id, new_team_id in moves.items():
        move_player_to_team(conn, player_id, division_id, new_team_id, note=full_note)


def list_player_move_notes(conn: PGConnection, player_id: int, division_id: int | None = None) -> list[dict]:
    """This player's recorded move reasons, newest first — admin-only in
    the UI (see move_player_to_team). Optionally scoped to one division."""
    where = "WHERE mn.player_id = %s" + (" AND mn.division_id = %s" if division_id is not None else "")
    params = (player_id, division_id) if division_id is not None else (player_id,)
    rows = conn.execute(
        f"""SELECT mn.id, mn.division_id, ft.name, tt.name, mn.note, mn.created_at
            FROM player_move_notes mn
            LEFT JOIN teams ft ON ft.id = mn.from_team_id
            LEFT JOIN teams tt ON tt.id = mn.to_team_id
            {where}
            ORDER BY mn.created_at DESC, mn.id DESC""",
        params,
    ).fetchall()
    return [
        {
            "id": r[0], "division_id": r[1],
            "from_team": display_text(r[2]) if r[2] else None, "to_team": display_text(r[3]) if r[3] else None,
            "note": r[4], "created_at": r[5],
        }
        for r in rows
    ]


def list_division_moves(conn: PGConnection, division_id: int) -> list[dict]:
    """Every logged move in the division, newest first: who went from which
    team to which, when, and the reason if one was given. A trade shows as
    one row per player, each carrying the trade's summary as its note (see
    trade_players). Admin-only in the UI, like list_player_move_notes."""
    rows = conn.execute(
        """SELECT mn.id, mn.player_id, p.first_name, p.last_name, ft.name, tt.name, mn.note, mn.created_at
           FROM player_move_notes mn
           JOIN players p ON p.id = mn.player_id
           LEFT JOIN teams ft ON ft.id = mn.from_team_id
           LEFT JOIN teams tt ON tt.id = mn.to_team_id
           WHERE mn.division_id = %s
           ORDER BY mn.created_at DESC, mn.id DESC""",
        (division_id,),
    ).fetchall()
    return [
        {
            "id": r[0], "player_id": r[1], "player": full_name(r[2], r[3]),
            "from_team": display_text(r[4]) if r[4] else None, "to_team": display_text(r[5]) if r[5] else None,
            "note": r[6], "created_at": r[7],
        }
        for r in rows
    ]


# ---------------------------------------------------------------------------
# Global players (identity persists across every division/season)
# ---------------------------------------------------------------------------

# A player photo as stored is already small (see player_photos); this only
# stops something that plainly isn't one from being saved.
MAX_PLAYER_PHOTO_BYTES = 1_000_000
PLAYER_PHOTO_TYPES = ("image/jpeg", "image/png", "image/webp")

# A photo's version: when it was last set, as whole seconds. NULL = no photo.
_PHOTO_VERSION_SQL = "(SELECT EXTRACT(EPOCH FROM ph.updated_at)::bigint FROM player_photos ph WHERE ph.player_id = {})"


def set_player_photo(conn: PGConnection, player_id: int, data: bytes, content_type: str) -> int:
    """Saves (or replaces) a player's photo and returns its new version.
    Raises ValueError if it isn't a JPEG/PNG/WebP image or is too large."""
    if content_type not in PLAYER_PHOTO_TYPES:
        raise ValueError("A photo must be a JPEG, PNG or WebP image.")
    if not data or len(data) > MAX_PLAYER_PHOTO_BYTES:
        raise ValueError("That photo is too large — it should be under 1 MB once shrunk.")
    row = conn.execute(
        """INSERT INTO player_photos (player_id, content_type, data) VALUES (%s, %s, %s)
           ON CONFLICT (player_id) DO UPDATE
               SET content_type = excluded.content_type, data = excluded.data, updated_at = now()
           RETURNING EXTRACT(EPOCH FROM updated_at)::bigint""",
        (player_id, content_type, psycopg2.Binary(data)),
    ).fetchone()
    conn.commit()
    return row[0]


def get_player_photo(conn: PGConnection, player_id: int) -> tuple[bytes, str] | None:
    """(image bytes, content type), or None if the player has no photo."""
    row = conn.execute("SELECT data, content_type FROM player_photos WHERE player_id = %s", (player_id,)).fetchone()
    return (bytes(row[0]), row[1]) if row else None


def delete_player_photo(conn: PGConnection, player_id: int) -> None:
    conn.execute("DELETE FROM player_photos WHERE player_id = %s", (player_id,))
    conn.commit()


def list_players(conn: PGConnection, include_deleted: bool = False) -> list[dict]:
    where = "" if include_deleted else "WHERE deleted_at IS NULL"
    rows = conn.execute(
        f"""SELECT id, first_name, last_name, nickname, birth_date, current_division_id,
                   contact_first_name, contact_last_name, contact_phone, contact_email, deleted_at,
                   parent_id, usa_ball_hockey_id, {_PHOTO_VERSION_SQL.format("players.id")}
            FROM players {where} ORDER BY last_name, first_name"""
    ).fetchall()
    # "photo_version": None when the player has no photo; otherwise it changes
    # whenever the photo does (see player_photos).
    cols = ["id", "first_name", "last_name", "nickname", "birth_date", "current_division_id",
            "contact_first_name", "contact_last_name", "contact_phone", "contact_email", "deleted_at",
            "parent_id", "usa_ball_hockey_id", "photo_version"]
    players = [dict(zip(cols, r)) for r in rows]
    division_ids: dict[int, list[int]] = {}
    for player_id, division_id in conn.execute(
        "SELECT player_id, division_id FROM player_divisions ORDER BY division_id"
    ).fetchall():
        division_ids.setdefault(player_id, []).append(division_id)
    # "name" is a derived display convenience (not a real column — see
    # first_name/last_name above), kept so the many read-only call sites
    # that just want "the player's name" don't need to know about the split.
    # "division_ids": every division they're registered in (see
    # player_divisions), main division (current_division_id) first.
    for p in players:
        p["name"] = full_name(p["first_name"], p["last_name"])
        p["division_ids"] = sorted(division_ids.get(p["id"], []), key=lambda d: d != p["current_division_id"])
    return players


def get_player(conn: PGConnection, player_id: int) -> dict | None:
    players = {p["id"]: p for p in list_players(conn, include_deleted=True)}
    return players.get(player_id)


def list_players_in_division(conn: PGConnection, division_id: int) -> list[dict]:
    """Every player "in" a division — the union of everything that records
    them there: a registration (player_divisions -- signed up, possibly not
    yet on a team), a roster entry on one of its teams, an evaluation, or
    a position for it. Registrations alone can't answer this for a past
    season: they only hold a player's *current* season, so each new
    season's registration would otherwise drop them from every earlier
    division's list. The per-season records never change, so the history
    stays complete. Each row also carries "teams": the names of any of this
    division's teams they're rostered on (empty if not rostered)."""
    id_rows = conn.execute(
        """SELECT DISTINCT p.id FROM players p
           WHERE p.deleted_at IS NULL AND (
               p.id IN (SELECT player_id FROM player_divisions WHERE division_id = %s)
               OR p.id IN (
                   SELECT re.player_id FROM roster_entries re
                   JOIN teams t ON t.id = re.team_id
                   WHERE t.division_id = %s AND re.player_id IS NOT NULL
               )
               OR p.id IN (SELECT player_id FROM evaluations WHERE division_id = %s)
               OR p.id IN (SELECT player_id FROM player_positions WHERE division_id = %s)
           )""",
        (division_id, division_id, division_id, division_id),
    ).fetchall()
    player_ids = [r[0] for r in id_rows]
    if not player_ids:
        return []

    by_id = {p["id"]: p for p in list_players(conn)}
    team_rows = conn.execute(
        """SELECT re.player_id, t.name FROM roster_entries re
           JOIN teams t ON t.id = re.team_id
           WHERE t.division_id = %s AND re.player_id = ANY(%s)""",
        (division_id, player_ids),
    ).fetchall()
    teams_by_player: dict[int, list[str]] = {}
    for player_id, team_name in team_rows:
        teams_by_player.setdefault(player_id, []).append(display_text(team_name))

    result = []
    for player_id in player_ids:
        p = dict(by_id[player_id])
        p["teams"] = sorted(teams_by_player.get(player_id, []))
        result.append(p)
    result.sort(key=lambda p: (p["last_name"] or "", p["first_name"] or ""))
    return result


# ---------------------------------------------------------------------------
# Parents — a shared entity multiple children (players) can link to, so
# "siblings" is simply "players who share a parent" rather than a pairwise
# link that gets awkward past two kids. Auto-matched from contact info on
# add/update (see get_or_create_parent, called from add_player/
# update_player) and backfilled once for players who predate this feature
# (see backfill_player_parents, run automatically by init_db) — a
# best-effort match, not a guarantee, correctable from the player's own
# profile via set_player_parent.
# ---------------------------------------------------------------------------

def _normalize_phone(phone: str | None) -> str | None:
    """Digits only, so "412-555-0100", "(412) 555-0100", and "4125550100"
    all compare equal."""
    if not phone:
        return None
    digits = "".join(c for c in phone if c.isdigit())
    return digits or None


def get_or_create_parent(
    conn: PGConnection, first_name: str | None, last_name: str | None,
    phone: str | None, email: str | None,
) -> int | None:
    """Find-or-create the parent/guardian identified by this contact info.
    Matches, in priority order (whichever this contact info actually has),
    on email, then phone, then first+last name — all case/formatting-
    insensitive. Returns None if there's not enough identifying info to
    safely match or create one at all (no name, no phone, no email)."""
    email_norm = normalize_text(email) or None
    phone_norm = _normalize_phone(phone)
    first_norm = normalize_text(first_name) or None
    last_norm = normalize_text(last_name) or None

    if not (email_norm or phone_norm or first_norm or last_norm):
        return None

    if email_norm:
        row = conn.execute("SELECT id FROM parents WHERE LOWER(email) = %s", (email_norm,)).fetchone()
        if row:
            return row[0]
    if phone_norm:
        for pid, existing_phone in conn.execute(
            "SELECT id, phone FROM parents WHERE phone IS NOT NULL"
        ).fetchall():
            if _normalize_phone(existing_phone) == phone_norm:
                return pid
    if first_norm and last_norm:
        row = conn.execute(
            "SELECT id FROM parents WHERE LOWER(first_name) = %s AND LOWER(last_name) = %s",
            (first_norm, last_norm),
        ).fetchone()
        if row:
            return row[0]

    cur = conn.execute(
        "INSERT INTO parents (first_name, last_name, phone, email) VALUES (%s, %s, %s, %s) RETURNING id",
        (
            first_name.strip() if first_name else None, last_name.strip() if last_name else None,
            phone.strip() if phone else None, email.strip() if email else None,
        ),
    )
    parent_id = cur.fetchone()[0]
    conn.commit()
    return parent_id


def list_parents(conn: PGConnection) -> list[dict]:
    """Every parent on file — for a "search existing parent" picker when
    manually linking/correcting a player's parent."""
    rows = conn.execute(
        "SELECT id, first_name, last_name, phone, email FROM parents ORDER BY last_name, first_name"
    ).fetchall()
    cols = ["id", "first_name", "last_name", "phone", "email"]
    parents = [dict(zip(cols, r)) for r in rows]
    for p in parents:
        p["name"] = full_name(p["first_name"], p["last_name"]) or "(no name on file)"
    return parents


def harden_sibling_requests(conn: PGConnection) -> int:
    """A play-with request between siblings (players sharing a parent) is
    always hard -- auto_draft keeps siblings together regardless, so a
    "soft" one would misstate what happens. Run after anything that adds a
    request or changes who's a sibling. Returns how many were switched."""
    cur = conn.execute(
        """UPDATE player_requests pr SET hard = TRUE
           FROM players p1, players p2
           WHERE p1.id = pr.player_id AND p2.id = pr.requested_player_id
             AND p1.parent_id = p2.parent_id AND NOT pr.hard AND NOT pr.avoid"""
    )
    conn.commit()
    return cur.rowcount


def set_player_parent(conn: PGConnection, player_id: int, parent_id: int | None):
    """Manually link (parent_id given) or unlink (parent_id=None) a player
    to a parent/sibling-group — for correcting a get_or_create_parent
    auto-match that got it wrong, or linking two profiles that weren't
    automatically matched (e.g. no contact info on file for one of them)."""
    conn.execute("UPDATE players SET parent_id = %s WHERE id = %s", (parent_id, player_id))
    conn.commit()
    harden_sibling_requests(conn)


def list_siblings(conn: PGConnection, player_id: int) -> list[dict]:
    """Other non-deleted players who share this player's parent — empty if
    this player has no parent linked yet."""
    player = get_player(conn, player_id)
    if not player or not player.get("parent_id"):
        return []
    return [p for p in list_players(conn) if p["parent_id"] == player["parent_id"] and p["id"] != player_id]


def link_players_as_siblings(conn: PGConnection, player_id_a: int, player_id_b: int) -> int:
    """Directly mark two players as siblings, without needing a parent
    record with actual name/contact info on file first (get_or_create_parent
    requires at least one of those to match/create one). Reuses whichever
    of the two already has a parent_id; if neither does, creates a bare
    parent row (no name/phone/email) to hold the link. If they already have
    *different* parents on file, player_b's group is merged into player_a's
    — every one of player_b's existing siblings moves too, not just
    player_b itself, so two known sibling groups combine into one rather
    than orphaning player_b's old siblings. Returns the shared parent_id."""
    if player_id_a == player_id_b:
        raise ValueError("A player can't be linked as their own sibling.")
    player_a = get_player(conn, player_id_a)
    player_b = get_player(conn, player_id_b)
    if player_a is None or player_b is None:
        raise ValueError("Player not found.")

    parent_id = player_a.get("parent_id") or player_b.get("parent_id")
    if parent_id is None:
        cur = conn.execute("INSERT INTO parents DEFAULT VALUES RETURNING id")
        parent_id = cur.fetchone()[0]
        conn.commit()

    old_parent_id = player_b.get("parent_id")
    if old_parent_id and old_parent_id != parent_id:
        conn.execute("UPDATE players SET parent_id = %s WHERE parent_id = %s", (parent_id, old_parent_id))
    else:
        conn.execute("UPDATE players SET parent_id = %s WHERE id = %s", (parent_id, player_id_b))
    conn.execute("UPDATE players SET parent_id = %s WHERE id = %s", (parent_id, player_id_a))
    conn.commit()
    harden_sibling_requests(conn)
    return parent_id


def add_player_request(
    conn: PGConnection, player_id: int, requested_player_id: int, note: str | None = None, hard: bool = False,
    avoid: bool = False,
) -> int:
    """Record player_id's request to play with requested_player_id next
    draft/season -- see the player_requests table comment for how this
    differs from Siblings. Soft unless `hard` (see set_player_request_hard),
    except between siblings, which is always hard (harden_sibling_requests).
    Also records the reverse request (requested_player_id -> player_id,
    same note and hard/soft) unless that one's already on file, so the
    pair shows as each player's own request. Raises ValueError if they're
    the same player, either doesn't exist, or this exact request already
    exists. Returns the forward request's id.

    avoid=True records the opposite -- "do not play with": keep the two on
    different teams (hard/soft doesn't apply). A pair has one or the other,
    never both."""
    if player_id == requested_player_id:
        raise ValueError("A player can't send a play-with request to themselves.")
    if get_player(conn, player_id) is None or get_player(conn, requested_player_id) is None:
        raise ValueError("Player not found.")
    existing = conn.execute(
        "SELECT avoid FROM player_requests WHERE (player_id, requested_player_id) IN ((%s, %s), (%s, %s))",
        (player_id, requested_player_id, requested_player_id, player_id),
    ).fetchone()
    if existing:
        raise ValueError(
            "That request already exists." if existing[0] == avoid else
            "These two already have the opposite request on file — remove it first."
        )
    hard = hard and not avoid
    cur = conn.execute(
        "INSERT INTO player_requests (player_id, requested_player_id, note, hard, avoid) "
        "VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (player_id, requested_player_id, note, hard, avoid),
    )
    request_id = cur.fetchone()[0]
    conn.execute(
        "INSERT INTO player_requests (player_id, requested_player_id, note, hard, avoid) "
        "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (player_id, requested_player_id) DO NOTHING",
        (requested_player_id, player_id, note, hard, avoid),
    )
    conn.commit()
    harden_sibling_requests(conn)
    return request_id


# A request and its reverse (see add_player_request) are one pair: switching
# or removing either one applies to both.
_REQUEST_PAIR_WHERE = """(id = %s OR (player_id, requested_player_id) IN (
    SELECT requested_player_id, player_id FROM player_requests WHERE id = %s))"""


def set_player_request_hard(conn: PGConnection, request_id: int, hard: bool):
    """Switch a play-with request (and its reverse) between soft
    (auto_draft honors it only while teams stay balanced) and hard (always
    placed together, like siblings). One between siblings stays hard."""
    conn.execute(
        f"UPDATE player_requests SET hard = %s WHERE NOT avoid AND {_REQUEST_PAIR_WHERE}",
        (hard, request_id, request_id),
    )
    conn.commit()
    harden_sibling_requests(conn)


def remove_player_request(conn: PGConnection, request_id: int):
    """Removes a play-with request and its reverse."""
    conn.execute(f"DELETE FROM player_requests WHERE {_REQUEST_PAIR_WHERE}", (request_id, request_id))
    conn.commit()


def list_player_requests(conn: PGConnection, player_id: int) -> list[dict]:
    """Every play-with request touching this player, in either direction,
    so it shows up on both the requester's and the requested player's
    profile alike (unlike a plain one-directional log) -- but as a direct
    pairwise edge (player_requests), not a shared-group relationship the
    way Siblings is. Each entry: {id, player_id (the *other* player),
    name, note, hard, avoid ("do not play with"), sibling (a play-with
    request between siblings is always hard -- see harden_sibling_requests),
    direction: "made" if this player sent the request, "received" if the
    other player did}. A pair recorded both ways (see add_player_request)
    is listed once, as "made"."""
    rows = conn.execute(
        """SELECT pr.id, pr.note, pr.hard, pr.avoid, COALESCE(p1.parent_id = p2.parent_id, FALSE),
                  pr.player_id, pr.requested_player_id,
                  p1.first_name, p1.last_name, p2.first_name, p2.last_name
           FROM player_requests pr
           JOIN players p1 ON p1.id = pr.player_id
           JOIN players p2 ON p2.id = pr.requested_player_id
           WHERE pr.player_id = %s OR pr.requested_player_id = %s
           ORDER BY pr.created_at""",
        (player_id, player_id),
    ).fetchall()
    results = []
    for req_id, note, hard, avoid, sibling, made_by, made_to, f1, l1, f2, l2 in rows:
        if made_by == player_id:
            other_id, other_name, direction = made_to, full_name(f2, l2), "made"
        else:
            other_id, other_name, direction = made_by, full_name(f1, l1), "received"
        results.append({
            "id": req_id, "player_id": other_id, "name": other_name, "note": note, "hard": hard,
            "avoid": avoid, "sibling": sibling, "direction": direction,
        })
    made_to_ids = {r["player_id"] for r in results if r["direction"] == "made"}
    return [r for r in results if r["direction"] == "made" or r["player_id"] not in made_to_ids]


def backfill_player_parents(conn: PGConnection) -> int:
    """One-time (but safe to re-run — skips anyone already linked) pass
    matching every player who has contact info on file but no parent_id
    yet, for players added before this feature existed. Run automatically
    by init_db. Returns how many were newly linked."""
    linked = 0
    for p in list_players(conn, include_deleted=True):
        if p.get("parent_id"):
            continue
        parent_id = get_or_create_parent(
            conn, p.get("contact_first_name"), p.get("contact_last_name"),
            p.get("contact_phone"), p.get("contact_email"),
        )
        if parent_id:
            conn.execute("UPDATE players SET parent_id = %s WHERE id = %s", (parent_id, p["id"]))
            linked += 1
    conn.commit()
    harden_sibling_requests(conn)
    return linked


def add_player(
    conn: PGConnection, first_name: str, last_name: str | None = None, nickname: str | None = None,
    birth_date: str | None = None, current_division_id: int | None = None,
    contact_first_name: str | None = None, contact_last_name: str | None = None,
    contact_phone: str | None = None, contact_email: str | None = None,
    usa_ball_hockey_id: str | None = None,
) -> int:
    # Auto-links this player to a parent/sibling-group matched (or created)
    # from the contact info given here — see get_or_create_parent(). A
    # best-effort match, not a guarantee (correctable afterward from the
    # player's profile), which is why this never blocks on it and just
    # takes whatever comes back, including None.
    parent_id = get_or_create_parent(conn, contact_first_name, contact_last_name, contact_phone, contact_email)
    cur = conn.execute(
        """INSERT INTO players
           (first_name, last_name, nickname, birth_date, current_division_id, contact_first_name,
            contact_last_name, contact_phone, contact_email, parent_id, usa_ball_hockey_id)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
           RETURNING id""",
        (first_name.strip(), (last_name or "").strip() or None, (nickname or "").strip() or None,
         birth_date, current_division_id, contact_first_name, contact_last_name, contact_phone, contact_email,
         parent_id, usa_ball_hockey_id),
    )
    player_id = cur.fetchone()[0]
    conn.commit()
    if current_division_id is not None:
        register_player_in_division(conn, player_id, current_division_id)
    return player_id


def _refresh_main_division(conn: PGConnection, player_id: int, prefer: int | None = None):
    """Keeps players.current_division_id one of the player's registrations
    (player_divisions): `prefer` if given, else the current one if still
    registered, else any remaining registration, else None."""
    registered = [r[0] for r in conn.execute(
        "SELECT division_id FROM player_divisions WHERE player_id = %s ORDER BY division_id", (player_id,)
    ).fetchall()]
    current = conn.execute("SELECT current_division_id FROM players WHERE id = %s", (player_id,)).fetchone()
    current = current[0] if current else None
    if prefer in registered:
        main = prefer
    elif current in registered:
        main = current
    else:
        main = registered[0] if registered else None
    if main != current:
        conn.execute("UPDATE players SET current_division_id = %s WHERE id = %s", (main, player_id))
    conn.commit()


def register_player_in_division(conn: PGConnection, player_id: int, division_id: int, main: bool = False):
    """Registers a player in a division, alongside any other age group they
    play in *this season*. Registrations from any other season are dropped
    first -- a player is never registered in, say, Fall and Spring at once.
    The first registration (or `main=True`) becomes their main division."""
    conn.execute(
        """DELETE FROM player_divisions pd USING divisions d, divisions target
           WHERE pd.division_id = d.id AND target.id = %s AND pd.player_id = %s
             AND (d.year, lower(d.season)) <> (target.year, lower(target.season))""",
        (division_id, player_id),
    )
    conn.execute(
        "INSERT INTO player_divisions (player_id, division_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
        (player_id, division_id),
    )
    conn.commit()
    _refresh_main_division(conn, player_id, prefer=division_id if main else None)


def set_registration_position(conn: PGConnection, player_id: int, division_id: int, position: str | None):
    """The position a player asked for when registering in this division
    (see player_divisions.position) -- blank clears it."""
    conn.execute(
        "UPDATE player_divisions SET position = %s WHERE player_id = %s AND division_id = %s",
        ((position or "").strip() or None, player_id, division_id),
    )
    conn.commit()


def list_registration_positions(conn: PGConnection, player_id: int) -> dict[int, str | None]:
    """division_id -> the position this player registered with there, for
    every division they're registered in -- positions are per division, so
    a goalie in one age group can skate in another."""
    return dict(conn.execute(
        "SELECT division_id, position FROM player_divisions WHERE player_id = %s", (player_id,)
    ).fetchall())


def get_registration_positions_for_division(conn: PGConnection, division_id: int) -> dict[int, str]:
    """player_id -> the position they registered with in this division, for
    everyone registered here who gave one -- one query, for roster grids."""
    return {
        r[0]: r[1] for r in conn.execute(
            "SELECT player_id, position FROM player_divisions WHERE division_id = %s AND position IS NOT NULL",
            (division_id,),
        ).fetchall()
    }


def is_goalie(position: str | None) -> bool:
    """Whether a position (registration preference or roster position)
    means goalie, e.g. "Goalie", "goaltender", "G"."""
    position = (position or "").strip().lower()
    return "goal" in position or position == "g"


def unregister_player_from_division(conn: PGConnection, player_id: int, division_id: int):
    """Removes one division registration; if it was the player's main
    division, another of their registrations (if any) takes over."""
    conn.execute(
        "DELETE FROM player_divisions WHERE player_id = %s AND division_id = %s", (player_id, division_id)
    )
    conn.commit()
    _refresh_main_division(conn, player_id)


def _set_main_division(conn: PGConnection, player_id: int, division_id: int | None):
    """What setting a player's (main) division means now that a player can
    be registered in several: None unregisters them everywhere; otherwise
    their old main division is swapped for this one (a move, as before),
    keeping any other same-season age group they're also registered in."""
    if division_id is None:
        conn.execute("DELETE FROM player_divisions WHERE player_id = %s", (player_id,))
        conn.commit()
        _refresh_main_division(conn, player_id)
        return
    current = conn.execute("SELECT current_division_id FROM players WHERE id = %s", (player_id,)).fetchone()
    if current and current[0] is not None and current[0] != division_id:
        conn.execute(
            "DELETE FROM player_divisions WHERE player_id = %s AND division_id = %s", (player_id, current[0])
        )
    register_player_in_division(conn, player_id, division_id, main=True)


def update_player(conn: PGConnection, player_id: int, **fields):
    """Update any subset of a player's profile fields, e.g.
    update_player(conn, 5, first_name="Alex", contact_phone="412-555-0100").

    Touching any contact_* field re-derives parent_id too (merged with
    whichever contact fields aren't part of this update), so editing just
    the phone number, say, still matches/creates the right parent using
    the name already on file rather than losing that context.

    current_division_id sets the player's main division -- see
    _set_main_division; register_player_in_division adds a second age
    group instead."""
    allowed = {
        "first_name", "last_name", "nickname", "birth_date", "current_division_id",
        "contact_first_name", "contact_last_name", "contact_phone", "contact_email", "usa_ball_hockey_id",
    }
    updates = {k: v for k, v in fields.items() if k in allowed}
    if "current_division_id" in updates:
        _set_main_division(conn, player_id, updates.pop("current_division_id"))
    if not updates:
        return
    contact_fields = ("contact_first_name", "contact_last_name", "contact_phone", "contact_email")
    if any(f in updates for f in contact_fields):
        current = get_player(conn, player_id) or {}
        merged = {f: updates.get(f, current.get(f)) for f in contact_fields}
        updates["parent_id"] = get_or_create_parent(conn, *(merged[f] for f in contact_fields))
    set_clause = ", ".join(f"{k} = %s" for k in updates)
    conn.execute(
        f"UPDATE players SET {set_clause} WHERE id = %s", (*updates.values(), player_id)
    )
    conn.commit()
    if "parent_id" in updates:
        harden_sibling_requests(conn)


def soft_delete_player(conn: PGConnection, player_id: int):
    conn.execute(
        "UPDATE players SET deleted_at = %s WHERE id = %s",
        (_utcnow().isoformat(timespec="seconds"), player_id),
    )
    conn.commit()


def restore_player(conn: PGConnection, player_id: int):
    conn.execute("UPDATE players SET deleted_at = NULL WHERE id = %s", (player_id,))
    conn.commit()


def player_division_history(conn: PGConnection, player_id: int) -> list[dict]:
    """Every division this player has a roster entry in (with the team and
    jersey number they wore), derived by joining roster_entries -> teams ->
    divisions rather than tracked separately, so it can never drift out of
    sync with the actual rosters."""
    rows = conn.execute(
        """SELECT DISTINCT d.id, d.year, d.season, d.age_group, d.category, t.name, re.number, t.id
           FROM roster_entries re
           JOIN teams t ON t.id = re.team_id
           JOIN divisions d ON d.id = t.division_id
           WHERE re.player_id = %s
           ORDER BY d.year DESC, d.season""",
        (player_id,),
    ).fetchall()
    return [
        {
            "division_id": r[0], "year": r[1], "season": display_text(r[2]),
            "age_group": r[3], "category": r[4], "team_name": display_text(r[5]), "number": r[6],
            "team_id": r[7],
        }
        for r in rows
    ]


def player_division_histories(conn: PGConnection, player_ids: list[int]) -> dict[int, list[dict]]:
    """Same data as player_division_history, for every id in player_ids at
    once — one query instead of one per player. Used wherever a list of
    many players needs their history (e.g. the Players tab's picker
    labels), since that N+1 pattern was slow enough over a remote database
    connection to make the whole app feel unresponsive on every rerun."""
    if not player_ids:
        return {}
    rows = conn.execute(
        """SELECT re.player_id, d.id, d.year, d.season, d.age_group, d.category, t.name, re.number, t.id
           FROM roster_entries re
           JOIN teams t ON t.id = re.team_id
           JOIN divisions d ON d.id = t.division_id
           WHERE re.player_id = ANY(%s)
           ORDER BY re.player_id, d.year DESC, d.season""",
        (player_ids,),
    ).fetchall()
    result: dict[int, list[dict]] = {}
    for r in rows:
        result.setdefault(r[0], []).append({
            "division_id": r[1], "year": r[2], "season": display_text(r[3]),
            "age_group": r[4], "category": r[5], "team_name": display_text(r[6]), "number": r[7],
            "team_id": r[8],
        })
    return result


def get_positions_for_team(conn: PGConnection, division_id: int, team_id: int) -> dict[int, str]:
    """Every position already set for this team/division, player_id ->
    position, in one query — used to batch-populate Team Rosters' Position
    column instead of one get_position() round trip per row."""
    rows = conn.execute(
        "SELECT player_id, position FROM player_positions WHERE division_id = %s AND team_id = %s",
        (division_id, team_id),
    ).fetchall()
    return {r[0]: r[1] for r in rows}


def get_season_grades_for_division(conn: PGConnection, division_id: int) -> dict[int, str]:
    """Every player's most recent evaluation grade for this division,
    player_id -> grade, in one query — used to batch-populate Team
    Rosters' Season Grade column instead of one get_season_grade() round
    trip per row."""
    rows = conn.execute(
        """SELECT DISTINCT ON (player_id) player_id, grade
           FROM evaluations WHERE division_id = %s
           ORDER BY player_id, created_at DESC, id DESC""",
        (division_id,),
    ).fetchall()
    return {r[0]: r[1] for r in rows}


def get_latest_grades_with_source(
    conn: PGConnection, division_id: int, player_ids: list[int]
) -> dict[int, dict]:
    """Like get_latest_grades, but also reports which division each grade
    actually came from, so a caller can flag a grade carried over from a
    different (usually past) division/age-group distinctly rather than
    presenting it as if it were evaluated in this one. player_id ->
    {"grade": str, "division_id": int, "is_current_division": bool},
    omitting anyone with no evaluation anywhere. Each entry also has
    Otherwise-latest means the most recent *season* (year, then spring <
    summer < fall < winter, as _SEASON_ORDER), not whichever grade was
    entered into the app last -- a past season imported later mustn't win.
    "same_age_group": whether the grade's division is this division's age
    group -- a grade from a different age group is flagged with an
    asterisk wherever grades are shown (see grade_display)."""
    if not player_ids:
        return {}
    rows = conn.execute(
        """SELECT DISTINCT ON (e.player_id) e.player_id, e.grade, e.division_id,
                  d.age_group = (SELECT age_group FROM divisions WHERE id = %s)
           FROM evaluations e JOIN divisions d ON d.id = e.division_id
           WHERE e.player_id = ANY(%s)
           ORDER BY e.player_id, (e.division_id = %s) DESC,
                    d.year DESC,
                    CASE lower(d.season) WHEN 'winter' THEN 3 WHEN 'fall' THEN 2
                                         WHEN 'summer' THEN 1 WHEN 'spring' THEN 0 ELSE -1 END DESC,
                    e.created_at DESC, e.id DESC""",
        (division_id, player_ids, division_id),
    ).fetchall()
    return {
        r[0]: {
            "grade": r[1], "division_id": r[2], "is_current_division": r[2] == division_id,
            "same_age_group": bool(r[3]),
        }
        for r in rows
    }


def grade_display(grade_info: dict | None) -> str | None:
    """A get_latest_grades_with_source entry as shown to people: the grade,
    with a trailing "*" when it came from a different age group."""
    if not grade_info or not grade_info["grade"]:
        return None
    return grade_info["grade"] + ("" if grade_info["same_age_group"] else "*")


def get_latest_grades(conn: PGConnection, division_id: int, player_ids: list[int]) -> dict[int, str]:
    """Each player's latest *available* grade for reference in this
    division: this division's own evaluation if one exists, otherwise
    their most recent evaluation from any other division — so a newly
    imported or returning player still shows a useful grade before
    they've been evaluated this season, instead of a blank cell. Used by
    the Divisions page's Players table (and its per-team grade
    breakdown); the player form's own Season Grade editor stays scoped to
    exactly the Working Division on purpose (see season_grade_input) —
    this is a read-only display convenience, not what gets edited.
    player_id -> grade, omitting anyone with no evaluation anywhere.
    See get_latest_grades_with_source if you also need to know whether a
    grade was carried over from a different division."""
    return {
        pid: info["grade"]
        for pid, info in get_latest_grades_with_source(conn, division_id, player_ids).items()
    }


def list_evaluated_player_ids(conn: PGConnection, division_id: int) -> set[int]:
    """Every player_id with at least one evaluation recorded for this
    division — used to filter for "has a rating on file for division X",
    e.g. checking who was already evaluated in a past season."""
    rows = conn.execute(
        "SELECT DISTINCT player_id FROM evaluations WHERE division_id = %s", (division_id,)
    ).fetchall()
    return {r[0] for r in rows}


# ---------------------------------------------------------------------------
# Player draft — a live, snake-order draft of a division's registered-but-
# unrostered players onto its teams. One active draft per division; delete
# it (delete_draft) to start over.
# ---------------------------------------------------------------------------

# A draft's own rules, each changeable per draft (see update_draft_settings):
#   order_type    "snake" (each round reverses the order) or "linear" (same order every round)
#   rounds        stop after this many rounds; None = keep going until the pool is empty
#   pick_seconds  the pick clock shown to everyone; None = no clock. It's a prompt, not
#                 an enforcer: nothing is picked automatically when it runs out.
#   who_picks     "coaches" (the team's own coach, or an admin) or "admins" (admins only)
DRAFT_SETTING_DEFAULTS = {"order_type": "snake", "rounds": None, "pick_seconds": None, "who_picks": "coaches"}


def clean_draft_settings(settings: dict | None) -> dict:
    """The given settings checked and laid over the defaults. Raises
    ValueError for a value that isn't allowed; unknown keys are dropped."""
    merged = {**DRAFT_SETTING_DEFAULTS, **{k: v for k, v in (settings or {}).items() if k in DRAFT_SETTING_DEFAULTS}}
    if merged["order_type"] not in ("snake", "linear"):
        raise ValueError("Draft order must be snake or linear.")
    if merged["who_picks"] not in ("coaches", "admins"):
        raise ValueError("Who picks must be coaches or admins.")
    for key, low, high in (("rounds", 1, 99), ("pick_seconds", 5, 3600)):
        if merged[key] in ("", 0):
            merged[key] = None
        if merged[key] is not None:
            merged[key] = int(merged[key])
            if not low <= merged[key] <= high:
                raise ValueError(f"{key.replace('_', ' ').capitalize()} must be between {low} and {high}.")
    return merged


_DRAFT_COLS = "id, division_id, status, current_pick_number, is_mock, settings, pick_started_at, now()"


def _draft_row(row) -> dict:
    return {
        "id": row[0], "division_id": row[1], "status": row[2], "current_pick_number": row[3],
        "is_mock": bool(row[4]), "settings": clean_draft_settings(row[5]),
        # When this pick went on the clock, and the server's own time to measure it against.
        "pick_started_at": row[6].isoformat(), "server_now": row[7].isoformat(),
    }


def get_draft(conn: PGConnection, division_id: int, mock: bool = False) -> dict | None:
    """The division's draft -- its real one, or with mock=True its mock
    (practice) draft; a division can have one of each at once."""
    row = conn.execute(
        f"SELECT {_DRAFT_COLS} FROM drafts WHERE division_id = %s AND is_mock = %s", (division_id, mock)
    ).fetchone()
    return _draft_row(row) if row else None


def get_draft_by_id(conn: PGConnection, draft_id: int) -> dict | None:
    row = conn.execute(f"SELECT {_DRAFT_COLS} FROM drafts WHERE id = %s", (draft_id,)).fetchone()
    return _draft_row(row) if row else None


def update_draft_settings(conn: PGConnection, draft_id: int, settings: dict) -> dict:
    """Changes some of a draft's settings, even mid-draft. The order type
    can only change before the first pick, since it decides whose pick each
    one already made was. Lowering `rounds` to at or below what's been
    played finishes the draft; raising it reopens one that ended on rounds."""
    draft = get_draft_by_id(conn, draft_id)
    if draft is None:
        raise ValueError("Draft not found.")
    merged = clean_draft_settings({**draft["settings"], **settings})
    picks_made = conn.execute("SELECT COUNT(*) FROM draft_picks WHERE draft_id = %s", (draft_id,)).fetchone()[0]
    if merged["order_type"] != draft["settings"]["order_type"] and picks_made:
        raise ValueError("The draft order can't change once picks have been made — undo them first.")
    conn.execute("UPDATE drafts SET settings = %s WHERE id = %s", (json.dumps(merged), draft_id))
    _refresh_draft_status(conn, draft_id)
    conn.commit()
    return merged


def _refresh_draft_status(conn: PGConnection, draft_id: int) -> None:
    """Sets the draft completed or in progress from where it stands: done
    when its pool is empty or its rounds are used up. Doesn't commit."""
    draft = get_draft_by_id(conn, draft_id)
    teams = conn.execute("SELECT COUNT(*) FROM draft_order WHERE draft_id = %s", (draft_id,)).fetchone()[0]
    rounds = draft["settings"]["rounds"]
    out_of_rounds = rounds is not None and teams and draft["current_pick_number"] > rounds * teams
    done = out_of_rounds or not draft_pool_for(conn, draft)
    conn.execute(
        "UPDATE drafts SET status = %s WHERE id = %s", ("completed" if done else "in_progress", draft_id)
    )


def list_draft_order(conn: PGConnection, draft_id: int) -> list[dict]:
    rows = conn.execute(
        """SELECT o.slot, o.team_id, t.name FROM draft_order o
           JOIN teams t ON t.id = o.team_id
           WHERE o.draft_id = %s ORDER BY o.slot""",
        (draft_id,),
    ).fetchall()
    return [{"slot": r[0], "team_id": r[1], "team_name": display_text(r[2])} for r in rows]


def draft_pool(conn: PGConnection, division_id: int) -> list[dict]:
    """Players eligible to be drafted: registered for this division
    (player_divisions) and not already on any of its teams' rosters.
    "position" is the one they asked for when registering; "grade" is their
    latest available one as shown everywhere else (grade_display: "B", or
    "B*" from a different age group), None if they've never been graded."""
    rows = conn.execute(
        """SELECT p.id, p.first_name, p.last_name, p.nickname, p.birth_date, pd.position
           FROM players p JOIN player_divisions pd ON pd.player_id = p.id AND pd.division_id = %s
           WHERE p.deleted_at IS NULL
             AND p.id NOT IN (
                 SELECT re.player_id FROM roster_entries re
                 JOIN teams t ON t.id = re.team_id
                 WHERE t.division_id = %s AND re.player_id IS NOT NULL
             )
           ORDER BY p.last_name, p.first_name""",
        (division_id, division_id),
    ).fetchall()
    cols = ["id", "first_name", "last_name", "nickname", "birth_date", "position"]
    players = [dict(zip(cols, r)) for r in rows]
    grades = get_latest_grades_with_source(conn, division_id, [p["id"] for p in players])
    for p in players:
        p["name"] = full_name(p["first_name"], p["last_name"])
        p["grade"] = grade_display(grades.get(p["id"]))
    return players


def draft_pool_for(conn: PGConnection, draft: dict) -> list[dict]:
    """Who can still be picked in this draft. A real draft's pool is
    draft_pool. A mock draft never touches rosters, so its pool is everyone
    registered in the division -- on a team already or not -- minus whoever
    the mock itself has picked; that way a mock can be run for practice even
    after the real teams are set."""
    if not draft["is_mock"]:
        return draft_pool(conn, draft["division_id"])
    rows = conn.execute(
        """SELECT p.id, p.first_name, p.last_name, p.nickname, p.birth_date, pd.position
           FROM players p JOIN player_divisions pd ON pd.player_id = p.id AND pd.division_id = %s
           WHERE p.deleted_at IS NULL
             AND p.id NOT IN (SELECT player_id FROM draft_picks WHERE draft_id = %s)
           ORDER BY p.last_name, p.first_name""",
        (draft["division_id"], draft["id"]),
    ).fetchall()
    cols = ["id", "first_name", "last_name", "nickname", "birth_date", "position"]
    players = [dict(zip(cols, r)) for r in rows]
    grades = get_latest_grades_with_source(conn, draft["division_id"], [p["id"] for p in players])
    for p in players:
        p["name"] = full_name(p["first_name"], p["last_name"])
        p["grade"] = grade_display(grades.get(p["id"]))
    return players


def _snake_team_id(order: list[dict], pick_number: int, linear: bool = False) -> tuple[int, int]:
    """(team_id, round) for a 1-based overall pick_number, given round-1
    order — odd rounds go slot 1..N, even rounds reverse to N..1 (or, for a
    linear draft, every round goes 1..N)."""
    n = len(order)
    round_num = (pick_number - 1) // n + 1
    pos_in_round = (pick_number - 1) % n
    if round_num % 2 == 0 and not linear:
        pos_in_round = n - 1 - pos_in_round
    return order[pos_in_round]["team_id"], round_num


def current_pick_team_id(conn: PGConnection, draft_id: int) -> int | None:
    """The team whose turn the current pick is — None if the draft has no
    team order (shouldn't happen once started) or has finished."""
    order = list_draft_order(conn, draft_id)
    draft = get_draft_by_id(conn, draft_id)
    if not order or draft is None or draft["status"] != "in_progress":
        return None
    team_id, _ = _snake_team_id(order, draft["current_pick_number"], draft["settings"]["order_type"] == "linear")
    return team_id


def start_draft(
    conn: PGConnection, division_id: int, team_ids_in_order: list[int],
    mock: bool = False, settings: dict | None = None,
) -> int:
    """Create a new draft for a division with the given round-1 team order
    and settings (see DRAFT_SETTING_DEFAULTS) -- its real draft, or with
    mock=True a practice one whose picks change no roster. Raises ValueError
    if one of that kind already exists for this division."""
    if get_draft(conn, division_id, mock) is not None:
        raise ValueError(
            f"A {'mock ' if mock else ''}draft already exists for this division — delete it first to start over."
        )
    if not team_ids_in_order:
        raise ValueError("Need at least one team to draft into.")
    cur = conn.execute(
        "INSERT INTO drafts (division_id, is_mock, settings) VALUES (%s, %s, %s) RETURNING id",
        (division_id, mock, json.dumps(clean_draft_settings(settings))),
    )
    draft_id = cur.fetchone()[0]
    for slot, team_id in enumerate(team_ids_in_order, start=1):
        conn.execute(
            "INSERT INTO draft_order (draft_id, team_id, slot) VALUES (%s, %s, %s)", (draft_id, team_id, slot)
        )
    conn.commit()
    return draft_id


def delete_draft(conn: PGConnection, draft_id: int):
    """Deletes the draft's own tracking (order/pick history) only — NOT the
    roster rows its picks already created, which by now are just normal
    roster entries like any other (edit/remove those from Team Rosters).
    A mock draft never made any, so deleting one leaves nothing behind."""
    conn.execute("DELETE FROM drafts WHERE id = %s", (draft_id,))
    conn.commit()


def submit_draft_pick(conn: PGConnection, draft_id: int, player_id: int) -> int:
    """Records the next pick for whichever team's turn it is, and creates a
    roster row for that player on that team — jersey number left as a
    placeholder ("TBD<n>") for the coach to fill in later via Team Rosters,
    same as any other roster row. A mock draft records the pick only: no
    roster row, nothing real changes. Raises ValueError if the draft isn't in
    progress or the player isn't in its pool. Returns the new roster row's
    id (None for a mock)."""
    draft = get_draft_by_id(conn, draft_id)
    if draft is None:
        raise ValueError("Draft not found.")
    pick_number = draft["current_pick_number"]
    if draft["status"] != "in_progress":
        raise ValueError("This draft has already finished.")

    order = list_draft_order(conn, draft_id)
    team_id, round_num = _snake_team_id(order, pick_number, draft["settings"]["order_type"] == "linear")

    if player_id not in {p["id"] for p in draft_pool_for(conn, draft)}:
        raise ValueError(
            "That player isn't in this draft's pool (already picked, or not registered for this division)."
            if draft["is_mock"] else
            "That player isn't in this draft's pool (already rostered, or not registered for this division)."
        )

    roster_entry_id = None
    if not draft["is_mock"]:
        already_on_team = conn.execute(
            "SELECT COUNT(*) FROM roster_entries WHERE team_id = %s AND number LIKE 'TBD%%'", (team_id,)
        ).fetchone()[0]
        player = get_player(conn, player_id)
        roster_entry_id = add_roster_entry(
            conn, team_id, f"TBD{already_on_team + 1}", player["name"], player_id=player_id
        )

    conn.execute(
        """INSERT INTO draft_picks (draft_id, pick_number, round, team_id, player_id, roster_entry_id)
           VALUES (%s, %s, %s, %s, %s, %s)""",
        (draft_id, pick_number, round_num, team_id, player_id, roster_entry_id),
    )
    conn.execute(
        "UPDATE drafts SET current_pick_number = %s, pick_started_at = now() WHERE id = %s",
        (pick_number + 1, draft_id),
    )
    _refresh_draft_status(conn, draft_id)
    conn.commit()
    return roster_entry_id


_GRADE_ORDER = "ABCD"


def auto_pick(conn: PGConnection, draft_id: int) -> int:
    """Makes the current pick for whoever is on the clock: the best player
    left, by grade (A first; a move-up grade just behind the plain one;
    ungraded last), then by name. Mock drafts only -- it's there so one
    person can run a practice draft without playing every team. Returns the
    player picked."""
    draft = get_draft_by_id(conn, draft_id)
    if draft is None:
        raise ValueError("Draft not found.")
    if not draft["is_mock"]:
        raise ValueError("Auto-pick is only for mock drafts.")
    pool = draft_pool_for(conn, draft)
    if not pool:
        raise ValueError("Nobody is left to pick.")

    def rank(p: dict) -> tuple:
        grade = p["grade"] or ""
        tier = _GRADE_ORDER.find(grade[:1].upper()) if grade else -1
        return (tier if tier >= 0 else 9, "*" in grade, (p["last_name"] or "").lower(), p["first_name"].lower())

    best = min(pool, key=rank)
    submit_draft_pick(conn, draft_id, best["id"])
    return best["id"]


def undo_last_pick(conn: PGConnection, draft_id: int):
    """Removes the most recent pick and the roster row it created, and
    rewinds current_pick_number so that pick is up for grabs again."""
    last = conn.execute(
        "SELECT id, pick_number, roster_entry_id FROM draft_picks WHERE draft_id = %s ORDER BY pick_number DESC LIMIT 1",
        (draft_id,),
    ).fetchone()
    if last is None:
        raise ValueError("No picks to undo.")
    pick_id, pick_number, roster_entry_id = last
    conn.execute("DELETE FROM draft_picks WHERE id = %s", (pick_id,))
    if roster_entry_id is not None:
        conn.execute("DELETE FROM roster_entries WHERE id = %s", (roster_entry_id,))
    conn.execute(
        "UPDATE drafts SET current_pick_number = %s, status = 'in_progress', pick_started_at = now() WHERE id = %s",
        (pick_number, draft_id),
    )
    conn.commit()


def list_draft_picks(conn: PGConnection, draft_id: int) -> list[dict]:
    """The draft's picks in order, each with the player's registered
    position and latest grade (as in draft_pool), for a draft board."""
    rows = conn.execute(
        """SELECT dp.pick_number, dp.round, t.name, p.first_name, p.last_name, p.nickname, dp.picked_at,
                  dp.team_id, dp.player_id, pd.position, d.division_id
           FROM draft_picks dp
           JOIN drafts d ON d.id = dp.draft_id
           JOIN teams t ON t.id = dp.team_id
           JOIN players p ON p.id = dp.player_id
           LEFT JOIN player_divisions pd ON pd.player_id = dp.player_id AND pd.division_id = d.division_id
           WHERE dp.draft_id = %s ORDER BY dp.pick_number""",
        (draft_id,),
    ).fetchall()
    cols = ["pick_number", "round", "team_name", "first_name", "last_name", "nickname", "picked_at",
            "team_id", "player_id", "position"]
    picks = [dict(zip(cols, r)) for r in rows]
    grades = get_latest_grades_with_source(conn, rows[0][10], [p["player_id"] for p in picks]) if rows else {}
    for p in picks:
        p["team_name"] = display_text(p["team_name"])
        p["player_name"] = full_name(p["first_name"], p["last_name"])
        p["grade"] = grade_display(grades.get(p["player_id"]))
    return picks


# ---------------------------------------------------------------------------
# Coaches (global; assigned to a team, which anchors them to one division)
# ---------------------------------------------------------------------------

def list_coaches(conn: PGConnection, include_deleted: bool = False) -> list[dict]:
    where = "" if include_deleted else "WHERE deleted_at IS NULL"
    rows = conn.execute(
        f"""SELECT id, first_name, last_name, nickname, phone, email, deleted_at
            FROM coaches {where} ORDER BY last_name, first_name"""
    ).fetchall()
    cols = ["id", "first_name", "last_name", "nickname", "phone", "email", "deleted_at"]
    coaches = [dict(zip(cols, r)) for r in rows]
    # "name" is a derived display convenience, same as players.name — see
    # list_players.
    for c in coaches:
        c["name"] = full_name(c["first_name"], c["last_name"])
    return coaches


def get_coach(conn: PGConnection, coach_id: int) -> dict | None:
    coaches = {c["id"]: c for c in list_coaches(conn, include_deleted=True)}
    return coaches.get(coach_id)


def add_coach(
    conn: PGConnection, first_name: str, last_name: str | None = None, nickname: str | None = None,
    phone: str | None = None, email: str | None = None,
) -> int:
    cur = conn.execute(
        """INSERT INTO coaches (first_name, last_name, nickname, phone, email)
           VALUES (%s, %s, %s, %s, %s) RETURNING id""",
        (first_name.strip(), (last_name or "").strip() or None, (nickname or "").strip() or None,
         phone, email),
    )
    coach_id = cur.fetchone()[0]
    conn.commit()
    return coach_id


def update_coach(conn: PGConnection, coach_id: int, **fields):
    """Update any subset of a coach's profile fields, e.g.
    update_coach(conn, 5, first_name="Alex", phone="412-555-0100")."""
    allowed = {"first_name", "last_name", "nickname", "phone", "email"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return
    set_clause = ", ".join(f"{k} = %s" for k in updates)
    conn.execute(f"UPDATE coaches SET {set_clause} WHERE id = %s", (*updates.values(), coach_id))
    conn.commit()


def soft_delete_coach(conn: PGConnection, coach_id: int):
    conn.execute(
        "UPDATE coaches SET deleted_at = %s WHERE id = %s",
        (_utcnow().isoformat(timespec="seconds"), coach_id),
    )
    conn.commit()


def restore_coach(conn: PGConnection, coach_id: int):
    conn.execute("UPDATE coaches SET deleted_at = NULL WHERE id = %s", (coach_id,))
    conn.commit()


def assign_coach_to_team(conn: PGConnection, team_id: int, coach_id: int):
    """Raises ValueError in either direction of a one-team-one-coach rule:
    if this team already has a *different* coach assigned (a team has
    exactly one coach at a time — remove the existing one first to replace
    them), or if this coach already coaches a different team in the same
    division (a coach can coach only one team per division, though that's
    still multiple teams across a season's different divisions, e.g. U10
    Summer and U13 Summer, or across different seasons)."""
    row = conn.execute("SELECT division_id FROM teams WHERE id = %s", (team_id,)).fetchone()
    if row is None:
        raise ValueError("Team not found.")
    division_id = row[0]

    existing_team_coach = conn.execute(
        "SELECT c.first_name, c.last_name FROM team_coaches tc JOIN coaches c ON c.id = tc.coach_id "
        "WHERE tc.team_id = %s AND tc.coach_id != %s",
        (team_id, coach_id),
    ).fetchone()
    if existing_team_coach:
        raise ValueError(
            f"This team already has a coach ({full_name(*existing_team_coach)}) — remove them first."
        )

    conflict = conn.execute(
        """SELECT t.name FROM team_coaches tc
           JOIN teams t ON t.id = tc.team_id
           WHERE tc.coach_id = %s AND t.division_id = %s AND t.id != %s""",
        (coach_id, division_id, team_id),
    ).fetchone()
    if conflict:
        raise ValueError(f"This coach already coaches {conflict[0]} in this division.")
    conn.execute(
        "INSERT INTO team_coaches (team_id, coach_id) VALUES (%s, %s) "
        "ON CONFLICT (team_id, coach_id) DO NOTHING",
        (team_id, coach_id),
    )
    conn.commit()


def remove_coach_from_team(conn: PGConnection, team_id: int, coach_id: int):
    conn.execute(
        "DELETE FROM team_coaches WHERE team_id = %s AND coach_id = %s", (team_id, coach_id)
    )
    conn.commit()


def list_team_coaches(conn: PGConnection, team_id: int) -> list[dict]:
    rows = conn.execute(
        """SELECT c.id, c.first_name, c.last_name, c.nickname FROM team_coaches tc
           JOIN coaches c ON c.id = tc.coach_id
           WHERE tc.team_id = %s AND c.deleted_at IS NULL ORDER BY c.last_name, c.first_name""",
        (team_id,),
    ).fetchall()
    return [
        {"id": r[0], "first_name": r[1], "last_name": r[2], "nickname": r[3], "name": full_name(r[1], r[2])}
        for r in rows
    ]


def list_team_coaches_for_division(conn: PGConnection, division_id: int) -> dict[int, list[dict]]:
    """Every team's assigned coach(es) in this division, team_id -> [coach
    dicts] (empty list if none), in one query — used to label team pickers
    with who coaches each one without a list_team_coaches() round trip per
    team. Teams with no coach still get a (empty-list) entry, via the LEFT
    JOIN, so callers don't need a fallback for a missing key."""
    rows = conn.execute(
        """SELECT t.id, c.id, c.first_name, c.last_name, c.nickname
           FROM teams t
           LEFT JOIN team_coaches tc ON tc.team_id = t.id
           LEFT JOIN coaches c ON c.id = tc.coach_id AND c.deleted_at IS NULL
           WHERE t.division_id = %s
           ORDER BY t.id, c.last_name, c.first_name""",
        (division_id,),
    ).fetchall()
    result: dict[int, list[dict]] = {}
    for team_id, coach_id, first_name, last_name, nickname in rows:
        result.setdefault(team_id, [])
        if coach_id is not None:
            result[team_id].append({
                "id": coach_id, "first_name": first_name, "last_name": last_name, "nickname": nickname,
                "name": full_name(first_name, last_name),
            })
    return result


def list_coach_teams(conn: PGConnection, coach_id: int) -> list[dict]:
    """Every team this coach is/has been assigned to, across every division
    and season — since teams are scoped one-per-season (a returning coach
    gets a new team_coaches row each season rather than reusing last
    season's team_id), this naturally accumulates the coach's full
    multi-season coaching history, not just their current assignment(s)."""
    rows = conn.execute(
        """SELECT t.id, t.name, d.id, d.year, d.season, d.age_group, d.category
           FROM team_coaches tc
           JOIN teams t ON t.id = tc.team_id
           JOIN divisions d ON d.id = t.division_id
           WHERE tc.coach_id = %s
           ORDER BY d.year DESC, d.season, t.name""",
        (coach_id,),
    ).fetchall()
    cols = ["team_id", "team_name", "division_id", "year", "season", "age_group", "category"]
    return [dict(zip(cols, r)) for r in rows]


# --- Coach children: explicit link from a coach to their own registered --
# player(s), so "does this coach have kids registered" and "which ones" can
# be answered directly rather than guessed from a name/contact-info match.

def list_coach_children(conn: PGConnection, coach_id: int) -> list[dict]:
    rows = conn.execute(
        """SELECT p.id, p.first_name, p.last_name, p.nickname, p.current_division_id
           FROM coach_children cc JOIN players p ON p.id = cc.player_id
           WHERE cc.coach_id = %s AND p.deleted_at IS NULL
           ORDER BY p.last_name, p.first_name""",
        (coach_id,),
    ).fetchall()
    cols = ["id", "first_name", "last_name", "nickname", "current_division_id"]
    children = [dict(zip(cols, r)) for r in rows]
    division_ids: dict[int, list[int]] = {}
    for player_id, division_id in conn.execute(
        "SELECT player_id, division_id FROM player_divisions WHERE player_id = ANY(%s)",
        ([c["id"] for c in children],),
    ).fetchall():
        division_ids.setdefault(player_id, []).append(division_id)
    for c in children:
        c["name"] = full_name(c["first_name"], c["last_name"])
        c["division_ids"] = division_ids.get(c["id"], [])
    return children


def link_coach_child(conn: PGConnection, coach_id: int, player_id: int):
    conn.execute(
        "INSERT INTO coach_children (coach_id, player_id) VALUES (%s, %s) "
        "ON CONFLICT (coach_id, player_id) DO NOTHING",
        (coach_id, player_id),
    )
    conn.commit()


def unlink_coach_child(conn: PGConnection, coach_id: int, player_id: int):
    conn.execute("DELETE FROM coach_children WHERE coach_id = %s AND player_id = %s", (coach_id, player_id))
    conn.commit()


def coach_ids_with_children(conn: PGConnection) -> set[int]:
    """Every coach_id with at least one linked child — used to filter/flag
    "has children registered" without an N+1 query per coach."""
    rows = conn.execute("SELECT DISTINCT coach_id FROM coach_children").fetchall()
    return {r[0] for r in rows}


def find_coach_children_in_division(conn: PGConnection, coach_id: int, division_id: int) -> list[dict]:
    """This coach's registered child(ren) currently in this division —
    the explicit coach_children link if one exists there; otherwise a
    best-effort fallback that looks for a player registered in this
    division (player_divisions) whose contact name matches the
    coach's own name and, if found, links them (see link_coach_child) so
    the match becomes an explicit, authoritative one from here on. This
    mirrors get_or_create_parent's contact-based auto-matching, just
    starting from the coach's own name instead of a shared parent —
    used by the Divisions page's coach-carryover panel so a returning
    coach whose kid is obviously registered under a matching name isn't
    wrongly treated as unrelated just because nobody's linked them yet.
    Still returns [] (never guesses) when no name matches, so the
    caller can prompt to link one manually instead."""
    explicit = [c for c in list_coach_children(conn, coach_id) if division_id in c["division_ids"]]
    if explicit:
        return explicit

    coach = get_coach(conn, coach_id)
    coach_key = (normalize_text(coach["first_name"]), normalize_text(coach["last_name"])) if coach else (None, None)
    if not coach_key[0]:
        return []

    for p in list_players_in_division(conn, division_id):
        player_key = (normalize_text(p.get("contact_first_name")), normalize_text(p.get("contact_last_name")))
        if player_key == coach_key:
            link_coach_child(conn, coach_id, p["id"])
            return [p]
    return []


# ---------------------------------------------------------------------------
# Auto-draft — a one-shot alternative to the live pick-by-pick draft above
# (start_draft/submit_draft_pick), which assigns the *entire* pool onto
# teams in a single pass instead of one pick at a time. Bypasses that flow
# entirely (no drafts/draft_order/draft_picks rows) because its hard
# placements -- siblings kept together, a coach's kid seated with their
# own parent's team -- can't be honored by submit_draft_pick's fixed snake
# turn order, which always determines the team for a pick, never the caller.
# ---------------------------------------------------------------------------

_AUTO_DRAFT_TIER_RANK = {"A": 0, "B": 1, "C": 2}  # anything else (D, or ungraded/"New") shares tier 3
_AUTO_DRAFT_TIER_SKILL = {0: 4, 1: 3, 2: 2, 3: 1}  # numeric skill value per tier, for balancing totals
# How far (in the skill points above) a requested teammate's team may
# already be ahead of the weakest team for a play-with request to still be
# honored -- two grade steps, e.g. an A-led team vs. a C-led one.
_AUTO_DRAFT_REQUEST_SKILL_SLACK = 2
# A team left without a goalie (fewer goalies than teams) counts as this
# many skill points weaker while balancing, so it drafts a little better
# to make up for it -- about one C player's worth.
_AUTO_DRAFT_NO_GOALIE_BONUS = 2


# After placement, auto_draft swaps same-grade players to reunite split soft
# play-with requests -- as long as the gap between the youngest and oldest
# team's average age stays within this (or, if it's already wider, doesn't
# grow).
_AUTO_DRAFT_SWAP_AGE_GAP_DAYS = 365


def _swap_to_join_requests(
    assignments: dict[int, int], existing_team_by_player: dict[int, int], pool_by_id: dict[int, dict],
    units: list[dict], unit_of_player: dict[int, int], goalie_ids: set[int], coach_kid_ids: set[int],
    tier_rank_of, request_pairs: list[tuple[int, int]], avoid_pairs: list[tuple[int, int]], conn: PGConnection,
) -> None:
    """Post-pass for auto_draft (updates `assignments` in place): for each
    soft request whose two players ended up on different teams, look for a
    one-for-one swap of same-grade players that puts them together -- so
    every team's size, skill and goalies are unchanged -- and make the one
    that keeps team ages most even, if the average-age gap between teams
    stays within _AUTO_DRAFT_SWAP_AGE_GAP_DAYS. Only players placed on
    their own are swapped: never goalies, siblings or hard-request groups,
    coach's kids, or anyone already rostered. A swap never splits a pair
    that's together or puts a "do not play with" pair together."""
    def team(pid: int) -> int | None:
        return assignments.get(pid) or existing_team_by_player.get(pid)

    birth: dict[int, int] = {}
    for pid, birth_date in [(p, pool_by_id[p]["birth_date"]) for p in pool_by_id] + conn.execute(
        "SELECT id, birth_date FROM players WHERE id = ANY(%s)", (list(existing_team_by_player),)
    ).fetchall():
        try:
            birth[pid] = date.fromisoformat(normalize_date(birth_date) or "").toordinal()
        except ValueError:
            pass

    def age_gap() -> float:
        by_team: dict[int, list[int]] = {}
        for pid in set(assignments) | set(existing_team_by_player):
            if pid in birth and team(pid) is not None:
                by_team.setdefault(team(pid), []).append(birth[pid])
        averages = [sum(v) / len(v) for v in by_team.values()]
        return max(averages) - min(averages) if len(averages) > 1 else 0.0

    movable = {
        pid for pid in assignments
        if len(units[unit_of_player[pid]]["player_ids"]) == 1 and units[unit_of_player[pid]]["pinned_team_id"] is None
        and pid not in goalie_ids and pid not in coach_kid_ids
    }

    def breaks_something(moved: set[int]) -> bool:
        together_before = {pair: before for pair, before in pairs_state.items() if moved & set(pair)}
        for (a, b), was_together in together_before.items():
            if was_together and team(a) != team(b):
                return True
        return any(team(a) == team(b) for a, b in avoid_pairs if moved & {a, b})

    improved = True
    while improved:
        improved = False
        pairs_state = {(a, b): team(a) == team(b) for a, b in request_pairs}
        for a, b in request_pairs:
            if team(a) == team(b):
                continue
            gap_now = age_gap()
            best = None
            for mover, stay in ((a, b), (b, a)):
                if mover not in movable:
                    continue
                src, dest = team(mover), team(stay)
                for partner in [p for p in movable if assignments[p] == dest and p != stay]:
                    if tier_rank_of(partner) != tier_rank_of(mover):
                        continue
                    assignments[mover], assignments[partner] = dest, src
                    gap = age_gap()
                    # Must actually join the pair -- otherwise (e.g. swapping
                    # the two halves of the pair) the loop could go forever.
                    ok = (
                        team(mover) == team(stay) and not breaks_something({mover, partner})
                        and gap <= max(_AUTO_DRAFT_SWAP_AGE_GAP_DAYS, gap_now)
                    )
                    assignments[mover], assignments[partner] = src, dest
                    if ok and (best is None or gap < best[0]):
                        best = (gap, mover, partner, src, dest)
            if best:
                _, mover, partner, src, dest = best
                assignments[mover], assignments[partner] = dest, src
                improved = True
                break


def get_auto_draft_run(conn: PGConnection, division_id: int) -> dict | None:
    """The division's auto-draft run — None once undone (undo_auto_draft
    deletes the row) or if auto_draft has never been run for this division.
    "stored" is True once store_auto_draft has locked it in, after which it
    can no longer be undone or re-run."""
    row = conn.execute(
        "SELECT id, roster_entry_ids, coach_assignments, created_at, warnings, stored_at "
        "FROM auto_draft_runs WHERE division_id = %s",
        (division_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "id": row[0], "division_id": division_id,
        "roster_entry_ids": json.loads(row[1]), "coach_assignments": json.loads(row[2]),
        "created_at": row[3], "warnings": json.loads(row[4]) if row[4] else [],
        "stored": row[5] is not None,
    }


_AUTO_DRAFT_STORED_MSG = "This division's auto-draft has been stored, so it can't be undone or re-run."


def store_auto_draft(conn: PGConnection, division_id: int):
    """Locks in this division's auto-draft run: undo_auto_draft and
    auto_draft refuse from then on, so the teams can't be changed by
    accident (trades and roster edits still work). There is deliberately
    no way back. Raises ValueError if there's no run to store."""
    if get_auto_draft_run(conn, division_id) is None:
        raise ValueError("No auto-draft to store for this division.")
    conn.execute(
        "UPDATE auto_draft_runs SET stored_at = CURRENT_TIMESTAMP WHERE division_id = %s AND stored_at IS NULL",
        (division_id,),
    )
    conn.commit()


def _draft_tier_rank(grade_info: dict | None) -> int:
    """A player's auto-draft tier (0 = A ... 3 = D/New) from a
    get_latest_grades_with_source entry. A grade from a different age group
    (a player moving up) counts as New."""
    if not grade_info or not grade_info["same_age_group"]:
        return 3
    return _AUTO_DRAFT_TIER_RANK.get((grade_info["grade"] or "").strip().upper(), 3)


def auto_draft_table(conn: PGConnection, division_id: int) -> list[dict]:
    """The division's current auto-draft run, one row per player it placed:
    {team, coach (the team's), parent_coach (a coach who's this player's
    parent -- see coach_children -- whether or not coaching here), number,
    player_id, name, grade (as displayed), draft_grade (the
    tier auto_draft ranked them by: "A".."C" or "D/New"), birth_date,
    position (registered), goalie, requests: [{name, hard, avoid, together}]}.
    Sorted by team, then draft grade, then oldest first. [] if no run."""
    run = get_auto_draft_run(conn, division_id)
    if run is None or not run["roster_entry_ids"]:
        return []
    rows = conn.execute(
        """SELECT re.number, t.id, t.name, p.id, p.first_name, p.last_name, p.birth_date, pd.position
           FROM roster_entries re
           JOIN teams t ON t.id = re.team_id
           JOIN players p ON p.id = re.player_id
           LEFT JOIN player_divisions pd ON pd.player_id = p.id AND pd.division_id = %s
           WHERE re.id = ANY(%s)""",
        (division_id, run["roster_entry_ids"]),
    ).fetchall()
    grades = get_latest_grades_with_source(conn, division_id, [r[3] for r in rows])
    requests_by_player: dict[int, list[dict]] = {}
    for r in list_division_requests(conn, division_id):
        if not r["other_in_division"]:
            continue
        together = r["team"] is not None and r["team"] == r["other_team"]
        for me, other in ((r["player_id"], r["other_name"]), (r["other_player_id"], r["name"])):
            requests_by_player.setdefault(me, []).append(
                {"name": other, "hard": r["hard"], "avoid": r["avoid"], "together": together}
            )
    coach_of_team = {
        team_id: ", ".join(full_name(c["first_name"], c["last_name"]) for c in coaches) or None
        for team_id, coaches in list_team_coaches_for_division(conn, division_id).items()
    }
    parent_coach: dict[int, list[str]] = {}
    for player_id, first, last in conn.execute(
        """SELECT cc.player_id, c.first_name, c.last_name FROM coach_children cc
           JOIN coaches c ON c.id = cc.coach_id AND c.deleted_at IS NULL
           WHERE cc.player_id = ANY(%s)""",
        ([r[3] for r in rows],),
    ).fetchall():
        parent_coach.setdefault(player_id, []).append(full_name(first, last))
    table = []
    for number, team_id, team, player_id, first, last, birth_date, position in rows:
        tier = _draft_tier_rank(grades.get(player_id))
        table.append({
            "coach": coach_of_team.get(team_id), "parent_coach": ", ".join(parent_coach.get(player_id, [])) or None,
            "team_id": team_id, "team": display_text(team), "number": number, "player_id": player_id,
            "name": full_name(first, last), "grade": grade_display(grades.get(player_id)),
            "draft_grade": "ABC"[tier] if tier < 3 else "D/New", "birth_date": birth_date,
            "position": position, "goalie": is_goalie(position),
            "requests": requests_by_player.get(player_id, []),
        })
    return sorted(table, key=lambda r: (r["team"] or "", r["draft_grade"], r["birth_date"] or "9999"))


def undo_auto_draft(conn: PGConnection, division_id: int):
    """Reverses this division's auto-draft run: removes exactly the roster
    rows and coach assignments it created (anything added or changed
    manually afterward is left alone), then clears the run record so the
    pool is back to how it was beforehand — ready for auto_draft() to be
    run again from scratch. Raises ValueError if there's nothing to undo,
    or if the run has been stored (see store_auto_draft)."""
    run = get_auto_draft_run(conn, division_id)
    if run is None:
        raise ValueError("No auto-draft to undo for this division.")
    if run["stored"]:
        raise ValueError(_AUTO_DRAFT_STORED_MSG)
    for roster_entry_id in run["roster_entry_ids"]:
        conn.execute("DELETE FROM roster_entries WHERE id = %s", (roster_entry_id,))
    for assignment in run["coach_assignments"]:
        conn.execute(
            "DELETE FROM team_coaches WHERE team_id = %s AND coach_id = %s",
            (assignment["team_id"], assignment["coach_id"]),
        )
    conn.execute("DELETE FROM auto_draft_runs WHERE id = %s", (run["id"],))
    conn.commit()


def auto_draft(conn: PGConnection, division_id: int) -> dict:
    """One-shot auto-draft: assigns every currently-undrafted player in this
    division's pool (see draft_pool) onto its teams in a single pass.

    Ranking: A > B > C > (D and ungraded/"New" players, treated as tied
    with each other). A grade from a different age group — a player moving
    up — counts as New. Within each grade, older (by birth date) always
    ranks above younger, so an older "New" player ranks above a younger D.

    Hard placements, resolved before the balanced pass so it treats them
    as already-seated when sizing up how full each team is:
      - Siblings (players sharing a parent, see the parents table) always
        land on the same team. So do both sides of a *hard* play-with
        request (player_requests.hard). If a player so linked already has a
        team in this division from outside this run, the rest of the group
        is forced onto that team.
      - A coach's own registered child (coach_children) is forced onto
        whichever team that coach already coaches in this division.
    Coach-follows-kid: a coach who does *not* yet coach a team in this
    division, but whose child is auto-drafted here, is assigned to
    whichever team their child lands on afterward, if that team has no
    coach yet (left alone, no warning, if it already has one).

    Goalies (by the position they registered with -- see
    player_divisions.position) go one per team: a unit with a goalie only
    goes to a team with the fewest goalies so far, so every team gets one
    before any gets a second (a warning lists teams left without one).
    Finally, same-grade one-for-one swaps reunite split soft requests
    while the average-age gap between teams stays within a year (see
    _swap_to_join_requests) -- sizes, skill and goalies don't change.

    Goalies are placed first; a team left without one then counts as
    _AUTO_DRAFT_NO_GOALIE_BONUS skill points weaker for the rest of the
    draft, so it gets slightly better skaters to make up for it.

    Everyone else is assigned greedily, best-skill unit first, always to
    whichever team currently has the lowest total skill (ties broken by
    fewest players so far) — keeping both roster size and aggregate rank
    as even as possible across teams. Soft placement, tried only for a unit
    with no hard placement above and skipped (with a warning) if it can't
    be honored without leaving a team more than one player ahead of the
    least-loaded one, or landing on a team already more than
    _AUTO_DRAFT_REQUEST_SKILL_SLACK skill points ahead of the weakest:
      - A "do not play with" request keeps two players on different teams
        (see player_requests.avoid), unless a hard placement above forces
        them together -- then it's a warning.
      - A soft (the default) play-with request (see player_requests /
        list_player_requests) —
        unlike a sibling, a deliberate but non-family "friend" ask — lands
        its unit on a requested unit's team if that unit was already
        placed earlier in this pass.

    Re-running this when a previous run exists for this division first
    undoes it (see undo_auto_draft), so re-drafting from scratch is just
    calling this again rather than a separate manual cleanup step.

    Raises ValueError if there are fewer than 2 teams or an empty pool, or
    if the previous run has been stored (see store_auto_draft).
    Returns {"assigned": n, "teams": n, "warnings": [...]}."""
    if get_auto_draft_run(conn, division_id) is not None:
        undo_auto_draft(conn, division_id)

    teams = list_teams(conn, division_id)
    if len(teams) < 2:
        raise ValueError("Add at least two teams to this division before auto-drafting.")
    pool = draft_pool(conn, division_id)
    if not pool:
        raise ValueError("No eligible players in this division's pool.")

    pool_by_id = {p["id"]: p for p in pool}
    # Latest available grade: this division's, else the player's most
    # recent from an earlier one -- so a returning player isn't ranked as
    # "New" just because they haven't been re-evaluated yet. A grade from a
    # different age group (a player moving up) doesn't carry over: they
    # rank as New/D until evaluated in this age group.
    grade_info = get_latest_grades_with_source(conn, division_id, list(pool_by_id))

    def tier_rank_of(player_id: int) -> int:
        return _draft_tier_rank(grade_info.get(player_id))

    def skill_of(player_id: int) -> int:
        return _AUTO_DRAFT_TIER_SKILL[tier_rank_of(player_id)]

    def draft_order_key(player_id: int) -> tuple[int, str]:
        """Lower sorts first (drafted sooner): by grade tier, then within
        a tier, older (earlier birth date) always ahead of younger. No
        birth date on file sorts last in its tier."""
        birth_date = normalize_date(pool_by_id[player_id]["birth_date"])
        if not (birth_date and re.fullmatch(r"\d{4}-\d{2}-\d{2}", birth_date)):
            birth_date = "9999-99-99"
        return (tier_rank_of(player_id), birth_date)

    division_players = conn.execute(
        """SELECT p.id, p.parent_id FROM players p
           JOIN player_divisions pd ON pd.player_id = p.id AND pd.division_id = %s
           WHERE p.deleted_at IS NULL""",
        (division_id,),
    ).fetchall()
    parent_of = {r[0]: r[1] for r in division_players if r[1] is not None}
    siblings_by_parent: dict[int, list[int]] = {}
    for pid, parent_id in parent_of.items():
        siblings_by_parent.setdefault(parent_id, []).append(pid)

    existing_team_by_player: dict[int, int] = {
        row[0]: row[1] for row in conn.execute(
            """SELECT re.player_id, re.team_id FROM roster_entries re
               JOIN teams t ON t.id = re.team_id
               WHERE t.division_id = %s AND re.player_id IS NOT NULL""",
            (division_id,),
        ).fetchall()
    }

    pool_ids = list(pool_by_id)

    # Hard links -- siblings, plus hard play-with requests -- joined
    # transitively (union-find), so a sibling of a hard-requested friend
    # comes along too.
    link_root: dict[int, int] = {}

    def find(pid: int) -> int:
        while link_root.get(pid, pid) != pid:
            pid = link_root[pid]
        return pid

    def union(pid_a: int, pid_b: int):
        link_root[find(pid_b)] = find(pid_a)

    for sibling_ids in siblings_by_parent.values():
        for pid in sibling_ids[1:]:
            union(sibling_ids[0], pid)
    for pid_a, pid_b in conn.execute(
        "SELECT player_id, requested_player_id FROM player_requests "
        "WHERE hard AND NOT avoid AND (player_id = ANY(%s) OR requested_player_id = ANY(%s))",
        (pool_ids, pool_ids),
    ).fetchall():
        union(pid_a, pid_b)
    linked_group: dict[int, list[int]] = {}
    for pid in set(link_root) | set(link_root.values()):
        linked_group.setdefault(find(pid), []).append(pid)

    # One "unit" per pool player, merging in any hard-linked pool players
    # (an already-rostered one pins the unit's team but isn't itself
    # re-assigned — it's already seated).
    units = []
    seen: set[int] = set()
    for player_id in pool_by_id:
        if player_id in seen:
            continue
        group = linked_group.get(find(player_id), [player_id])
        pool_member_ids = [pid for pid in group if pid in pool_by_id]
        pinned_team_id = next(
            (existing_team_by_player[pid] for pid in group if pid in existing_team_by_player), None
        )
        seen.update(pool_member_ids)
        units.append({"idx": len(units), "player_ids": pool_member_ids, "pinned_team_id": pinned_team_id})

    # Soft play-with requests (see player_requests / list_player_requests)
    # are a preference, unlike the hard links above: only meaningful when
    # both sides of a request are in this pool, and honored on placement
    # below only if it keeps teams balanced -- an unresolved one just gets
    # a warning rather than blocking the draft.
    unit_of_player = {pid: u["idx"] for u in units for pid in u["player_ids"]}
    # A request and its reverse are one pair (see add_player_request).
    request_pairs = sorted({
        (min(r[0], r[1]), max(r[0], r[1])) for r in conn.execute(
            "SELECT player_id, requested_player_id FROM player_requests "
            "WHERE NOT avoid AND player_id = ANY(%s) AND requested_player_id = ANY(%s)",
            (pool_ids, pool_ids),
        ).fetchall()
        if unit_of_player[r[0]] != unit_of_player[r[1]]  # already together (e.g. also siblings)
    })
    requested_units: dict[int, set[int]] = {}
    for pid_a, pid_b in request_pairs:
        requested_units.setdefault(unit_of_player[pid_a], set()).add(unit_of_player[pid_b])
        requested_units.setdefault(unit_of_player[pid_b], set()).add(unit_of_player[pid_a])

    # "Do not play with" (avoid) requests: a unit never goes to a team that
    # already has someone it avoids -- a pool player placed earlier in this
    # pass, or one already on a roster here -- unless every otherwise-
    # eligible team does (then it's placed anyway and warned about below).
    avoid_pairs = sorted({
        (min(a, b), max(a, b)) for a, b in conn.execute(
            "SELECT player_id, requested_player_id FROM player_requests WHERE avoid AND player_id = ANY(%s)",
            (pool_ids,),
        ).fetchall()
        if b in pool_by_id or b in existing_team_by_player
    })
    avoided_by_unit: dict[int, set[int]] = {}
    for pid_a, pid_b in avoid_pairs:
        for me, other in ((pid_a, pid_b), (pid_b, pid_a)):
            if me in unit_of_player:
                avoided_by_unit.setdefault(unit_of_player[me], set()).add(other)

    # Coach's-kid: pin a unit to a team the coach already coaches.
    coach_team_by_id: dict[int, int] = {}
    for team_id, coaches in list_team_coaches_for_division(conn, division_id).items():
        for c in coaches:
            coach_team_by_id[c["id"]] = team_id
    for coach_id, team_id in coach_team_by_id.items():
        children = {c["id"] for c in list_coach_children(conn, coach_id)}
        if not children:
            continue
        for unit in units:
            if children.intersection(unit["player_ids"]):
                unit["pinned_team_id"] = unit["pinned_team_id"] or team_id

    # Goalies: one per team. A pool player is a goalie by the position they
    # registered with; an already-rostered one by their roster position,
    # else their registration.
    goalie_ids = {pid for pid, p in pool_by_id.items() if is_goalie(p["position"])}
    for player_id, position in conn.execute(
        """SELECT player_id, position FROM player_positions WHERE division_id = %s
           UNION ALL
           SELECT player_id, position FROM player_divisions WHERE division_id = %s""",
        (division_id, division_id),
    ).fetchall():
        if player_id in existing_team_by_player and is_goalie(position):
            goalie_ids.add(player_id)

    team_size = {t["id"]: 0 for t in teams}
    team_skill = {t["id"]: 0 for t in teams}
    team_goalies = {t["id"]: 0 for t in teams}
    for player_id, team_id in existing_team_by_player.items():
        if team_id in team_size:
            team_size[team_id] += 1
            team_skill[team_id] += skill_of(player_id)
            team_goalies[team_id] += player_id in goalie_ids

    assignments: dict[int, int] = {}
    pinned_units = [u for u in units if u["pinned_team_id"] is not None]
    # Units bringing a goalie go first (right after the pinned ones), so
    # which teams end up without a goalie is settled before everyone else
    # is placed -- those teams then draft a little better (see
    # _AUTO_DRAFT_NO_GOALIE_BONUS).
    open_units = sorted(
        (u for u in units if u["pinned_team_id"] is None),
        key=lambda u: (
            not any(pid in goalie_ids for pid in u["player_ids"]),
            min(draft_order_key(pid) for pid in u["player_ids"]),
        ),
    )

    def balance_skill(team_id: int) -> int:
        """Skill as balancing sees it: a team without a goalie counts as
        weaker than its players alone (only once there are goalies to have
        gone around)."""
        short = bool(goalie_ids) and team_goalies[team_id] == 0
        return team_skill[team_id] - (_AUTO_DRAFT_NO_GOALIE_BONUS if short else 0)

    team_of_unit: dict[int, int] = {}
    for unit in pinned_units + open_units:
        unit_goalies = sum(pid in goalie_ids for pid in unit["player_ids"])
        # A unit bringing a goalie may only go to a team with the fewest
        # goalies so far, so every team gets one before any gets a second.
        eligible = list(team_size)
        if unit_goalies:
            fewest_goalies = min(team_goalies.values())
            eligible = [t for t in team_size if team_goalies[t] == fewest_goalies]
        avoided_teams = {
            assignments.get(pid) or existing_team_by_player.get(pid) for pid in avoided_by_unit.get(unit["idx"], ())
        }
        eligible = [t for t in eligible if t not in avoided_teams] or eligible
        requested_team_id = None
        if unit["pinned_team_id"] is None:
            # Only redirect to a team that's currently among the least-loaded
            # (so placing this unit there leaves it at most one unit ahead)
            # and not already stronger than the weakest team by more than
            # _AUTO_DRAFT_REQUEST_SKILL_SLACK -- balanced by rank, not just
            # by head count.
            min_size = min(team_size.values())
            min_skill = min(balance_skill(t) for t in team_size)
            for other_idx in requested_units.get(unit["idx"], ()):
                other_team_id = team_of_unit.get(other_idx)
                if (
                    other_team_id in eligible and team_size[other_team_id] == min_size
                    and balance_skill(other_team_id) - min_skill <= _AUTO_DRAFT_REQUEST_SKILL_SLACK
                ):
                    requested_team_id = other_team_id
                    break
        team_id = (
            unit["pinned_team_id"] or requested_team_id
            or min(eligible, key=lambda t: (balance_skill(t), team_size[t], t))
        )
        team_of_unit[unit["idx"]] = team_id
        for pid in unit["player_ids"]:
            assignments[pid] = team_id
        team_size[team_id] += len(unit["player_ids"])
        team_skill[team_id] += sum(skill_of(pid) for pid in unit["player_ids"])
        team_goalies[team_id] += unit_goalies

    _swap_to_join_requests(
        assignments, existing_team_by_player, pool_by_id, units, unit_of_player, goalie_ids,
        {r[0] for r in conn.execute("SELECT player_id FROM coach_children").fetchall()},
        tier_rank_of, request_pairs, avoid_pairs, conn,
    )

    # Number each team's new players after whatever's already on its
    # roster, same "placeholder jersey number" convention as
    # submit_draft_pick's "TBD<n>".
    next_number = {t["id"]: 0 for t in teams}
    for team_id in existing_team_by_player.values():
        if team_id in next_number:
            next_number[team_id] += 1
    roster_entry_ids = []
    for player_id, team_id in assignments.items():
        next_number[team_id] += 1
        roster_entry_id = add_roster_entry(
            conn, team_id, f"AUTO{next_number[team_id]}", pool_by_id[player_id]["name"], player_id=player_id
        )
        roster_entry_ids.append(roster_entry_id)

    warnings: list[str] = []
    for pid_a, pid_b in request_pairs:
        if assignments.get(pid_a) != assignments.get(pid_b):
            warnings.append(
                f"Could not honor play-with request between {pool_by_id[pid_a]['name']} and "
                f"{pool_by_id[pid_b]['name']} — it would have unbalanced the teams."
            )
    for pid_a, pid_b in avoid_pairs:
        team_a = assignments.get(pid_a) or existing_team_by_player.get(pid_a)
        if team_a is not None and team_a == (assignments.get(pid_b) or existing_team_by_player.get(pid_b)):
            names = {p["id"]: p["name"] for p in list_players(conn) if p["id"] in (pid_a, pid_b)}
            warnings.append(
                f"{names[pid_a]} and {names[pid_b]} (do not play with) ended up on the same team — siblings, "
                "a hard request or a coach's kid placement forced it."
            )
    team_name = {t["id"]: t["name"] for t in teams}
    # Only when there are goalies to go around -- a division with none
    # registered (e.g. no positions recorded) would otherwise always warn.
    no_goalie = [team_name[t] for t in team_size if team_goalies[t] == 0]
    if goalie_ids and no_goalie:
        warnings.append(
            f"No goalie on {', '.join(no_goalie)} — only {len(goalie_ids)} goalie(s) registered for "
            f"{len(teams)} teams."
        )
    if goalie_ids and max(team_goalies.values()) > max(1, -(-len(goalie_ids) // len(teams))):
        warnings.append(
            "Siblings or hard requests put more than one goalie on "
            + ", ".join(f"{team_name[t]} ({n})" for t, n in team_goalies.items() if n > 1) + "."
        )

    # Coach-follows-kid: a coach with no team yet in this division whose
    # child just got auto-drafted is assigned to that child's team.
    coach_assignments = []
    for coach_id in coach_ids_with_children(conn):
        if coach_id in coach_team_by_id:
            continue
        children_ids = {c["id"] for c in list_coach_children(conn, coach_id)}
        landed_team_ids = {assignments[pid] for pid in children_ids if pid in assignments}
        # Only a team still without a coach -- one that already has one
        # (e.g. every team's coach set before drafting) is left alone, not
        # warned about: the parent just isn't coaching this season.
        coached_team_ids = {
            r[0] for r in conn.execute(
                "SELECT DISTINCT team_id FROM team_coaches WHERE team_id = ANY(%s)", (list(landed_team_ids),)
            ).fetchall()
        }
        landed_team_ids -= coached_team_ids
        if not landed_team_ids:
            continue
        team_id = sorted(landed_team_ids)[0]
        try:
            assign_coach_to_team(conn, team_id, coach_id)
            coach_assignments.append({"team_id": team_id, "coach_id": coach_id})
        except ValueError as e:
            warnings.append(str(e))

    conn.execute(
        "INSERT INTO auto_draft_runs (division_id, roster_entry_ids, coach_assignments, warnings) "
        "VALUES (%s, %s, %s, %s)",
        (division_id, json.dumps(roster_entry_ids), json.dumps(coach_assignments), json.dumps(warnings)),
    )
    conn.commit()
    return {"assigned": len(assignments), "teams": len(teams), "warnings": warnings}


# ---------------------------------------------------------------------------
# Player list import (CSV/Excel/ODS) — always into a specific, already-
# selected division; this never creates or infers a division from the
# file. A two-step flow: build_player_import_plan() figures out, per row,
# whether it's a new player or matches an existing one (flagging anything
# it can't decide confidently on its own), a caller (the UI) resolves
# whatever needs a human's judgment, then apply_player_import_plan() writes
# it. Column names are matched flexibly (case/whitespace-insensitive,
# several accepted spellings per field) since different leagues' exports
# don't all use the same headers — see the real one this was modeled on,
# scripts/import_summer_player_list.py, whose spreadsheet is the source of
# these exact header spellings.
# ---------------------------------------------------------------------------

PLAYER_IMPORT_FIELDS: dict[str, list[str]] = {
    "name": ["player name", "name", "full name", "player"],
    "first_name": ["first name", "first"],
    "last_name": ["last name", "last"],
    "birth_date": ["date of birth", "dob", "birth date", "birthdate"],
    "contact_first_name": ["parent firstname", "parent first name", "contact first name", "guardian first name"],
    "contact_last_name": ["parent lastname", "parent last name", "contact last name", "guardian last name"],
    "contact_phone": [
        "primary contact telephone", "phone", "phone number", "contact phone", "telephone", "parent phone",
    ],
    "contact_email": ["primary contact email", "email", "contact email", "parent email"],
    "team": ["team", "team name", "recent team"],
    "number": ["number", "jersey", "jersey #", "jersey number", "#"],
    "position": ["position"],
    "coach": ["coach", "coach name"],
    "request": [
        "teammate request", "teammate requests", "request", "requests",
        "draft request", "draft requests", "play with", "play-with request",
    ],
    "sibling": ["sibling", "siblings", "request/sibling", "request/siblings", "sibling request"],
}

# A header that doesn't exactly match any alias above falls back to a
# word-boundary match instead — real source files are inconsistent,
# ranging from a tidy "Position" column to a verbatim registration-form
# question ("What position does your child prefer?"), or "First Name" vs.
# "Player First Name" vs. "Participant First Name". Word-boundary (not a
# bare substring) matters here — a naive "team" in "teammate request", or
# "coach" in "coaching notes", would wrongly claim a header that isn't
# actually about a coach at all; \b keeps "coach" as a whole word without
# giving up on the fallback for it entirely.
#
# No "team" entry here, deliberately: a whole-word "team" still isn't safe
# enough to guess from, since an org can have "Team" as part of its own
# name — a real file this was tested against had "Is your child new to
# Team Pittsburgh?", which \bteam\b matches just as validly as an actual
# team-assignment column would. Team assignment relies on the exact
# aliases ("team"/"team name"/"recent team") only; anything else is left
# unmatched rather than risking that kind of false positive.
PLAYER_IMPORT_CONTAINS_FALLBACK: dict[str, list[str]] = {
    "birth_date": ["birth date", "birthdate", "date of birth", "dob"],
    "contact_phone": ["phone", "telephone", "cell", "cellphone", "cell phone"],
    "contact_email": ["email"],
    "number": ["jersey number", "jersey"],
    "position": ["position"],
    "coach": ["coach"],
    "sibling": ["sibling", "siblings"],
    "request": ["teammate request", "teammate", "request", "play with"],
}

# A header naming a first/last name field is ambiguous on its own --
# "First Name" could be the player's or a parent's ("Account First Name",
# "Guardian First Name"). Resolved by whether one of these appears in the
# header: present means it's about the contact, not the player.
_OTHER_PERSON_WORDS = ("parent", "guardian", "account", "contact", "emergency")


def _normalize_header(header: str) -> str:
    """Loose-match form of a column header for the substring fallback
    below: lowercased, internal whitespace collapsed, trailing "?"
    dropped — tolerates a verbatim survey-style question, not just a tidy
    label."""
    return re.sub(r"\s+", " ", header.strip().lower()).rstrip("?").strip()


def _contains_word(text: str, phrase: str) -> bool:
    """Whether `phrase` appears in `text` as a whole word (or phrase), not
    as part of a longer word — e.g. "team" matches "assigned team" but not
    "teammate request", and "coach" matches "co-coach" but not "coaching
    notes"."""
    return re.search(rf"\b{re.escape(phrase)}\b", text) is not None


def detect_player_import_columns(headers: list[str]) -> dict[str, str]:
    """Best-effort match of a file's actual column headers to
    PLAYER_IMPORT_FIELDS's canonical names. Returns {field:
    actual_header_as_given} for whatever it recognized — absence of "name"
    (or both "first_name" and "last_name") means the file can't be used,
    since there's no name to match or create a player by.

    Three passes, each only considering headers no earlier pass already
    claimed (so, e.g., a "Phone Number" header claimed by contact_phone
    can't also be claimed by "number" for jersey number):
      1. Exact match against PLAYER_IMPORT_FIELDS (case/whitespace-
         insensitive) — unambiguous, so tried first.
      2. first_name/last_name vs. contact_first_name/contact_last_name,
         told apart by an _OTHER_PERSON_WORDS qualifier (see above).
      3. A substring fallback for the remaining fields in
         PLAYER_IMPORT_CONTAINS_FALLBACK."""
    by_exact = {h.strip().lower(): h for h in headers if h and h.strip()}
    by_loose = {_normalize_header(h): h for h in headers if h and h.strip()}

    detected: dict[str, str] = {}
    used: set[str] = set()

    for field, aliases in PLAYER_IMPORT_FIELDS.items():
        for alias in aliases:
            header = by_exact.get(alias) or by_loose.get(alias)
            if header and header not in used:
                detected[field] = header
                used.add(header)
                break

    for normalized_header, header in by_loose.items():
        if header in used:
            continue
        is_other_person = any(_contains_word(normalized_header, word) for word in _OTHER_PERSON_WORDS)
        if _contains_word(normalized_header, "first name"):
            field = "contact_first_name" if is_other_person else "first_name"
        elif _contains_word(normalized_header, "last name"):
            field = "contact_last_name" if is_other_person else "last_name"
        else:
            continue
        if field not in detected:
            detected[field] = header
            used.add(header)

    for field, substrings in PLAYER_IMPORT_CONTAINS_FALLBACK.items():
        if field in detected:
            continue
        for normalized_header, header in by_loose.items():
            if header not in used and any(_contains_word(normalized_header, sub) for sub in substrings):
                detected[field] = header
                used.add(header)
                break

    return detected


def _is_missing_import_value(value) -> bool:
    """True for a genuinely empty cell — None, or a pandas/numpy NaN float
    (an empty cell read with dtype=str still comes back as float NaN, not
    a string, so this can't just check `value is None`). NaN is the only
    Python value that isn't equal to itself, which is what `value != value`
    actually tests here — safe for every other type (str, int, etc.)."""
    return value is None or value != value


def _import_cell(row: dict, columns: dict[str, str], field: str) -> str | None:
    header = columns.get(field)
    if header is None:
        return None
    value = row.get(header)
    if _is_missing_import_value(value):
        return None
    value = str(value).strip()
    return value or None


def _normalize_import_date(row: dict, columns: dict[str, str]) -> str | None:
    header = columns.get("birth_date")
    if header is None:
        return None
    value = row.get(header)
    if _is_missing_import_value(value) or (isinstance(value, str) and not value.strip()):
        return None
    if hasattr(value, "strftime"):  # a real date/datetime cell (openpyxl/pandas), not text
        return value.strftime("%Y-%m-%d")
    return normalize_date(str(value).strip())


def build_player_import_plan(conn: PGConnection, division_id: int, rows: list[dict], columns: dict[str, str]) -> list[dict]:
    """For each row (a dict keyed by the file's own headers), work out what
    importing it would do. Returns a list of plan rows, in file order, each
    with:
      "row_number": 1-based position in the file (for display/error messages)
      "name", "first_name", "last_name", "birth_date", "contact_first_name",
        "contact_last_name", "contact_phone", "contact_email": parsed fields
      "team_name", "number", "position", "coach_name": also parsed, used by
        apply_player_import_plan() for roster/coach assignment — None if
        the file has no such column, or this row left it blank
      "request_text": the registration's free-text teammate/draft request,
        verbatim -- turned into soft play-with requests by
        apply_player_import_plan() (see _resolve_import_names)
      "sibling_text": likewise for a "Siblings"/"Request/Sibling" column --
        each name found is linked as this player's sibling
      "status": "invalid" (no name — skipped, never applied), "create" (no
        matching existing player), "update" (a single confident match),
        "ambiguous" (2+ same-name candidates that birth_date couldn't tell
        apart — see "candidates"), or "conflict" (a single same-name match,
        but its stored birth_date disagrees with the file's — see
        "conflict_detail")
      "matched_player_id": set for "update" (auto-resolved) only
      "candidates": the competing existing players, for "ambiguous"
      "conflict_detail": {"existing": ..., "incoming": ..., "sibling_match": ...}
        birth dates for "conflict" -- "sibling_match" is a sibling's name
        when the incoming date exactly matches one of the matched player's
        siblings (same parent), a strong sign the file swapped two kids'
        dates rather than this genuinely being a different birth date; None
        otherwise
      "resolved_action": None for "ambiguous"/"conflict" until a caller
        (the UI) sets it to "use_existing" (with "resolved_player_id" set)
        or "create_new"; pre-set to "create"/"update" for the other two
        statuses, matching "status", so apply_player_import_plan() only
        ever looks at "resolved_action"/"resolved_player_id" — never
        "status" itself — and a row nobody has reviewed can't slip through.
    """
    existing_by_name: dict[str, list[dict]] = {}
    for p in list_players(conn):
        existing_by_name.setdefault(p["name"].strip().lower(), []).append(p)

    plan = []
    for i, row in enumerate(rows, start=1):
        name = _import_cell(row, columns, "name")
        first_name = _import_cell(row, columns, "first_name")
        last_name = _import_cell(row, columns, "last_name")
        if not name and (first_name or last_name):
            name = full_name(first_name, last_name)
        if name and not (first_name or last_name):
            first_name, last_name = split_full_name(name)

        entry = {
            "row_number": i,
            "name": name,
            "first_name": first_name,
            "last_name": last_name,
            "birth_date": _normalize_import_date(row, columns),
            "contact_first_name": _import_cell(row, columns, "contact_first_name"),
            "contact_last_name": _import_cell(row, columns, "contact_last_name"),
            "contact_phone": _import_cell(row, columns, "contact_phone"),
            "contact_email": _import_cell(row, columns, "contact_email"),
            "team_name": _import_cell(row, columns, "team"),
            "number": _import_cell(row, columns, "number"),
            "position": _import_cell(row, columns, "position"),
            "coach_name": _import_cell(row, columns, "coach"),
            "request_text": _import_cell(row, columns, "request"),
            "sibling_text": _import_cell(row, columns, "sibling"),
        }

        if not name:
            entry.update(status="invalid", matched_player_id=None, candidates=[], conflict_detail=None,
                         resolved_action="invalid", resolved_player_id=None)
            plan.append(entry)
            continue

        candidates = existing_by_name.get(name.strip().lower(), [])
        if len(candidates) == 0:
            entry.update(status="create", matched_player_id=None, candidates=[], conflict_detail=None,
                         resolved_action="create", resolved_player_id=None)
        elif len(candidates) == 1:
            match = candidates[0]
            if entry["birth_date"] and match["birth_date"] and entry["birth_date"] != match["birth_date"]:
                # The incoming birth date exactly matching one of this
                # player's *siblings* (same parent) is a strong signal that
                # two kids' dates got swapped/transposed in the source file
                # -- e.g. "David" and "Leah" imported with each other's DOB
                # -- rather than this genuinely being a different birth
                # date. Surfaced to the reviewer so "Different person" isn't
                # picked by mistake for what's actually the same kid.
                sibling_match = next(
                    (s for s in list_siblings(conn, match["id"]) if s["birth_date"] == entry["birth_date"]), None
                )
                entry.update(
                    status="conflict", matched_player_id=match["id"], candidates=[match],
                    conflict_detail={
                        "existing": match["birth_date"], "incoming": entry["birth_date"],
                        "sibling_match": sibling_match["name"] if sibling_match else None,
                    },
                    resolved_action=None, resolved_player_id=None,
                )
            else:
                entry.update(status="update", matched_player_id=match["id"], candidates=[match], conflict_detail=None,
                             resolved_action="update", resolved_player_id=match["id"])
        else:
            # Multiple same-name candidates -- use birth_date (if the file
            # has one) to try to tell them apart before giving up and
            # asking a human. This is the "use all available data to
            # validate" step, not just a name lookup.
            by_dob = [c for c in candidates if entry["birth_date"] and c["birth_date"] == entry["birth_date"]]
            if len(by_dob) == 1:
                match = by_dob[0]
                entry.update(status="update", matched_player_id=match["id"], candidates=[match], conflict_detail=None,
                             resolved_action="update", resolved_player_id=match["id"])
            else:
                entry.update(status="ambiguous", matched_player_id=None, candidates=candidates, conflict_detail=None,
                             resolved_action=None, resolved_player_id=None)
        plan.append(entry)
    return plan


# A registration's teammate request is free text typed by a parent, e.g.
# "Cora Krause we live next door", "Jessica Moore (cousin)", "Cole Jones,
# Kellan Comiskey", "Bobby Dobson - uncle/car pool". Split into one piece
# per requested name on commas/semicolons/"&"/"and"/" / "; each piece then
# drops a trailing " - comment".
_REQUEST_SPLIT_RE = re.compile(r"[,;&\n]|\s/\s|\band\b|\bor\b", re.IGNORECASE)


def parse_request_names(text: str | None) -> list[str]:
    """The name-bearing pieces of a free-text teammate request, parenthetical
    asides and possessives ("Elliot Casselberry's Cousin") removed. Each
    piece may still carry trailing words ("... we live next door") --
    _match_requested_players looks for a player's name *within* it."""
    if not text:
        return []
    text = re.sub(r"\([^)]*\)", " ", text)
    pieces = []
    for piece in _REQUEST_SPLIT_RE.split(text):
        piece = re.split(r"\s[-–—]\s", piece, maxsplit=1)[0]
        piece = re.sub(r"['’]s\b", "", piece)
        piece = " ".join(piece.split())
        if piece:
            pieces.append(piece)
    return pieces


def _normalize_person_name(name: str) -> str:
    return " ".join(name.lower().split())


def _match_requested_players(piece: str, players_by_name: dict[str, list[dict]]) -> list[list[dict]]:
    """Each player name appearing as consecutive words in this request
    piece, left to right -- so "Harper Abbott Roman Mckain" (no separator)
    finds both -- as its list of same-named candidates; [] if none. At each
    position the longest name wins, so "Mary Ann Smith" beats "Mary Ann".
    Only a whole first+last name counts: a last name alone ("Casselberry")
    or a nickname ("Bobby" for Robert) is too much of a guess to link
    automatically."""
    words = _normalize_person_name(piece).split()
    found = []
    start = 0
    while start < len(words):
        for length in range(min(len(words) - start, 4), 1, -1):
            matches = players_by_name.get(" ".join(words[start:start + length]))
            if matches:
                found.append(matches)
                start += length
                break
        else:
            start += 1
    return found


def _import_request(conn: PGConnection, player_id: int, other_id: int, text: str) -> bool:
    """A registration's teammate request becomes a *soft* play-with
    request, the raw text kept as its note so context like "we live next
    door" isn't lost. False if it's already on file (a re-import)."""
    try:
        add_player_request(conn, player_id, other_id, text)
    except ValueError:
        return False
    return True


def _import_sibling(conn: PGConnection, player_id: int, other_id: int, text: str) -> bool:
    """A registration's sibling entry links the two as siblings (a shared
    parent). False if they already are."""
    parent_id = get_player(conn, player_id)["parent_id"]
    if parent_id is not None and parent_id == get_player(conn, other_id)["parent_id"]:
        return False
    link_players_as_siblings(conn, player_id, other_id)
    return True


def _resolve_import_names(
    conn: PGConnection, division_id: int, linkers: list[tuple[dict, int]], text_field: str, what: str, link,
) -> tuple[int, list[str]]:
    """For each imported (row, player_id), finds the players named in the
    row's free-text `text_field` and calls link(conn, player_id,
    other_id, text) for each, which returns whether it made a new link.
    Runs after every row is written, so a name appearing later in the same
    file still resolves. A name matching more than one player prefers the
    one registered in this division; anything still ambiguous or unmatched
    is left for a human (returned as a warning) rather than guessed at.

    Returns (links made, warnings)."""
    players_by_name: dict[str, list[dict]] = {}
    for p in list_players(conn):
        players_by_name.setdefault(_normalize_person_name(p["name"]), []).append(p)

    added = 0
    warnings: list[str] = []
    for entry, player_id in linkers:
        text = entry.get(text_field)
        where = f"Row {entry['row_number']} ({entry['name']})"
        for piece in parse_request_names(text):
            found = _match_requested_players(piece, players_by_name)
            if not found:
                warnings.append(
                    f"{where}: couldn't match {what} \"{piece}\" to a player — "
                    "add it from their profile if it names one."
                )
            for candidates in found:
                matches = [m for m in candidates if m["id"] != player_id]
                in_division = [m for m in matches if division_id in m["division_ids"]]
                if len(in_division) == 1 or len(matches) == 1:
                    if link(conn, player_id, (in_division or matches)[0]["id"], text):
                        added += 1
                elif matches:
                    warnings.append(
                        f"{where}: {what} \"{piece}\" matches more than one player — add it from their profile."
                    )
    return added, warnings


def apply_player_import_plan(conn: PGConnection, division_id: int, plan: list[dict]) -> dict:
    """Write a plan built by build_player_import_plan() (with every
    "ambiguous"/"conflict" row's "resolved_action" filled in by the UI) to
    the database. A row whose "resolved_action" is still None (an
    ambiguous/conflict row nobody resolved) is skipped, not guessed at.

    Team/coach are only ever touched when the row actually has one (per
    the row's own "team_name"/"coach_name") -- a name-only row just
    creates/updates the player profile and nothing else. A team is
    found-or-created in this division by name; a coach is found-or-created
    globally by name and assigned to that team. That assignment is skipped
    with a warning (not an error that aborts the rest of the import) if it
    would violate assign_coach_to_team's one-coach-per-team /
    one-team-per-coach-per-division rule -- either this team already has a
    *different* coach, or this coach already coaches a *different* team in
    this division."""
    created = updated = skipped = rostered = coached = 0
    warnings: list[str] = []
    linkers: list[tuple[dict, int]] = []

    for entry in plan:
        action = entry["resolved_action"]
        if action in (None, "invalid"):
            skipped += 1
            continue

        if action == "create":
            player_id = add_player(
                conn, entry["first_name"] or entry["name"], entry["last_name"],
                birth_date=entry["birth_date"], current_division_id=division_id,
                contact_first_name=entry["contact_first_name"], contact_last_name=entry["contact_last_name"],
                contact_phone=entry["contact_phone"], contact_email=entry["contact_email"],
            )
            created += 1
        elif action == "use_existing" or action == "update":
            player_id = entry.get("resolved_player_id") or entry["matched_player_id"]
            update_player(
                conn, player_id, first_name=entry["first_name"] or entry["name"], last_name=entry["last_name"],
                birth_date=entry["birth_date"],
                contact_first_name=entry["contact_first_name"], contact_last_name=entry["contact_last_name"],
                contact_phone=entry["contact_phone"], contact_email=entry["contact_email"],
            )
            # Adds this division alongside any other age group they're in
            # this season, rather than moving them out of it.
            register_player_in_division(conn, player_id, division_id)
            updated += 1
        else:
            skipped += 1
            continue

        if entry["position"]:
            set_registration_position(conn, player_id, division_id, entry["position"])
        if entry.get("request_text") or entry.get("sibling_text"):
            linkers.append((entry, player_id))

        team_name = entry["team_name"]
        if not team_name:
            continue
        team_id = add_team(conn, division_id, team_name)

        if entry["number"]:
            existing_entry = next(
                (r for r in list_roster(conn, team_id) if r["number"] == entry["number"]), None
            )
            if existing_entry:
                conn.execute(
                    "UPDATE roster_entries SET name = %s, player_id = %s WHERE id = %s",
                    (entry["name"], player_id, existing_entry["id"]),
                )
                conn.commit()
            else:
                add_roster_entry(conn, team_id, entry["number"], entry["name"], player_id=player_id)
            rostered += 1

        if entry["position"]:
            row = conn.execute(
                "SELECT id FROM roster_entries WHERE team_id = %s AND player_id = %s", (team_id, player_id)
            ).fetchone()
            if row:
                set_position(conn, player_id, division_id, team_id, entry["position"])

        coach_name = entry["coach_name"]
        if coach_name:
            existing_coaches = {c["name"].strip().lower(): c["id"] for c in list_coaches(conn)}
            coach_id = existing_coaches.get(coach_name.strip().lower())
            if coach_id is None:
                coach_first, coach_last = split_full_name(coach_name)
                coach_id = add_coach(conn, coach_first, coach_last)
            try:
                assign_coach_to_team(conn, team_id, coach_id)
                coached += 1
            except ValueError as e:
                warnings.append(f"Row {entry['row_number']} ({entry['name']}): {e}")

    siblings, sibling_warnings = _resolve_import_names(
        conn, division_id, linkers, "sibling_text", "sibling", _import_sibling
    )
    requested, request_warnings = _resolve_import_names(
        conn, division_id, linkers, "request_text", "teammate request", _import_request
    )
    warnings.extend(sibling_warnings + request_warnings)

    return {
        "created": created, "updated": updated, "skipped": skipped, "rostered": rostered,
        "coached": coached, "requested": requested, "siblings": siblings, "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Evaluations (a player's grade for a given division/team)
# ---------------------------------------------------------------------------

def add_evaluation(conn: PGConnection, player_id: int, division_id: int, team_id: int | None, grade: str) -> int:
    cur = conn.execute(
        "INSERT INTO evaluations (player_id, division_id, team_id, grade) VALUES (%s, %s, %s, %s) RETURNING id",
        (player_id, division_id, team_id, grade),
    )
    evaluation_id = cur.fetchone()[0]
    conn.commit()
    return evaluation_id


def list_division_evaluations(conn: PGConnection, division_id: int) -> list[dict]:
    """Every evaluation recorded for exactly this division -- no carried-over
    grades from other seasons -- one row per evaluation, with the player,
    their team in this division (the evaluation's own team, else the team
    they're rostered on here) and jersey number. Sorted by team, then name.
    Deleted players are left out."""
    rows = conn.execute(
        """SELECT e.id, e.player_id, p.first_name, p.last_name, e.grade, e.created_at,
                  COALESCE(et.name, rt.name) AS team_name, re.number
           FROM evaluations e
           JOIN players p ON p.id = e.player_id AND p.deleted_at IS NULL
           LEFT JOIN teams et ON et.id = e.team_id
           LEFT JOIN LATERAL (
               SELECT re.team_id, re.number FROM roster_entries re
               JOIN teams t ON t.id = re.team_id AND t.division_id = e.division_id
               WHERE re.player_id = e.player_id LIMIT 1
           ) re ON TRUE
           LEFT JOIN teams rt ON rt.id = re.team_id
           WHERE e.division_id = %s
           ORDER BY team_name NULLS LAST, p.last_name, p.first_name, e.created_at""",
        (division_id,),
    ).fetchall()
    return [
        {
            "id": r[0], "player_id": r[1], "name": full_name(r[2], r[3]), "grade": r[4],
            "created_at": r[5], "team_name": display_text(r[6]) if r[6] else None, "number": r[7],
        }
        for r in rows
    ]


# ---------------------------------------------------------------------------
# Coach ratings (coaches grade their own players A-D on four skills from a
# texted, no-login link -- see schema_postgres.sql's coach_ratings)
# ---------------------------------------------------------------------------

RATING_SKILLS = ("offense", "defense", "speed", "aggression", "goaltending")
RATING_GRADES = ("A", "B", "C", "D")


def get_rating_token(conn: PGConnection, division_id: int) -> str | None:
    row = conn.execute("SELECT rating_token FROM divisions WHERE id = %s", (division_id,)).fetchone()
    return row[0] if row else None


def set_rating_token(conn: PGConnection, division_id: int, enabled: bool = True) -> str | None:
    """Give this division a fresh ratings link token (replacing any old one,
    so a previously texted link stops working), or turn the link off."""
    token = secrets.token_urlsafe(24) if enabled else None
    conn.execute("UPDATE divisions SET rating_token = %s WHERE id = %s", (token, division_id))
    conn.commit()
    return token


def get_rating_division(conn: PGConnection, token: str) -> dict | None:
    """The (not-deleted) division a ratings link token belongs to, or None."""
    if not token:
        return None
    row = conn.execute(
        "SELECT id, year, season, age_group, category FROM divisions "
        "WHERE rating_token = %s AND deleted_at IS NULL",
        (token,),
    ).fetchone()
    if row is None:
        return None
    return {"id": row[0], "year": row[1], "season": display_text(row[2]), "age_group": row[3], "category": row[4]}


def list_rating_teams(conn: PGConnection, division_id: int) -> list[dict]:
    """The division's teams for the ratings link's picker: name, coach
    names, and whether that team's ratings have been submitted."""
    coaches = list_team_coaches_for_division(conn, division_id)
    submitted = {
        r[0]: r[1] for r in conn.execute(
            "SELECT s.team_id, s.submitted_at FROM coach_rating_submissions s "
            "JOIN teams t ON t.id = s.team_id WHERE t.division_id = %s",
            (division_id,),
        ).fetchall()
    }
    return [
        {
            "id": t["id"], "name": t["name"],
            "coaches": [c["name"] for c in coaches.get(t["id"], [])],
            "submitted_at": submitted.get(t["id"]),
        }
        for t in list_teams(conn, division_id)
    ]


def get_team_ratings(conn: PGConnection, team_id: int) -> dict:
    """One team's roster with each linked player's current ratings, plus
    when the team's ratings were submitted (None while unlocked). Roster
    rows not linked to a player profile can't be rated and come back with
    player_id None."""
    division_id = conn.execute("SELECT division_id FROM teams WHERE id = %s", (team_id,)).fetchone()[0]
    roster = list_roster(conn, team_id)
    ids = [r["player_id"] for r in roster if r["player_id"] is not None]
    existing = {}
    if ids:
        existing = {
            r[0]: dict(zip(RATING_SKILLS, r[1:]))
            for r in conn.execute(
                "SELECT player_id, offense, defense, speed, aggression, goaltending FROM coach_ratings "
                "WHERE division_id = %s AND player_id = ANY(%s)",
                (division_id, ids),
            ).fetchall()
        }
    blank = dict.fromkeys(RATING_SKILLS)
    players = [
        {"player_id": r["player_id"], "number": r["number"], "name": r["name"],
         **existing.get(r["player_id"], blank)}
        for r in roster
    ]
    row = conn.execute(
        "SELECT submitted_at FROM coach_rating_submissions WHERE team_id = %s", (team_id,)
    ).fetchone()
    return {"players": players, "submitted_at": row[0] if row else None}


def submit_team_ratings(conn: PGConnection, team_id: int, ratings: list[dict]):
    """Save a team's ratings and mark them submitted (locked). Only players
    on this team's roster are accepted; a blank skill is stored as NULL.
    Raises ValueError for an unknown player or a grade outside A-D."""
    division_id = conn.execute("SELECT division_id FROM teams WHERE id = %s", (team_id,)).fetchone()[0]
    on_roster = {r["player_id"] for r in list_roster(conn, team_id) if r["player_id"] is not None}
    rows = []
    for r in ratings:
        if r.get("player_id") not in on_roster:
            raise ValueError("That player isn't on this team.")
        values = []
        for skill in RATING_SKILLS:
            grade = (r.get(skill) or "").strip().upper() or None
            if grade is not None and grade not in RATING_GRADES:
                raise ValueError(f"{skill.title()} must be A, B, C or D.")
            values.append(grade)
        rows.append((r["player_id"], division_id, team_id, *values))
    for row in rows:
        conn.execute(
            """INSERT INTO coach_ratings
                   (player_id, division_id, team_id, offense, defense, speed, aggression, goaltending)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (player_id, division_id) DO UPDATE SET
                   team_id = EXCLUDED.team_id, offense = EXCLUDED.offense, defense = EXCLUDED.defense,
                   speed = EXCLUDED.speed, aggression = EXCLUDED.aggression,
                   goaltending = EXCLUDED.goaltending, updated_at = now()""",
            row,
        )
    conn.execute(
        "INSERT INTO coach_rating_submissions (team_id) VALUES (%s) "
        "ON CONFLICT (team_id) DO UPDATE SET submitted_at = now()",
        (team_id,),
    )
    conn.commit()


def unlock_team_ratings(conn: PGConnection, team_id: int):
    """Edit: un-submit a team's ratings so its coach can change them. The
    saved grades stay until they submit again."""
    conn.execute("DELETE FROM coach_rating_submissions WHERE team_id = %s", (team_id,))
    conn.commit()


def list_division_coach_ratings(conn: PGConnection, division_id: int) -> list[dict]:
    """Every coach rating in this division for the admin view, by team then
    player name. Deleted players are left out."""
    rows = conn.execute(
        """SELECT cr.player_id, p.first_name, p.last_name, t.name,
                  cr.offense, cr.defense, cr.speed, cr.aggression, cr.goaltending, cr.updated_at
           FROM coach_ratings cr
           JOIN players p ON p.id = cr.player_id AND p.deleted_at IS NULL
           LEFT JOIN teams t ON t.id = cr.team_id
           WHERE cr.division_id = %s
           ORDER BY t.name NULLS LAST, p.last_name, p.first_name""",
        (division_id,),
    ).fetchall()
    return [
        {"player_id": r[0], "name": full_name(r[1], r[2]), "team_name": display_text(r[3]) if r[3] else None,
         **dict(zip(RATING_SKILLS, r[4:9])), "updated_at": r[9]}
        for r in rows
    ]


def list_division_requests(conn: PGConnection, division_id: int) -> list[dict]:
    """Every play-with request touching a player registered in this
    division, one row per pair (a mutual request's two directions -- see
    add_player_request -- are listed once). Each row: {id, player_id,
    name, team, other_player_id, other_name, other_team, other_in_division,
    hard, avoid ("do not play with"), note}, where "player" is always the one in this division (the
    alphabetically first when both are) and team is their team here, or
    None if not yet rostered. Sorted by name. Deleted players are left
    out."""
    rows = conn.execute(
        """SELECT pr.id, pr.hard, pr.avoid, pr.note,
                  p1.id, p1.first_name, p1.last_name, pd1.player_id IS NOT NULL,
                  p2.id, p2.first_name, p2.last_name, pd2.player_id IS NOT NULL
           FROM player_requests pr
           JOIN players p1 ON p1.id = pr.player_id AND p1.deleted_at IS NULL
           JOIN players p2 ON p2.id = pr.requested_player_id AND p2.deleted_at IS NULL
           LEFT JOIN player_divisions pd1 ON pd1.player_id = p1.id AND pd1.division_id = %s
           LEFT JOIN player_divisions pd2 ON pd2.player_id = p2.id AND pd2.division_id = %s
           WHERE pd1.player_id IS NOT NULL OR pd2.player_id IS NOT NULL
           ORDER BY pr.created_at, pr.id""",
        (division_id, division_id),
    ).fetchall()
    team_of = {
        r[0]: display_text(r[1]) for r in conn.execute(
            """SELECT re.player_id, t.name FROM roster_entries re
               JOIN teams t ON t.id = re.team_id
               WHERE t.division_id = %s AND re.player_id IS NOT NULL""",
            (division_id,),
        ).fetchall()
    }

    pairs: dict[frozenset, dict] = {}
    for req_id, hard, avoid, note, id1, f1, l1, in_div1, id2, f2, l2, in_div2 in rows:
        key = frozenset((id1, id2))
        if key in pairs:
            continue
        a = (id1, full_name(f1, l1), bool(in_div1))
        b = (id2, full_name(f2, l2), bool(in_div2))
        if not a[2] or (b[2] and b[1].lower() < a[1].lower()):
            a, b = b, a
        pairs[key] = {
            "id": req_id, "player_id": a[0], "name": a[1], "team": team_of.get(a[0]),
            "other_player_id": b[0], "other_name": b[1], "other_team": team_of.get(b[0]),
            "other_in_division": b[2], "hard": hard, "avoid": avoid, "note": note,
        }
    return sorted(pairs.values(), key=lambda r: (r["name"].lower(), r["other_name"].lower()))


def list_evaluations(conn: PGConnection, player_id: int) -> list[dict]:
    rows = conn.execute(
        """SELECT e.id, d.year, d.season, d.age_group, t.name, e.grade, e.created_at
           FROM evaluations e
           JOIN divisions d ON d.id = e.division_id
           LEFT JOIN teams t ON t.id = e.team_id
           WHERE e.player_id = %s
           ORDER BY e.created_at DESC""",
        (player_id,),
    ).fetchall()
    return [
        {
            "id": r[0], "year": r[1], "season": display_text(r[2]), "age_group": r[3],
            "team_name": display_text(r[4]) if r[4] else None, "grade": r[5], "created_at": r[6],
        }
        for r in rows
    ]


def delete_evaluation(conn: PGConnection, evaluation_id: int):
    conn.execute("DELETE FROM evaluations WHERE id = %s", (evaluation_id,))
    conn.commit()


def get_season_grade(conn: PGConnection, player_id: int, division_id: int) -> str | None:
    """A player's "Season Grade" — the most recent evaluation on record for
    them in a given division (a division already IS one season's instance
    of an age group, so this needs no separate concept/table of its own)."""
    row = conn.execute(
        """SELECT grade FROM evaluations WHERE player_id = %s AND division_id = %s
           ORDER BY created_at DESC, id DESC LIMIT 1""",
        (player_id, division_id),
    ).fetchone()
    return row[0] if row else None


def set_season_grade(conn: PGConnection, player_id: int, division_id: int, team_id: int | None, grade: str):
    """Set a player's Season Grade for a division: updates that player's
    most recent evaluation there in place rather than growing a new history
    row every time, since a quick roster-grid edit isn't a new evaluation
    event the way the Evaluations popover's "Add evaluation" is.

    A blank grade is ignored: a grade input may set or change a grade but
    never erase one (an accidentally cleared box used to delete the
    evaluation outright). Removing an evaluation is only ever the explicit,
    audited delete_evaluation. Any overwrite is kept in evaluations_audit."""
    grade = grade.strip()
    if not grade:
        return
    existing_id = conn.execute(
        """SELECT id FROM evaluations WHERE player_id = %s AND division_id = %s
           ORDER BY created_at DESC, id DESC LIMIT 1""",
        (player_id, division_id),
    ).fetchone()
    if existing_id:
        conn.execute(
            "UPDATE evaluations SET grade = %s, team_id = %s WHERE id = %s", (grade, team_id, existing_id[0])
        )
        conn.commit()
    else:
        add_evaluation(conn, player_id, division_id, team_id, grade)


def get_position(conn: PGConnection, player_id: int, division_id: int, team_id: int) -> str | None:
    """A player's position on one specific team for one division — unlike
    Season Grade, this is scoped to the team too (not just the division),
    since the same player could in principle be rostered on more than one
    team within a division."""
    row = conn.execute(
        "SELECT position FROM player_positions WHERE player_id = %s AND division_id = %s AND team_id = %s",
        (player_id, division_id, team_id),
    ).fetchone()
    return row[0] if row else None


def set_position(conn: PGConnection, player_id: int, division_id: int, team_id: int, position: str):
    """Set (or clear) a player's position for one team/division — a plain
    current value with no history, so this just overwrites the row."""
    position = position.strip()
    if not position:
        conn.execute(
            "DELETE FROM player_positions WHERE player_id = %s AND division_id = %s AND team_id = %s",
            (player_id, division_id, team_id),
        )
    else:
        conn.execute(
            """INSERT INTO player_positions (player_id, division_id, team_id, position) VALUES (%s, %s, %s, %s)
               ON CONFLICT(player_id, division_id, team_id) DO UPDATE SET position = excluded.position""",
            (player_id, division_id, team_id, position),
        )
    conn.commit()


# ---------------------------------------------------------------------------
# Player stats
# ---------------------------------------------------------------------------

def get_player_stats(conn: PGConnection, division_id: int) -> list[dict]:
    """Per-player goals/assists/points/penalties/shootout stats for one
    division, keyed by (team name, jersey number) straight from the games
    already scanned — a roster entry is NOT required for a player to show
    up. If a roster entry exists for that (team, number), its name is used;
    otherwise the player is shown as "#<number>" until someone identifies
    them in Team Rosters. "player_id" is included so the UI can offer a
    "create/link player" action when it's still None."""

    def _tally(query: str) -> dict[tuple[str, str], int]:
        return {(team, number): count for team, number, count in conn.execute(query, (division_id, division_id))}

    goals = _tally(
        """SELECT team, scorer_number, COUNT(*) FROM (
               SELECT gm.home_team AS team, gl.scorer_number
               FROM goals gl JOIN games gm ON gm.id = gl.game_id AND gl.side = 'home'
               WHERE gm.division_id = %s
               UNION ALL
               SELECT gm.away_team AS team, gl.scorer_number
               FROM goals gl JOIN games gm ON gm.id = gl.game_id AND gl.side = 'away'
               WHERE gm.division_id = %s
           ) sub
           WHERE scorer_number IS NOT NULL AND scorer_number <> ''
           GROUP BY team, scorer_number"""
    )
    assists = {}
    for team, number, count in conn.execute(
        """SELECT team, player_number, COUNT(*) FROM (
               SELECT gm.home_team AS team, gl.assist1_number AS player_number
               FROM goals gl JOIN games gm ON gm.id = gl.game_id AND gl.side = 'home'
               WHERE gm.division_id = %s AND gl.assist1_number IS NOT NULL AND gl.assist1_number <> ''
               UNION ALL
               SELECT gm.away_team, gl.assist1_number
               FROM goals gl JOIN games gm ON gm.id = gl.game_id AND gl.side = 'away'
               WHERE gm.division_id = %s AND gl.assist1_number IS NOT NULL AND gl.assist1_number <> ''
               UNION ALL
               SELECT gm.home_team, gl.assist2_number
               FROM goals gl JOIN games gm ON gm.id = gl.game_id AND gl.side = 'home'
               WHERE gm.division_id = %s AND gl.assist2_number IS NOT NULL AND gl.assist2_number <> ''
               UNION ALL
               SELECT gm.away_team, gl.assist2_number
               FROM goals gl JOIN games gm ON gm.id = gl.game_id AND gl.side = 'away'
               WHERE gm.division_id = %s AND gl.assist2_number IS NOT NULL AND gl.assist2_number <> ''
           ) sub
           GROUP BY team, player_number""",
        (division_id, division_id, division_id, division_id),
    ):
        assists[(team, number)] = count
    penalties = _tally(
        """SELECT team, player_number, COUNT(*) FROM (
               SELECT gm.home_team AS team, pen.player_number
               FROM penalties pen JOIN games gm ON gm.id = pen.game_id AND pen.side = 'home'
               WHERE gm.division_id = %s
               UNION ALL
               SELECT gm.away_team, pen.player_number
               FROM penalties pen JOIN games gm ON gm.id = pen.game_id AND pen.side = 'away'
               WHERE gm.division_id = %s
           ) sub
           WHERE player_number IS NOT NULL AND player_number <> ''
           GROUP BY team, player_number"""
    )
    # Shootout attempts are tracked separately — they never count toward "goals".
    shootout: dict[tuple[str, str], tuple[int, int]] = {}
    for team, number, attempts, made in conn.execute(
        """SELECT team, player_number, COUNT(*), COALESCE(SUM(scored), 0) FROM (
               SELECT gm.home_team AS team, so.player_number, so.scored
               FROM shootout_attempts so JOIN games gm ON gm.id = so.game_id AND so.side = 'home'
               WHERE gm.division_id = %s
               UNION ALL
               SELECT gm.away_team, so.player_number, so.scored
               FROM shootout_attempts so JOIN games gm ON gm.id = so.game_id AND so.side = 'away'
               WHERE gm.division_id = %s
           ) sub
           WHERE player_number IS NOT NULL AND player_number <> ''
           GROUP BY team, player_number""",
        (division_id, division_id),
    ):
        shootout[(team, number)] = (attempts, made)

    # A soft-deleted player's link doesn't count as linked here (see
    # list_roster) — the row reverts to unlinked until restored/re-linked.
    roster = {
        (team, number): (name, player_id)
        for team, number, name, player_id in conn.execute(
            """SELECT t.name, re.number,
                      COALESCE(NULLIF(TRIM(CONCAT_WS(' ', p.first_name, p.last_name)), ''), re.name), p.id
               FROM roster_entries re
               JOIN teams t ON t.id = re.team_id
               LEFT JOIN players p ON p.id = re.player_id AND p.deleted_at IS NULL
               WHERE t.division_id = %s""",
            (division_id,),
        )
    }
    team_ids = {
        name: team_id
        for team_id, name in conn.execute("SELECT id, name FROM teams WHERE division_id = %s", (division_id,))
    }

    keys = set(goals) | set(assists) | set(penalties) | set(shootout) | set(roster)

    stats = []
    for team, number in keys:
        g = goals.get((team, number), 0)
        a = assists.get((team, number), 0)
        so_attempts, so_made = shootout.get((team, number), (0, 0))
        name, player_id = roster.get((team, number), (None, None))
        stats.append({
            "team_id": team_ids.get(team), "team": team, "number": number,
            "name": name or f"#{number}", "player_id": player_id,
            "goals": g, "assists": a, "points": g + a,
            "penalties": penalties.get((team, number), 0),
            "shootout_goals": so_made, "shootout_misses": so_attempts - so_made,
        })
    stats.sort(key=lambda s: (s["team"], s["number"]))
    return stats


# ---------------------------------------------------------------------------
# Standings
# ---------------------------------------------------------------------------

def get_standings(conn: PGConnection, division_id: int) -> list[dict]:
    """Per-team season record for one division, sorted by points then the
    tiebreak chain: head-to-head record, goal differential, regulation
    wins, OT wins, goals against (fewer first), goals for (more first).

    Points: 3 for a regulation win, 2 for an OT/shootout win, 1 for an OT/
    shootout loss, 1 each for an unresolved regulation tie, 0 for a
    regulation loss."""
    games = conn.execute(
        """SELECT home_team, away_team, home_final_score, away_final_score,
                  winner, ot_winner, ot_loser
           FROM games WHERE winner IS NOT NULL AND division_id = %s""",
        (division_id,),
    ).fetchall()

    teams: dict[str, dict] = {}

    def team(name: str) -> dict:
        if name not in teams:
            teams[name] = {
                "team": name, "games_played": 0, "wins": 0, "losses": 0,
                "ot_wins": 0, "ot_losses": 0, "ties": 0, "points": 0,
                "goals_for": 0, "goals_against": 0, "head_to_head": {},
            }
        return teams[name]

    for home_team, away_team, home_score, away_score, winner, ot_winner, ot_loser in games:
        if not home_team or not away_team:
            continue
        h, a = team(home_team), team(away_team)
        h["games_played"] += 1
        a["games_played"] += 1
        h["goals_for"] += home_score or 0
        h["goals_against"] += away_score or 0
        a["goals_for"] += away_score or 0
        a["goals_against"] += home_score or 0

        h_h2h = h["head_to_head"].setdefault(away_team, {"wins": 0, "losses": 0})
        a_h2h = a["head_to_head"].setdefault(home_team, {"wins": 0, "losses": 0})

        if winner == "tie":
            h["ties"] += 1
            a["ties"] += 1
            h["points"] += 1
            a["points"] += 1
        elif ot_winner:
            win_side, lose_side = (h, a) if ot_winner == "home" else (a, h)
            win_h2h, lose_h2h = (h_h2h, a_h2h) if ot_winner == "home" else (a_h2h, h_h2h)
            win_side["ot_wins"] += 1
            win_side["points"] += 2
            lose_side["ot_losses"] += 1
            lose_side["points"] += 1
            win_h2h["wins"] += 1
            lose_h2h["losses"] += 1
        elif winner in ("home", "away"):
            win_side, lose_side = (h, a) if winner == "home" else (a, h)
            win_h2h, lose_h2h = (h_h2h, a_h2h) if winner == "home" else (a_h2h, h_h2h)
            win_side["wins"] += 1
            win_side["points"] += 3
            lose_side["losses"] += 1
            win_h2h["wins"] += 1
            lose_h2h["losses"] += 1

    for t in teams.values():
        t["goal_diff"] = t["goals_for"] - t["goals_against"]

    return _sort_standings(list(teams.values()))


def _sort_standings(teams: list[dict]) -> list[dict]:
    return sorted(teams, key=functools.cmp_to_key(_compare_teams))


def _compare_teams(a: dict, b: dict) -> int:
    """Negative if a ranks above b, positive if below, 0 if fully tied."""
    if a["points"] != b["points"]:
        return b["points"] - a["points"]

    a_h2h = a["head_to_head"].get(b["team"], {"wins": 0, "losses": 0})
    b_h2h = b["head_to_head"].get(a["team"], {"wins": 0, "losses": 0})
    if a_h2h["wins"] != b_h2h["wins"]:
        return b_h2h["wins"] - a_h2h["wins"]

    if a["goal_diff"] != b["goal_diff"]:
        return b["goal_diff"] - a["goal_diff"]
    if a["wins"] != b["wins"]:
        return b["wins"] - a["wins"]
    if a["ot_wins"] != b["ot_wins"]:
        return b["ot_wins"] - a["ot_wins"]
    if a["goals_against"] != b["goals_against"]:
        return a["goals_against"] - b["goals_against"]
    return b["goals_for"] - a["goals_for"]


# ---------------------------------------------------------------------------
# Display tables — the exact rows/columns/order/sort shown in the app, so the
# UI and the Excel export can never drift out of sync with each other.
# ---------------------------------------------------------------------------

def standings_table(conn: PGConnection, division_id: int) -> list[dict]:
    standings = get_standings(conn, division_id)
    show_ties = any(s["ties"] for s in standings)
    table = []
    for i, s in enumerate(standings):
        row = {
            "Rank": i + 1, "Team": display_text(s["team"]), "GP": s["games_played"],
            "W": s["wins"], "L": s["losses"], "OTW": s["ot_wins"], "OTL": s["ot_losses"],
        }
        if show_ties:
            row["T"] = s["ties"]
        row.update({"PTS": s["points"], "GF": s["goals_for"], "GA": s["goals_against"], "DIFF": s["goal_diff"]})
        table.append(row)
    return table


def player_stats_table(conn: PGConnection, division_id: int) -> list[dict]:
    stats = sorted(get_player_stats(conn, division_id), key=lambda s: (-s["points"], -s["goals"]))
    return [
        {
            "Team": display_text(s["team"]), "#": s["number"], "Name": display_text(s["name"]),
            "G": s["goals"], "A": s["assists"], "PTS": s["points"], "PIM": s["penalties"],
            "SO Made": s["shootout_goals"], "SO Missed": s["shootout_misses"],
        }
        for s in stats
    ]


def roster_table(conn: PGConnection, division_id: int, include_contacts: bool = True) -> list[dict]:
    """Every rostered player in the division, per team: team, coach(es),
    jersey number, name, birthday, grade, position (their position on
    this team if set, else the one they registered with), whether they're
    a goalie, play-with requests, and the parent's name -- plus their phone
    and email unless include_contacts is False (a role that hides contact
    details). The grade
    is the player's latest available (this division's, else their most
    recent), marked "*" when from a different age group (grade_display). Requests list both directions: "->
    Name" for one this player made, "<- Name" for one made to them."""
    sort_key = _NUMERIC_SORT_KEY.format(col="re.number")
    rows = conn.execute(
        f"""SELECT t.id, t.name, re.number, re.name, re.player_id, p.birth_date,
                  p.contact_first_name, p.contact_last_name, p.contact_phone, p.contact_email,
                  p.first_name, p.last_name
           FROM roster_entries re
           JOIN teams t ON t.id = re.team_id
           LEFT JOIN players p ON p.id = re.player_id
           WHERE t.division_id = %s AND t.deleted_at IS NULL
           ORDER BY t.name, {sort_key}, re.number""",
        (division_id,),
    ).fetchall()
    # Teams stay in the query's order; within a team, last then first name.
    team_order = {team_id: i for i, team_id in reversed(list(enumerate(r[0] for r in rows)))}
    rows.sort(key=lambda r: (team_order[r[0]], _roster_name_key(r[10], r[11], r[3])))
    player_ids = [r[4] for r in rows if r[4] is not None]
    coaches_by_team = list_team_coaches_for_division(conn, division_id)
    grades = get_latest_grades_with_source(conn, division_id, player_ids)

    requests_by_player: dict[int, list[str]] = {}
    if player_ids:
        for made_by, made_to, avoid, f1, l1, f2, l2 in conn.execute(
            """SELECT pr.player_id, pr.requested_player_id, pr.avoid,
                      p1.first_name, p1.last_name, p2.first_name, p2.last_name
               FROM player_requests pr
               JOIN players p1 ON p1.id = pr.player_id
               JOIN players p2 ON p2.id = pr.requested_player_id
               WHERE pr.player_id = ANY(%s) OR pr.requested_player_id = ANY(%s)
               ORDER BY pr.created_at""",
            (player_ids, player_ids),
        ).fetchall():
            tag = " (do not play with)" if avoid else ""
            requests_by_player.setdefault(made_by, []).append(f"-> {full_name(f2, l2)}{tag}")
            requests_by_player.setdefault(made_to, []).append(f"<- {full_name(f1, l1)}{tag}")
        # A pair recorded both ways (see add_player_request) shows once, as "->".
        for player_id, entries in requests_by_player.items():
            made = {e[3:] for e in entries if e.startswith("-> ")}
            requests_by_player[player_id] = [e for e in entries if e.startswith("-> ") or e[3:] not in made]

    team_positions = {
        (r[0], r[1]): r[2] for r in conn.execute(
            "SELECT player_id, team_id, position FROM player_positions WHERE division_id = %s", (division_id,)
        ).fetchall() if r[2]
    }
    registered_positions = {
        r[0]: r[1] for r in conn.execute(
            "SELECT player_id, position FROM player_divisions WHERE division_id = %s", (division_id,)
        ).fetchall() if r[1]
    }

    table = []
    for team_id, team, number, name, player_id, birth_date, parent_first, parent_last, phone, email, _, _ in rows:
        grade_info = grades.get(player_id) if player_id is not None else None
        grade = grade_display(grade_info)
        position = team_positions.get((player_id, team_id)) or registered_positions.get(player_id)
        table.append({
            "Team": display_text(team),
            "Coach": ", ".join(
                f'{c["name"]} "{c["nickname"]}"' if c["nickname"] else c["name"]
                for c in coaches_by_team.get(team_id, [])
            ) or None,
            "Number": number,
            "Name": display_text(name),
            "Birthday": birth_date,
            "Grade": grade,
            "Position": position,
            "Goalie": "Yes" if is_goalie(position) else None,
            "Play-with Requests": "; ".join(requests_by_player.get(player_id, [])) or None,
            "Parent": full_name(parent_first, parent_last) or None,
        })
        if include_contacts:
            table[-1]["Parent Phone"] = phone
            table[-1]["Parent Email"] = email
    return table


def games_table(conn: PGConnection, division_id: int) -> list[dict]:
    labels = {
        "id": "ID", "game_date": "Date", "division": "Division",
        "home_team": "Home", "home_final_score": "Home Score",
        "away_team": "Away", "away_final_score": "Away Score",
        "winner": "Winner", "ot_winner": "OT Winner", "ot_loser": "OT Loser",
        "source_file": "Source File",
    }
    return [{labels[k]: v for k, v in row.items()} for row in list_games(conn, division_id)]


def _readable_text_color(fill_hex: str) -> str:
    """Black or white -- whichever reads on a team color (black on yellow,
    orange, light blue; white on red, blue, black...)."""
    h = fill_hex.lstrip("#")
    r, g, b = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
    lum = 0.2126 * r + 0.7152 * g + 0.0722 * b
    return "FF000000" if lum > 0.4 else "FFFFFFFF"


def write_team_sheet(book, conn: PGConnection, division: dict) -> None:
    """One tab in the Team Pittsburgh team-sheet format for a division: a
    black title band ("TEAM PITTSBURGH BALL HOCKEY - 2026 FALL SEASON -
    PENGUIN DIVISION"), then teams four across, each a name on its team
    color with an "HC:" line, over first/last-name rows alternating white
    and light gray. Unused team slots in the last band are blacked out,
    as on the printed sheet."""
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    teams = sorted(list_teams(conn, division["id"]), key=lambda t: t["name"].lower())
    coaches = list_team_coaches_for_division(conn, division["id"])
    player_by_id = {p["id"]: p for p in list_players(conn, include_deleted=True)}  # once, not per row
    players_by_team = {}
    for t in teams:
        entries = []
        for e in list_roster(conn, t["id"]):
            p = player_by_id.get(e["player_id"]) if e["player_id"] else None
            first, last = (p["first_name"], p["last_name"]) if p else split_full_name(e["name"])
            entries.append((display_text(first) or "", display_text(last) or ""))
        players_by_team[t["id"]] = sorted(entries, key=lambda n: (n[1].lower(), n[0].lower()))

    ws = book.create_sheet(title=display_text(division["age_group"])[:31])
    black = PatternFill("solid", fgColor="FF000000")
    thin = Side(style="thin", color="FF000000")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    first_col, per_band, width = 2, 4, 2  # B.., four teams across, two columns (first, last) each
    last_col = first_col + per_band * width - 1

    for col in range(first_col, last_col + 1):
        ws.cell(row=1, column=col).fill = black
    ws.merge_cells(start_row=2, start_column=first_col, end_row=2, end_column=last_col)
    title = ws.cell(row=2, column=first_col)
    title.value = (
        f"TEAM PITTSBURGH BALL HOCKEY - {division['year']} {display_text(division['season']).upper()} SEASON - "
        f"{display_text(division['age_group']).upper()} DIVISION"
    )
    title.fill = black
    title.font = Font(name="Calibri", size=16, bold=True, color="FFFFFF00")
    title.alignment = Alignment(horizontal="center", vertical="center")

    row = 3
    for band_start in range(0, max(len(teams), 1), per_band):
        band = teams[band_start:band_start + per_band]
        slots = max(13, *(len(players_by_team[t["id"]]) for t in band)) if band else 13
        for slot in range(per_band):
            c0 = first_col + slot * width
            team = band[slot] if slot < len(band) else None
            fill = PatternFill("solid", fgColor="FF" + (team["color"] or "#FFFFFF").lstrip("#").upper()) if team else black
            text = _readable_text_color(team["color"] or "#FFFFFF") if team else "FFFFFFFF"
            for col in range(c0, c0 + width):
                for r in (row, row + 1):
                    ws.cell(row=r, column=col).fill = fill
            name_cell = ws.cell(row=row, column=c0, value=team["name"].upper() if team else None)
            name_cell.font = Font(name="Times New Roman", size=14, bold=True, color=text)
            ws.merge_cells(start_row=row + 1, start_column=c0, end_row=row + 1, end_column=c0 + width - 1)
            coach_names = ", ".join(c["name"] for c in coaches.get(team["id"], [])) if team else ""
            hc = ws.cell(row=row + 1, column=c0, value=f"HC: {coach_names}" if team else None)
            hc.font = Font(name="Times New Roman", size=13, bold=True, color=text)
            names = players_by_team.get(team["id"], []) if team else []
            for i in range(slots):
                r = row + 2 + i
                stripe = PatternFill("solid", fgColor="FFFFFFFF" if i % 2 == 0 else "FFF3F3F3")
                for j, value in enumerate(names[i] if i < len(names) else ("", "")):
                    cell = ws.cell(row=r, column=c0 + j, value=value or None)
                    cell.fill, cell.border = stripe, box
                    cell.font = Font(name="Calibri", size=11, bold=True)
                    cell.alignment = Alignment(horizontal="left")
        row += 2 + slots + 1  # name + HC rows, the player rows, one blank row

    for i in range(per_band * width):
        ws.column_dimensions[chr(ord("A") + first_col - 1 + i)].width = 13
    ws.column_dimensions["A"].width = 3
    ws.page_setup.orientation = "landscape"
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 1


def export_workbook(conn: PGConnection, division_id: int, include_contacts: bool = True) -> bytes:
    """Build an in-memory .xlsx with one sheet per table, matching what's
    shown in the app (Games, Standings, Player Stats, Rosters) for one
    division. include_contacts=False leaves parents' phone and email out
    of the Rosters sheet (for a role that hides contact details).

    First come team-sheet tabs (write_team_sheet) for every division in the
    same season that has teams, youngest age group first -- the printable
    rosters, like the season's Team Pittsburgh sheet."""
    import pandas as pd

    divisions = list_divisions(conn)
    this = next((d for d in divisions if d["id"] == division_id), None)
    age_order = {name: i for i, name in enumerate(AGE_GROUPS)}
    season_divisions = sorted(
        (
            d for d in divisions
            if this and d["year"] == this["year"] and d["season"].lower() == this["season"].lower()
            and list_teams(conn, d["id"])
        ),
        key=lambda d: (age_order.get(d["age_group"], len(age_order)), d["age_group"]),
    )

    buf = BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        for d in season_divisions:
            write_team_sheet(writer.book, conn, d)
        sheets = {
            "Games": games_table(conn, division_id),
            "Standings": standings_table(conn, division_id),
            "Player Stats": player_stats_table(conn, division_id),
            "Rosters": roster_table(conn, division_id, include_contacts=include_contacts),
        }
        for sheet_name, rows in sheets.items():
            df = pd.DataFrame(rows)
            df.to_excel(writer, sheet_name=sheet_name, index=False)
    return buf.getvalue()


def read_table_bytes(filename: str, data: bytes) -> list[dict]:
    """A CSV/XLSX/XLS/ODS file's rows as a list of {header: value} dicts,
    dispatched by filename extension -- the byte-based twin of the
    Streamlit app's read_uploaded_table (which takes a Streamlit
    UploadedFile instead), for a caller that already has the raw bytes
    (e.g. an API endpoint's UploadFile). Raises ValueError for an
    unrecognized extension or a file pandas can't parse, with a message
    naming the actual problem rather than a raw pandas traceback."""
    import pandas as pd

    name = (filename or "").lower()
    buf = BytesIO(data)
    try:
        if name.endswith(".csv"):
            df = pd.read_csv(buf, dtype=str)
        elif name.endswith((".xlsx", ".xls")):
            df = pd.read_excel(buf, dtype=str)
        elif name.endswith(".ods"):
            df = pd.read_excel(buf, engine="odf", dtype=str)
        else:
            raise ValueError(f"Unrecognized file type for {filename!r} — use a .csv, .xlsx, .xls, or .ods file.")
    except ValueError:
        raise
    except Exception as e:
        raise ValueError(f"Couldn't read {filename!r}: {e}") from e
    return df.to_dict("records")
