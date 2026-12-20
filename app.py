"""Reading Bot — Mattermost slash command handler + Summer Reading game board."""

import json, os, re, hmac

from contextlib import asynccontextmanager

from datetime import date, datetime, timedelta, timezone

from pathlib import Path

from fastapi import FastAPI, Request

from fastapi.responses import JSONResponse, FileResponse, RedirectResponse

try:

    from zoneinfo import ZoneInfo

except ImportError:

    ZoneInfo = None


import scoring, db, gcal, bingo as bingo_mod

from parser import parse_read_command, normalize, MAX_PAGES, MAX_POSITION_PAGE

from rapidfuzz import process, fuzz

# ---------------------------------------------------------------------------

# Config

# ---------------------------------------------------------------------------


MILESTONE_THRESHOLDS = [
    (1500, "🎉 **1,500 points!** Small reward unlocked!"),
    (3000, "🏆 **3,000 points!** Medium reward unlocked!"),
    (4500, "🌟 **4,500 points!** BIG reward unlocked!"),
]

MILESTONE_PTS = [t for t, _ in MILESTONE_THRESHOLDS]

MILESTONE_LABELS = ["Small reward", "Medium reward", "Big reward"]


FAMILY_GOAL = int(os.environ.get("FAMILY_GOAL", "10000"))

FAMILY_GOAL_PCT_MILESTONES = [25, 50, 75, 100]


SLASH_TOKEN_READ = os.environ.get("SLASH_TOKEN_READ", "")

SLASH_TOKEN_READING = os.environ.get("SLASH_TOKEN_READING", "")

SLASH_TOKEN_BOOK = os.environ.get("SLASH_TOKEN_BOOK", "")

SLASH_TOKEN_BINGO = os.environ.get("SLASH_TOKEN_BINGO", "")


TZ_LOCAL = os.environ.get("TZ_LOCAL", "America/New_York")


# Summer date window for the board

SUMMER_START = os.environ.get("SUMMER_START", "2026-06-01")

SUMMER_END = os.environ.get("SUMMER_END", "2026-08-31")


# Derived from the single readers config so the board renders whoever is
# configured. Same fields as before (no leakage of the extra 'level' key).
from readers import READERS, READER_KEYS, resolve_reader, get_reader

PLAYERS_CONFIG = [
    {
        "key": r["key"],
        "name": r["name"],
        "monogram": r["monogram"],
        "age": r["age"],
        "grade": r["grade"],
    }
    for r in READERS
]


# Reader used in help text examples — whoever is configured first.
_eg_reader = READER_KEYS[0] if READER_KEYS else "reader"

BOARD_DIR = Path(__file__).parent / "board"


# ---------------------------------------------------------------------------

# Book database

# ---------------------------------------------------------------------------

BOOKS_FILE = Path(__file__).parent / "books.json"

_BUILTIN_BOOKS: list[dict] = json.loads(BOOKS_FILE.read_text())


def _all_books() -> list[dict]:

    return _BUILTIN_BOOKS + db.get_custom_books()


def _build_index(books: list[dict]) -> dict[str, dict]:

    idx: dict[str, dict] = {}
    for book in books:
        idx[book["key"]] = book
        idx[normalize(book["title"])] = book
        for alias in book.get("aliases", []):
            idx[normalize(alias)] = book
    return idx


def _book_by_key_index() -> dict[str, dict]:

    return {b["key"]: b for b in _all_books()}


def find_book(query: str):

    books = _all_books()
    idx = _build_index(books)
    norm_q = normalize(query)
    if norm_q in idx:
        return idx[norm_q], 100
    # token_set_ratio scores any alias whose words are a subset of the query as
    # 100, so a one-word alias ("truth" for LionBoy: The Truth) used to tie with
    # the real title for "fight for truth" and win on catalog order. Among the
    # top-scoring aliases, prefer the one closest to the whole query.
    results = process.extract(
        norm_q, list(idx.keys()), scorer=fuzz.token_set_ratio, score_cutoff=72, limit=None
    )
    # A near miss on a Bible book is some other title ("The Action Bible" is not Acts).
    results = [r for r in results if r[1] >= 90 or not idx[r[0]].get("whole_book_pages")]
    if not results:
        return None, 0
    top = max(r[1] for r in results)
    matched_alias, score, _ = max(
        (r for r in results if r[1] == top), key=lambda r: (fuzz.ratio(norm_q, r[0]), len(r[0]))
    )
    return idx[matched_alias], score


# Books of the Bible are logged whole, not by the page: page counts mean little
# across editions, and a book starts partway through the volume, so "on page
# 1100" would credit everything before it. Their catalog entries carry
# `whole_book_pages`, the length in ordinary novel pages (about 250 words each).
WHOLE_BOOK_ERROR = (
    "Books of the Bible are logged whole, so leave out the page number: "
    "just `Bible - Genesis`. Nothing was logged."
)


def find_whole_book(query: str):
    """The whole-book entry named exactly by `query`, else None.

    Deliberately not fuzzy. A match logs an entire book with no page count to
    sanity-check it, so "John 3" must not log all of John, nor "Bible" Job.
    """
    books = _all_books()
    norm_q = normalize(query)
    exact = _build_index(books).get(norm_q)
    if exact is not None:
        return exact if exact.get("whole_book_pages") else None
    name = re.sub(r"^(bible )?(the )?((book|gospel) (of|according to) )?", "", norm_q)
    for book in books:
        if book.get("whole_book_pages") and f"bible {name}" in book.get("aliases", []):
            return book
    return None


# ---------------------------------------------------------------------------

# Helpers

# ---------------------------------------------------------------------------


def fmt_pts(pts: float) -> str:

    return f"{pts:.1f}" if pts != int(pts) else str(int(pts))


def check_milestones(reader: str, prev: float, new: float) -> list[str]:

    return [msg for threshold, msg in MILESTONE_THRESHOLDS if prev < threshold <= new]


def check_family_goal(prev_combined: float, new_combined: float) -> list[int]:

    hit = []
    for pct in FAMILY_GOAL_PCT_MILESTONES:
        threshold = FAMILY_GOAL * pct / 100
        if prev_combined < threshold <= new_combined:
            hit.append(pct)
    return hit


