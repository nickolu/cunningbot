"""Tests for Framed result tracking: parsing, stats, sync, and catch-up."""

import copy
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, patch

import pytest

from bot.domain.framed import stats_service
from bot.domain.framed.interpreter import InterpretError, parse_reply
from bot.domain.framed.parser import (
    parse_message, parse_miss_shorthand, parse_share, parse_simple,
)
from bot.domain.framed.puzzle import (
    FAIL, date_for_puzzle, get_tz, latest_complete_day, points_for, puzzle_for_date,
)
from bot.domain.framed.stats import (
    daily_ranking, head_to_head, leaderboard, player_stats, scope_length, winners,
)
from bot.domain.framed.puzzle import date_range
from bot.domain.framed.sync_service import (
    MAX_LLM_ATTEMPTS, ChatMessage, pending_days, prepare_backfill, sync_guild,
)

PT = get_tz("America/Los_Angeles")
GUILD = "123"


def share(puzzle: int, squares: str) -> str:
    return (
        f"Framed #{puzzle}\n🎥 {squares}\n\nhttps://framed.wtf/\n"
        "Framed - The daily movie guessing game\nGuess the movie from 6 frames."
    )


# --- Puzzle numbers ---

def test_puzzle_numbers_match_framed_wtf():
    assert puzzle_for_date(date(2022, 3, 12)) == 1
    assert puzzle_for_date(date(2026, 9, 17)) == 1651
    assert date_for_puzzle(1650) == date(2026, 9, 16)


def test_points():
    assert [points_for(s) for s in (1, 2, 3, 4, 5, 6, FAIL)] == [6, 5, 4, 3, 2, 1, 0]


def test_latest_complete_day_uses_pacific_midnight():
    # 2026-09-17 06:30 UTC is 23:30 on the 16th in Pacific time.
    assert latest_complete_day(datetime(2026, 9, 17, 6, 30, tzinfo=timezone.utc), PT) == date(2026, 9, 15)
    # 08:00 UTC is 01:00 Pacific on the 17th, so the 16th is over.
    assert latest_complete_day(datetime(2026, 9, 17, 8, 0, tzinfo=timezone.utc), PT) == date(2026, 9, 16)


# --- Parsing ---

@pytest.mark.parametrize("squares, score", [
    ("🟥 🟩 ⬛ ⬛ ⬛ ⬛", 2),
    ("🟩 ⬛ ⬛ ⬛ ⬛ ⬛", 1),
    ("🟥 🟥 🟥 🟥 🟥 🟩", 6),
    ("🟥 🟥 🟥 🟥 🟥 🟥", FAIL),
])
def test_parse_share(squares, score):
    result = parse_share(share(1650, squares))
    assert result.score == score
    assert result.puzzle == 1650
    assert result.source == "share"


def test_share_with_variation_selectors_and_text_before():
    text = "ugh\nFramed #1650\n🎥 🟥 🟥 🟩 ⬛️ ⬛️ ⬛️"
    assert parse_share(text).score == 3


def test_side_games_are_not_the_daily_game():
    text = "Framed - One Frame Challenge #500\n🎥 🟩 ⬛ ⬛ ⬛ ⬛ ⬛"
    assert parse_share(text) is None


@pytest.mark.parametrize("text, score", [
    ("3", 3), (" 3/6 ", 3), ("5!", 5), ("X", FAIL), ("x/6", FAIL), ("0", FAIL),
    ("7", FAIL), ("three", 3), ("Nada", FAIL), ("six.", 6),
])
def test_parse_simple(text, score):
    assert parse_simple(text).score == score


@pytest.mark.parametrize("text", ["F", "f.", "Also F", "👎", "🙅\u200d♂️", "Nope!",
                                  "||never heard of it||", "🤷\u200d♂️"])
def test_parse_miss_shorthand(text):
    assert parse_miss_shorthand(text).score == FAIL


@pytest.mark.parametrize("text", ["fine", "never heard of that actor", "F for Kyle"])
def test_shorthand_needs_the_whole_message(text):
    assert parse_miss_shorthand(text) is None


