"""Private Rich Message transport and escaped Telegram HTML components."""

import logging
from html import escape
from typing import Any

from telegram import Bot, InputFile
from telegram.error import BadRequest, EndPointNotFound

log = logging.getLogger(__name__)


def button(label: str, data: str, style: str = "") -> str:
    attr = f' style="{style}"' if style else ""
    if not 1 <= len(data.encode()) <= 64:
        raise ValueError("Invalid callback length")
    return (
        f'<tg-button type="callback_data" data="{escape(data)}"{attr}>{escape(label)}</tg-button>'
    )


def copy(label: str, value: str) -> str:
    if not value or len(value.encode("utf-16-le")) > 512:
        return ""
    return f'<tg-button type="copy_text" text="{escape(value)}">{escape(label)}</tg-button>'


def row(*buttons: str) -> str:
    content = "".join(buttons)
    return f"<tg-button-row>{content}</tg-button-row>" if content else ""


def details(title: str, body: str, expanded: bool = False) -> str:
    attr = " open" if expanded else ""
    return f"<details{attr}><summary>{escape(title)}</summary>{body}</details>"


def table(*items: tuple[str, str]) -> str:
    cells = "".join(f"<tr><td>{escape(k)}</td><td>{escape(v)}</td></tr>" for k, v in items)
    return f"<table compact>{cells}</table>"


async def deliver(
    bot: Bot,
    user: int,
    html: str,
    *,
    message: int | None = None,
    protected: bool = False,
    preview: bytes | None = None,
) -> int | None:
    """Fall back only on explicit rejection. Never repeat an ambiguous network send."""
    if not isinstance(bot, Bot):
        return None
    content: dict[str, Any] = {"html": html, "skip_entity_detection": True}
    args: dict[str, Any] = {"rich_message": content}
    endpoint = "sendRichMessage"
    if message is not None:
        endpoint = "editMessageText"
        # PTB 22.8 requires a text argument but omits None on the wire.
    else:
        args["protect_content"] = protected
    if preview:
        args["preview"] = InputFile(preview, filename="preview.png")
        content["media"] = [
            {"id": "sample", "media": {"type": "photo", "media": "attach://preview"}}
        ]
    try:
        if message is not None:
            await bot.edit_message_text(
                text=None,  # type: ignore[arg-type]
                chat_id=user,
                message_id=message,
                api_kwargs=args,
            )
            return message
        result = await bot.do_api_request(endpoint, {"chat_id": user, **args})
        return int(result["message_id"])
    except (EndPointNotFound, BadRequest) as exc:
        if message is not None and "message is not modified" in str(exc).lower():
            return message
        log.warning("Rich panel rejected by Telegram (%s), using alternate layout", endpoint)
        return None