def _truthy(value) -> bool:
    """Coerce a JSON field to a flag without bool()'s string trap.

    bool("false") is True, so a client sending the string "false" would set the
    flag. Only real booleans, 1, and explicit affirmative words count.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in {"true", "yes", "1", "on"}
    return False


def _in_channel(text: str):

    return JSONResponse({"response_type": "in_channel", "text": text})


def _ephemeral(text: str):

    return JSONResponse({"response_type": "ephemeral", "text": text})


def _valid_slash_token(form, expected: str) -> bool:
    """Constant-time check of the Mattermost slash-command token.

    If no token is configured for a command (expected == ""), the check is
    skipped so the command keeps working — but that means it's unauthenticated,
    so keep the SLASH_TOKEN_* env vars set. Returns True when the request is
    allowed to proceed.
    """
    if not expected:
        return True
    supplied = form.get("token") or ""
    return hmac.compare_digest(str(supplied), str(expected))


def _prose_pages_for_day(reader: str, day: str) -> int:
    """Pages read that day that count toward a bingo page milestone.

    Excludes audiobook sessions and illustrated formats. Books missing from the
    catalogue are counted: an unknown book is assumed to be prose, matching how
    scoring treats a missing format.
    """
    idx = _book_by_key_index()
    total = 0
    for row in db.get_daily_sessions(reader, day):
        if row.get("audiobook"):
            continue
        book = idx.get(row["book_key"]) or {}
        if book.get("format") in bingo_mod.NON_PROSE_FORMATS:
            continue
        if book.get("whole_book_pages"):
            continue  # logged whole on one day, read over who knows how many
        total += int(row["pages"] or 0)
    return total


def _process_bingo(
    reader: str,
    session_pages: int,
    session_minutes: int,
    book: dict,
    finished: bool,
    book_key: str,
    session_date: str,
    audiobook: bool = False,
) -> list[str]:
    # Audiobooks don't count toward bingo — listening, not reading.
    if audiobook:
        return []
    extra_lines = []
    # IMPORTANT: pass session_date (already localized via _today()) into the
    # db queries so they don't fall back to date.today() — which is UTC inside
    # the container and silently reads from the wrong day after ~8pm Eastern.
    today_local = date.fromisoformat(session_date)
    # Page milestones are prose-only and never count listening. get_daily_stats
    # sums everything (right for the board, wrong here), so the day is rebuilt
    # from its rows with the comic and audiobook pages dropped -- otherwise
    # 49 pages of Dog Man plus 1 page of a novel checks "50 pages in one day".
    daily_pages = _prose_pages_for_day(reader, session_date)
    books_finished_week = db.get_books_finished_this_week(
        reader, today=today_local, exclude_audiobook=True
    )
    book_first_date = db.get_book_first_session_date(reader, book_key)
    if book.get("whole_book_pages"):
        # One entry for the whole book says nothing about pace, so it can't earn
        # the "in one sitting / one day / N days" squares.
        session_pages, book_first_date = 0, None
    book_total_pages = db.get_book_total_pages(reader, book_key, exclude_audiobook=True)
    card_num = db.get_bingo_card_num(reader)
    books_finished_total = _books_finished_count(reader, exclude_audiobook=True)
    triggers = bingo_mod.auto_detect(
        reader,
        session_pages,
        session_minutes,
        daily_pages,
        book,
        finished,
        book_first_date,
        session_date,
        books_finished_week,
        book_total_pages=book_total_pages,
        card_num=card_num,
        books_finished_total=books_finished_total,
    )
    newly_checked = []
    for square_id, reason in triggers:
        label = bingo_mod.square_label(reader, square_id, card_num)
        if db.bingo_check(reader, square_id, "auto", reason):
            extra_lines.append(f"🎯 Bingo auto-check: **{label}**")
            newly_checked.append(square_id)
    if newly_checked:
        _award_bingo_lines(reader, extra_lines, session_date, card_num=card_num)
    return extra_lines


def _award_bingo_lines(
    reader: str, out_lines: list[str], session_date: str = None, card_num: int = 1
):

    checked = db.bingo_get_checked(reader)
    already = db.bingo_get_lines_awarded(reader)
    new_lines = bingo_mod.check_new_lines(reader, checked, already, card_num=card_num)
    for line_id, line_label, square_labels in new_lines:
        bonus = bingo_mod.line_bonus(card_num)
        db.bingo_award_line(reader, line_id)
        db.add_bingo_points(reader, bonus, f"Bingo {line_label}", session_date=session_date)
        total = db.get_total_stats(reader)["pts"]
        squares_str = " → ".join(square_labels)
        out_lines.append(f"✨ **Bingo line complete! +{bonus} pts** " f"({line_label})")
        out_lines.append(f"  {squares_str}")
        out_lines.append(f"  {reader.capitalize()}'s new total: **{fmt_pts(total)} pts**")
        gcal_day = date.fromisoformat(session_date) if session_date else _today()
        gcal.post_bingo_line(reader, line_label, square_labels, total, gcal_day, bonus=bonus)
    # ── Card-complete check ────────────────────────────────────────────────
    awarded_now = db.bingo_get_lines_awarded(reader)
    if len(awarded_now) >= bingo_mod.total_lines():
        new_card = db.increment_bingo_card(reader)
        next_bonus = bingo_mod.line_bonus(new_card)
        # Re-init free square on new card
        free_id = bingo_mod.get_free_square(reader, new_card)
        if free_id:
            db.bingo_init(reader, {free_id})
        total_pts = db.get_total_stats(reader)["pts"]
        out_lines.append("")
        out_lines.append(
            f"🎉 **BINGO CARD #{card_num} COMPLETE!** {reader.capitalize()} finished every line!"
        )
        out_lines.append(f"  Starting Card #{new_card} — each line now worth **{next_bonus} pts**!")
        out_lines.append(f"  {reader.capitalize()}'s total: **{fmt_pts(total_pts)} pts**")


def _revoke_broken_bingo_lines(reader: str, out_lines: list[str], card_num: int = 1) -> int:
    """Take back line awards whose squares are no longer all checked.

    Undo has to actually undo. Checking a square used to mean typing
    `/bingo check <reader> <square>`, so "points already awarded are kept" was a
    reasonable rule -- you did not award yourself 25 points by accident. Tapping a
    square on the web takes one finger, and a mis-tap that permanently inflates a
    child's score with no way back is worse than the small risk of losing points
    you meant to keep.

    Deliberately does NOT run after a card roll: increment_bingo_card() wipes both
    bingo_state and bingo_lines_awarded, so there is nothing left to reconcile and
    the points banked for the finished card stay banked.
    """
    checked = db.bingo_get_checked(reader)
    squares = bingo_mod.get_card_squares(reader, card_num)
    checked_ix = {i for i, sq in enumerate(squares) if sq[0] in checked}
    bonus = bingo_mod.line_bonus(card_num)
    revoked = 0
    for line_id in sorted(db.bingo_get_lines_awarded(reader)):
        m = re.match(r"^line_(\d+)$", line_id)
        if not m:
            continue
        idx = int(m.group(1))
        if idx >= len(bingo_mod.BINGO_LINES):
            continue
        if all(pos in checked_ix for pos in bingo_mod.BINGO_LINES[idx]):
            continue
        label = bingo_mod.LINE_LABELS[idx]
        db.bingo_revoke_line(reader, line_id)
        db.remove_bingo_points(reader, f"Bingo {label}")
        out_lines.append(f"↩️ **{label}** is no longer complete — **−{bonus} pts**")
        revoked += 1
    return revoked


def _post_realtime_summaries(reader: str, today: date):

    stats = db.get_daily_stats(reader, today.isoformat())
    streak = db.get_streak(reader, today=today)
    gcal.post_daily_summary(reader, stats["pts"], stats["pages"], streak, today)
    days_until_sunday = (6 - today.weekday()) % 7
    sunday = today + timedelta(days=days_until_sunday)
    week_num = today.isocalendar()[1]
    reader_pts = [
        (get_reader(k)["name"], db.get_weekly_stats(k, today=today)["pts"]) for k in READER_KEYS
    ]
    if any(p > 0 for _, p in reader_pts):
        gcal.post_weekly_summary(reader_pts, f"Week {week_num}", sunday)


@asynccontextmanager
async def _lifespan(app: FastAPI):

    db.init_db()
    for _reader in READER_KEYS:
        _card_n = db.get_bingo_card_num(_reader)
        _free = bingo_mod.get_free_square(_reader, _card_n)
        if _free:
            db.bingo_init(_reader, {_free})
    yield


# ---------------------------------------------------------------------------

# App

# ---------------------------------------------------------------------------

app = FastAPI(title="Reading Bot", lifespan=_lifespan)


@app.get("/health")
def health():

    return {"status": "ok", "books": len(_BUILTIN_BOOKS)}


# ===========================================================================

# Summer Reading game board — /board, /board/ipad, /board.json

# ===========================================================================


def _local_tz():

    if ZoneInfo is None:
        return timezone.utc
    try:
        return ZoneInfo(TZ_LOCAL)
    except Exception:
        return timezone.utc


def _today() -> date:
    """Current date in the configured local timezone (not UTC)."""
    try:
        return datetime.now(_local_tz()).date()
    except Exception:
        return date.today()


_DAY_NAMES = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_DAY_ABBREVS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _parse_session_date(raw: str | None, today: date) -> date | None:
    """Resolve a date string from /read date= param to a date object.
    Supports: YYYY-MM-DD, 'today', 'yesterday', day names or 3-letter
    abbreviations (e.g. 'saturday'/'sat' = most recent past Saturday).
    Returns None if the value can't be parsed or is in the future —
    silently logging on the wrong day is worse than an error.
    """
    if raw is None:
        return today
    raw = raw.lower().strip()
    if raw == "today":
        return today
    if raw == "yesterday":
        return today - timedelta(days=1)
    target_dow = None
    if raw in _DAY_NAMES:
        target_dow = _DAY_NAMES.index(raw)
    elif raw in _DAY_ABBREVS:
        target_dow = _DAY_ABBREVS.index(raw)
    if target_dow is not None:
        delta = (today.weekday() - target_dow) % 7
        if delta == 0:
            delta = 7  # "saturday" when today IS saturday means last Saturday
        return today - timedelta(days=delta)
    try:
        d = date.fromisoformat(raw)
    except ValueError:
        return None
    if d > today:
        return None
    return d


_MONTH_ABBR = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

_DAY_SHORT = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _fmt_short_date(d: date) -> str:

    return f"{_MONTH_ABBR[d.month-1]} {d.day}"


def _fmt_today_label(d: date) -> str:

    return f"{_DAY_SHORT[d.weekday()]}, {_MONTH_ABBR[d.month-1]} {d.day}"


def _fmt_local_time(iso_utc: str) -> str:

    if not iso_utc:
        return ""
    try:
        dt = datetime.fromisoformat(iso_utc)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local = dt.astimezone(_local_tz())
        h = local.hour % 12 or 12
        ampm = "p" if local.hour >= 12 else "a"
        return f"{h}:{local.minute:02d}{ampm}"
    except Exception:
        return ""


def _when_label(sess_date: date, today: date) -> str:

    delta = (today - sess_date).days
    if delta == 0:
        return "Today"
    if delta == 1:
        return "Yest"
    if 0 < delta < 7:
        return _DAY_SHORT[sess_date.weekday()]
    return _fmt_short_date(sess_date)


def _books_finished_count(reader: str, since: str = None, exclude_audiobook: bool = False) -> int:
    """Count distinct book_keys where any session is finished=1.

    exclude_audiobook is for bingo, which does not count listening.
    """
    audio = " AND audiobook=0" if exclude_audiobook else ""
    with db.get_conn() as conn:
        try:
            if since:
                row = conn.execute(
                    "SELECT COUNT(DISTINCT book_key) AS n FROM sessions "
                    "WHERE reader=? AND finished=1 AND book_key != 'bingo-bonus' "
                    "AND session_date >= ?" + audio,
                    (reader, since),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(DISTINCT book_key) AS n FROM sessions "
                    "WHERE reader=? AND finished=1 AND book_key != 'bingo-bonus'" + audio,
                    (reader,),
                ).fetchone()
            return int(row["n"])
        except Exception:
            return 0


def _recent_sessions_enriched(
    reader: str, limit: int = 3, book_idx: dict = None, since: str = None
) -> list[dict]:
    """Pull recent sessions with extra fields the board needs."""
    if book_idx is None:
        book_idx = _book_by_key_index()
    today = _today()
    with db.get_conn() as conn:
        if since:
            rows = conn.execute(
                """SELECT book_key, book_title, pages, minutes, points, session_date, logged_at, finished

                   FROM sessions

                   WHERE reader=? AND book_key != 'bingo-bonus' AND session_date >= ?

                   ORDER BY logged_at DESC LIMIT ?""",
                (reader, since, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT book_key, book_title, pages, minutes, points, session_date, logged_at, finished

                   FROM sessions

                   WHERE reader=? AND book_key != 'bingo-bonus'

                   ORDER BY logged_at DESC LIMIT ?""",
                (reader, limit),
            ).fetchall()
    out = []
    for s in rows:
        book = book_idx.get(s["book_key"])
        if book is None:
            book, _ = find_book(s["book_title"])
        detail = ""
        if book is not None:
            fmt = book.get("format", "chapter_book")
            if fmt in scoring.SPECIAL_OVERRIDES:
                detail = fmt.replace("_", " ").title()
            else:
                lex = book.get("lexile") or 0
                tier_name, _ = scoring.get_tier(lex, reader)
                tier_label = scoring.TIER_LABELS.get(tier_name, tier_name).title()
                cls = book.get("classification", "standard")
                cls_label = "" if cls == "standard" else f" × {cls.replace('_', ' ').title()}"
                detail = f"{lex}L · {tier_label}{cls_label}" if lex else tier_label
        sess_d = date.fromisoformat(s["session_date"])
        out.append(
            {
                "date": s["session_date"],
                "finished": bool(s["finished"]),
                "title": s["book_title"],
                "when_label": _when_label(sess_d, today),
                "when_time": _fmt_local_time(s["logged_at"]),
                "pages": int(s["pages"]),
                "points": float(s["points"]),
                "detail_meta": detail,
            }
        )
    return out


