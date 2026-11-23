"""把 Discord inso803 #to-do-list 的新訊息變成 Google 日曆行程，並修正日曆上格式不符的標題。

    python -m brief.todo_sync            # 正式執行（GitHub Actions：todo-sync.yml，每天 06:20）
    python -m brief.todo_sync --dry-run  # 只印出結果，不建立行程、不改標題、不按反應、不發摘要

第一部分：#to-do-list → 日曆
- 只處理 2026-11-22T16:00Z 之後、還沒有 ✅／❓ 反應、不是 bot 發的訊息
- 解析得出日期 → 建立行程（標題照晨報格式），按 ✅；看不出日期 → 按 ❓（之後不再重試）
- 同一則訊息就算 ✅ 沒按成功，也會用 extendedProperties 的 discord_message_id 防止重複建立

第二部分：修正標題
- 主日曆今天起 16 天內、使用者自己建立的行程，標題不符合 `類型 課名 內容` → 請 LLM 改成正確格式

有做事的話在 #morning-briefing 貼一則摘要。
鐵律：bot 只會在 inso803 的 #to-do-list 按反應、在 inso803 的 #morning-briefing 發摘要（頻道 ID 寫死）。
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
from datetime import datetime, time, timedelta

import requests

from morning_report.sources.discord_source import DISCORD_API_BASE

from . import config
from .sources.google_calendar import _credentials
from .todo_parse import (
    DONE_EMOJI,
    SKIP_EMOJI,
    TITLE_FIX_PROMPT,
    build_system_prompt,
    describe,
    event_body,
    is_after_cutoff,
    is_handled,
    is_well_formed,
    parse_llm_output,
    parse_title_fix,
)

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
# 鐵律：只在 inso803 動作
GUILD_ID = "1532427731449544910"
TODO_CHANNEL_ID = "1534601713728884807"  # inso803 #to-do-list
REPORT_CHANNEL_ID = "1547445470555807794"  # inso803 #morning-briefing
TITLE_FIX_DAYS = 16


def _discord_headers() -> dict:
    return {"Authorization": f"Bot {config.DISCORD_BOT_TOKEN}"}


def fetch_messages(limit: int = 100) -> list[dict]:
    resp = requests.get(
        f"{DISCORD_API_BASE}/channels/{TODO_CHANNEL_ID}/messages",
        headers=_discord_headers(),
        params={"limit": limit},
        timeout=15,
    )
    resp.raise_for_status()
    messages = resp.json()
    messages.reverse()  # 舊到新
    return messages


def react(message_id: str, emoji: str) -> None:
    resp = requests.put(
        f"{DISCORD_API_BASE}/channels/{TODO_CHANNEL_ID}/messages/{message_id}"
        f"/reactions/{urllib.parse.quote(emoji)}/@me",
        headers=_discord_headers(),
        timeout=15,
    )
    resp.raise_for_status()


def ask_llm(system: str, user: str) -> dict:
    resp = requests.post(
        GROQ_URL,
        headers={"Authorization": f"Bearer {config.GROQ_API_KEY}"},
        json={
            "model": config.GROQ_MODEL,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        },
        timeout=60,
    )
    resp.raise_for_status()
    return json.loads(resp.json()["choices"][0]["message"]["content"])


def already_created(service, message_id: str) -> bool:
    resp = (
        service.events()
        .list(
            calendarId=config.GOOGLE_CALENDAR_ID,
            privateExtendedProperty=f"discord_message_id={message_id}",
            maxResults=1,
        )
        .execute()
    )
    return bool(resp.get("items"))


def post_summary(lines: list[str]) -> None:
    resp = requests.post(
        f"{DISCORD_API_BASE}/channels/{REPORT_CHANNEL_ID}/messages",
        headers=_discord_headers(),
        json={"content": "\n".join(lines)[:1900], "allowed_mentions": {"parse": []}},
        timeout=15,
    )
    resp.raise_for_status()


def sync_todos(service, dry_run: bool) -> tuple[list[str], list[str], list[str]]:
    added, skipped, failed = [], [], []
    for msg in fetch_messages():
        text = (msg.get("content") or "").strip()
        if not text or msg.get("author", {}).get("bot") or is_handled(msg) or not is_after_cutoff(msg):
            continue
        sent_date = datetime.fromisoformat(msg["timestamp"]).astimezone(config.TZ).date()
        link = f"https://discord.com/channels/{GUILD_ID}/{TODO_CHANNEL_ID}/{msg['id']}"
        try:
            parsed = parse_llm_output(ask_llm(build_system_prompt(sent_date), text), sent_date)
        except Exception as exc:  # 這則失敗就留到明天再試，不影響其他則
            print(f"[todo_sync] 解析失敗「{text}」：{type(exc).__name__}: {exc}", file=sys.stderr)
            failed.append(text)
            continue

        if parsed is None or parsed.day < datetime.now(config.TZ).date():
            print(f"[todo_sync] ❓ 看不出日期或已過期：{text}")
            skipped.append(text)
            if not dry_run:
                react(msg["id"], SKIP_EMOJI)
            continue

        print(f"[todo_sync] ✅ {describe(parsed)}  ← 「{text}」")
        if dry_run:
            continue
        try:
            if not already_created(service, msg["id"]):
                body = event_body(parsed, config.TZ, msg["id"], link, text)
                service.events().insert(calendarId=config.GOOGLE_CALENDAR_ID, body=body).execute()
            react(msg["id"], DONE_EMOJI)
            added.append(describe(parsed))
        except Exception as exc:
            print(f"[todo_sync] 建立失敗「{text}」：{type(exc).__name__}: {exc}", file=sys.stderr)
            failed.append(text)
    return added, skipped, failed


def fix_titles(service, dry_run: bool) -> tuple[list[str], list[str]]:
    today = datetime.now(config.TZ).date()
    time_min = datetime.combine(today, time.min, tzinfo=config.TZ).isoformat()
    time_max = datetime.combine(today + timedelta(days=TITLE_FIX_DAYS), time.min, tzinfo=config.TZ).isoformat()
    fixed, failed = [], []
    items = (
        service.events()
        .list(calendarId=config.GOOGLE_CALENDAR_ID, timeMin=time_min, timeMax=time_max, singleEvents=True)
        .execute()
        .get("items", [])
    )
    for item in items:
        summary = item.get("summary", "")
        if item.get("status") == "cancelled" or is_well_formed(summary):
            continue
        if not (item.get("organizer") or {}).get("self"):  # 別人邀請的行程不改
            continue
        if item.get("recurringEventId"):  # 週期性行程改單一場會很亂，先跳過
            continue
        try:
            new_title = parse_title_fix(ask_llm(TITLE_FIX_PROMPT, summary), summary)
            print(f"[todo_sync] 標題修正：{summary} → {new_title}")
            if not dry_run:
                service.events().patch(
                    calendarId=config.GOOGLE_CALENDAR_ID,
                    eventId=item["id"],
                    body={"summary": new_title},
                    sendUpdates="none",
                ).execute()
            fixed.append(f"{summary} → {new_title}")
        except Exception as exc:
            print(f"[todo_sync] 標題修正失敗「{summary}」：{type(exc).__name__}: {exc}", file=sys.stderr)
            failed.append(summary)
    return fixed, failed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Discord #to-do-list → Google 日曆")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    missing = [
        name
        for name, value in (
            ("DISCORD_BOT_TOKEN", config.DISCORD_BOT_TOKEN),
            ("GROQ_API_KEY", config.GROQ_API_KEY),
            ("GOOGLE_CALENDAR_ID", config.GOOGLE_CALENDAR_ID),
        )
        if not value
    ]
    if missing:
        print(f"[todo_sync] 缺少設定：{', '.join(missing)}", file=sys.stderr)
        return 1

    from googleapiclient.discovery import build

    service = build("calendar", "v3", credentials=_credentials(), cache_discovery=False)

    added, skipped, failed = sync_todos(service, args.dry_run)
    fixed, fix_failed = fix_titles(service, args.dry_run)
    failed += fix_failed
    print(f"[todo_sync] 新增 {len(added)}、❓ {len(skipped)}、修正標題 {len(fixed)}、失敗 {len(failed)}")

    if not args.dry_run and (added or fixed or failed):
        lines = []
        if added:
            lines.append(f"📅 已從 #to-do-list 加進日曆（{len(added)}）：")
            lines += [f"・{line}" for line in added]
        if fixed:
            lines.append(f"✏️ 已修正日曆標題格式（{len(fixed)}）：")
            lines += [f"・{line}" for line in fixed]
        if failed:
            lines.append(f"⚠️ {len(failed)} 項處理失敗，明天會再試：")
            lines += [f"・{t}" for t in failed]
        post_summary(lines)
    return 1 if failed and not (added or fixed) else 0


if __name__ == "__main__":
    raise SystemExit(main())