@pytest.mark.parametrize("text, score", [
    ("6. pathetic.", 6), ("3 lol", 3), ("2 barely", 2),
    ("Nope. Couldn't come up with the name", FAIL), ("F, never heard of it", FAIL),
])
def test_score_followed_by_an_aside(text, score):
    assert (parse_simple(text) or parse_miss_shorthand(text)).score == score


@pytest.mark.parametrize("text", ["4 people played today", "3 of us missed", "5 that was rough for everyone"])
def test_a_sentence_about_numbers_is_not_a_score(text):
    assert parse_simple(text) is None


@pytest.mark.parametrize("text", ["8", "12", "got it in 3", "lol", "", "nada this time, brutal"])
def test_parse_simple_leaves_the_rest(text):
    assert parse_message(text) is None


def test_parse_reply_keeps_only_candidates_and_valid_scores():
    reply = 'sure {"results": [{"index": 1, "score": 4, "corrects": true}, ' \
            '{"index": 2, "score": "X"}, {"index": 0, "score": 2}, {"index": 3, "score": 9}]}'
    assert parse_reply(reply, [1, 2, 3]) == {1: (4, True), 2: (FAIL, False)}


def test_parse_reply_raises_on_garbage():
    with pytest.raises(InterpretError):
        parse_reply("There was an error: rate limited", [0])


@pytest.mark.parametrize("reply, expected", [
    # Fenced, and a bare X where the model forgot the quotes.
    ('```json\n{"results":[{"index":0,"score":1},{"index":1,"score":X}]}\n```',
     {0: (1, False), 1: (FAIL, False)}),
    # Prose either side, and braces inside a string.
    ('Here you go:\n{"results":[{"index":1,"score":3,"note":"said {maybe} 3"}]}\nhope that helps',
     {1: (3, False)}),
    # Two objects: the first one is the answer.
    ('{"results": []} {"results": [{"index": 1, "score": 2}]}', {}),
])
def test_parse_reply_survives_the_models_formatting(reply, expected):
    assert parse_reply(reply, [0, 1]) == expected


@pytest.mark.asyncio
async def test_interpret_day_retries_an_unreadable_reply():
    from bot.domain.framed.interpreter import DayMessage, interpret_day

    messages = [DayMessage(index=0, author="amy", time="09:00", text="hmm", parsed_score=None)]
    llm = AsyncMock(side_effect=["not json at all", '{"results":[{"index":0,"score":4}]}'])
    assert await interpret_day(date(2026, 9, 16), messages, llm) == {0: (4, False)}
    assert llm.await_count == 2

    llm = AsyncMock(return_value="still not json")
    with pytest.raises(InterpretError):
        await interpret_day(date(2026, 9, 16), messages, llm)
    assert llm.await_count == 2


# --- Stats ---

D1, D2, D3, D4 = date(2026, 9, 1), date(2026, 9, 2), date(2026, 9, 3), date(2026, 9, 4)


def test_daily_ranking_ties_and_misses():
    ranking = daily_ranking({"a": 3, "b": 2, "c": 3, "d": FAIL})
    assert [(e.rank, e.user_id, e.points, e.winner) for e in ranking] == [
        (1, "b", 5, True), (2, "a", 4, False), (2, "c", 4, False), (4, "d", 0, False),
    ]
    assert sorted(winners({"a": 2, "b": 2, "c": 5})) == ["a", "b"]
    assert winners({"a": FAIL, "b": FAIL}) == []


def test_leaderboard_ranks_by_points():
    scores = {D1: {"a": 1, "b": 2}, D2: {"a": FAIL, "b": 3}, D3: {"b": 6, "c": 1}}
    rows = leaderboard(scores)
    assert [(r.rank, r.user_id, r.points, r.played, r.wins) for r in rows] == [
        # a and c tie on points; c's 6 per game beats a's 3.
        (1, "b", 10, 3, 1), (2, "c", 6, 1, 1), (3, "a", 6, 2, 1),
    ]