def _last_days(reader: str, today: date, since: str = None, n: int = 7) -> list[dict]:
    """Pages and points for each of the last n days, oldest first, ending today.

    A rolling window, unlike week.by_day (Mon..Sun): on a Monday it still shows the
    weekend. Points include bingo bonuses, like the totals. Days before the season
    started count as empty.
    """
    out = []
    for i in range(n - 1, -1, -1):
        d = today - timedelta(days=i)
        if since and d.isoformat() < since:
            ds = {"pages": 0, "pts": 0, "sessions": 0}
        else:
            ds = db.get_daily_stats(reader, d.isoformat())
        out.append(
            {
                "date": d.isoformat(),
                "name": _DAY_SHORT[d.weekday()],
                "pages": int(ds["pages"]),
                "pts": round(float(ds["pts"]), 2),
                "sessions": int(ds["sessions"]),
                "is_today": d == today,
            }
        )
    return out


def _avg_ppp(reader: str, since: str = None):
    """Average points-per-page across the season (or all-time if since is None).
    Pages-weighted: total points / total pages. Returns None if no pages logged."""
    q = (
        "SELECT COALESCE(SUM(points),0) AS pts, "
        "       COALESCE(SUM(pages),0)  AS pages "
        "FROM sessions WHERE reader=? AND book_key != 'bingo-bonus' AND pages > 0"
    )
    params = [reader]
    if since:
        q += " AND session_date >= ?"
        params.append(since)
    with db.get_conn() as conn:
        row = conn.execute(q, params).fetchone()
    pages = row["pages"] or 0
    if pages == 0:
        return None
    return float(row["pts"]) / float(pages)


def _build_player(p_cfg: dict, today: date, book_idx: dict, stats_from: str = None) -> dict:

    key = p_cfg["key"]
    daily = db.get_daily_stats(key, today.isoformat())
    weekly = db.get_weekly_stats(key, today=today)
    total = db.get_total_stats(key, since=stats_from)
    # Week breakdown (Mon..Sun)
    week_start = today - timedelta(days=today.weekday())
    by_day = []
    days_read = 0
    for i in range(7):
        d = week_start + timedelta(days=i)
        ds = db.get_daily_stats(key, d.isoformat())
        sessions = int(ds["sessions"])
        if sessions > 0:
            days_read += 1
        by_day.append(
            {
                "name": _DAY_SHORT[i],
                "pages": int(ds["pages"]),
                "sessions": sessions,
                "is_today": d == today,
                "is_future": d > today,
            }
        )
    # Milestones
    cleared = [i for i, pts in enumerate(MILESTONE_PTS) if total["pts"] >= pts]
    next_index = next((i for i, pts in enumerate(MILESTONE_PTS) if total["pts"] < pts), None)
    next_to_go = (MILESTONE_PTS[next_index] - total["pts"]) if next_index is not None else None
    progress_all = min(1.0, float(total["pts"]) / float(MILESTONE_PTS[-1]))
    # Tier chip — season average pts/pg (stable; not reset weekly)
    avg_ppp = _avg_ppp(key, since=stats_from)
    if avg_ppp is None:
        tier_label, tier_ppp_str = "Avg", "—"
    else:
        tier_label, tier_ppp_str = "Avg", f"{avg_ppp:.2f}"
    # Bingo state
    bingo_card_num = db.get_bingo_card_num(key)
    bingo_squares = bingo_mod.get_card_squares(key, bingo_card_num)
    bingo_checked = db.bingo_get_checked(key)
    bingo_awarded = db.bingo_get_lines_awarded(key)
    squares_checked_idx = [i for i, sq in enumerate(bingo_squares) if sq[0] in bingo_checked]
    bingo_lines_idx = []
    for i, line in enumerate(bingo_mod.BINGO_LINES):
        line_id = f"line_{i}"
        if line_id in bingo_awarded:
            bingo_lines_idx.append(i)
    return {
        "key": key,
        "name": p_cfg["name"],
        "monogram": p_cfg["monogram"],
        "age": p_cfg["age"],
        "grade": p_cfg["grade"],
        "total_pts": float(total["pts"]),
        "books_finished": _books_finished_count(key, since=stats_from),
        "tier_label": tier_label,
        "tier_ppp": tier_ppp_str,
        "today": {
            "pages": int(daily["pages"]),
            "pts": float(daily["pts"]),
            "sessions": int(daily["sessions"]),
        },
        "week": {
            "pts": float(weekly["pts"]),
            "pages": int(weekly["pages"]),
            "days_read": days_read,
            "by_day": by_day,
        },
        "milestones": {
            "cleared_indices": cleared,
            "next_index": next_index,
            "next_to_go": next_to_go,
            "progress_overall": progress_all,
        },
        "bingo": {
            "squares_checked": squares_checked_idx,
            "lines": bingo_lines_idx,
            "lines_count": len(bingo_lines_idx),
            "pts_bonus": len(bingo_lines_idx) * bingo_mod.line_bonus(bingo_card_num),
            "card_num": bingo_card_num,
            "grid_size": 5,
        },
        "recent": _recent_sessions_enriched(key, limit=3, book_idx=book_idx, since=stats_from),
        # Rolling last 7 days (ending today) for Family Hub's reading screen.
        "last7": _last_days(key, today, since=stats_from),
        "log7": _recent_sessions_enriched(
            key, limit=50, book_idx=book_idx, since=max(filter(None, [stats_from, (today - timedelta(days=6)).isoformat()]))
        ),
    }


def _build_board_payload() -> dict:

    today = _today()
    summer_start = date.fromisoformat(SUMMER_START)
    summer_end = date.fromisoformat(SUMMER_END)
    total_days = (summer_end - summer_start).days + 1
    day_of_sum = max(1, min(total_days, (today - summer_start).days + 1))
    days_left = max(0, (summer_end - today).days)
    pct = (day_of_sum - 1) / max(1, total_days - 1)
    # Only count summer sessions once summer has started
    stats_from = SUMMER_START if today >= summer_start else None
    book_idx = _book_by_key_index()
    players = [_build_player(cfg, today, book_idx, stats_from=stats_from) for cfg in PLAYERS_CONFIG]
    # Family goal
    per_reader = {k: db.get_total_stats(k, since=stats_from)["pts"] for k in READER_KEYS}
    combined = sum(per_reader.values())
    return {
        "today": {
            "iso": today.isoformat(),
            "label": _fmt_today_label(today),
        },
        "summer": {
            "day": day_of_sum,
            "total": total_days,
            "left": days_left,
            "start_label": _fmt_short_date(summer_start),
            "end_label": _fmt_short_date(summer_end),
            "pct": pct,
        },
        "family_goal": {
            "current": float(combined),
            "target": FAMILY_GOAL,
            "pct": min(combined / FAMILY_GOAL, 1.0),
            **{k: float(per_reader[k]) for k in READER_KEYS},
        },
        "milestones": [{"pts": p, "label": l} for p, l in zip(MILESTONE_PTS, MILESTONE_LABELS)],
        # Card geometry travels with the data so the board doesn't carry its own
        # copy of the line map. Two copies of a constant cannot stay in step once
        # cards are definable in config.
        "bingo": {
            "size": bingo_mod.CARD_SIZE,
            "free_index": bingo_mod.FREE_INDEX,
            "lines": bingo_mod.BINGO_LINES,
        },
        "players": players,
    }


_FORMAT_LABELS = {
    "chapter_book": "Chapter book",
    "early_chapter_book": "Early chapter",
    "dense_middle_grade": "Dense middle grade",
    "dense_classic": "Dense classic",
    "nonfiction": "Nonfiction",
    "graphic_novel": "Graphic novel",
    "graphic_novel_telgemeier": "Graphic novel",
    "easy_reader": "Easy reader",
}

_CLASS_LABELS = {
    "masterpiece": "Masterpiece",
    "modern_classic": "Modern Classic",
    "standard": "",
}


