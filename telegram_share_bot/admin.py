"""Owner-only Telegram monitoring. Never read arbitrary logs or accept paths."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
import shutil
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html import escape
from typing import Any

from telegram import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.constants import ChatType
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from telegram_share_bot import rich, rich_admin
from telegram_share_bot.monitoring import DAY, TERMINAL, VERSION, Event, History

audit = logging.getLogger("telegram_share_bot.admin.audit")
Button = tuple[str, str]
Rows = list[list[Button]]
HOME = ("← Overview", "home")


def code_block(text: str) -> str:
    return f"<pre>{escape(text, quote=False)}</pre>"


def copy_button(text: str, label: str = "Copy") -> InlineKeyboardButton:
    return InlineKeyboardButton(label, copy_text=CopyTextButton(text))


def formatted(key: str, text: str) -> str:
    if key.startswith(("list:", "warnings:")) or key == "live":
        title, _, entries = text.partition("\n\n")
        return (
            escape(title) + "\n\n" + "\n".join(code_block(entry) for entry in entries.split("\n\n"))
        )
    if key.startswith("op:"):
        details, _, timeline = text.partition("\n\nDiagnostics · elapsed since start\n")
        if timeline:
            return (
                escape(details) + "\n\nDiagnostics · elapsed since start\n" + code_block(timeline)
            )
    return escape(text)


def owners() -> frozenset[int]:
    raw = os.getenv("ADMIN_USER_IDS", "").strip()
    if not raw:
        return frozenset()
    values = [v.strip() for v in raw.split(",")]
    if not all(re.fullmatch(r"[1-9][0-9]{0,15}", v) for v in values):
        audit.warning("Invalid ADMIN_USER_IDS, administration disabled")
        return frozenset()
    return frozenset(map(int, values))


def stamp(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%d %b %H:%M:%S")


def summary(e: Event) -> str:
    status = e.stage if e.failure == "none" else e.failure
    return f"{stamp(e.at)} · {e.provider} · {e.fmt}\n{status} · {e.elapsed:.1f}s · {e.route}"


@dataclass
class Session:
    token: str = field(default_factory=lambda: secrets.token_hex(6))
    message: int = 0
    expires: float = field(default_factory=lambda: time.monotonic() + 900)
    actions: set[str] = field(default_factory=set)
    live: asyncio.Task[None] | None = None
    back: str = "home"
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def keyboard(self, rows: Rows, text: str = "") -> InlineKeyboardMarkup:
        self.actions = {key for row in rows for _, key in row}
        keyboard = [
            [
                InlineKeyboardButton(label, callback_data=f"adm:{self.token}:{key}")
                for label, key in row
            ]
            for row in rows
        ]
        if text:
            if len(text) <= 256:
                button = copy_button(text)
            else:
                self.actions.add("copy")
                button = InlineKeyboardButton(
                    "Send copyable code block", callback_data=f"adm:{self.token}:copy"
                )
            keyboard.insert(max(0, len(keyboard) - 1), [button])
        return InlineKeyboardMarkup(keyboard)

    def stop(self) -> None:
        if self.live:
            self.live.cancel()
            self.live = None


class SystemEvents(logging.Handler):
    """Expose event categories and code locations only, never raw arguments."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.entries: deque[str] = deque(maxlen=100)
        self.errors = 0

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno >= logging.ERROR:
            self.errors += 1
        category = record.funcName or "unknown"
        if record.exc_info and record.exc_info[0]:
            category = record.exc_info[0].__name__
        elif record.msg == "Telegram polling failure (%s)":
            category = "Polling failure"
        elif record.name == audit.name:
            category = "Denied or expired access"
        elif record.msg == "%s%s":
            category = "Request warning · see Issues"
        self.entries.appendleft(
            f"{stamp(record.created)} · {record.levelname} · {record.module}:{record.lineno}"
            f"\n{category}"
        )

    def recent(self) -> list[str]:
        self.acquire()
        try:
            return list(self.entries)
        finally:
            self.release()