def test_days_not_posted_count_as_misses():
    # Five days tracked; "a" posted on two of them, solving one.
    scores = {D1: {"a": 2}, D2: {"a": FAIL}}
    scope = (D1, D1 + timedelta(days=4))
    ps = player_stats(scores, "a", as_of=D1 + timedelta(days=4), scope=scope)
    assert ps.days == 5 and ps.played == 2 and ps.solved == 1
    assert ps.missed == 1 and ps.absent == 3
    assert ps.solve_rate == pytest.approx(1 / 5)      # not 1/2
    assert ps.play_rate == pytest.approx(2 / 5)
    assert ps.points_per_day == pytest.approx(5 / 5)  # a 2 is 5 points, over 5 days


def test_lifetime_scope_starts_at_a_players_first_result():
    # "old" has played since D1; "new" only showed up on D3.
    scores = {D1: {"old": 3}, D2: {"old": 3}, D3: {"old": 3, "new": 1}, D4: {"new": 1}}
    rows = {r.user_id: r for r in leaderboard(scores, scope=(None, D4))}
    assert rows["old"].days == 4          # D1..D4
    assert rows["new"].days == 2          # D3..D4, not punished for D1-D2
    assert rows["new"].solve_rate == 1.0

    # A period keeps its own start, so a mid-period joiner is judged on it all.
    period = {r.user_id: r for r in leaderboard(scores, scope=(D1, D4))}
    assert period["new"].days == 4 and period["new"].solve_rate == pytest.approx(0.5)


def test_scope_length():
    assert scope_length((D1, D4), None) == 4
    assert scope_length((None, D4), D3) == 2      # from their first result
    assert scope_length((None, D4), None) == 0    # never played
    assert scope_length((D4, D1), None) == 0      # end before start
    assert scope_length(None, D1) == 0


def test_streaks():
    scores = {
        D1: {"a": 2}, D2: {"a": FAIL}, D3: {"a": 4},
        D4: {"a": 1},
        D4 - timedelta(days=10): {"a": 3},
    }
    ps = player_stats(scores, "a", as_of=D4)
    assert ps.played == 5 and ps.solved == 4 and ps.points == 5 + 0 + 3 + 6 + 4
    assert ps.current_play_streak == 4 and ps.longest_play_streak == 4
    assert ps.current_solve_streak == 2 and ps.longest_solve_streak == 2
    assert ps.average_guesses == pytest.approx((2 + 4 + 1 + 3) / 4)
    assert ps.perfect == 1

    # Missing the latest day ends current streaks but not longest.
    later = player_stats(scores, "a", as_of=D4 + timedelta(days=1))
    assert later.current_play_streak == 0 and later.longest_play_streak == 4


def test_head_to_head():
    scores = {D1: {"a": 2, "b": 3}, D2: {"a": FAIL, "b": 6}, D3: {"a": 4, "b": 4}, D4: {"a": 1}}
    h = head_to_head(scores, "a", "b")
    assert (h.days, h.a_better, h.b_better, h.tied) == (3, 1, 1, 1)


# --- Sync ---

class FakeStore:
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        self.config = config
        self.days: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self.synced: Dict[str, Dict[str, Any]] = {}
        self.overrides: Dict[str, Dict[str, Any]] = {}
        self.players: Dict[str, str] = {}
        self.status: Dict[str, Any] = {}
        self.redis_client = SimpleNamespace(redis=None)

    async def get_config(self, guild_id):
        return copy.deepcopy(self.config)

    async def save_config(self, guild_id, config):
        self.config = copy.deepcopy(config)

    async def get_synced(self, guild_id):
        return copy.deepcopy(self.synced)

    async def save_day(self, guild_id, day, results, meta):
        self.days[day] = copy.deepcopy(results)
        self.synced[day] = copy.deepcopy(meta)

    async def unmark_days(self, guild_id, days):
        for d in days:
            self.synced.pop(d, None)

    async def get_days(self, guild_id, days):
        return {d: copy.deepcopy(self.days.get(d, {})) for d in days}

    async def get_overrides(self, guild_id):
        return copy.deepcopy(self.overrides)

    async def get_players(self, guild_id):
        return dict(self.players)

    async def set_players(self, guild_id, names):
        self.players.update(names)

    async def get_status(self, guild_id):
        return dict(self.status)

    async def update_status(self, guild_id, changes):
        self.status.update(changes)