def _build_library_payload() -> dict:

    today = _today()
    book_idx = _book_by_key_index()
    players_out = []
    for p_cfg in PLAYERS_CONFIG:
        reader = p_cfg["key"]
        with db.get_conn() as conn:
            # Totals
            tot = conn.execute(
                """SELECT COUNT(DISTINCT book_key) AS books_total,

                          COUNT(DISTINCT CASE WHEN finished=1 THEN book_key END) AS books_finished,

                          COALESCE(SUM(pages),0)   AS pages,

                          COALESCE(SUM(points),0)  AS points,

                          COUNT(*) AS sessions

                   FROM sessions WHERE reader=? AND book_key != 'bingo-bonus'""",
                (reader,),
            ).fetchone()
            # Per-season totals. The library is deliberately all-time -- books
            # read never disappear when a season rolls -- so this is how a
            # completed season is summarised rather than filtered away.
            season_rows = conn.execute(
                """SELECT season,

                          COUNT(DISTINCT book_key) AS books_total,

                          COUNT(DISTINCT CASE WHEN finished=1 THEN book_key END) AS books_finished,

                          COALESCE(SUM(pages),0)   AS pages,

                          COALESCE(SUM(points),0)  AS points,

                          COUNT(*) AS sessions

                   FROM sessions WHERE reader=? AND book_key != 'bingo-bonus'

                   GROUP BY season ORDER BY season""",
                (reader,),
            ).fetchall()
            season_totals = [
                {
                    "season": r["season"],
                    "books_total": int(r["books_total"]),
                    "books_finished": int(r["books_finished"]),
                    "pages": int(r["pages"]),
                    "points": float(r["points"]),
                    "sessions": int(r["sessions"]),
                }
                for r in season_rows
            ]
            # Per-book rows
            rows = conn.execute(
                """SELECT book_key, book_title,

                          COALESCE(SUM(pages),0)   AS pages_read,

                          COALESCE(SUM(points),0)  AS points_earned,

                          COUNT(*)                 AS sessions,

                          MAX(finished)            AS finished,

                          MAX(CASE WHEN finished=1 THEN session_date END) AS finished_date,

                          MIN(session_date)         AS first_session,

                          MAX(session_date)         AS last_session,

                          GROUP_CONCAT(DISTINCT season) AS seasons

                   FROM sessions

                   WHERE reader=? AND book_key != 'bingo-bonus'

                   GROUP BY book_key, book_title

                   ORDER BY MAX(session_date) DESC""",
                (reader,),
            ).fetchall()
        books_out = []
        for row in rows:
            bk = book_idx.get(row["book_key"])
            lexile = bk.get("lexile") if bk else None
            fmt = (bk.get("format") if bk else None) or "chapter_book"
            cls = (bk.get("classification") if bk else None) or "standard"
            il = (bk.get("interest_level") if bk else None) or ""
            ppp_result = scoring.compute_points(bk or {}, reader, 1) if bk else None
            tier_label = scoring.TIER_LABELS.get(ppp_result["tier"], "") if ppp_result else ""
            ppp = ppp_result["ppp"] if ppp_result else 0.0
            books_out.append(
                {
                    "key": row["book_key"],
                    "title": row["book_title"],
                    "lexile": lexile,
                    "format": fmt,
                    "format_label": _FORMAT_LABELS.get(fmt, fmt.replace("_", " ").title()),
                    "classification": cls,
                    "classification_label": _CLASS_LABELS.get(cls, cls),
                    "interest_level": il,
                    "tier_label": tier_label,
                    "pts_per_page": ppp,
                    "pages_read": int(row["pages_read"]),
                    "points_earned": float(row["points_earned"]),
                    "sessions": int(row["sessions"]),
                    "finished": bool(row["finished"]),
                    "finished_date": row["finished_date"],
                    "first_session": row["first_session"],
                    "last_session": row["last_session"],
                    # Every season this book was read in. A book straddling a
                    # rollover legitimately belongs to both, so it is a list
                    # rather than a single attribution.
                    "seasons": sorted((row["seasons"] or "").split(",")) if row["seasons"] else [],
                }
            )
        players_out.append(
            {
                "key": p_cfg["key"],
                "name": p_cfg["name"],
                "monogram": p_cfg["monogram"],
                "age": p_cfg["age"],
                "grade": p_cfg["grade"],
                "totals": {
                    "books_total": int(tot["books_total"]),
                    "books_finished": int(tot["books_finished"]),
                    "pages": int(tot["pages"]),
                    "points": float(tot["points"]),
                    "sessions": int(tot["sessions"]),
                },
                "by_season": season_totals,
                "books": books_out,
            }
        )
    all_seasons = sorted(
        {s_ for p in players_out for s_ in (x["season"] for x in p["by_season"]) if s_}
    )
    return {
        "today": {
            "iso": today.isoformat(),
            "label": _fmt_today_label(today),
        },
        # Every season the library has data for, oldest first. The current one
        # comes from config and may not be present yet if nothing is logged.
        "seasons": all_seasons,
        "current_season": db.CURRENT_SEASON,
        "players": players_out,
    }


@app.get("/board", include_in_schema=False)
async def board_redirect():

    return RedirectResponse(url="/board/", status_code=307)


@app.get("/board/", include_in_schema=False)
async def board_desktop():

    return FileResponse(BOARD_DIR / "index.html", media_type="text/html")


@app.get("/board/ipad", include_in_schema=False)
async def board_ipad():

    return FileResponse(BOARD_DIR / "ipad.html", media_type="text/html")


@app.get("/board/board.js", include_in_schema=False)
async def board_js():

    return FileResponse(
        BOARD_DIR / "board.js",
        media_type="application/javascript",
        headers={"Cache-Control": "public, max-age=60"},
    )


@app.get("/library", include_in_schema=False)
@app.get("/library/", include_in_schema=False)
async def library_redirect():
    return RedirectResponse(url="/board/library", status_code=301)


@app.get("/board/library", include_in_schema=False)
async def board_library():
    return FileResponse(BOARD_DIR / "library.html", media_type="text/html")


@app.get("/board.json")
async def board_json():

    payload = _build_board_payload()
    return JSONResponse(payload, headers={"Cache-Control": "no-store, must-revalidate"})


@app.get("/library.json")
async def library_json():

    payload = _build_library_payload()
    return JSONResponse(payload, headers={"Cache-Control": "no-store, must-revalidate"})


# ===========================================================================

# /read  — log a session   (unchanged from live app)

# ===========================================================================

# ===========================================================================
# Web logging API — lets you log reading from the browser (the /log page),
# so Mattermost is optional. Reuses the same scoring/db helpers the slash
# commands use. Optional LOG_PIN gates writes for internet-exposed deploys.
# ===========================================================================
LOG_PIN = os.environ.get("LOG_PIN", "")

_WEB_FORMATS = [
    {"value": "chapter_book", "label": "Chapter book", "needs_lexile": True},
    {"value": "early_chapter_book", "label": "Early chapter book", "needs_lexile": False},
    {"value": "graphic_novel", "label": "Graphic novel", "needs_lexile": False},
    {"value": "easy_reader", "label": "Easy reader", "needs_lexile": False},
    {"value": "picture_book", "label": "Picture book", "needs_lexile": False},
    {"value": "nonfiction", "label": "Nonfiction", "needs_lexile": True},
    {"value": "dense_middle_grade", "label": "Dense middle-grade", "needs_lexile": True},
    {"value": "dense_classic", "label": "Dense classic", "needs_lexile": True},
]
_VALID_FORMATS = {f["value"] for f in _WEB_FORMATS}


def _plain(s: str) -> str:
    """Strip Markdown emphasis so a slash-style message reads cleanly as text."""
    return re.sub(r"\*\*|\*|`|_", "", s or "").strip()


def _log_pin_ok(request: Request, body: dict) -> bool:
    if not LOG_PIN:
        return True
    supplied = (
        request.headers.get("X-Log-Pin")
        or (body.get("pin") if isinstance(body, dict) else "")
        or ""
    )
    return hmac.compare_digest(str(supplied), LOG_PIN)


def _book_by_key(key: str):
    for b in _all_books():
        if b.get("key") == key:
            return b
    return None


def resolve_book_for_log(book_raw: str, fmt_hint, inline_lexile):
    """Non-interactive book resolution for the web form.

    Returns (book, None) if resolved, or (None, needs_dict) when a new book
    needs a format (and Lexile) from the user before it can be added.
    """
    book, _ = find_book(book_raw)
    if book is not None:
        return book, None
    title = book_raw.strip()
    key = re.sub(r"\s+", "-", normalize(book_raw))[:40]
    if fmt_hint not in _VALID_FORMATS:
        return None, {
            "reason": "new_book",
            "title": title,
            "message": f"“{title}” isn’t in the catalog yet — pick a format to add it.",
        }
    needs_lex = next((f["needs_lexile"] for f in _WEB_FORMATS if f["value"] == fmt_hint), False)
    if needs_lex and inline_lexile is None:
        return None, {
            "reason": "need_lexile",
            "title": title,
            "format": fmt_hint,
            "message": f"“{title}” needs a Lexile (look it up at hub.lexile.com, or estimate).",
        }
    lex = inline_lexile if needs_lex else None
    db.add_custom_book(key, title, lex, fmt_hint, "standard", [normalize(title)])
    return {
        "key": key,
        "title": title,
        "lexile": lex or 0,
        "format": fmt_hint,
        "classification": "standard",
    }, None


def perform_log(
    reader, book, pages, minutes, finished, audiobook, session_date_local, today_local
) -> dict:
    """Shared logging core: score, persist, run milestone/family/bingo side
    effects + calendar sync, and return a structured result. Used by the web
    API; mirrors what the /read slash handler does."""
    ug_warning = None
    _rcfg = get_reader(reader)
    if _rcfg and _rcfg.get("warn_upper_grade") and book.get("interest_level") == "UG":
        ug_warning = (
            f"{book['title']} is tagged for upper grades (9+). "
            "Make sure a parent has previewed the content."
        )
    result = scoring.compute_points(book, reader, pages, audiobook=audiobook)
    ppp, points = result["ppp"], result["points"]
    prev_combined = sum(db.get_total_stats(k)["pts"] for k in READER_KEYS)
    prev_total = db.get_total_stats(reader)["pts"]
    db.log_session(
        reader,
        book["key"],
        book["title"],
        pages,
        minutes,
        ppp,
        points,
        finished=finished,
        session_date=session_date_local.isoformat(),
        audiobook=audiobook,
    )
    daily = db.get_daily_stats(reader, session_date_local.isoformat())
    weekly = db.get_weekly_stats(reader, today=session_date_local)
    total = db.get_total_stats(reader)
    events = []
    for msg in check_milestones(reader, prev_total, total["pts"]):
        gcal.post_milestone(reader, msg, total["pts"], session_date_local)
        events.append(_plain(msg))
    new_combined = sum(db.get_total_stats(k)["pts"] for k in READER_KEYS)
    for pct in check_family_goal(prev_combined, new_combined):
        events.append(f"Family goal {pct}% reached: {fmt_pts(new_combined)} / {FAMILY_GOAL} pts!")
        gcal.post_family_goal(pct, new_combined, FAMILY_GOAL, session_date_local)
    for bl in (
        _process_bingo(
            reader,
            pages,
            minutes,
            book,
            finished,
            book["key"],
            session_date_local.isoformat(),
            audiobook=audiobook,
        )
        or []
    ):
        line = _plain(bl)
        if line:
            events.append(line)
    _post_realtime_summaries(reader, today_local)
    backdated = session_date_local != today_local
    if backdated:
        _post_realtime_summaries(reader, session_date_local)
    return {
        "reader": reader,
        "book_title": book["title"],
        "pages": pages,
        "minutes": minutes,
        "finished": finished,
        "audiobook": audiobook,
        "ppp": ppp,
        "points": points,
        "tier": result.get("tier"),
        "tier_label": scoring.TIER_LABELS.get(result.get("tier"), result.get("tier")),
        "lexile": result.get("lexile"),
        "format": result.get("format"),
        "daily_pages": daily["pages"],
        "week_pts": weekly["pts"],
        "total_pts": total["pts"],
        "ug_warning": ug_warning,
        "events": events,
        "backdated": backdated,
        "session_date": session_date_local.isoformat(),
    }


