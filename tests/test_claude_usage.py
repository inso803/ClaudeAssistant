from datetime import date, datetime

from brief import claude_usage as cu
from brief.config import TZ

USAGE = {
    "five_hour": {"utilization": 38.0, "resets_at": "2026-11-29T06:20:00.000000+00:00"},
    "seven_day": {"utilization": 55.0, "resets_at": "2026-12-03T00:00:00+00:00"},
}


def test_usage_line_uses_taipei_time():
    line = cu.format_usage_line(cu.parse_usage(USAGE))
    assert line == "Claude 用量：5 小時剩 62%（14:20 刷新）・本週剩 45%（12/03 08:00 刷新）"


def test_usage_line_without_active_window():
    line = cu.format_usage_line(cu.parse_usage({"five_hour": None, "seven_day": {"utilization": 0}}))
    assert line == "Claude 用量：5 小時剩 100%・本週剩 100%"


def test_error_lines():
    assert cu.format_error_line(cu.UsageFetchError("x", 401)) == "Claude 用量讀取失敗（401 → 請更新 sessionKey）"
    assert cu.format_error_line(cu.UsageFetchError("x", 403)) == "Claude 用量讀取失敗（403 → 可能被 Cloudflare 擋）"
    assert "未設定" in cu.format_error_line(cu.UsageFetchError("未設定 CLAUDE_SESSION_KEY"))


def test_build_report_never_raises(monkeypatch):
    monkeypatch.delenv("CLAUDE_SESSION_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_RENEWAL_DATE", raising=False)
    report = cu.build_report(date(2026, 11, 30), record=False)
    assert report.line.startswith("Claude 用量讀取失敗")


def test_renewal_reminder_window():
    today = date(2026, 11, 29)
    assert cu.format_renewal_reminder(date(2026, 12, 2), today).endswith("還有 3 天")
    assert cu.format_renewal_reminder(date(2026, 11, 29), today).endswith("今天")
    assert cu.format_renewal_reminder(date(2026, 12, 3), today) is None
    assert cu.format_renewal_reminder(date(2026, 11, 28), today) is None
    assert cu.format_renewal_reminder(None, today) is None


def test_history_keeps_90_days(tmp_path):
    path = tmp_path / "h.json"
    old = cu.UsageSnapshot(10, None, 20, None, datetime(2026, 8, 1, 6, 30, tzinfo=TZ))
    new = cu.UsageSnapshot(30, None, 40, None, datetime(2026, 11, 29, 6, 30, tzinfo=TZ))
    cu.append_history(old, path)
    records = cu.append_history(new, path)
    assert [r["date"] for r in records] == ["2026-11-29"]
    assert records[0]["seven_day_pct"] == 40


def _rec(d, sd, fh=0):
    return {"date": d, "fetched_at": f"{d}T06:30:00+08:00", "five_hour_pct": fh, "seven_day_pct": sd}


def test_weekly_summary():
    records = [
        _rec("2026-11-22", 10),
        _rec("2026-11-23", 15, 20), _rec("2026-11-24", 30, 70), _rec("2026-11-25", 35),
        _rec("2026-11-26", 5), _rec("2026-11-27", 12), _rec("2026-11-28", 20), _rec("2026-11-29", 26),
    ]
    text = cu.format_weekly_summary(records, date(2026, 11, 30))
    assert "11/23～11/29" in text
    assert "用最兇：11/24（二）約 15%" in text
    assert "5 小時額度最高到 70%（11/24）" in text
    # 每日：5,15,5,5(重置),7,8,6 → 平均 7.3
    assert "平均每天用掉週額度約 7%" in text


def test_redact_hides_identifiers():
    out = cu.redact([{"uuid": "12345678-abcd", "name": "Someone's org", "capabilities": ["chat"]}])
    assert "12345678-abcd" not in str(out) and out[0]["capabilities"] == ["chat"]


def test_classify_status_separates_bad_key_from_cloudflare():
    bad_key = '{"type":"error","error":{"type":"permission_error","message":"Invalid authorization","details":{"error_code":"account_session_invalid"}}}'
    assert cu.classify_status(403, "application/json", bad_key) == 401
    assert cu.classify_status(403, "text/html; charset=UTF-8", "<html>Just a moment...</html>") == 403
    assert cu.classify_status(500, "application/json", "{}") == 500