def msg(day: date, hour: int, author: str, content: str, minute: int = 0, bot: bool = False) -> ChatMessage:
    local = datetime(day.year, day.month, day.day, hour, minute, tzinfo=PT)
    return ChatMessage(
        id=int(local.timestamp() * 1000) + hash(author) % 1000,
        author_id=f"id-{author}",
        author_name=author,
        created_at=local.astimezone(timezone.utc),
        content=content,
        is_bot=bot,
    )


class FakeHistory:
    def __init__(self, messages: List[ChatMessage]):
        self.messages = sorted(messages, key=lambda m: m.created_at)
        self.calls: List[tuple] = []

    def __call__(self, after, before):
        self.calls.append((after, before))

        async def gen():
            for m in self.messages:
                if after < m.created_at < before:
                    yield m
        return gen()


def now_after(day: date) -> datetime:
    """03:00 Pacific the morning after `day`."""
    nxt = day + timedelta(days=1)
    return datetime(nxt.year, nxt.month, nxt.day, 3, tzinfo=PT).astimezone(timezone.utc)


SEP15, SEP16 = date(2026, 9, 15), date(2026, 9, 16)


def config(first_day: date) -> Dict[str, Any]:
    return {"channel_id": "1", "timezone": "America/Los_Angeles", "recap": True,
            "first_day": first_day.isoformat()}


@pytest.mark.asyncio
async def test_sync_reads_a_day_with_every_kind_of_post():
    store = FakeStore(config(SEP16))
    history = FakeHistory([
        msg(SEP16, 8, "nick", share(1650, "🟥 🟩 ⬛ ⬛ ⬛ ⬛")),
        msg(SEP16, 9, "amy", "3"),
        msg(SEP16, 10, "amy", "wait no, 4"),               # LLM correction
        msg(SEP16, 11, "bob", "nada"),
        msg(SEP16, 12, "cat", share(1400, "🟩 ⬛ ⬛ ⬛ ⬛ ⬛")),  # archive puzzle
        msg(SEP16, 13, "dan", "got it on the last frame"),  # LLM
        msg(SEP16, 14, "CunningBot", "5", bot=True),
        msg(SEP15, 22, "eve", "2"),                         # a different day
    ])
    llm = AsyncMock(return_value='{"results": [{"index": 2, "score": 4, "corrects": true}, '
                                 '{"index": 4, "score": 6}]}')

    report = await sync_guild(store, GUILD, history, llm, now=now_after(SEP16))

    assert report.synced_days == [SEP16]
    day = store.days["2026-09-16"]
    assert {uid: r["score"] for uid, r in day.items()} == {
        "id-nick": 2, "id-amy": 4, "id-bob": FAIL, "id-dan": 6,
    }
    assert day["id-amy"]["source"] == "llm"
    assert store.synced["2026-09-16"]["llm_failed"] is False
    assert store.players["id-nick"] == "nick"
    prompt = llm.call_args[0][1]
    assert "[already read as 3]" in prompt and "Framed #1650" in prompt


@pytest.mark.asyncio
async def test_miss_shorthand_counts_but_never_overrides_a_real_score():
    store = FakeStore(config(SEP16))
    history = FakeHistory([
        msg(SEP16, 8, "nick", "2"),
        msg(SEP16, 9, "amy", "F"),          # amy's own miss
        msg(SEP16, 10, "nick", "F"),        # sympathy for amy: nick still has a 2
        msg(SEP16, 11, "bob", "👎"),
        msg(SEP16, 12, "cat", "3"),
        msg(SEP16, 13, "cat", "actually 4"),  # a real correction still wins
        msg(SEP16, 14, "dan", "5"),
        msg(SEP16, 15, "dan", "picked wrong on 2"),  # talk, not a new result
    ])
    llm = AsyncMock(return_value='{"results": [{"index": 5, "score": 4, "corrects": true}, '
                                 '{"index": 7, "score": 2}]}')
    await sync_guild(store, GUILD, history, llm, now=now_after(SEP16))
    assert {uid: r["score"] for uid, r in store.days["2026-09-16"].items()} == {
        "id-nick": 2, "id-amy": FAIL, "id-bob": FAIL, "id-cat": 4, "id-dan": 5,
    }