class Panel:
    def __init__(self, users: frozenset[int], history: History) -> None:
        self.events = SystemEvents()
        self.users = users
        self.history = history
        self.sessions: dict[int, Session] = {}
        self.started = time.monotonic()

    def authorized(self, update: Update) -> int | None:
        user, chat = update.effective_user, update.effective_chat
        if (
            user
            and chat
            and chat.type == ChatType.PRIVATE
            and chat.id == user.id
            and user.id in self.users
            and not user.is_bot
        ):
            return user.id
        return None

    def page(self, session: Session, key: str) -> tuple[str, Rows]:
        h = self.history
        now = time.time()
        today = now - now % DAY
        rows: Rows = []
        if key in ("home", "stats", "week", "month"):
            days = {"week": 7, "month": 30}.get(key, 1)
            stats = h.stats(today - (days - 1) * DAY)
            count = sum(r[1] for r in stats)
            ok, failed, cancelled, hits = [sum(r[i] for r in stats) for i in (2, 3, 4, 5)]
            avg = sum(r[6] * r[1] for r in stats) / max(1, count)
            period = "Today" if days == 1 else f"Last {days} days"
            text = (
                f"Share Bot · v{VERSION}\n{period} · UTC\n\n"
                f"{count} requests · {ok} completed\n{failed} failed · {cancelled} cancelled\n"
                f"{hits} cache hits · {avg:.1f}s average"
            )
            if not h.available:
                text += "\n⚠ History unavailable"
            if key == "home":
                current = h.activity()
                active = sum(e.stage not in TERMINAL for e in current)
                queued = sum(e.stage == "queued" for e in current)
                text += f"\n{active} in progress · {queued} queued"
                rows = [
                    [("Requests", "list:0:0:-:-"), ("Issues", "list:0:1:-:-")],
                    [("Statistics", "stats"), ("System", "system")],
                    [("Live activity", "live"), ("Archive", "list:0:0:-:0")],
                    [("Refresh", "home"), ("Close", "close")],
                ]
            else:
                text += "\n\n" + "\n".join(
                    f"{r[0]} · {r[1]} requests · {r[3]} failed · {r[6]:.1f}s" for r in stats
                )
                rows = [[("Today", "stats"), ("7 days", "week"), ("30 days", "month")], [HOME]]
            return text, rows
        if key == "system":
            try:
                free = f"{shutil.disk_usage(h.path.parent).free / 1024**3:.2f} GiB"
            except OSError:
                free = "Unavailable"
            text = (
                f"System · v{VERSION}\nStarted {stamp(h.started)} UTC\n"
                f"Uptime {int((time.monotonic() - self.started) / 60)} min\n"
                f"Free storage {free}\nHistory {'online' if h.available else 'unavailable'}\n"
                f"Unwritten events {h.dropped}\nRetention {h.days} days · {h.rows} requests"
            )
            return text, [[("Warnings & errors", "warnings:0")], [("Refresh", "system"), HOME]]
        if key.startswith("warnings:"):
            offset = int(key.split(":")[1])
            entries = self.events.recent()
            lines = entries[offset : offset + 10]
            if offset + 10 < len(entries):
                rows.append([("Older", f"warnings:{offset + 10}")])
            rows.append([("Latest", "warnings:0"), HOME])
            return "System events · UTC\n\n" + ("\n\n".join(lines) or "No warnings"), rows
        if key == "live":
            items = h.activity()[:8]
            return (
                "Live activity · UTC · 5 min\n\n"
                + ("\n\n".join(map(summary, items)) or "No recent requests"),
                [[("Pause", "pause"), HOME]],
            )
        if key.startswith("op:"):
            op = key.split(":")[1]
            found = h.search(op=op)
            if not found:
                return "Request expired.", [[HOME]]
            e = found[0]
            text = (
                f"UTC · {summary(e)}\n\nID {e.op} · v{e.version}\nCache {e.cache}\n"
                f"{e.result}\n{e.source}\n\nDiagnostics · elapsed since start\n"
                f"{e.timeline or 'Timeline expired'}"
            )
            if h.diagnostic_report(op):
                rows.append(
                    [("Diagnostic report", f"report:{op}"), ("Download .txt", f"file:{op}")]
                )
            else:
                text += "\nNo diagnostic snapshot retained."
            rows.append([("← Results", session.back), HOME])
            return text, rows
        if key.startswith("filter:"):
            _, issues, day = key.split(":")
            buttons = [(p, f"list:0:{issues}:{p}:{day}") for p, *_ in h.stats(now - h.days * DAY)]
            rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
            return "Filter by provider", [*rows, [("All", f"list:0:{issues}:-:{day}"), HOME]]
        if not key.startswith("list:"):
            return "Monitoring closed.", []
        session.back = key
        _, page, issues, provider, day = key.split(":")
        index = int(page)
        begin = today - int(day) * DAY if day != "-" else 0
        events = h.search(
            since=begin,
            until=begin + DAY if begin else now + 1,
            issues=issues == "1",
            provider="" if provider == "-" else provider,
            offset=index * 5,
        )
        title = "Issues" if issues == "1" else "Requests"
        title += f" · {provider}" if provider != "-" else ""
        if begin:
            title += " · " + datetime.fromtimestamp(begin, UTC).date().isoformat()
        text = f"{title} · UTC · page {index + 1}\n\n"
        text += (
            "\n\n".join(f"{i}. {summary(e)}" for i, e in enumerate(events[:5], 1)) or "No results"
        )
        if events:
            rows.append([(str(i), f"op:{e.op}") for i, e in enumerate(events[:5], 1)])
        nav = []
        if index:
            nav.append(("← Previous", f"list:{index - 1}:{issues}:{provider}:{day}"))
        if len(events) > 5:
            nav.append(("Next →", f"list:{index + 1}:{issues}:{provider}:{day}"))
        if nav:
            rows.append(nav)
        if begin:
            dates = []
            if int(day) + 1 < h.days:
                dates.append(("Older", f"list:0:{issues}:{provider}:{int(day) + 1}"))
            if int(day):
                dates.append(("Newer", f"list:0:{issues}:{provider}:{int(day) - 1}"))
            if dates:
                rows.append(dates)
        rows.extend([[("Filter", f"filter:{issues}:{day}"), ("Refresh", key)], [HOME]])
        return text, rows

    async def open(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = self.authorized(update)
        if user is None:
            audit.warning("Denied monitoring request")
            return
        audit.info("Opened private monitoring panel")
        session = Session()
        previous = self.sessions.get(user)
        if previous:
            previous.stop()
        self.sessions[user] = session
        if await self.rich_page(context.bot, user, session, "home"):
            return
        text, rows = await asyncio.to_thread(self.page, session, "home")
        sent = await context.bot.send_message(
            chat_id=user, text=text, reply_markup=session.keyboard(rows), protect_content=True
        )
        session.message = sent.message_id

    async def rich_page(self, bot: Any, user: int, s: Session, key: str) -> bool:
        view: rich_admin.View | None
        if key == "home":
            view = await asyncio.to_thread(rich_admin.dashboard, self.history, s.token)
        elif key.startswith("op:"):
            view = await asyncio.to_thread(
                rich_admin.diagnostic, self.history, s.token, key.split(":")[1], s.back
            )
            if view is None:
                return False
        else:
            return False
        sent = await rich.deliver(bot, user, view.html, message=s.message or None, protected=True)
        if sent is None:
            return False
        s.message = sent
        s.actions = view.actions
        if key == "home":
            s.back = "home"
        return True

    async def refresh(self, bot: Any, user: int, s: Session, key: str) -> None:
        if await self.rich_page(bot, user, s, key):
            return
        text, rows = await asyncio.to_thread(self.page, s, key)
        try:
            await bot.edit_message_text(
                chat_id=user,
                message_id=s.message,
                text=formatted(key, text),
                parse_mode="HTML",
                disable_web_page_preview=True,
                reply_markup=s.keyboard(
                    rows,
                    text if key not in {"home", "close"} and not key.startswith("filter:") else "",
                ),
            )
        except BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise

    async def live_updates(self, bot: Any, user: int, s: Session) -> None:
        end = min(s.expires, time.monotonic() + 300)
        last = self.history.activity()
        try:
            while time.monotonic() < end:
                await asyncio.sleep(min(5, max(0, end - time.monotonic())))
                if self.sessions.get(user) is not s or user not in self.users:
                    return
                current = self.history.activity()
                if current != last and time.monotonic() < end:
                    await self.refresh(bot, user, s, "live")
                    last = current
            await self.refresh(bot, user, s, "home" if time.monotonic() < s.expires else "close")
        except TelegramError:
            audit.warning("Live panel unavailable")

    async def callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        if not q:
            return
        user = self.authorized(update)
        s = self.sessions.get(user or 0)
        prefix, _, key = (q.data or "").removeprefix("adm:").partition(":")
        if (
            user is None
            or s is None
            or prefix != s.token
            or not q.message
            or q.message.message_id != s.message
            or time.monotonic() >= s.expires
            or key not in s.actions
        ):
            audit.warning("Denied or expired monitoring callback")
            await q.answer("Unavailable or expired", show_alert=True)
            return
        await q.answer()
        async with s.lock:
            if self.sessions.get(user) is not s or key not in s.actions:
                return
            audit.info("Monitoring view %s", key.split(":")[0])
            # Use the exact snapshot the admin tapped, even if live data has advanced.
            displayed = q.message.text if isinstance(q.message, Message) else None
            if key.startswith(("report:", "file:")):
                op = key.split(":")[1]
                report = await asyncio.to_thread(self.history.diagnostic_report, op)
                if not report:
                    await self.refresh(context.bot, user, s, f"op:{op}")
                    return
                if key.startswith("file:") or len(report.encode("utf-16-le")) > 8000:
                    await context.bot.send_document(
                        chat_id=user,
                        document=report.encode("utf-8"),
                        filename=f"diagnostic_{op}.txt",
                        disable_notification=True,
                        protect_content=False,
                    )
                else:
                    await context.bot.send_message(
                        chat_id=user,
                        text=code_block(report),
                        parse_mode="HTML",
                        disable_notification=True,
                        protect_content=False,
                    )
                return
            if key == "copy":
                if displayed:
                    await context.bot.send_message(
                        chat_id=user,
                        text=code_block(displayed),
                        parse_mode="HTML",
                        protect_content=False,
                        disable_notification=True,
                    )
                return
            s.stop()
            if key == "pause":
                await q.edit_message_reply_markup(
                    reply_markup=s.keyboard([[("Resume", "live"), HOME]], displayed or "")
                )
                return
            await self.refresh(context.bot, user, s, key)
            if key == "live":
                s.live = asyncio.create_task(self.live_updates(context.bot, user, s))
            if key == "close":
                self.sessions.pop(user, None)
