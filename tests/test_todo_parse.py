from datetime import date, time
from zoneinfo import ZoneInfo

from brief.todo_parse import (
    ParsedEvent,
    build_system_prompt,
    date_table,
    event_body,
    fallback_title,
    is_after_cutoff,
    is_handled,
    is_well_formed,
    parse_llm_output,
    parse_title_fix,
)

TZ = ZoneInfo("Asia/Taipei")
SENT = date(2026, 11, 23)  # 週一


def test_date_table_labels_this_week_wednesday():
    table = date_table(SENT)
    assert "2026-11-25（週三，本週／這周，後天）" in table
    assert "2026-12-02（週三，下週／下周）" in table
    assert table.splitlines()[0] == "2026-11-23（週一，本週／這周，今天）"


def test_date_table_sunday_is_still_this_week():
    table = date_table(date(2026, 11, 29))  # 週日
    assert table.splitlines()[0].startswith("2026-11-29（週日，本週")
    assert "2026-11-30（週一，下週／下周，明天）" in table


def test_prompt_mentions_title_format():
    prompt = build_system_prompt(SENT)
    assert "類型 課名 內容" in prompt and "其他 領蛋糕" in prompt


def test_parse_timed_event():
    raw = {"is_event": True, "title": "其他 領蛋糕", "date": "2026-11-25", "start": "12:00", "end": None}
    assert parse_llm_output(raw, SENT) == ParsedEvent("其他 領蛋糕", date(2026, 11, 25), time(12, 0), None)


def test_parse_forces_title_format():
    raw = {"is_event": True, "title": "領蛋糕", "date": "2026-11-25", "start": "12:00"}
    assert parse_llm_output(raw, SENT).title == "其他 領蛋糕"


def test_parse_all_day_and_rejects():
    all_day = parse_llm_output({"is_event": True, "title": "其他 繳費", "date": "2026-11-30"}, SENT)
    assert all_day.start is None and all_day.end is None
    assert parse_llm_output({"is_event": False}, SENT) is None
    assert parse_llm_output({"is_event": True, "title": "", "date": "2026-11-25"}, SENT) is None
    assert parse_llm_output({"is_event": True, "title": "x", "date": "2020-01-01"}, SENT) is None
    assert parse_llm_output({"is_event": True, "title": "x", "date": "2026-11-25", "start": "25:00"}, SENT) is None


def test_end_before_start_is_dropped():
    ev = parse_llm_output(
        {"is_event": True, "title": "其他 x", "date": "2026-11-25", "start": "14:00", "end": "13:00"}, SENT
    )
    assert ev.end is None


def test_event_body_timed_defaults_to_one_hour():
    body = event_body(ParsedEvent("其他 領蛋糕", date(2026, 11, 25), time(12, 0), None), TZ, "123", "link", "原文")
    assert body["start"]["dateTime"] == "2026-11-25T12:00:00+08:00"
    assert body["end"]["dateTime"] == "2026-11-25T13:00:00+08:00"
    assert body["extendedProperties"]["private"]["discord_message_id"] == "123"


def test_event_body_all_day():
    body = event_body(ParsedEvent("其他 繳費", date(2026, 11, 30), None, None), TZ, "1", "l", "t")
    assert body["start"] == {"date": "2026-11-30"}
    assert body["end"] == {"date": "2026-12-01"}


def test_is_handled_counts_any_check_or_question_reaction():
    assert is_handled({"reactions": [{"emoji": {"name": "✅"}, "me": True, "count": 1}]})
    assert is_handled({"reactions": [{"emoji": {"name": "✅"}, "me": False, "count": 1}]})  # 使用者帳號按的
    assert is_handled({"reactions": [{"emoji": {"name": "❓"}, "me": False, "count": 1}]})
    assert not is_handled({"reactions": [{"emoji": {"name": "👍"}, "me": False, "count": 1}]})
    assert not is_handled({})


def test_cutoff():
    assert not is_after_cutoff({"timestamp": "2026-11-17T08:29:46.652000+00:00"})
    assert is_after_cutoff({"timestamp": "2026-11-22T16:21:41.347000+00:00"})


def test_title_format_helpers():
    assert is_well_formed("考試 ADA 段考") and is_well_formed("其他 會議")
    assert not is_well_formed("會議") and not is_well_formed("其他")
    assert fallback_title("會議") == "其他 會議"
    assert parse_title_fix({"title": "考試 計結 小考"}, "計結小考") == "考試 計結 小考"
    assert parse_title_fix({"title": "會議"}, "會議") == "其他 會議"
    assert parse_title_fix({}, "會議") == "其他 會議"