@pytest.mark.asyncio
async def test_sync_skips_llm_when_rules_read_everything():
    store = FakeStore(config(SEP16))
    history = FakeHistory([msg(SEP16, 8, "nick", "2"), msg(SEP16, 9, "amy", "F")])
    llm = AsyncMock()
    await sync_guild(store, GUILD, history, llm, now=now_after(SEP16))
    llm.assert_not_called()


@pytest.mark.asyncio
async def test_today_is_not_read_until_it_ends():
    store = FakeStore(config(SEP16))
    history = FakeHistory([msg(SEP16, 8, "nick", "2")])
    evening = datetime(2026, 9, 16, 22, tzinfo=PT).astimezone(timezone.utc)
    report = await sync_guild(store, GUILD, history, AsyncMock(), now=evening)
    assert report.synced_days == [] and history.calls == []


@pytest.mark.asyncio
async def test_missed_days_are_caught_up_in_one_read():
    start = date(2026, 9, 10)
    store = FakeStore(config(start))
    store.synced["2026-09-10"] = {"llm_failed": False}
    history = FakeHistory([
        msg(date(2026, 9, 12), 9, "nick", "1"),
        msg(date(2026, 9, 14), 9, "nick", "2"),
        msg(SEP16, 9, "nick", "3"),
    ])
    report = await sync_guild(store, GUILD, history, AsyncMock(), now=now_after(SEP16))

    assert report.synced_days == [date(2026, 9, d) for d in range(11, 17)]
    assert len(history.calls) == 1
    assert store.days["2026-09-11"] == {}
    assert store.days["2026-09-14"]["id-nick"]["score"] == 2
    assert pending_days(store.config, store.synced, now_after(SEP16)) == []


@pytest.mark.asyncio
async def test_max_days_leaves_the_rest_for_next_time():
    store = FakeStore(config(date(2026, 9, 1)))
    report = await sync_guild(store, GUILD, FakeHistory([]), AsyncMock(), now=now_after(SEP16), max_days=5)
    assert len(report.synced_days) == 5 and report.remaining_days == 11
    report = await sync_guild(store, GUILD, FakeHistory([]), AsyncMock(), now=now_after(SEP16), max_days=31)
    assert len(report.synced_days) == 11 and report.remaining_days == 0


@pytest.mark.asyncio
async def test_llm_failure_keeps_rule_results_and_retries():
    store = FakeStore(config(SEP16))
    history = FakeHistory([msg(SEP16, 8, "nick", "2"), msg(SEP16, 9, "amy", "so close, 5 lol")])
    failing = AsyncMock(side_effect=RuntimeError("timeout"))

    report = await sync_guild(store, GUILD, history, failing, now=now_after(SEP16))
    assert report.llm_failed_days == [SEP16]
    assert list(store.days["2026-09-16"]) == ["id-nick"]
    assert pending_days(store.config, store.synced, now_after(SEP16)) == [SEP16]

    working = AsyncMock(return_value='{"results": [{"index": 1, "score": 5}]}')
    report = await sync_guild(store, GUILD, history, working, now=now_after(SEP16))
    assert report.llm_failed_days == []
    assert store.days["2026-09-16"]["id-amy"]["score"] == 5


@pytest.mark.asyncio
async def test_llm_retries_stop_after_max_attempts():
    store = FakeStore(config(SEP16))
    history = FakeHistory([msg(SEP16, 9, "amy", "hmm")])
    failing = AsyncMock(side_effect=RuntimeError("down"))
    for _ in range(MAX_LLM_ATTEMPTS):
        await sync_guild(store, GUILD, history, failing, now=now_after(SEP16))
    assert pending_days(store.config, store.synced, now_after(SEP16)) == []
    data = await stats_service.load(store, GUILD, now=now_after(SEP16))
    assert data.unreadable == [SEP16]
    assert "couldn't read" in stats_service.sync_warning(data, now=now_after(SEP16))


