"""傳到 Discord：沿用舊版晨報的 bot（DISCORD_BOT_TOKEN）、頻道與 API base。"""

from __future__ import annotations

from datetime import date

import requests

from morning_report.sources.discord_source import DISCORD_API_BASE

from . import config


def _headers() -> dict:
    return {"Authorization": f"Bot {config.DISCORD_BOT_TOKEN}"}


def is_todays_brief(msg: dict, bot_user_id: str, today: date) -> bool:
    """bot 自己發的、開頭是「☀️ 12/1（」的訊息才算今天的晨報。"""
    author = msg.get("author") or {}
    content = (msg.get("content") or "").lstrip()
    return author.get("id") == bot_user_id and content.startswith(f"☀️ {today.month}/{today.day}（")


def brief_already_sent(today: date) -> bool:
    """頻道最近 30 則裡是否已經有今天的晨報。

    06:30 由外部排程（cron-job.org）觸發，GitHub 自己的 cron 留著當備援，
    兩邊都跑到時靠這個避免重複發送。
    """
    if not config.DISCORD_BOT_TOKEN or not config.DISCORD_CHANNEL_ID:
        raise RuntimeError("未設定 DISCORD_BOT_TOKEN 或 DISCORD_MORNING_BRIEF_CHANNEL_ID")
    me = requests.get(f"{DISCORD_API_BASE}/users/@me", headers=_headers(), timeout=15)
    me.raise_for_status()
    recent = requests.get(
        f"{DISCORD_API_BASE}/channels/{config.DISCORD_CHANNEL_ID}/messages",
        headers=_headers(),
        params={"limit": 30},
        timeout=15,
    )
    recent.raise_for_status()
    bot_id = me.json()["id"]
    return any(is_todays_brief(m, bot_id, today) for m in recent.json())


def send_messages(chunks: list[str]) -> None:
    if not config.DISCORD_BOT_TOKEN or not config.DISCORD_CHANNEL_ID:
        raise RuntimeError("未設定 DISCORD_BOT_TOKEN 或 DISCORD_MORNING_BRIEF_CHANNEL_ID")
    for chunk in chunks:
        resp = requests.post(
            f"{DISCORD_API_BASE}/channels/{config.DISCORD_CHANNEL_ID}/messages",
            headers=_headers(),
            json={"content": chunk, "allowed_mentions": {"parse": []}},
            timeout=15,
        )
        resp.raise_for_status()
    print(f"[send] 已傳送 {len(chunks)} 則訊息到 Discord。")