def perform_position_log(
    reader, book, page, minutes, finished, audiobook, session_date_local, today_local, label,
    minutes_mode="max",
) -> dict:
    """Position mode: move the day's automatic row for this book to `page`.

    See db.upsert_position_row for the arithmetic (and `minutes_mode`: 'max' for
    the scrobbler's absolute minutes, 'add' for a person's typed minutes).
    Side effects (milestones, family goal, bingo, calendar) run only when the
    row gained pages or the book flipped to finished, so a repeated or stale
    post never re-awards.
    """
    day = session_date_local.isoformat()
    prev_combined = sum(db.get_total_stats(k)["pts"] for k in READER_KEYS)
    prev_total = db.get_total_stats(reader)["pts"]

    def _score(row_pages):
        r = scoring.compute_points(book, reader, row_pages, audiobook=audiobook)
        return r["ppp"], r["points"]

    w = db.upsert_position_row(
        reader, book["key"], book["title"], page, minutes, day, finished, audiobook, _score,
        label, max_added=MAX_PAGES, minutes_mode=minutes_mode,
    )
    res = {
        "reader": reader,
        "book_title": book["title"],
        "logged": w["changed"],
        "pages_added": w["pages_added"],
        "row_pages": w["row_pages"],
        "page": page,
        "other_pages": w["other_pages"],
        "logged_pages": w["other_pages"] + w["row_pages"],
        "minutes_posted": minutes,
        "finished_flipped": w["finished_flipped"],
        "session_id": w["session_id"],
        "pages": w["row_pages"],
        "minutes": w["minutes"],
        "finished": w["finished"],
        "audiobook": w["audiobook"],
        "session_date": day,
        "events": [],
    }
    if not w["changed"]:
        return res
    if w["pages_added"] <= 0 and not w["finished_flipped"]:
        return res  # minutes-only update: nothing to award or announce
    events = res["events"]
    total = db.get_total_stats(reader)
    for msg in check_milestones(reader, prev_total, total["pts"]):
        gcal.post_milestone(reader, msg, total["pts"], session_date_local)
        events.append(_plain(msg))
    new_combined = sum(db.get_total_stats(k)["pts"] for k in READER_KEYS)
    for pct in check_family_goal(prev_combined, new_combined):
        events.append(f"Family goal {pct}% reached: {fmt_pts(new_combined)} / {FAMILY_GOAL} pts!")
        gcal.post_family_goal(pct, new_combined, FAMILY_GOAL, session_date_local)
    # A position row's "sitting" is that book's whole day. bingo_check is
    # idempotent (an already-checked square returns False and awards nothing).
    for bl in (
        _process_bingo(
            reader, w["row_pages"], w["minutes"], book, w["finished"], book["key"], day,
            audiobook=w["audiobook"],
        )
        or []
    ):
        line = _plain(bl)
        if line:
            events.append(line)
    _post_realtime_summaries(reader, today_local)
    backdated = session_date_local != today_local
    if backdated:
        _post_realtime_summaries(reader, session_date_local)
    daily = db.get_daily_stats(reader, day)
    weekly = db.get_weekly_stats(reader, today=session_date_local)
    res.update(
        ppp=w["ppp"],
        points=w["points"],
        points_added=round(w["points"] - w["old_points"], 2),
        daily_pages=daily["pages"],
        week_pts=weekly["pts"],
        total_pts=total["pts"],
        backdated=backdated,
    )
    return res


def _plural(n, word="page"):
    return f"{n} {word}" + ("" if n == 1 else "s")


def _position_message(res: dict) -> str:
    """One plain-text sentence describing a position post that added no pages
    (or the pages it did add), shared by the slash reply and the web result."""
    title, page = res["book_title"], res["page"]
    known = res.get("known_pages")
    of_n = f" of {known}" if known else ""
    if res["pages_added"] > 0:
        return f"+{_plural(res['pages_added'])} (now on page {page}){of_n}"
    msg = f"Already logged {_plural(res['logged_pages'])} of {title}; page {page} adds nothing."
    if res.get("logged") and res.get("minutes_posted"):
        msg += f" Added {_plural(res['minutes_posted'], 'minute')}."
    return msg


def _position_json(
    reader, book, page, minutes, finished, audiobook, session_date_local, today_local, label, mode
):
    """Run a position post and shape the JSON reply. Used by the scrobbler path,
    the web form and the command bar."""
    try:
        res = perform_position_log(
            reader, book, page, minutes, finished, audiobook, session_date_local, today_local,
            label, minutes_mode=mode,
        )
    except ValueError:
        # One post would add more than MAX_PAGES pages (the manual-entry cap).
        return JSONResponse(
            {
                "ok": False,
                "error": f"That jump looks too large (max {MAX_PAGES} pages per post). Nothing logged.",
            },
            status_code=400,
        )
    if mode == "add":  # humans get a ready-made sentence; scrobbler replies are unchanged
        res["message"] = _position_message(res)
    return JSONResponse({"ok": True, **res})


def _position_log(request_body: dict):
    """Validate and run a position-mode post. Returns a JSONResponse.

    The scrobbler contract: `book_key` is required and `minutes` is the day's
    absolute total ('max'). The web form may instead send a typed `book` (same
    resolution and new-book `needs` flow as the pages path) and/or
    `minutes_mode: "add"` so typed minutes accumulate.
    """
    body = request_body

    def bad(msg):
        return JSONResponse({"ok": False, "error": msg}, status_code=400)

    def as_int(v):
        if isinstance(v, bool):
            return None
        try:
            return int(v)
        except (TypeError, ValueError):
            return None

    reader = resolve_reader(body.get("reader", "") or "")
    if not reader:
        return bad("Pick a reader.")
    book_key = (body.get("book_key") or "").strip() if isinstance(body.get("book_key"), str) else ""
    book_raw = (body.get("book") or "").strip() if isinstance(body.get("book"), str) else ""
    if not book_key and not book_raw:
        return bad("book_key is required for position logging.")
    page = as_int(body.get("page"))
    if page is None or page < 0:
        return bad("page must be an integer 0 or greater.")
    if page > MAX_POSITION_PAGE:
        return bad(f"page looks too large (max {MAX_POSITION_PAGE}).")
    minutes = as_int(body.get("minutes") if body.get("minutes") is not None else 0)
    if minutes is None or minutes < 0:
        return bad("minutes must be an integer 0 or greater.")
    mode = body.get("minutes_mode")
    if mode is None:
        mode = "max" if book_key else "add"
    if mode not in ("max", "add"):
        return bad("minutes_mode must be 'max' or 'add'.")
    book = None
    if book_key:
        book = _book_by_key(book_key)
        if book is None:
            return bad("That book is no longer available.")
    today_local = _today()
    date_hint = (str(body.get("date") or "")).strip() or None
    session_date_local = _parse_session_date(date_hint, today_local)
    if session_date_local is None:
        return bad("Couldn’t understand the date (or it’s in the future). Nothing logged.")
    if book is None:
        fmt_hint = (str(body.get("format") or "")).strip() or None
        lex = str(body.get("lexile") or "").strip()
        book, needs = resolve_book_for_log(book_raw, fmt_hint, int(lex) if lex.isdigit() else None)
        if needs:
            return JSONResponse({"ok": False, "needs": needs})
    if book.get("whole_book_pages"):
        return bad(_plain(WHOLE_BOOK_ERROR))
    label = (str(body.get("source") or "")).strip()[:40] or ("auto" if mode == "max" else "web")
    return _position_json(
        reader, book, page, minutes, _truthy(body.get("finished")),
        _truthy(body.get("audiobook")), session_date_local, today_local, label, mode,
    )


@app.get("/log", include_in_schema=False)
async def log_page():
    return FileResponse(BOARD_DIR / "log.html", media_type="text/html")


