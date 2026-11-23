"""to-do-list → Google 日曆：不碰網路的純邏輯，方便用 pytest 測。

流程：
1. build_system_prompt(sent_date)：給 LLM 一張「從發文日起 21 天」的日期對照表，
   讓「這周三」「明天」這種相對說法有明確答案（以「發文那天」為基準，不是以同步那天）。
2. parse_llm_output(raw, sent_date)：檢查 LLM 回的 JSON，不合理就回傳 None。
3. event_body(...)：組成 Google Calendar API 的 event。
4. 標題格式修正：日曆上自己建的行程，標題不符合晨報格式（`類型 課名 內容`）就改。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

from .classify import MANUAL_RE

WEEKDAYS = "一二三四五六日"
DONE_EMOJI = "✅"  # 已建立行程
SKIP_EMOJI = "❓"  # 看不出日期，不建立；之後也不再重試
DEFAULT_DURATION = timedelta(hours=1)
TABLE_DAYS = 21
# 這個時間以前的訊息一律不碰（同步功能 2026-11-23 才開始用，舊訊息是別的用途）
CUTOFF = datetime(2026, 11, 22, 16, 0, tzinfo=timezone.utc)

TITLE_RULES = """標題格式（使用者的晨報系統要求）：
- `類型 課名 內容`，類型只能是 作業／考試／專題／其他，中間用半形空格分隔。
- 只有明確是作業、考試（小考、段考、期中、期末等）或專題，而且看得出課名時，才用 作業／考試／專題，
  課名照使用者寫的簡稱（例：「週五計結小考」→「考試 計結 小考」；「下周一交計網HW3」→「作業 計網 HW3」）。
- 其他所有情況（包含提到作業但沒寫課名）一律用 `其他 內容`，不寫課名、不自己猜課名
  （例：「這周三中午12.要去領蛋糕」→「其他 領蛋糕」；「會議」→「其他 會議」）。
- 內容要簡短，去掉日期、時間和「要去」「記得」「要」等贅字。"""


@dataclass(frozen=True)
class ParsedEvent:
    title: str
    day: date
    start: time | None  # None = 全天
    end: time | None


def date_table(sent_date: date, days: int = TABLE_DAYS) -> str:
    """一行一天：2026-11-25（週三，本週）。週一為一週的開始。"""
    week_start = sent_date - timedelta(days=sent_date.weekday())
    lines = []
    for i in range(days):
        d = sent_date + timedelta(days=i)
        week_offset = (d - week_start).days // 7
        week_label = {0: "本週／這周", 1: "下週／下周", 2: "下下週"}.get(week_offset, "")
        rel = {0: "今天", 1: "明天", 2: "後天"}.get(i, "")
        tags = "，".join(t for t in (f"週{WEEKDAYS[d.weekday()]}", week_label, rel) if t)
        lines.append(f"{d.isoformat()}（{tags}）")
    return "\n".join(lines)


def build_system_prompt(sent_date: date) -> str:
    return f"""你負責把使用者在待辦頻道打的一則訊息轉成行事曆行程。時區是台北。
訊息是在 {sent_date.isoformat()}（週{WEEKDAYS[sent_date.weekday()]}）發的，所有相對日期都以這天為準。
日期對照表（「這周三」就是標「本週」的週三，「下周三」就是標「下週」的週三）：
{date_table(sent_date)}

規則：
- 時間：「中午12」「中午12.」= 12:00；「下午3」= 15:00；「晚上7點半」= 19:30；「早上9」= 09:00。
  「12.」「3.」後面的點只是標點，不是小數。
- 只有開始時間就把 end 設成 null。沒有時間就 start、end 都是 null（全天行程）。
- 只寫「週三」沒寫本週／下週：選對照表中最近、而且不早於發文日的那個週三。
- 寫了具體日期（例如 12/3、12月3號）就用那天；年份選不早於發文日的最近一次。
- 完全看不出日期的（例如「買牙膏」），is_event 設 false。

{TITLE_RULES}