@pytest.mark.asyncio
async def test_backfill_extends_tracking_and_rereads():
    store = FakeStore(config(SEP16))
    store.synced["2026-09-16"] = {"llm_failed": False}
    days = await prepare_backfill(store, GUILD, date(2026, 9, 14), SEP16)
    assert days == 3
    assert store.config["first_day"] == "2026-09-14"
    assert pending_days(store.config, store.synced, now_after(SEP16)) == [
        date(2026, 9, 14), SEP15, SEP16]


# --- Loading and warnings ---

@pytest.mark.asyncio
async def test_scope_skips_the_months_before_anyone_played():
    store = FakeStore(config(date(2026, 1, 1)))
    # Tracking starts Jan 1, but the group's first result is Sep 15.
    store.days["2026-09-15"] = {"id-a": {"score": 3}}
    store.synced = {d.isoformat(): {"llm_failed": False}
                    for d in date_range(date(2026, 1, 1), SEP16)}
    data = await stats_service.load(store, GUILD, now=now_after(SEP16))
    assert data.group_started == SEP15
    # The year's leaderboard counts from the first result, not from January.
    assert data.scope(date(2026, 1, 1), SEP16) == (SEP15, SEP16)
    _, rows = stats_service.leaderboard_for(data, "year")
    assert rows[0].days == 2 and rows[0].played == 1


@pytest.mark.asyncio
async def test_load_applies_overrides_and_flags_pending_days():
    store = FakeStore(config(SEP15))
    store.days["2026-09-15"] = {"id-a": {"score": 3}, "id-b": {"score": 2}}
    store.synced["2026-09-15"] = {"llm_failed": False}
    store.overrides = {"2026-09-15:id-a": {"score": 1}, "2026-09-15:id-b": {"score": None}}
    now = now_after(SEP16)

    data = await stats_service.load(store, GUILD, now=now)
    assert data.scores == {SEP15: {"id-a": 1}}
    assert data.pending == [SEP16]
    assert data.as_of == SEP15   # streaks don't break on the unread day
    assert "1 day not read yet" in stats_service.sync_warning(data, now=now)
    assert "sync worker isn't running" in stats_service.sync_warning(data, now=now)

    store.status["last_worker_run_at"] = now.isoformat()
    data = await stats_service.load(store, GUILD, now=now)
    assert "isn't running" not in stats_service.sync_warning(data, now=now)


def test_parse_day_and_periods():
    latest = SEP16
    assert stats_service.parse_day(None, latest) == latest
    assert stats_service.parse_day("#1650", latest) == SEP16
    assert stats_service.parse_day("2026-01-02", latest) == date(2026, 1, 2)
    assert stats_service.parse_day("tuesday", latest) is None
    assert stats_service.resolve_period("month", latest)[:2] == (date(2026, 9, 1), latest)
    assert stats_service.resolve_period("all", latest, 2024)[:2] == (date(2024, 1, 1), date(2024, 12, 31))


def test_find_players():
    names = {"1": "Nick", "2": "Nicole", "3": "Amy"}
    assert stats_service.find_players(names, "nick") == ["1"]
    assert sorted(stats_service.find_players(names, "nic")) == ["1", "2"]
    assert stats_service.find_players(names, "zed") == []


# --- Agent tool ---

@pytest.mark.asyncio
async def test_framed_stats_tool_leaderboard_and_player():
    from bot.domain.agent.tools.framed_stats import execute_framed_stats

    store = FakeStore(config(SEP16))
    store.days["2026-09-16"] = {"id-a": {"score": 2}, "id-b": {"score": FAIL}}
    store.synced["2026-09-16"] = {"llm_failed": False}
    store.players = {"id-a": "Nick", "id-b": "Amy"}
    store.status["last_worker_run_at"] = datetime.now(timezone.utc).isoformat()
    channel = SimpleNamespace(guild=SimpleNamespace(id=123))

    with patch("bot.app.redis.framed_store.FramedRedisStore", return_value=store):
        board = await execute_framed_stats({"action": "leaderboard", "period": "all"}, channel)  # noqa: E501
        player = await execute_framed_stats({"action": "player", "player": "amy"}, channel)
        missing = await execute_framed_stats({"action": "player", "player": "zed"}, channel)

    assert "**1.** Nick — **5 pts**" in board
    assert "Framed stats for Amy" in player and "Solved:** 0%" in player
    assert "Known players: Amy, Nick" in missing