@app.get("/api/config", include_in_schema=False)
async def api_config():
    return JSONResponse(
        {
            "readers": PLAYERS_CONFIG,
            "formats": _WEB_FORMATS,
            "pin_required": bool(LOG_PIN),
            "max_pages": MAX_PAGES,
        },
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/books", include_in_schema=False)
async def api_books(q: str = "", limit: int = 8):
    q = (q or "").strip()
    if len(q) < 2:
        return JSONResponse([])
    idx = _build_index(_all_books())
    # Same tie-break as find_book: token_set_ratio gives short aliases ("truth")
    # a perfect score for longer queries, so rank ties by closeness to the whole
    # query. Score everything first; truncating before the tie-break could drop
    # the real title from a crowd of tied short aliases.
    nq = normalize(q)
    matches = process.extract(nq, list(idx.keys()), scorer=fuzz.token_set_ratio, limit=None)
    matches.sort(key=lambda m: (m[1], fuzz.ratio(nq, m[0])), reverse=True)
    matches = matches[: max(limit * 3, 12)]
    seen, out = set(), []
    for alias, score, _ in matches:
        b = idx[alias]
        if b["key"] in seen:
            continue
        seen.add(b["key"])
        out.append(
            {
                "key": b["key"],
                "title": b["title"],
                "lexile": b.get("lexile"),
                "format": b.get("format"),
                "classification": b.get("classification"),
                "whole_book_pages": b.get("whole_book_pages"),
            }
        )
        if len(out) >= limit:
            break
    return JSONResponse(out)


@app.post("/api/log", include_in_schema=False)
async def api_log(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Expected a JSON body."}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "Expected a JSON object."}, status_code=400)
    if not _log_pin_ok(request, body):
        return JSONResponse({"ok": False, "error": "Wrong or missing PIN."}, status_code=403)
    # ---- position mode: absolute book position from an automated client ----
    if "page" in body and not body.get("command"):
        return _position_log(body)
    # ---- command-bar path: same syntax as the /read slash command ----
    whole_book = None  # set when no page count was given and none is needed
    if body.get("command"):
        parsed = parse_read_command(body["command"])
        if parsed.get("missing_amount"):
            whole_book = find_whole_book(parsed["book_raw"])
        if "error" in parsed and whole_book is None:
            return JSONResponse({"ok": False, "error": _plain(parsed["error"])}, status_code=400)
        reader, pages, minutes = parsed["reader"], parsed["pages"], parsed["minutes"]
        position = parsed.get("position")
        book_raw, fmt_hint = parsed["book_raw"], parsed.get("format_hint")
        finished = parsed.get("finished", False)
        audiobook = parsed.get("audiobook", False)
        date_hint = parsed.get("date")
        # From the parser, which strips it out of the title. Re-scanning the raw
        # command here used to leave "lexile=750" embedded in the book title.
        inline_lexile = parsed.get("lexile")
        book_key = None
    # ---- structured-form path ----
    else:
        position = None
        reader = resolve_reader(body.get("reader", ""))
        if not reader:
            return JSONResponse({"ok": False, "error": "Pick a reader."}, status_code=400)
        if body.get("pages") in (None, ""):
            if body.get("book_key"):
                picked = _book_by_key(body["book_key"])
                whole_book = picked if picked and picked.get("whole_book_pages") else None
            else:
                whole_book = find_whole_book(str(body.get("book") or ""))
        try:
            pages = whole_book["whole_book_pages"] if whole_book else int(body.get("pages"))
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "Enter a page count."}, status_code=400)
        if pages <= 0:
            return JSONResponse(
                {"ok": False, "error": "Pages must be greater than 0."}, status_code=400
            )
        if pages > MAX_PAGES:
            return JSONResponse(
                {
                    "ok": False,
                    "error": f"Pages looks too large (max {MAX_PAGES}) — split into sessions.",
                },
                status_code=400,
            )
        try:
            minutes = int(body.get("minutes") or 0)
            if minutes < 0:
                return JSONResponse(
                    {"ok": False, "error": "Minutes must be 0 or greater."}, status_code=400
                )
        except (TypeError, ValueError):
            minutes = 0
        book_raw = (body.get("book") or "").strip()
        book_key = (body.get("book_key") or "").strip() or None
        fmt_hint = (body.get("format") or "").strip() or None
        inline_lexile = (
            int(body["lexile"]) if str(body.get("lexile") or "").strip().isdigit() else None
        )
        # bool("false") is True in Python, so a JSON string flag would mark a
        # book finished. Accept only real booleans and explicit truthy tokens.
        finished = _truthy(body.get("finished"))
        audiobook = _truthy(body.get("audiobook"))
        date_hint = (body.get("date") or "").strip() or None
        if not book_raw and not book_key:
            return JSONResponse({"ok": False, "error": "Pick or type a book."}, status_code=400)
    # ---- resolve the book ----
    if whole_book is not None:
        book, pages, finished = whole_book, whole_book["whole_book_pages"], True
    elif body.get("book_key"):
        book = _book_by_key(body["book_key"])
        if book is None:
            return JSONResponse(
                {"ok": False, "error": "That book is no longer available."}, status_code=400
            )
    else:
        book, needs = resolve_book_for_log(book_raw, fmt_hint, inline_lexile)
        if needs:
            return JSONResponse({"ok": False, "needs": needs})
    if whole_book is None and book.get("whole_book_pages"):
        return JSONResponse({"ok": False, "error": _plain(WHOLE_BOOK_ERROR)}, status_code=400)
    today_local = _today()
    session_date_local = _parse_session_date(date_hint, today_local)
    if session_date_local is None:
        return JSONResponse(
            {
                "ok": False,
                "error": f"Couldn’t understand the date (or it’s in the future). Nothing logged.",
            },
            status_code=400,
        )
    if position is not None:
        # "on page N" typed in the command bar: same day row as the scrobbler,
        # but typed minutes add up.
        return _position_json(
            reader, book, position, minutes, finished, audiobook, session_date_local,
            today_local, "web", "add",
        )
    res = perform_log(
        reader, book, pages, minutes, finished, audiobook, session_date_local, today_local
    )
    return JSONResponse({"ok": True, **res})


def _bingo_payload(reader: str) -> dict:
    """Everything the web board needs to draw and operate one reader's card.

    The slash command was the only place square *labels* were ever exposed, which
    left the honour-system squares uncheckable outside Mattermost. This is the
    same data, shaped for a browser.
    """
    card_num = db.get_bingo_card_num(reader)
    squares = bingo_mod.get_card_squares(reader, card_num)
    state = {r["square_id"]: r for r in db.bingo_get_state(reader)}
    awarded = db.bingo_get_lines_awarded(reader)
    bonus = bingo_mod.line_bonus(card_num)
    free_id = bingo_mod.get_free_square(reader, card_num)

    out = []
    for i, (sid, label, trigger) in enumerate(squares):
        s = state.get(sid) or {}
        out.append(
            {
                "index": i,
                "id": sid,
                "label": label,
                "checked": bool(s.get("checked")),
                "auto": bool(trigger),
                "free": sid == free_id,
                "method": s.get("method"),
                "reason": s.get("reason"),
                "checked_at": s.get("checked_at"),
            }
        )
    return {
        "reader": reader,
        "card_num": card_num,
        "size": bingo_mod.CARD_SIZE,
        "free_index": bingo_mod.FREE_INDEX,
        "lines": bingo_mod.BINGO_LINES,
        "lines_awarded": sorted(awarded),
        "lines_count": len(awarded),
        "line_bonus": bonus,
        "pts_bonus": len(awarded) * bonus,
        "squares": out,
    }


@app.get("/api/bingo", include_in_schema=False)
async def api_bingo_get(request: Request):
    reader = resolve_reader(request.query_params.get("reader", ""))
    if not reader:
        return JSONResponse({"ok": False, "error": "Pick a reader."}, status_code=400)
    return JSONResponse({"ok": True, **_bingo_payload(reader)})


