from datetime import date

from brief.send import is_todays_brief

TODAY = date(2026, 12, 1)


def test_matches_bot_brief_for_today():
    msg = {"author": {"id": "bot"}, "content": "☀️ 12/1（二）早安\n..."}
    assert is_todays_brief(msg, "bot", TODAY)


def test_ignores_other_days_and_prefix_collisions():
    assert not is_todays_brief({"author": {"id": "bot"}, "content": "☀️ 11/30（一）早安"}, "bot", TODAY)
    # 12/10、12/11 不能被當成 12/1
    assert not is_todays_brief({"author": {"id": "bot"}, "content": "☀️ 12/10（四）早安"}, "bot", TODAY)


def test_ignores_other_authors_and_non_brief_messages():
    assert not is_todays_brief({"author": {"id": "me"}, "content": "☀️ 12/1（二）早安"}, "bot", TODAY)
    # bot 發的 Discord 回報提到日期也不算
    assert not is_todays_brief({"author": {"id": "bot"}, "content": "📬 回報 12/1（二）"}, "bot", TODAY)
