"""Grouped, owner-only incident notifications. Delivery is best effort."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
from collections import defaultdict, deque
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

import httpx
from telegram import InlineKeyboardMarkup
from telegram.error import TelegramError

from telegram_share_bot.admin import Panel, code_block, copy_button
from telegram_share_bot.log_archive import positive
from telegram_share_bot.monitoring import DAY, ERRORS, Event

log = logging.getLogger(__name__)


@dataclass
class PollHealth:
    last: float = field(default_factory=time.monotonic)

    async def response(self, response: httpx.Response) -> None:
        if response.is_success:
            self.last = time.monotonic()


@dataclass
class Provider:
    failures: deque[float] = field(default_factory=lambda: deque(maxlen=100))
    streak: int = 0
    opened: float | None = None


class Incidents:
    def __init__(self, threshold: int = 5) -> None:
        self.threshold = threshold
        self.providers: dict[str, Provider] = defaultdict(Provider)
        self.active: set[str] = set()

    def request(self, e: Event) -> str | None:
        p = self.providers[e.provider]
        if e.stage in ERRORS:
            p.streak = 0
            while p.failures and e.at - p.failures[0] > 600:
                p.failures.popleft()
            p.failures.append(e.at)
            if p.opened is None and len(p.failures) >= self.threshold:
                p.opened = e.at
                return (
                    f"⚠ {e.provider} · {len(p.failures)} failures in 10 min\nLatest · {e.failure}"
                )
        elif e.stage == "complete" and p.opened is not None:
            p.streak += 1
            if p.streak >= 3:
                self.providers.pop(e.provider)
                return f"✅ {e.provider} recovered · 3 consecutive successful requests"
        return None

    def change(self, label: str, problem: bool) -> str | None:
        if problem and label not in self.active:
            self.active.add(label)
            return "⚠ " + label
        if not problem and label in self.active:
            self.active.remove(label)
            return "✅ Resolved · " + label
        return None


class Alerts:
    def __init__(self, panel: Panel, poll: PollHealth) -> None:
        self.panel = panel
        panel.history.outcomes = deque(maxlen=512)
        self.retry_after: dict[int, float] = {}
        self.poll = poll
        self.incidents = Incidents(min(100, positive("ALERT_FAILURE_COUNT", 5)))
        self.last_error = -1e9
        self.error_count = 0
        self.daily = os.getenv("ALERT_DAILY_SUMMARY", "false").lower() == "true"
        self.day = int(time.time() // DAY)
        self.queue_since: float | None = None
        self.marker = panel.history.path.with_name(".monitor-running")
        self.marked = False
        self.task: asyncio.Task[None] | None = None
        self.outbox: dict[int, deque[str]] = {user: deque(maxlen=20) for user in panel.users}

    def enqueue(self, text: str | None) -> None:
        if text:
            for messages in self.outbox.values():
                messages.append(text)

    def start_marker(self) -> None:
        try:
            self.marker.parent.mkdir(parents=True, exist_ok=True)
            if self.marker.exists():
                self.enqueue("⚠ Bot restarted after an unclean shutdown")
            else:
                self.marker.touch(exist_ok=False)
            self.marked = True
        except OSError:
            log.warning("Could not track monitoring startup")

    async def check(self) -> None:
        h = self.panel.history
        now = time.monotonic()
        for event in h.take_outcomes():
            self.enqueue(self.incidents.request(event))
        errors = self.panel.events.errors
        if errors > self.error_count and now - self.last_error >= 600:
            self.enqueue(
                f"⚠ {errors - self.error_count} application error(s) · see /admin → System"
            )
            self.last_error = now
            self.error_count = errors
        if any(e.stage == "queued" for e in h.activity()):
            if self.queue_since is None:
                self.queue_since = now
        else:
            self.queue_since = None
        self.enqueue(
            self.incidents.change(
                "Persistent media queue",
                self.queue_since is not None and now - self.queue_since >= 30,
            )
        )
        self.enqueue(
            self.incidents.change("No successful Telegram poll for 60s", now - self.poll.last >= 60)
        )
        if now - self.panel.started >= 30:
            self.enqueue(self.incidents.change("Monitoring storage unavailable", not h.available))
        try:
            usage = await asyncio.to_thread(shutil.disk_usage, h.path.parent)
            self.enqueue(self.incidents.change("Low disk space", usage.free < 512 * 1024**2))
        except OSError:
            pass
        day = int(time.time() // DAY)
        if self.daily and day != self.day and h.available:
            stats = await asyncio.to_thread(h.stats, (day - 1) * DAY, day * DAY)
            self.enqueue(
                f"Yesterday · UTC\n{sum(r[1] for r in stats)} requests · "
                f"{sum(r[3] for r in stats)} failed · {sum(r[5] for r in stats)} cache hits"
            )
            self.day = day

    async def deliver(self, bot: Any) -> None:
        for user, messages in self.outbox.items():
            if (
                not messages
                or user not in self.panel.users
                or self.retry_after.get(user, 0) > time.monotonic()
            ):
                continue
            try:
                async with asyncio.timeout(10):
                    await bot.send_message(
                        chat_id=user,
                        text=code_block("\n\n".join(messages)[:4000]),
                        parse_mode="HTML",
                        reply_markup=InlineKeyboardMarkup(
                            [
                                [
                                    copy_button(
                                        item, "Copy" if len(messages) == 1 else f"Copy alert {i}"
                                    )
                                ]
                                for i, item in enumerate(messages, 1)
                                if len(item) <= 256
                            ]
                        ),
                        protect_content=True,
                        disable_web_page_preview=True,
                    )
                messages.clear()
            except (TimeoutError, TelegramError):
                # Never report delivery failure through this same channel.
                self.retry_after[user] = time.monotonic() + 60
                log.debug("Monitoring notification deferred")

    async def run(self, bot: Any) -> None:
        self.poll.last = time.monotonic()
        await asyncio.to_thread(self.start_marker)
        while True:
            await asyncio.sleep(10)
            try:
                await self.check()
                await self.deliver(bot)
            except Exception:
                log.warning("Monitoring check failed", exc_info=True)

    async def close(self) -> None:
        if self.task:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
        if self.marked:
            with suppress(OSError):
                self.marker.unlink(missing_ok=True)