@app.post("/api/bingo", include_in_schema=False)
async def api_bingo_post(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Expected a JSON body."}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "Expected a JSON object."}, status_code=400)
    if not _log_pin_ok(request, body):
        return JSONResponse({"ok": False, "error": "Wrong or missing PIN."}, status_code=403)

    reader = resolve_reader(body.get("reader", ""))
    if not reader:
        return JSONResponse({"ok": False, "error": "Pick a reader."}, status_code=400)

    square_id = (body.get("square_id") or "").strip()
    if not square_id:
        return JSONResponse({"ok": False, "error": "Pick a square."}, status_code=400)

    card_num = db.get_bingo_card_num(reader)
    # square_label() falls back to returning the ID it was given, so it cannot be
    # used to validate. square_index() returns None for an unknown square, which
    # is what stops a bad ID being written to the DB as a phantom checked square.
    if bingo_mod.square_index(reader, square_id, card_num=card_num) is None:
        return JSONResponse(
            {"ok": False, "error": "That square is not on this card."}, status_code=400
        )
    label = bingo_mod.square_label(reader, square_id, card_num=card_num)

    want_checked = _truthy(body.get("checked", True))
    events: list[str] = []

    if want_checked:
        changed = db.bingo_check(reader, square_id, "manual", "checked from the web")
        if changed:
            # Awarding runs on the card the square belongs to. Read the card number
            # back afterwards: completing the final line rolls the reader onto a new
            # card, which resets the grid the browser is holding.
            # Local date, not the container's UTC one: without it an evening
            # tap writes a future-dated bonus row that breaks the streak walk
            # and lands the points in tomorrow (or next week).
            _award_bingo_lines(reader, events, session_date=_today().isoformat(), card_num=card_num)
    else:
        changed = db.bingo_uncheck(reader, square_id)
        if changed:
            _revoke_broken_bingo_lines(reader, events, card_num=card_num)

    payload = _bingo_payload(reader)
    return JSONResponse(
        {
            "ok": True,
            "changed": changed,
            "square_id": square_id,
            "label": label,
            "checked": want_checked,
            "card_rolled": payload["card_num"] != card_num,
            "events": [_plain(e) for e in events],
            "total_pts": db.get_total_stats(reader)["pts"],
            **payload,
        }
    )


def _slash_position_reply(
    reader, book, position, minutes, finished, audiobook, session_date_local, today_local,
    ug_warning,
):
    """`/read ... on page N`: move the day's position row and word the reply."""
    try:
        res = perform_position_log(
            reader, book, position, minutes, finished, audiobook, session_date_local,
            today_local, "mattermost", minutes_mode="add",
        )
    except ValueError:
        return _ephemeral(
            f"That jump looks too large (max {MAX_PAGES} pages in one go). _Nothing was logged._"
        )
    res["known_pages"] = book.get("pages") or book.get("page_count")
    backdated = session_date_local != today_local
    day_label = _fmt_today_label(session_date_local) if backdated else "Today"
    head = (
        f"📖 **{reader.capitalize()} — {book['title']}**"
        + (" 🎧" if res["audiobook"] else "")
        + (" _(finished!)_" if res["finished"] else "")
        + (f" _(logged for {day_label})_" if backdated else "")
    )
    if not res["logged"]:
        return _ephemeral(_position_message(res))
    if res["pages_added"] <= 0 and not res["finished_flipped"]:
        return _ephemeral(f"{head}\n{_position_message(res)}")
    lines = [head, _position_message(res)]
    if res["pages_added"] > 0:
        lines[-1] += f" · {res['ppp']} pts/pg · **+{fmt_pts(res['points_added'])} pts**"
        if res["audiobook"]:
            full = scoring.compute_points(book, reader, res["row_pages"], audiobook=True)
            lines[-1] += f"  ·  🎧 _audiobook: ¼ points_ (was {full.get('full_ppp')} pts/pg)"
    lines.append(
        f"{day_label}: {res['daily_pages']} pages · "
        f"Week: {fmt_pts(res['week_pts'])} pts · Total: {fmt_pts(res['total_pts'])} pts"
    )
    if ug_warning:
        lines.append(ug_warning)
    lines.extend(res["events"])
    return _in_channel("\n".join(lines))


@app.post("/slash/read")
async def slash_read(request: Request):

    form = await request.form()
    if not _valid_slash_token(form, SLASH_TOKEN_READ):
        return _ephemeral("⛔ Unauthorized (invalid slash-command token).")
    text = (form.get("text") or "").strip()
    if not text:
        return _ephemeral(
            f'Usage: `/read [{"|".join(READER_KEYS)}] "book title" pages=N`  (pages you read)\n'
            f'or `/read [{"|".join(READER_KEYS)}] "book title" on page N`  (the page you\'re on)\n'
            "Add `finished` when you finish the book · `audiobook` for ¼ points · "
            "`date=yesterday` to backdate."
        )
    parsed = parse_read_command(text)
    whole_book = find_whole_book(parsed["book_raw"]) if parsed.get("missing_amount") else None
    if "error" in parsed and whole_book is None:
        return _ephemeral(parsed["error"])
    reader = parsed["reader"]
    pages = parsed["pages"]
    position = parsed.get("position")
    # How the user said how much they read, echoed back in the unknown-book prompts.
    amount = f"on page {position}" if position is not None else f"pages={pages}"
    minutes = parsed["minutes"]
    book_raw = parsed["book_raw"]
    fmt_hint = parsed.get("format_hint")
    finished = parsed.get("finished", False)
    date_hint = parsed.get("date")
    audiobook = parsed.get("audiobook", False)
    if whole_book is not None:
        book, pages, finished = whole_book, whole_book["whole_book_pages"], True
    else:
        book, _ = find_book(book_raw)
        if book is not None and book.get("whole_book_pages"):
            return _ephemeral(WHOLE_BOOK_ERROR)
    # From the parser, which strips it out of the title. Re-scanning the raw
    # text here used to leave "lexile=750" embedded in the book title and key.
    inline_lexile = parsed.get("lexile")
    if book is None:
        safe = book_raw.replace('"', "")
        title = book_raw.strip()
        key = re.sub(r"\s+", "-", normalize(book_raw))[:40]
        if fmt_hint is None and inline_lexile is None:
            return _ephemeral(
                f"📚 I don't recognise **{book_raw}** yet. What format is it?\n"
                f"Reply with one of:\n"
                f'• `/read {reader} "{safe}" {amount} format=chapter lexile=750`\n'
                f'• `/read {reader} "{safe}" {amount} format=early` _(easy chapter book)_\n'
                f'• `/read {reader} "{safe}" {amount} format=graphic`\n'
                f'• `/read {reader} "{safe}" {amount} format=easy`\n'
                f"_(Replace 750 with the actual Lexile — look it up at hub.lexile.com)_"
            )
        if fmt_hint is None and inline_lexile is not None:
            fmt_hint = "chapter_book"
        if fmt_hint == "chapter_book" and inline_lexile is None:
            return _ephemeral(
                f"📚 Adding **{title}** as a chapter book — what's the Lexile?\n"
                f'`/read {reader} "{safe}" {amount} format=chapter lexile=750`\n'
                f"_(Replace 750 with the real score, or 800 as a default)_"
            )
        if fmt_hint in (
            "chapter_book",
            "early_chapter_book",
            "dense_middle_grade",
            "dense_classic",
            "nonfiction",
        ):
            db.add_custom_book(key, title, inline_lexile, fmt_hint, "standard", [normalize(title)])
            book = {
                "key": key,
                "title": title,
                "lexile": inline_lexile or 0,
                "format": fmt_hint,
                "classification": "standard",
            }
        else:
            db.add_custom_book(key, title, None, fmt_hint, "standard", [normalize(title)])
            book = {
                "key": key,
                "title": title,
                "lexile": 0,
                "format": fmt_hint,
                "classification": "standard",
            }
    ug_warning = None
    _rcfg = get_reader(reader)
    if _rcfg and _rcfg.get("warn_upper_grade") and book.get("interest_level") == "UG":
        ug_warning = (
            f"📚 **{book['title']}** is tagged for upper grades (9+). "
            f"Make sure a parent has previewed the content."
        )
    today_local = _today()
    session_date_local = _parse_session_date(date_hint, today_local)
    if session_date_local is None:
        return _ephemeral(
            f"📅 Couldn't understand `date={date_hint}` (or it's in the future).\n"
            "Use `date=2026-06-07`, `date=yesterday`, or a day name like `date=saturday`.\n"
            "_Nothing was logged._"
        )
    is_backdated = session_date_local != today_local
    if position is not None:
        return _slash_position_reply(
            reader, book, position, minutes, finished, audiobook, session_date_local,
            today_local, ug_warning,
        )
    result = scoring.compute_points(book, reader, pages, audiobook=audiobook)
    ppp = result["ppp"]
    points = result["points"]
    prev_combined = sum(db.get_total_stats(k)["pts"] for k in READER_KEYS)
    prev_total = db.get_total_stats(reader)["pts"]
    db.log_session(
        reader,
        book["key"],
        book["title"],
        pages,
        minutes,
        ppp,
        points,
        finished=finished,
        session_date=session_date_local.isoformat(),
        audiobook=audiobook,
    )
    daily = db.get_daily_stats(reader, session_date_local.isoformat())
    weekly = db.get_weekly_stats(reader, today=session_date_local)
    total = db.get_total_stats(reader)
    fmt = result["format"]
    if fmt in scoring.SPECIAL_OVERRIDES:
        score_line = (
            f"{pages} pages × {ppp} pts/pg "
            f"({fmt.replace('_', ' ')}) = **{fmt_pts(points)} pts**"
        )
    elif result.get("tier") == "override":
        score_line = f"{pages} pages × {ppp} pts/pg (override) = **{fmt_pts(points)} pts**"
    else:
        tier_label = scoring.TIER_LABELS.get(result["tier"], result["tier"])
        bonus_str = f" +{result['bonus']} classic bonus" if result.get("bonus") else ""
        density = result.get("density", 1.0)
        density_str = f" ×{density} density" if density != 1.0 else ""
        score_line = (
            f"{pages} pages × {ppp} pts/pg "
            f"({result['lexile']}L, {tier_label}{bonus_str}{density_str}) "
            f"= **{fmt_pts(points)} pts**"
        )
    if whole_book is not None:
        score_line = f"Whole book, worth {score_line}"
    if audiobook:
        full = result.get("full_ppp")
        score_line += f"  ·  🎧 _audiobook: ¼ points_ (was {full} pts/pg)"
    day_label = _fmt_today_label(session_date_local) if is_backdated else "Today"
    lines = [
        f"📖 **{reader.capitalize()} — {book['title']}**"
        + (" 🎧" if audiobook else "")
        + (" _(finished!)_" if finished else "")
        + (f" _(logged for {day_label})_" if is_backdated else ""),
        score_line,
        (
            f"{day_label}: {daily['pages']} pages · "
            f"Week: {fmt_pts(weekly['pts'])} pts · "
            f"Total: {fmt_pts(total['pts'])} pts"
        ),
    ]
    if ug_warning:
        lines.append(ug_warning)
    milestone_msgs = check_milestones(reader, prev_total, total["pts"])
    lines.extend(milestone_msgs)
    for msg in milestone_msgs:
        gcal.post_milestone(reader, msg, total["pts"], session_date_local)
    new_combined = sum(db.get_total_stats(k)["pts"] for k in READER_KEYS)
    for pct in check_family_goal(prev_combined, new_combined):
        fam_msg = f"🏆 **Family goal {pct}% reached: {fmt_pts(new_combined)} / {FAMILY_GOAL} pts!**"
        lines.append(fam_msg)
        gcal.post_family_goal(pct, new_combined, FAMILY_GOAL, session_date_local)
    bingo_lines = _process_bingo(
        reader,
        pages,
        minutes,
        book,
        finished,
        book["key"],
        session_date_local.isoformat(),
        audiobook=audiobook,
    )
    if bingo_lines:
        lines.append("")
        lines.extend(bingo_lines)
    _post_realtime_summaries(reader, today_local)
    # For backdated sessions, also update the session day's gcal event
    if is_backdated:
        _post_realtime_summaries(reader, session_date_local)
    return _in_channel("\n".join(lines))


# ===========================================================================

# /reading  — totals dashboard   (unchanged from live app)

# ===========================================================================


@app.post("/slash/reading")
async def slash_reading(request: Request):

    form = await request.form()
    if not _valid_slash_token(form, SLASH_TOKEN_READING):
        return _ephemeral("⛔ Unauthorized (invalid slash-command token).")
    text = (form.get("text") or "").strip().lower()
    if text == "export":
        csv = db.get_all_sessions_csv()
        return _ephemeral(f"```\n{csv}\n```")
    _rk = resolve_reader(text)
    if _rk:
        readers = [_rk]
    else:
        readers = list(READER_KEYS)
    today_local = _today()
    lines = []
    for reader in readers:
        daily = db.get_daily_stats(reader, today_local.isoformat())
        weekly = db.get_weekly_stats(reader, today=today_local)
        total = db.get_total_stats(reader)
        recent = db.get_recent_sessions(reader, limit=3)
        books_finished = _books_finished_count(reader)
        name = reader.capitalize()
        next_ms = next(((t, msg) for t, msg in MILESTONE_THRESHOLDS if total["pts"] < t), None)
        ms_str = f" · next milestone: {next_ms[0]} pts" if next_ms else " · 🏆 all milestones hit!"
        awarded = db.bingo_get_lines_awarded(reader)
        bingo_str = f" · 🎯 {len(awarded)} bingo line(s)" if awarded else ""
        lines.append(f"**{name}**")
        lines.append(f"Today: {daily['pages']} pages · {fmt_pts(daily['pts'])} pts")
        lines.append(f"This week: {fmt_pts(weekly['pts'])} pts · {weekly['pages']} pages")
        lines.append(
            f"All-time: **{fmt_pts(total['pts'])} pts** · "
            f"**{books_finished} books finished** · "
            f"{total['pages']} pages · {total['days_read']} days read"
            f"{ms_str}{bingo_str}"
        )
        if recent:
            lines.append("Recent:")
            for s in recent:
                lines.append(
                    f"  • {s['book_title']} — {s['pages']}p → {fmt_pts(s['points'])} pts ({s['session_date']})"
                )
        lines.append("")
    combined = sum(db.get_total_stats(k)["pts"] for k in READER_KEYS)
    pct = min(int(combined / FAMILY_GOAL * 100), 100)
    bar_filled = pct // 10
    bar = "█" * bar_filled + "░" * (10 - bar_filled)
    lines.append(f"Family goal: {bar} {pct}%  ({fmt_pts(combined)} / {FAMILY_GOAL} pts)")
    return _ephemeral("\n".join(lines).rstrip())


# ===========================================================================

# /book  — look up a title's pts/pg, or set its Lexile   (unchanged)

# ===========================================================================


@app.post("/slash/book")
async def slash_book(request: Request):

    form = await request.form()
    if not _valid_slash_token(form, SLASH_TOKEN_BOOK):
        return _ephemeral("⛔ Unauthorized (invalid slash-command token).")
    raw = (form.get("text") or "").strip()
    if not raw:
        return _ephemeral(
            "Usage:\n"
            '• `/book "title"` — look up pts/pg\n'
            '• `/book "title" lexile=750` — set/update the Lexile for an unknown or custom book'
        )
    lex_m = re.search(r"\blexile\s*=\s*(\d+)", raw, re.I)
    set_lexile = int(lex_m.group(1)) if lex_m else None
    query = re.sub(r"\blexile\s*=\s*\d+", "", raw, flags=re.I).strip().strip('"').strip("'").strip()
    if not query:
        return _ephemeral('Usage: `/book "title"` or `/book "title" lexile=750`')
    book, score = find_book(query)
    if set_lexile is not None:
        if book is not None and score < 90:
            book = None
        if book is not None:
            updated = db.update_custom_book_lexile(book["key"], set_lexile)
            if updated:
                book["lexile"] = set_lexile
                ppp = " · ".join(
                    f"{get_reader(k)['name']}: **{scoring.compute_points(book, k, 1)['ppp']} pts/pg**"
                    for k in READER_KEYS
                )
                return _ephemeral(f"✅ Updated **{book['title']}** → Lexile {set_lexile}L\n" + ppp)
            else:
                lex = book.get("lexile") or "N/A"
                return _ephemeral(
                    f"📚 **{book['title']}** is a built-in book (currently {lex}L) — "
                    f"its Lexile can't be changed here."
                )
        else:
            title = query.strip('"').strip("'")
            key = re.sub(r"\s+", "-", normalize(title))[:40]
            db.add_custom_book(
                key, title, set_lexile, "chapter_book", "standard", [normalize(title)]
            )
            book = {
                "key": key,
                "title": title,
                "lexile": set_lexile,
                "format": "chapter_book",
                "classification": "standard",
            }
            ppp = " · ".join(
                f"{get_reader(k)['name']}: **{scoring.compute_points(book, k, 1)['ppp']} pts/pg**"
                for k in READER_KEYS
            )
            return _ephemeral(
                f"✅ Added **{title}** as a chapter book at {set_lexile}L\n" + ppp + "\n"
                f'Log sessions with `/read [name] "{title}" pages=N` or `... on page N`'
            )
    if book is None:
        return _ephemeral(
            f"❓ Couldn't find **{query}**.\n"
            "• Log a session with `format=chapter lexile=750` to add it\n"
            f'• Or: `/book "{query}" lexile=750`'
        )
    per_reader = [(get_reader(k), scoring.compute_points(book, k, 1)) for k in READER_KEYS]
    fmt = book.get("format", "chapter_book").replace("_", " ")
    cls = book.get("classification", "standard").replace("_", " ")
    lex = f"{book['lexile']}L" if book.get("lexile") else "N/A"
    il = book.get("interest_level", "")
    il_str = f" · AR: {il}" if il else ""
    dens = scoring.get_density(book)
    d_str = f" · density ×{dens}" if dens != 1.0 else ""
    reader_lines = [
        f"{rc['name']}: **{cp['ppp']} pts/pg** ({scoring.TIER_LABELS.get(cp['tier'], cp['tier'])})"
        for rc, cp in per_reader
    ]
    lines = [
        f"📚 **{book['title']}**",
        f"Format: {fmt} · Lexile: {lex} · {cls}{il_str}{d_str}",
        *reader_lines,
    ]
    whole = book.get("whole_book_pages")
    if whole:
        totals = " · ".join(
            f"{rc['name']}: **{fmt_pts(scoring.compute_points(book, rc['key'], whole)['points'])} pts**"
            for rc, _ in per_reader
        )
        lines.append(f"Logged as a whole book ({whole} pages' worth), no page count needed: {totals}")
    if score < 90:
        lines.append(f'_(matched "{query}" with {score}% confidence)_')
    if not book.get("lexile"):
        lines.append(f"_(Lexile unknown — set it with `/book \"{book['title']}\" lexile=750`)_")
    if book.get("interest_level") == "UG":
        _warn = [rc["name"] for rc, _ in per_reader if rc.get("warn_upper_grade")]
        if _warn:
            lines.append(
                f"⚠️ _Upper grades (9+) — parent preview recommended for {' & '.join(_warn)}_"
            )
    return _ephemeral("\n".join(lines))


# ===========================================================================

# /bingo  — check/uncheck/show/audit   (unchanged from live app)

# ===========================================================================


@app.post("/slash/bingo")
async def slash_bingo(request: Request):

    form = await request.form()
    if not _valid_slash_token(form, SLASH_TOKEN_BINGO):
        return _ephemeral("⛔ Unauthorized (invalid slash-command token).")
    text = (form.get("text") or "").strip()
    if not text:
        return _ephemeral(
            "Usage:\n"
            f"• `/bingo check {_eg_reader} pillow fort` — mark a square\n"
            f"• `/bingo uncheck {_eg_reader} pillow fort` — undo a check\n"
            f"• `/bingo show {_eg_reader}` — view current card\n"
            f"• `/bingo audit {_eg_reader}` — show method + timestamp per square"
        )
    parts = text.split(None, 2)
    sub = parts[0].lower() if parts else ""
    if sub in ("check", "uncheck", "show", "audit"):
        if len(parts) < 2:
            return _ephemeral(f"Usage: `/bingo {sub} [{'|'.join(READER_KEYS)}] [square]`")
        reader = resolve_reader(parts[1])
        if not reader:
            return _ephemeral(
                f"Unknown reader **{parts[1]}**. Use one of: {', '.join(READER_KEYS)}."
            )
        square_query = parts[2] if len(parts) > 2 else ""
    else:
        return _ephemeral("Unknown subcommand. Use: `check`, `uncheck`, `show`, or `audit`.")
    if sub == "show":
        card_num = db.get_bingo_card_num(reader)
        squares = bingo_mod.get_card_squares(reader, card_num)
        checked = db.bingo_get_checked(reader)
        awarded = db.bingo_get_lines_awarded(reader)
        bpts = len(awarded) * bingo_mod.line_bonus(card_num)
        rows = []
        for i in range(0, 25, 5):
            row = []
            for sid, label, _trigger in squares[i : i + 5]:
                mark = "✅" if sid in checked else "⬜"
                row.append(f"{mark} {label[:20]}")
            rows.append("  ".join(row))
        card_label = f" (Card {card_num})" if card_num > 1 else ""
        lines = [
            f"**{reader.capitalize()}'s Bingo Card{card_label}**",
            "```",
            *rows,
            "```",
            f"Lines completed: {len(awarded)}  ·  Bonus pts: {bpts}",
        ]
        return _ephemeral("\n".join(lines))
    if sub == "audit":
        card_num = db.get_bingo_card_num(reader)
        state = {r["square_id"]: r for r in db.bingo_get_state(reader)}
        squares = bingo_mod.get_card_squares(reader, card_num)
        card_label = f" (Card {card_num})" if card_num > 1 else ""
        lines = [f"**{reader.capitalize()} bingo audit{card_label}:**"]
        for sid, label, _trigger in squares:
            s = state.get(sid)
            if s and s.get("checked"):
                ts = (s.get("checked_at") or "")[:16].replace("T", " ")
                method = s.get("method", "?")
                reason = s.get("reason") or ""
                lines.append(
                    f"  ✅ **{label}** — {method} @ {ts}" + (f"  _{reason}_" if reason else "")
                )
            else:
                lines.append(f"  ⬜ {label}")
        awarded = db.bingo_get_lines_awarded(reader)
        lines.append(f"\nLines awarded: {', '.join(sorted(awarded)) or 'none'}")
        return _ephemeral("\n".join(lines))
    if not square_query:
        return _ephemeral(f"Which square? `/bingo {sub} {reader} <square name or ID>`")
    _card_num = db.get_bingo_card_num(reader)
    match = bingo_mod.find_square(reader, square_query, card_num=_card_num)
    if match is None:
        return _ephemeral(
            f"❓ Couldn't match **{square_query}** to a square on {reader.capitalize()}'s card.\n"
            f"Try `/bingo show {reader}` to see all squares."
        )
    square_id, label = match
    if sub == "uncheck":
        ok = db.bingo_uncheck(reader, square_id)
        if ok:
            msg = [f"↩️ Unchecked **{label}** for {reader.capitalize()}."]
            _revoke_broken_bingo_lines(reader, msg, card_num=_card_num)
            return _ephemeral("\n".join(msg))
        return _ephemeral(f"**{label}** wasn't checked — nothing to undo.")
    norm_q = square_query.lower().replace("_", " ").strip()
    if norm_q not in (square_id.lower().replace("_", " "), label.lower()):
        return _ephemeral(
            f"Did you mean **{label}** (`{square_id}`)?\n"
            f"If yes, run: `/bingo check {reader} {square_id.lower()}`"
        )
    ok = db.bingo_check(reader, square_id, "manual", "manual check")
    if not ok:
        return _ephemeral(f"**{label}** is already checked — nothing to do.")
    out_lines = [f"✅ Checked **{label}** for {reader.capitalize()}!"]
    _award_bingo_lines(
        reader,
        out_lines,
        session_date=_today().isoformat(),
        card_num=db.get_bingo_card_num(reader),
    )
    return _in_channel("\n".join(out_lines))
