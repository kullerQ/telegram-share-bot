"""Private preference panels with inline controls and a local sample post."""

import asyncio
import io
import logging
import tempfile
import threading
import time
from functools import lru_cache
from html import escape
from pathlib import Path

from telegram import Bot

from telegram_share_bot.config import Settings
from telegram_share_bot.media.models import DownloadError
from telegram_share_bot.media.x_render import Layout
from telegram_share_bot.media.x_source import Post, Snapshot
from telegram_share_bot.rich import button, deliver, details, row
from telegram_share_bot.storage.user_settings import CaptionPreference, UserSharingSettings

from .preferences import X_OPTIONS, _selected_caption

SAMPLE = {
    "en": "A quiet morning by the sea.",
    "pl": "Spokojny poranek nad morzem.",
    "uk": "Тихий ранок біля моря.",
    "ru": "Тихое утро у моря.",  # noqa: RUF001
    "de": "Ein ruhiger Morgen am Meer.",
    "fr": "Un matin calme au bord de la mer.",
    "es": "Una mañana tranquila junto al mar.",
    "it": "Una mattina tranquilla al mare.",
    "pt": "Uma manhã tranquila à beira-mar.",
    "tr": "Deniz kenarında sakin bir sabah.",  # noqa: RUF001
    "ar": "صباح هادئ على شاطئ البحر.",
    "cs": "Klidné ráno u moře.",
    "nl": "Een rustige ochtend aan zee.",
    "hi": "समुद्र किनारे एक शांत सुबह।",
    "ja": "静かな海辺の朝。",
    "ko": "바닷가의 조용한 아침.",
    "sv": "En lugn morgon vid havet.",
    "zh-cn": "海边宁静的早晨。",
    "he": "בוקר שקט ליד הים.",
    "th": "เช้าที่เงียบสงบริมทะเล.",
}


@lru_cache(maxsize=32)
def preview(theme: str, display: str, language: str) -> bytes:
    translation = SAMPLE.get(language, "") if language != "fr" and display != "original" else ""
    post = Post(
        "Coast Notes",
        "coast_example",
        "",
        False,
        SAMPLE["fr"],
        translation,
        "French",
        1797063300,
        (12400, 12, 48, 326, 19),
        (),
    )
    with tempfile.TemporaryDirectory() as folder:
        layout = Layout(
            Snapshot((post,), theme, display, language),
            Path(folder),
            time.monotonic() + 8,
            threading.Event(),
        )
        buf = io.BytesIO()
        layout.compose().convert("RGB").save(buf, "PNG")
        return buf.getvalue()


def render(
    user: int, p: UserSharingSettings, settings: Settings, panel: str, image: bool = False
) -> str:
    def action(label: str, key: str, style: str = "") -> str:
        return button(label, f"settings:{user}:{key}", style)

    def options(field: str, selected: str, values: dict[str, str]) -> str:
        return row(
            *(
                action(
                    ("✓ " if k == selected else "") + label,
                    field + ":" + k,
                    "primary" if k == selected else "",
                )
                for k, label in values.items()
            )
        )

    close = action("Close", "menu:close")
    if panel == "confirm":
        return (
            "<h2>Reset preferences?</h2><p>Restore default sharing and X post settings.</p>"
            + row(
                action("Keep settings", "menu:main"),
                action("Reset defaults", "all:reset", "danger"),
            )
        )
    langs = X_OPTIONS["x_language"]
    language = escape(langs.get(p.x_language, "English"))
    if panel == "main":
        q = p.video_quality.value
        cap = (_selected_caption(p, settings) or CaptionPreference.OFF).value
        fmt = p.default_format.value if p.default_format else "unspecified"
        desc = {
            "auto-best": "Adapts to the source and download speed.",
            "source-best": "Tries the highest available quality.",
            "balanced": "Smaller downloads with good picture quality.",
        }
        captions = {
            "custom": "Uses the text you add after a link.",
            "media-title": "Links the title to the source unless you add text.",
            "off": "Sends media without a caption.",
        }
        fmt_desc = (
            "Choose each time in direct messages."
            if fmt == "unspecified"
            else f"Direct links send {fmt} automatically."
        )
        x = escape(p.x_theme.title() + " · " + p.x_display.title()) + (
            " · " + language if p.x_display != "original" else ""
        )
        return "".join(
            [
                "<h2>⚙️ Settings</h2><p>Changes save automatically.</p><hr/><h3>Video quality</h3>",
                options(
                    "quality",
                    q,
                    {"auto-best": "Auto", "source-best": "Best", "balanced": "Balanced"},
                ),
                f"<p>{desc[q]}</p><hr/><h3>Caption</h3>",
                options(
                    "caption", cap, {"custom": "Custom", "media-title": "Media title", "off": "Off"}
                ),
                f"<p>{captions[cap]}</p><hr/><h3>Default format</h3>",
                options("format", fmt, {"unspecified": "Ask", "video": "Video", "audio": "Audio"}),
                f"<p>{fmt_desc}</p><hr/><h3>X Posts</h3><p>{x}</p>",
                row(action("Configure X posts →", "menu:x")),
                details(
                    "How these settings work",
                    "<p>Quality and captions apply to your shares. "
                    "Default format only affects direct messages. "
                    "Inline sharing still offers available formats.</p>",
                ),
                row(action("Reset defaults", "menu:confirm", "danger"), close),
            ]
        )
    parts = [
        "<h2>X Post settings</h2><p>For rendered posts.</p><hr/><h3>Appearance</h3>",
        options("x_theme", p.x_theme, X_OPTIONS["x_theme"]),
        "<h3>Translation</h3>",
        options("x_display", p.x_display, X_OPTIONS["x_display"]),
    ]
    if p.x_display != "original":
        expanded = panel in {"languages", "more"}
        parts += [
            "<p>Falls back to the original if unavailable.</p><h3>Translation language</h3>",
            row(
                action(
                    language + (" ▴" if expanded else " ▾"),
                    "menu:x" if expanded else "menu:languages",
                )
            ),
        ]
        if expanded:
            items = list(langs.items())
            parts.extend(
                options("x_language", p.x_language, dict(items[i : i + 2]))
                for i in range(0, len(items), 2)
            )
    text = [SAMPLE["fr"]]
    if p.x_display != "original" and p.x_language != "fr":
        if p.x_display == "translated":
            text.clear()
        text.append(SAMPLE.get(p.x_language, SAMPLE["en"]))
    sample = (
        '<img src="tg://photo?id=sample"/>'
        if image
        else "<p>"
        + escape(p.x_theme.title())
        + " · Coast Notes</p>"
        + "".join("<p>" + escape(t) + "</p>" for t in text)
    )
    parts.extend(
        [details("Post preview", sample, True), row(action("← Settings", "menu:main"), close)]
    )
    return "".join(parts)


async def show(
    bot: Bot,
    user: int,
    p: UserSharingSettings,
    settings: Settings,
    panel: str = "main",
    message: int | None = None,
) -> bool:
    if panel == "x":
        try:
            image = await asyncio.to_thread(preview, p.x_theme, p.x_display, p.x_language)
        except (OSError, DownloadError, TimeoutError):
            logging.getLogger(__name__).warning("X sample preview unavailable")
        else:
            if await deliver(
                bot, user, render(user, p, settings, panel, True), message=message, preview=image
            ):
                return True
    return bool(await deliver(bot, user, render(user, p, settings, panel), message=message))
