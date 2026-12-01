"""Claude 用量監督：讀 claude.ai 的非官方用量端點，產生晨報的一句話、歷史紀錄、週摘要、續訂提醒。

claude.ai 沒有官方用量 API，這裡用的是網頁前端自己在打的端點（隨時可能改版）：
    GET https://claude.ai/api/organizations                 → org uuid
    GET https://claude.ai/api/organizations/{uuid}/usage    → five_hour / seven_day
認證：Cookie `sessionKey=...`，從環境變數 CLAUDE_SESSION_KEY 讀（本機 .env / $env:，Actions 用 Secret）。
claude.ai 前面有 Cloudflare，所以用 curl_cffi 模擬 Chrome 的 TLS 指紋。

安全：sessionKey 只放在 request header 裡，不印、不寫檔；錯誤訊息印出前會再遮一次。

CLI（本機測試用）：
    python -m brief.claude_usage --inspect      # 印 /organizations 與 /usage 的原始 JSON（敏感值遮掉）
    python -m brief.claude_usage                # 抓一次、記進歷史、印出晨報那一句
    python -m brief.claude_usage --weekly       # 印週趨勢摘要（用歷史檔）
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from . import config

BASE_URL = "https://claude.ai/api"
HISTORY_PATH = Path(__file__).resolve().parent.parent / "data" / "claude_usage_history.json"
HISTORY_KEEP_DAYS = 90
RENEWAL_REMIND_DAYS = 3
WEEKDAYS = "一二三四五六日"


# ───────────────────────── 抓取 ─────────────────────────


class UsageFetchError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


@dataclass
class UsageSnapshot:
    five_hour_pct: float          # 已用 %
    five_hour_resets: datetime | None
    seven_day_pct: float
    seven_day_resets: datetime | None
    fetched_at: datetime


def _session_key() -> str:
    key = os.environ.get("CLAUDE_SESSION_KEY", "").strip()
    if not key:
        raise UsageFetchError("未設定 CLAUDE_SESSION_KEY")
    return key


def _scrub(text: str) -> str:
    """把任何長得像 sessionKey 的字串遮掉，避免出現在 log。"""
    key = os.environ.get("CLAUDE_SESSION_KEY", "").strip()
    if key:
        text = text.replace(key, "***")
    return re.sub(r"sk-ant-[A-Za-z0-9_\-]+", "sk-ant-***", text)


def classify_status(status: int, content_type: str, body: str) -> int:
    """把「sessionKey 失效」統一成 401。

    實測：claude.ai 對無效 sessionKey 回的是 403 + JSON（error_code=account_session_invalid），
    而 Cloudflare 擋下來是 403 + HTML 驗證頁。只有後者才當作「被 Cloudflare 擋」。
    """
    if status in (401, 403) and "json" in content_type:
        try:
            err = json.loads(body).get("error") or {}
        except (ValueError, AttributeError):
            err = {}
        code = (err.get("details") or {}).get("error_code", "")
        if status == 401 or "session" in code or err.get("type") in ("authentication_error", "permission_error"):
            return 401
    return status


def _get(session, path: str) -> Any:
    try:
        resp = session.get(f"{BASE_URL}{path}", timeout=20)
    except Exception as exc:  # 網路錯誤
        raise UsageFetchError(_scrub(f"連線失敗：{type(exc).__name__}: {exc}")) from None
    if resp.status_code != 200:
        raise UsageFetchError(
            f"HTTP {resp.status_code}（{path.split('/')[-1] or path}）",
            classify_status(resp.status_code, resp.headers.get("content-type", ""), resp.text),
        )
    try:
        return resp.json()
    except ValueError:
        raise UsageFetchError("回傳不是 JSON（可能是 Cloudflare 驗證頁）", resp.status_code) from None


def _make_session():
    from curl_cffi import requests as cffi_requests  # 延後匯入：沒裝也不影響晨報其他部分

    session = cffi_requests.Session(impersonate="chrome")
    session.headers.update({
        "Cookie": f"sessionKey={_session_key()}",
        "Accept": "application/json",
        "Referer": "https://claude.ai/",
    })
    return session


def pick_org(orgs: list[dict]) -> dict:
    if not isinstance(orgs, list) or not orgs:
        raise UsageFetchError("/organizations 回傳是空的")
    for org in orgs:  # 優先選有 chat 能力的（個人帳號那個）
        if "chat" in (org.get("capabilities") or []):
            return org
    return orgs[0]


def _parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(config.TZ)


def parse_usage(payload: dict, fetched_at: datetime | None = None) -> UsageSnapshot:
    def window(name: str) -> tuple[float, datetime | None]:
        w = payload.get(name) or {}
        return float(w.get("utilization") or 0), _parse_time(w.get("resets_at"))

    fh, fh_reset = window("five_hour")
    sd, sd_reset = window("seven_day")
    return UsageSnapshot(fh, fh_reset, sd, sd_reset, fetched_at or datetime.now(config.TZ))


def fetch_all() -> tuple[list[dict], dict, dict]:
    """回傳 (organizations 原始 JSON, 選到的 org, usage 原始 JSON)。"""
    session = _make_session()
    orgs = _get(session, "/organizations")
    org = pick_org(orgs)
    usage = _get(session, f"/organizations/{org['uuid']}/usage")
    return orgs, org, usage


# ───────────────────────── 續訂日（可插拔來源）─────────────────────────


def renewal_from_org(org: dict) -> date | None:
    """從 /organizations 的欄位找續訂／到期日。

    2026-11-29 實測：/organizations 只有 billing_type="stripe_subscription"、
    analytics_subscription_plan="claude_pro"、capabilities=["claude_pro","chat"]，
    沒有任何日期型的續訂／到期欄位（subscription_management、plan_display_name 都是 null）。
    TODO：目前 /organizations 看不到續訂日。等用 DevTools 找到真正的 billing／subscription
    端點後，在這裡（或新增一個 source 函式加進 RENEWAL_SOURCES）實作。先保留幾個猜測的欄位名，
    哪天 API 真的帶了就會自動生效。
    """
    sub = org.get("subscription") if isinstance(org.get("subscription"), dict) else {}
    for key in ("subscription_renews_at", "current_period_end", "renews_at", "billing_period_end"):
        value = org.get(key) or sub.get(key)
        if value:
            try:
                return _parse_time(value).date()
            except (ValueError, AttributeError):
                pass
    return None


def renewal_from_env(_org: dict) -> date | None:
    """過渡方案：手動設環境變數 CLAUDE_RENEWAL_DATE=YYYY-MM-DD（本機 .env 或 GitHub Secret）。"""
    raw = os.environ.get("CLAUDE_RENEWAL_DATE", "").strip()
    return date.fromisoformat(raw) if raw else None


RENEWAL_SOURCES: list[Callable[[dict], date | None]] = [renewal_from_org, renewal_from_env]


def get_renewal_date(org: dict) -> date | None:
    for source in RENEWAL_SOURCES:
        try:
            found = source(org)
        except Exception as exc:
            print(f"[claude_usage] 續訂日來源 {source.__name__} 失敗：{_scrub(str(exc))}", file=sys.stderr)
            continue
        if found:
            return found
    return None


# ───────────────────────── 文字輸出 ─────────────────────────


def _hhmm(dt: datetime | None) -> str:
    return dt.strftime("%H:%M") if dt else "--:--"


def format_usage_line(s: UsageSnapshot) -> str:
    fh_left = max(0, round(100 - s.five_hour_pct))
    sd_left = max(0, round(100 - s.seven_day_pct))
    fh = f"5 小時剩 {fh_left}%" + (f"（{_hhmm(s.five_hour_resets)} 刷新）" if s.five_hour_resets else "")
    sd = f"本週剩 {sd_left}%" + (
        f"（{s.seven_day_resets.strftime('%m/%d %H:%M')} 刷新）" if s.seven_day_resets else ""
    )
    return f"Claude 用量：{fh}・{sd}"


def format_error_line(err: Exception) -> str:
    status = getattr(err, "status", None)
    if status == 401:
        hint = "401 → 請更新 sessionKey"
    elif status == 403:
        hint = "403 → 可能被 Cloudflare 擋"
    elif status:
        hint = f"HTTP {status}"
    else:
        hint = _scrub(str(err)) or type(err).__name__
    return f"Claude 用量讀取失敗（{hint}）"


def format_renewal_reminder(renewal: date | None, today: date) -> str | None:
    if renewal is None:
        return None
    days = (renewal - today).days
    if not 0 <= days <= RENEWAL_REMIND_DAYS:
        return None
    when = "今天" if days == 0 else f"還有 {days} 天"
    return f"🔔 Claude 方案 {renewal.month}/{renewal.day}（{WEEKDAYS[renewal.weekday()]}）續訂／到期，{when}"


# ───────────────────────── 歷史 ─────────────────────────


def load_history(path: Path = HISTORY_PATH) -> list[dict]:
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


def append_history(s: UsageSnapshot, path: Path = HISTORY_PATH) -> list[dict]:
    records = load_history(path)
    records.append({
        "date": s.fetched_at.date().isoformat(),
        "fetched_at": s.fetched_at.isoformat(timespec="seconds"),
        "five_hour_pct": round(s.five_hour_pct, 1),
        "seven_day_pct": round(s.seven_day_pct, 1),
    })
    cutoff = (s.fetched_at.date() - timedelta(days=HISTORY_KEEP_DAYS)).isoformat()
    records = [r for r in records if r["date"] > cutoff]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(records, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return records


def daily_usage(records: list[dict]) -> dict[date, float]:
    """估算每天用掉多少「週額度 %」：當天最後一筆 − 前一天最後一筆（週額度重置時就取當天值）。

    週額度是滾動 7 天的累計值，所以這只是近似；一天抓越多次越準。
    """
    last_of_day: dict[date, float] = {}
    for r in sorted(records, key=lambda r: r["fetched_at"]):
        last_of_day[date.fromisoformat(r["date"])] = r["seven_day_pct"]
    result: dict[date, float] = {}
    prev: float | None = None
    for d in sorted(last_of_day):
        cur = last_of_day[d]
        result[d] = cur if prev is None or cur < prev else cur - prev
        prev = cur
    return result


def format_weekly_summary(records: list[dict], today: date) -> str | None:
    """過去 7 天（不含今天）的趨勢摘要。沒有資料回傳 None。"""
    start, end = today - timedelta(days=7), today - timedelta(days=1)
    per_day = daily_usage([r for r in records if date.fromisoformat(r["date"]) >= start - timedelta(days=1)])
    week = {d: v for d, v in per_day.items() if start <= d <= end}
    if not week:
        return None
    peak_5h: dict[date, float] = {}
    for r in records:
        d = date.fromisoformat(r["date"])
        if start <= d <= end:
            peak_5h[d] = max(peak_5h.get(d, 0), r["five_hour_pct"])
    top_day = max(week, key=week.get)
    avg = sum(week.values()) / len(week)
    top_5h_day = max(peak_5h, key=peak_5h.get)
    lines = [
        f"📊 Claude 用量週報（{start.month}/{start.day}～{end.month}/{end.day}，{len(week)} 天有資料）",
        f"・平均每天用掉週額度約 {avg:.0f}%",
        f"・用最兇：{top_day.month}/{top_day.day}（{WEEKDAYS[top_day.weekday()]}）約 {week[top_day]:.0f}%",
        f"・5 小時額度最高到 {peak_5h[top_5h_day]:.0f}%（{top_5h_day.month}/{top_5h_day.day}）",
    ]
    last = max(records, key=lambda r: r["fetched_at"])
    lines.append(f"・目前本週已用 {last['seven_day_pct']:.0f}%")
    return "\n".join(lines)


# ───────────────────────── 給晨報用的整合入口 ─────────────────────────


@dataclass
class UsageReport:
    line: str                       # 晨報那一句（成功或失敗版）
    renewal_reminder: str | None
    weekly_summary: str | None      # 只有週一才有


def build_report(today: date, record: bool = True) -> UsageReport:
    """永遠不丟例外：任何失敗都變成失敗版那一句，晨報照常發。"""
    renewal_reminder = None
    try:
        _orgs, org, usage = fetch_all()
        snap = parse_usage(usage)
        line = format_usage_line(snap)
        if record:
            append_history(snap)
        renewal_reminder = format_renewal_reminder(get_renewal_date(org), today)
    except Exception as exc:
        print(f"[claude_usage] 讀取失敗：{_scrub(f'{type(exc).__name__}: {exc}')}", file=sys.stderr)
        line = format_error_line(exc)
        try:  # 抓不到 org 也還能用手動設定的續訂日提醒
            renewal_reminder = format_renewal_reminder(renewal_from_env({}), today)
        except ValueError:
            pass

    weekly = None
    if today.weekday() == 0:
        try:
            weekly = format_weekly_summary(load_history(), today)
        except Exception as exc:
            print(f"[claude_usage] 週報失敗：{exc}", file=sys.stderr)
    return UsageReport(line, renewal_reminder, weekly)


# ───────────────────────── CLI ─────────────────────────


_SENSITIVE = re.compile(r"(email|name|phone|uuid|id$|key|token|secret)", re.I)


def redact(obj: Any, parent_key: str = "") -> Any:
    if isinstance(obj, dict):
        return {k: redact(v, k) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(v, parent_key) for v in obj]
    if isinstance(obj, str) and _SENSITIVE.search(parent_key) and obj:
        return "(遮)"
    return obj


def _interesting_keys(obj: Any, prefix: str = "") -> list[str]:
    pat = re.compile(r"bill|subscri|plan|renew|period|expire|tier|rate_limit|stripe|seat", re.I)
    found = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            path = f"{prefix}.{k}" if prefix else k
            if pat.search(k):
                found.append(f"{path} = {json.dumps(redact(v, k), ensure_ascii=False)[:120]}")
            found += _interesting_keys(v, path)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            found += _interesting_keys(v, f"{prefix}[{i}]")
    return found


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description="Claude 用量監督")
    p.add_argument("--inspect", action="store_true", help="印出原始 JSON（遮掉敏感值），不記歷史")
    p.add_argument("--weekly", action="store_true", help="印週趨勢摘要")
    p.add_argument("--no-record", action="store_true", help="不寫進歷史檔")
    args = p.parse_args(argv)
    today = datetime.now(config.TZ).date()

    if args.weekly:
        print(format_weekly_summary(load_history(), today) or "（歷史資料不足，還沒有週報）")
        return 0

    if args.inspect:
        try:
            orgs, org, usage = fetch_all()
        except UsageFetchError as exc:
            print(format_error_line(exc))
            return 1
        print("===== /organizations（遮掉敏感值）=====")
        print(json.dumps(redact(orgs), ensure_ascii=False, indent=2))
        print("\n===== 可能跟方案／帳單有關的欄位 =====")
        print("\n".join(_interesting_keys(orgs)) or "（沒有）")
        print(f"\n===== /organizations/<uuid>/usage =====")
        print(json.dumps(redact(usage), ensure_ascii=False, indent=2))
        print("\n===== 晨報那一句 =====")
        print(format_usage_line(parse_usage(usage)))
        return 0

    report = build_report(today, record=not args.no_record)
    print(report.line)
    if report.renewal_reminder:
        print(report.renewal_reminder)
    if "讀取失敗" in report.line:
        if os.environ.get("GITHUB_ACTIONS"):  # 變成 Actions 摘要頁的紅色註記（不含任何密鑰）
            print(f"::error title=Claude usage::{report.line}")
        return 1
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::notice title=Claude usage::{report.line}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