# --- Recap ---

@pytest.mark.asyncio
async def test_recap_posts_once_after_the_day_is_read():
    from bot.app import framed_runtime

    store = FakeStore(config(SEP16))
    now = datetime.now(timezone.utc)
    latest = latest_complete_day(now, PT)
    store.config["first_day"] = latest.isoformat()
    channel = SimpleNamespace(send=AsyncMock())

    with patch.object(framed_runtime, "resolve_channel", AsyncMock(return_value=channel)):
        # Not read yet: no recap.
        assert await framed_runtime.post_recap_if_due(None, store, GUILD) is False

        store.days[latest.isoformat()] = {"id-a": {"score": 2}}
        store.synced[latest.isoformat()] = {"llm_failed": False}
        store.players = {"id-a": "Nick"}
        assert await framed_runtime.post_recap_if_due(None, store, GUILD) is True
        assert await framed_runtime.post_recap_if_due(None, store, GUILD) is False

    channel.send.assert_awaited_once()
    embed = channel.send.call_args.kwargs["embed"]
    assert f"#{puzzle_for_date(latest)}" in embed.title and "Nick" in embed.description
    assert embed.url == "https://framed.wtf"


# --- Corrections: after-midnight shares, remarks over AI reads ---

@pytest.mark.asyncio
async def test_after_midnight_share_is_credited_to_the_previous_day():
    store = FakeStore(config(SEP15))
    history = FakeHistory([
        msg(SEP15, 20, "amy", "5"),                                   # amy's first post
        msg(SEP16, 1, "amy", share(1649, "🟥 🟩 ⬛ ⬛ ⬛ ⬛")),          # yesterday's, after midnight
        msg(SEP16, 1, "bob", share(1649, "🟩 ⬛ ⬛ ⬛ ⬛ ⬛")),
        msg(SEP16, 2, "cat", share(1648, "🟩 ⬛ ⬛ ⬛ ⬛ ⬛")),          # two days old: stale
        msg(SEP16, 9, "amy", share(1650, "🟩 ⬛ ⬛ ⬛ ⬛ ⬛")),
    ])
    await sync_guild(store, GUILD, history, None, now=now_after(SEP16))

    assert {u: r["score"] for u, r in store.days["2026-09-15"].items()} == {"id-amy": 2, "id-bob": 1}
    assert store.days["2026-09-15"]["id-amy"]["source"] == "share"
    assert {u: r["score"] for u, r in store.days["2026-09-16"].items()} == {"id-amy": 1}


@pytest.mark.asyncio
async def test_after_midnight_share_updates_a_day_that_was_already_saved():
    store = FakeStore(config(SEP15))
    store.days["2026-09-15"] = {"id-amy": {
        "score": 5, "message_id": "1", "source": "number",
        "posted_at": datetime(2026, 9, 15, 20, tzinfo=PT).astimezone(timezone.utc).isoformat()}}
    store.synced["2026-09-15"] = {"synced_at": "x", "players": 1, "llm_failed": False, "attempts": 0}
    history = FakeHistory([msg(SEP16, 1, "amy", share(1649, "🟥 🟩 ⬛ ⬛ ⬛ ⬛"))])

    report = await sync_guild(store, GUILD, history, None, now=now_after(SEP16))

    assert report.synced_days == [SEP16]
    assert store.days["2026-09-15"]["id-amy"]["score"] == 2
    assert store.synced["2026-09-15"]["synced_at"] == "x"   # meta kept
    assert 0 not in [r["score"] for r in store.days["2026-09-16"].values()]

    # Re-reading the earlier day alone keeps the credited share.
    await prepare_backfill(store, GUILD, SEP15, SEP15)
    await sync_guild(store, GUILD, FakeHistory([msg(SEP15, 20, "amy", "5")]), None,
                     now=now_after(SEP16))
    assert store.days["2026-09-15"]["id-amy"]["score"] == 2