只回傳 JSON，格式：
{{"is_event": true, "title": "其他 領蛋糕", "date": "YYYY-MM-DD", "start": "HH:MM" 或 null, "end": "HH:MM" 或 null}}"""


def is_well_formed(title: str) -> bool:
    return bool(MANUAL_RE.match(" ".join((title or "").split())))


def fallback_title(text: str) -> str:
    """LLM 給的標題不合格式時的保底：一律當「其他」。"""
    text = " ".join((text or "").split()) or "（無標題）"
    return text if is_well_formed(text) else f"其他 {text}"


TITLE_FIX_PROMPT = f"""你負責把行事曆上一個行程的標題改成符合格式的標題，意思不要變。
{TITLE_RULES}

只回傳 JSON：{{"title": "其他 會議"}}"""


def parse_title_fix(raw: dict, original: str) -> str:
    title = " ".join(str((raw or {}).get("title") or "").split())
    return title[:100] if is_well_formed(title) else fallback_title(original)


def _parse_hhmm(value) -> time | None:
    if value in (None, ""):
        return None
    text = str(value).strip()
    parts = text.split(":")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        raise ValueError(f"時間格式不對：{value!r}")
    h, m = int(parts[0]), int(parts[1])
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError(f"時間超出範圍：{value!r}")
    return time(h, m)


def parse_llm_output(raw: dict, sent_date: date) -> ParsedEvent | None:
    """不是行程、或內容不合理就回傳 None。"""
    if not isinstance(raw, dict) or not raw.get("is_event"):
        return None
    title = str(raw.get("title") or "").strip()
    if not title:
        return None
    try:
        day = date.fromisoformat(str(raw.get("date")))
        start = _parse_hhmm(raw.get("start"))
        end = _parse_hhmm(raw.get("end"))
    except (TypeError, ValueError):
        return None
    # 日期要落在「發文前一天 ~ 一年內」，超出多半是 LLM 算錯
    if not (sent_date - timedelta(days=1) <= day <= sent_date + timedelta(days=366)):
        return None
    if start is None:
        end = None
    elif end is not None and end <= start:
        end = None
    return ParsedEvent(title=fallback_title(title)[:100], day=day, start=start, end=end)


def event_body(ev: ParsedEvent, tz, message_id: str, message_link: str, original_text: str) -> dict:
    body = {
        "summary": ev.title,
        "description": f"從 Discord #to-do-list 自動建立\n原文：{original_text}\n{message_link}",
        "extendedProperties": {"private": {"discord_message_id": message_id}},
    }
    if ev.start is None:
        body["start"] = {"date": ev.day.isoformat()}
        body["end"] = {"date": (ev.day + timedelta(days=1)).isoformat()}
    else:
        start_dt = datetime.combine(ev.day, ev.start, tzinfo=tz)
        end_dt = datetime.combine(ev.day, ev.end, tzinfo=tz) if ev.end else start_dt + DEFAULT_DURATION
        body["start"] = {"dateTime": start_dt.isoformat(), "timeZone": "Asia/Taipei"}
        body["end"] = {"dateTime": end_dt.isoformat(), "timeZone": "Asia/Taipei"}
    return body


def is_handled(message: dict) -> bool:
    """已經有 ✅ 或 ❓ 反應的訊息就跳過（不管是 bot 還是使用者帳號按的——之前 Claude 排程用使用者帳號按過）。"""
    for reaction in message.get("reactions") or []:
        if (reaction.get("emoji") or {}).get("name") in (DONE_EMOJI, SKIP_EMOJI) and reaction.get("count", 1) > 0:
            return True
    return False


def is_after_cutoff(message: dict) -> bool:
    return datetime.fromisoformat(message["timestamp"]) >= CUTOFF


def describe(ev: ParsedEvent) -> str:
    when = f"{ev.day.month}/{ev.day.day}（週{WEEKDAYS[ev.day.weekday()]}）"
    if ev.start:
        when += f" {ev.start.strftime('%H:%M')}"
        if ev.end:
            when += f"–{ev.end.strftime('%H:%M')}"
    else:
        when += " 全天"
    return f"{when} {ev.title}"
