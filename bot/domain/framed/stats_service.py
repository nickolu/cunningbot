"""Loads saved Framed results and renders them as text.

The slash commands, the daily recap, and the agent tool all read through here,
so the numbers and their wording are the same everywhere.
"""

import calendar
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from bot.domain.framed.puzzle import (
    FAIL, MAX_GUESSES, date_for_puzzle, format_score, get_tz, latest_complete_day,
    points_for, puzzle_for_date,
)
from bot.domain.framed.stats import (
    HeadToHead, LeaderboardRow, PlayerStats, Scope, Scores, daily_ranking,
    filter_period, leaderboard, player_stats,
)
from bot.domain.framed.sync_service import MAX_LLM_ATTEMPTS, pending_days

# The worker ticks every 10 minutes; well past that means it isn't running.
WORKER_STALE_AFTER = timedelta(hours=1)

PERIODS = ("week", "month", "year", "all")


@dataclass
class FramedData:
    config: Dict[str, Any]
    scores: Scores
    names: Dict[str, str]
    status: Dict[str, Any]
    latest_day: date                      # the last finished day
    as_of: date                           # the last finished day that's been read
    pending: List[date] = field(default_factory=list)
    unreadable: List[date] = field(default_factory=list)
    # How each result was read, for /framed day: date -> user id -> {"source", "fixed"}.
    # Not used by the stats themselves.
    details: Dict[date, Dict[str, Dict[str, Any]]] = field(default_factory=dict)

    @property
    def group_started(self) -> Optional[date]:
        """The first day anyone posted. Days before it count against nobody."""
        return min(self.scores) if self.scores else None

    def scope(self, start: Optional[date], end: Optional[date]) -> Scope:
        """The days a player is judged on for a period; see stats.Scope.

        A period keeps its own start, so joining midway through a year still
        counts the whole year. All time has no start, so each player is judged
        from their own first result.
        """
        if start is not None and self.group_started is not None:
            start = max(start, self.group_started)
        return start, min(end or self.as_of, self.as_of)

    def name(self, user_id: str) -> str:
        return self.names.get(user_id) or "Unknown player"


async def load(store: Any, guild_id: str, now: Optional[datetime] = None) -> Optional[FramedData]:
    now = now or datetime.now(timezone.utc)
    config = await store.get_config(guild_id)
    if not config:
        return None
    tz = get_tz(config.get("timezone"))
    synced = await store.get_synced(guild_id)
    raw = await store.get_days(guild_id, synced.keys())

    scores: Scores = {}
    details: Dict[date, Dict[str, Dict[str, Any]]] = {}
    for day_str, results in raw.items():
        try:
            day = date.fromisoformat(day_str)
        except ValueError:
            continue
        scores[day] = {uid: int(r.get("score", FAIL)) for uid, r in results.items()}
        details[day] = {uid: {"source": r.get("source")} for uid, r in results.items()}

    for key, override in (await store.get_overrides(guild_id)).items():
        day_str, _, uid = key.partition(":")
        try:
            day = date.fromisoformat(day_str)
        except ValueError:
            continue
        if override.get("score") is None:
            scores.get(day, {}).pop(uid, None)
            details.get(day, {}).pop(uid, None)
        else:
            scores.setdefault(day, {})[uid] = int(override["score"])
            details.setdefault(day, {})[uid] = {"source": "fix", "fixed": True}

    unreadable = sorted(
        date.fromisoformat(d) for d, meta in synced.items()
        if meta.get("llm_failed") and int(meta.get("attempts") or 0) >= MAX_LLM_ATTEMPTS
    )
    latest_day = latest_complete_day(now, tz)
    pending = pending_days(config, synced, now)
    # Streaks run back from the newest day that's been read, so an unread
    # yesterday doesn't zero everyone's current streak.
    as_of = latest_day
    while as_of in pending:
        as_of -= timedelta(days=1)
    return FramedData(
        config=config,
        scores={d: s for d, s in scores.items() if s},
        names=await store.get_players(guild_id),
        status=await store.get_status(guild_id),
        latest_day=latest_day,
        as_of=as_of,
        pending=pending,
        unreadable=unreadable,
        details=details,
    )


def resolve_period(
    period: str, latest_day: date, year: Optional[int] = None
) -> Tuple[Optional[date], Optional[date], str]:
    """(start, end, label). Month and year are the ones `latest_day` falls in."""
    if year is not None:
        return date(year, 1, 1), date(year, 12, 31), str(year)
    if period == "week":
        return latest_day - timedelta(days=6), latest_day, "Last 7 days"
    if period == "month":
        start = latest_day.replace(day=1)
        return start, latest_day, "%s %d" % (calendar.month_name[start.month], start.year)
    if period == "year":
        return date(latest_day.year, 1, 1), latest_day, str(latest_day.year)
    return None, None, "All time"


