"""Protected admin overview and expandable diagnostic snapshots."""

import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html import escape

from telegram_share_bot.monitoring import DAY, TERMINAL, VERSION, Event, History
from telegram_share_bot.rich import button, copy, details, row, table


@dataclass
class View:
    token: str
    html: str = ""
    actions: set[str] = field(default_factory=set)

    def action(self, label: str, key: str, style: str = "") -> str:
        self.actions.add(key)
        return button(label, f"adm:{self.token}:{key}", style)


def summary(e: Event) -> str:
    return (
        f"{e.op} · {e.provider} · {e.fmt} · {e.route} · {e.elapsed:.2f}s · "
        f"{e.stage if e.failure == 'none' else e.failure}"
    )


def dashboard(history: History, token: str) -> View:
    view = View(token)
    action = view.action
    now = time.time()
    stats = history.stats(now - now % DAY)
    count, completed, failed, cancelled, hits = [sum(r[i] for r in stats) for i in range(1, 6)]
    avg = sum(r[6] * r[1] for r in stats) / max(count, 1)
    events = history.activity()
    queued = sum(e.stage == "queued" for e in events)
    active = sum(e.stage not in TERMINAL and e.stage != "queued" for e in events)
    recent = history.search(issues=True, limit=2)
    parts = [f"<h2>Share Bot · v{escape(VERSION)}</h2><p>Private admin · Today · UTC</p>"]
    if not history.available:
        parts.append("<p>⚠ History unavailable</p>")
    else:
        parts.append(
            table(
                ("Requests", str(count)),
                ("Completed", str(completed)),
                ("Failed", str(failed)),
                ("Cancelled", str(cancelled)),
                ("Cache hits", str(hits)),
                ("Average", f"{avg:.1f}s"),
            )
        )
    parts.extend(
        [
            row(action("Statistics", "stats"), action("Requests", "list:0:0:-:-")),
            f"<hr/><h3>Live activity</h3><p>{active} processing · {queued} queued</p>",
            row(action("View live →", "live")),
            "<hr/><h3>Recent issues</h3>",
        ]
    )
    for e in recent:
        stamp = datetime.fromtimestamp(e.at, UTC).strftime("%d %b %H:%M")
        parts.extend(
            [
                f"<p><b>{escape(e.provider)} · {escape(e.fmt)}</b> · {stamp} UTC</p>"
                f"<p>{escape(e.failure)}</p>",
                row(action("Inspect →", f"op:{e.op}"), copy("Copy summary", summary(e))),
            ]
        )
    if not recent and history.available:
        parts.append("<p>No recent issues</p>")
    parts.extend(
        [
            row(action("All issues", "list:0:1:-:-"), action("Archive", "list:0:0:-:0")),
            row(action("System", "system"), action("Refresh", "home"), action("Close", "close")),
        ]
    )
    view.html = "".join(parts)
    return view


def diagnostic(history: History, token: str, op: str, back: str) -> View | None:
    events = history.search(op=op)
    report = history.diagnostic_report(op)
    if not events or not report:
        return None
    e = events[0]
    view = View(token)
    stamp = datetime.fromtimestamp(e.at, UTC).strftime("%d %b %Y · %H:%M:%S UTC")
    title = {"complete": "completed", "cache_send_failed": "failed"}.get(e.stage, e.stage)
    parts = [
        f"<h2>Request {escape(title)}</h2>"
        f"<p>{escape(e.provider)} · {escape(e.fmt)} · {escape(e.route)}</p>"
        f"<p>{stamp}</p><p>ID <code>{escape(op)}</code> · v{escape(e.version)}</p>"
    ]
    if e.source.startswith(("https://", "http://")):
        parts.append(
            row(
                f'<tg-button type="url" url="{escape(e.source)}">Open source</tg-button>',
                copy("Copy URL", e.source),
            )
        )
    chunks = re.split(
        r"\n(REQUEST|PROCESSING|FAILURE|SETTINGS|DELIVERY|DETAILS|ENVIRONMENT)\n", report
    )
    sections = dict(zip(chunks[1::2], chunks[2::2], strict=True))
    failure = sections.get("FAILURE", "")
    facts = sections.get("DETAILS", "")
    fields = [("Duration", f"{e.elapsed:.2f}s"), ("Cache", e.cache)]
    if e.failure != "none":
        fields.append(("Category", e.failure))
    for label in ("Last stage", "Retryable"):
        match = re.search(rf"^{label}: (.+)$", failure, re.M)
        if match:
            fields.append((label, match[1]))
    reasons = [
        line
        for line in (facts + "\n" + failure).splitlines()
        if line.startswith(
            ("yt-dlp:", "FxEmbed: post lookup", "Reason:", "Telegram:", "HTTP status:")
        )
    ]
    for reason in list(dict.fromkeys(reasons))[:3]:
        parts.append("<p>" + escape(reason) + "</p>")
    parts.append(table(*fields))
    for key, label in (
        ("PROCESSING", "Processing timeline"),
        ("DETAILS", "Processing details"),
        ("FAILURE", "Exception chain"),
        ("REQUEST", "Request and media"),
        ("SETTINGS", "Request settings"),
        ("DELIVERY", "Delivery"),
        ("ENVIRONMENT", "Environment"),
    ):
        value = sections.get(key, "").strip()
        if value:
            if len(value) > 1200:
                value = value[:1150] + "… (see full report)"
            parts.append(details(label, "<pre>" + escape(value) + "</pre>", key == "PROCESSING"))
    parts.extend(
        [
            row(
                copy(
                    "Copy summary",
                    (summary(e) + " · " + reasons[0] if reasons else summary(e))[:240],
                ),
                copy("Copy ID", op),
            ),
            row(
                view.action("Full report", "report:" + op),
                view.action("Download .txt", "file:" + op),
            ),
            row(
                view.action("← Results", back) if back != "home" else "",
                view.action("← Overview", "home"),
            ),
        ]
    )
    view.html = "".join(parts)
    return view