@pytest.mark.asyncio
async def test_after_midnight_share_before_tracking_started_is_ignored():
    store = FakeStore(config(SEP16))
    history = FakeHistory([msg(SEP16, 1, "amy", share(1649, "🟩 ⬛ ⬛ ⬛ ⬛ ⬛"))])
    await sync_guild(store, GUILD, history, None, now=now_after(SEP16))
    assert "2026-09-15" not in store.days


@pytest.mark.asyncio
async def test_a_remark_does_not_overwrite_an_ai_read_result():
    store = FakeStore(config(SEP16))
    history = FakeHistory([
        msg(SEP16, 9, "dan", "got it on the last frame"),   # LLM reads 6
        msg(SEP16, 10, "dan", "F"),                         # sympathy for someone else
        msg(SEP16, 11, "eve", "nailed it on 2"),            # LLM reads 2
        msg(SEP16, 12, "eve", "4"),                         # a real score replaces it
    ])
    llm = AsyncMock(return_value='{"results": [{"index": 0, "score": 6}, {"index": 2, "score": 2}]}')
    await sync_guild(store, GUILD, history, llm, now=now_after(SEP16))
    day = store.days["2026-09-16"]
    assert day["id-dan"]["score"] == 6 and day["id-dan"]["source"] == "llm"
    assert day["id-eve"]["score"] == 4


# --- Fix permissions and day annotations ---

def test_resolve_fix_target():
    resolve = stats_service.resolve_fix_target
    assert resolve("1", False) == ("1", None)                     # self by default
    assert resolve("1", False, player_id="1") == ("1", None)      # naming yourself is fine
    assert resolve("1", False, user_id_text="1") == ("1", None)
    uid, why = resolve("1", False, player_id="2")
    assert uid is None and "only fix your own" in why
    uid, why = resolve("1", False, user_id_text="2")
    assert uid is None and "only fix your own" in why
    assert resolve("1", True, player_id="2") == ("2", None)
    assert resolve("1", True, user_id_text=" 2 ") == ("2", None)  # admin, ID of someone who left
    assert resolve("1", True, user_id_text="abc")[0] is None
    assert resolve("1", True, player_id="2", user_id_text="3")[0] is None


def test_fix_announcement_names_only():
    f = stats_service.fix_announcement
    assert f("Amy", "Amy", True, 1650, 3, False) == "✏️ Amy set their result to 3 for Framed #1650"
    assert f("Zed", "Bob", False, 1650, FAIL, False) == "✏️ Zed set Bob's result to X for Framed #1650"
    assert "removed their fix" in f("Amy", "Amy", True, 1650, None, True)
    assert "a miss" in f("Amy", "Amy", True, 1650, None, False)


@pytest.mark.asyncio
async def test_day_view_tags_ai_reads_and_fixes():
    store = FakeStore(config(SEP15))
    store.days["2026-09-15"] = {
        "id-a": {"score": 3, "source": "share"},
        "id-b": {"score": 2, "source": "llm"},
        "id-c": {"score": 4, "source": "number"},
        "id-d": {"score": 5, "source": "number"},
    }
    store.synced["2026-09-15"] = {"llm_failed": False}
    store.players = {"id-a": "amy", "id-b": "bob", "id-c": "cat", "id-d": "dan"}
    store.overrides = {"2026-09-15:id-c": {"score": 1}, "2026-09-15:id-d": {"score": None}}
    data = await stats_service.load(store, GUILD, now=now_after(SEP15))

    _, plain = stats_service.format_day(data, SEP15)
    assert "AI-read" not in plain and "✏️" not in plain       # recap/agent output unchanged
    _, body = stats_service.format_day(data, SEP15, annotate=True)
    lines = {name: line for name in ("amy", "bob", "cat", "dan") for line in body.split("\n") if name in line}
    assert "share" in lines["amy"]
    assert "AI-read" in lines["bob"]
    assert "✏️" in lines["cat"] and "number" not in lines["cat"]
    assert "dan" not in body      # removed by a fix