def parse_day(text: Optional[str], latest_day: date) -> Optional[date]:
    """'1650', '#1650', '2026-09-16', 'yesterday', or blank (the latest day)."""
    cleaned = (text or "").strip().lstrip("#").lower()
    if not cleaned or cleaned == "yesterday":
        return latest_day
    if cleaned.isdigit():
        return date_for_puzzle(int(cleaned))
    try:
        return date.fromisoformat(cleaned)
    except ValueError:
        return None


def find_players(names: Dict[str, str], query: str) -> List[str]:
    """User ids whose name matches: exact (case-insensitive) first, else substring."""
    q = (query or "").strip().lower().lstrip("@")
    if not q:
        return []
    exact = [uid for uid, n in names.items() if n.lower() == q]
    if exact:
        return exact
    return [uid for uid, n in names.items() if q in n.lower()]


# --- Text ---

def _day_label(day: date) -> str:
    return "Framed #%d · %s %d, %d" % (
        puzzle_for_date(day), day.strftime("%a %b"), day.day, day.year)


SOURCE_TAGS = {
    "share": "share",
    "number": "number",
    "word": "word",
    "shorthand": "miss",
    "llm": "AI-read",
}


def source_note(detail: Optional[Dict[str, Any]]) -> str:
    """Short note on how a result was read, e.g. ' · ✏️ fixed' or ' · AI-read'."""
    if not detail:
        return ""
    if detail.get("fixed"):
        return " · ✏️ fixed"
    tag = SOURCE_TAGS.get(detail.get("source") or "")
    return " · %s" % tag if tag else ""


def format_day(data: FramedData, day: date, annotate: bool = False) -> Tuple[str, str]:
    """(title, body) for one day's ranking.

    With `annotate`, each line says how the result was read (share, AI-read,
    ...) and marks fixed results with ✏️.
    """
    title = _day_label(day)
    day_scores = data.scores.get(day, {})
    if not day_scores:
        if day > data.latest_day:
            return title, "That day isn't over yet. Results are read after midnight."
        if day in data.pending:
            return title, "That day hasn't been read yet."
        return title, "Nobody posted a result."
    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    lines = []
    details = data.details.get(day, {})
    for entry in daily_ranking(day_scores):
        badge = medals.get(entry.rank, "") if entry.score != FAIL else "💀"
        lines.append("%s **%d.** %s — %s/6 · %d pt%s%s" % (
            badge, entry.rank, data.name(entry.user_id),
            format_score(entry.score), entry.points,
            "" if entry.points == 1 else "s",
            source_note(details.get(entry.user_id)) if annotate else "",
        ))
    return title, "\n".join(line.strip() for line in lines)


def format_leaderboard(
    rows: List[LeaderboardRow], data: FramedData, limit: int = 15
) -> str:
    if not rows:
        return "No results in this period."
    lines = []
    for row in rows[:limit]:
        lines.append(
            "**%d.** %s — **%d pts** · %d%% solved · %d of %d days · %.2f pts/day · %d win%s" % (
                row.rank, data.name(row.user_id), row.points,
                round(100 * row.solve_rate), row.played, row.days or row.played,
                row.points_per_day, row.wins, "" if row.wins == 1 else "s",
            )
        )
    if len(rows) > limit:
        lines.append("…and %d more" % (len(rows) - limit))
    return "\n".join(lines)


def leaderboard_for(
    data: FramedData, period: str, year: Optional[int] = None
) -> Tuple[str, List[LeaderboardRow]]:
    start, end, label = resolve_period(period, data.latest_day, year)
    rows = leaderboard(filter_period(data.scores, start, end), data.scope(start, end))
    return label, rows


def stats_for(data: FramedData, user_id: str, period: str = "all",
              year: Optional[int] = None) -> PlayerStats:
    start, end, _ = resolve_period(period, data.latest_day, year)
    return player_stats(
        filter_period(data.scores, start, end), user_id, data.as_of,
        data.scope(start, end),
    )


def format_player(data: FramedData, stats: PlayerStats) -> str:
    if not stats.played:
        return "No results yet."
    lifetime = {r.user_id: r for r in leaderboard(data.scores, data.scope(None, None))}
    _, year_rows = leaderboard_for(data, "year")
    year_rank = next((r.rank for r in year_rows if r.user_id == stats.user_id), None)
    avg = stats.average_guesses
    lines = [
        "**Solved:** %d%% of the %d days since %s" % (
            round(100 * stats.solve_rate), stats.days, stats.first_played),
        "**Posted:** %d days (%d%%) · **missed:** %d · **no post:** %d" % (
            stats.played, round(100 * stats.play_rate), stats.missed, stats.absent),
        "**Points:** %d · %.2f per day" % (stats.points, stats.points_per_day),
        "**Average guess when solved:** %s · **Perfect 1s:** %d" % (
            "%.2f" % avg if avg is not None else "—", stats.perfect),
        "**Daily wins:** %d · **last played:** %s" % (stats.wins, stats.last_played),
        "**Rank:** #%d all-time · %s this year" % (
            lifetime[stats.user_id].rank,
            "#%d" % year_rank if year_rank else "unranked"),
        "**Solve streak:** %d current · %d longest" % (
            stats.current_solve_streak, stats.longest_solve_streak),
        "**Play streak:** %d current · %d longest" % (
            stats.current_play_streak, stats.longest_play_streak),
        "",
        "```",
        distribution_chart(stats),
        "```",
    ]
    return "\n".join(lines)


def distribution_chart(stats: PlayerStats, width: int = 20) -> str:
    """Scores 1-6, posted misses, then days with no post (also misses)."""
    counts = [(format_score(s), stats.distribution.get(s, 0))
              for s in list(range(1, MAX_GUESSES + 1)) + [FAIL]]
    counts.append(("–", stats.absent))
    biggest = max(c for _, c in counts) or 1
    return "\n".join(
        "%s │%s %d" % (label, "█" * max(1 if count else 0, round(width * count / biggest)), count)
        for label, count in counts
    )


def format_head_to_head(data: FramedData, a: str, b: str, h2h: HeadToHead) -> str:
    if not h2h.days:
        return "%s and %s haven't played on the same day yet." % (data.name(a), data.name(b))
    return (
        "Over %d day%s both played:\n**%s** did better %d time%s\n**%s** did better %d time%s\n"
        "Tied %d time%s" % (
            h2h.days, "" if h2h.days == 1 else "s",
            data.name(a), h2h.a_better, "" if h2h.a_better == 1 else "s",
            data.name(b), h2h.b_better, "" if h2h.b_better == 1 else "s",
            h2h.tied, "" if h2h.tied == 1 else "s",
        )
    )


def sync_warning(data: FramedData, now: Optional[datetime] = None) -> Optional[str]:
    """A one-line heads-up when the numbers may be incomplete, else None."""
    now = now or datetime.now(timezone.utc)
    notes = []
    if data.pending:
        notes.append(
            "%d day%s not read yet (oldest %s)" % (
                len(data.pending), "" if len(data.pending) == 1 else "s",
                data.pending[0].isoformat())
        )
    worker_run = data.status.get("last_worker_run_at")
    try:
        stale = (
            worker_run is None
            or now - datetime.fromisoformat(worker_run) > WORKER_STALE_AFTER
        )
    except ValueError:
        stale = True
    if data.pending and stale:
        notes.append("the sync worker isn't running — try `/framed sync`")
    if data.unreadable:
        notes.append(
            "%d day%s had posts the bot couldn't read — see `/framed status`" % (
                len(data.unreadable), "" if len(data.unreadable) == 1 else "s")
        )
    return "⚠️ " + "; ".join(notes) if notes else None


def resolve_fix_target(
    invoker_id: str,
    is_admin: bool,
    player_id: Optional[str] = None,
    user_id_text: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """(user id to fix, None) or (None, why not) for a /framed fix request.

    Anyone may fix their own result (neither argument given, or naming
    themselves). Fixing another player, including by raw Discord id for
    someone who left the server, needs an administrator. Giving both a player
    and an id is ambiguous.
    """
    text = (user_id_text or "").strip()
    if player_id and text:
        return None, "Give either a player or a player_id, not both."
    if text:
        if not text.isdigit():
            return None, "player_id must be a Discord user ID (digits only)."
        target = text
    else:
        target = player_id or invoker_id
    if target != invoker_id and not is_admin:
        return None, "You can only fix your own result. Fixing someone else's needs an administrator."
    return target, None


def fix_announcement(
    fixer: str, player: str, own: bool, puzzle: int, value: Optional[int], undo: bool
) -> str:
    """The public line posted after a fix. Names only, so nobody is pinged."""
    who = "their" if own else "%s's" % player
    if undo:
        return "✏️ %s removed %s fix for Framed #%d" % (fixer, who, puzzle)
    if value is None:
        return "✏️ %s set %s result to no result (a miss) for Framed #%d" % (fixer, who, puzzle)
    return "✏️ %s set %s result to %s for Framed #%d" % (
        fixer, who, "X" if value == FAIL else str(value), puzzle)


def points_label(score: int) -> str:
    return "%s/6 (%d pts)" % (format_score(score), points_for(score))
