"""Public X post snapshots and bounded attachment downloads."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from yt_dlp.jsinterp import js_number_to_string

from telegram_share_bot.diagnostics import record
from telegram_share_bot.media.models import DownloadError, MediaFormat
from telegram_share_bot.media.network import GuardedAsyncHTTPTransport
from telegram_share_bot.platforms.urls import has_url_credentials, x_target
from telegram_share_bot.storage.user_settings import UserSharingSettings

MAX_ATTACHMENTS = 20
UNAVAILABLE = "This X post is unavailable. Check that the post is public."
TEMPORARY = "Could not load this X post right now. Try again or choose Video or Audio."


@dataclass(frozen=True)
class Attachment:
    kind: str
    identity: str
    url: str = field(repr=False)


@dataclass(frozen=True)
class Poll:
    choices: tuple[tuple[str, int], ...]
    status: str

    @property
    def votes(self) -> int:
        return sum(count for _, count in self.choices)


def _parse_poll(data: object) -> Poll | None:
    if not isinstance(data, dict):
        return None
    items = data.get("choices")
    if not isinstance(items, list) or not 2 <= len(items) <= 4:
        return None
    choices = []
    for item in items:
        if not isinstance(item, dict):
            return None
        label, votes = item.get("label"), item.get("count")
        if not isinstance(label, str) or not label.strip() or len(label) > 256:
            return None
        if type(votes) is not int or not 0 <= votes < 2**63:
            return None
        choices.append((" ".join(label.split()), votes))
    status = data.get("time_left_en")
    if not isinstance(status, str) or len(status) > 80:
        status = ""
    return Poll(tuple(choices), status.strip())


@dataclass(frozen=True)
class Post:
    author: str
    handle: str
    avatar: str
    verified: bool
    text: str
    translation: str
    source_language: str
    timestamp: int
    counts: tuple[int | None, ...]
    media: tuple[Attachment, ...]
    poll: Poll | None = None
    affiliation: str = ""


@dataclass(frozen=True)
class Snapshot:
    posts: tuple[Post, ...]
    theme: str
    display: str
    language: str
    photo_index: int = 0

    @property
    def key(self) -> str:
        # Exclude expiring CDN query strings. Include every visible value and media order.
        visible = self.posts[0].media[self.photo_index - 1] if self.photo_index else self
        version = "x1-" if self.photo_index else "x3-"
        return version + hashlib.sha256(repr(visible).encode()).hexdigest()[:32]


def client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=GuardedAsyncHTTPTransport(),
        trust_env=False,
        follow_redirects=False,
        timeout=12,
        headers={"User-Agent": "Mozilla/5.0 (compatible; TelegramShareBot/1.0)"},
    )


def parse_post(data: dict[str, Any], language: str) -> Post:
    author = data.get("author") or {}
    if data.get("type") != "status" or not author.get("screen_name") or author.get("protected"):
        raise DownloadError(UNAVAILABLE)
    translation = data.get("translation") or {}
    if not language or translation.get("target_lang") != language or language == data.get("lang"):
        translation = {}
    attachments: list[Attachment] = []
    for item in (data.get("media") or {}).get("all") or []:
        kind = item["type"]
        if len(attachments) >= MAX_ATTACHMENTS:
            raise DownloadError(
                f"Cannot render more than {MAX_ATTACHMENTS} attachments per X post."
            )
        if kind not in {"video", "gif", "photo", "animated_gif"}:
            raise DownloadError("Unsupported X attachment.")
        url = item["url"]
        if kind != "photo" and ".mp4" not in urlsplit(url).path.lower():
            url = next(
                (x["url"] for x in item.get("formats", []) if x.get("container") == "video/mp4"),
                url,
            )
        attachments.append(Attachment(kind, str(item.get("id") or urlsplit(url).path), url))
    counts = tuple(
        data.get(k) if isinstance(data.get(k), int) else None
        for k in ("views", "replies", "reposts", "likes", "bookmarks")
    )
    return Post(
        str(author.get("name") or author["screen_name"]),
        author["screen_name"],
        author.get("avatar_url") or "",
        bool((author.get("verification") or {}).get("verified")),
        data.get("text") or "",
        translation.get("text") or "",
        translation.get("source_lang_en") or data.get("lang") or "",
        int(data.get("created_timestamp") or 0),
        counts,
        tuple(attachments),
        _parse_poll(data.get("poll")),
    )


async def _lookup(
    c: httpx.AsyncClient, post_id: str, language: str, *, max_bytes: int = 2_000_000
) -> dict[str, Any]:
    url = "https://api.fxtwitter.com/2/status/" + post_id
    async with c.stream("GET", url, params={"lang": language} if language else {}) as response:
        if response.status_code == 404:
            record("FxEmbed: post lookup HTTP 404")
            raise DownloadError(UNAVAILABLE)
        response.raise_for_status()
        payload = bytearray()
        async for part in response.aiter_bytes():
            if len(payload) + len(part) > max_bytes:
                raise DownloadError(UNAVAILABLE)
            payload.extend(part)
    data = json.loads(payload)["status"]
    if not isinstance(data, dict) or str(data.get("id")) != post_id:
        raise DownloadError(UNAVAILABLE)
    return data


async def thumbnail_candidate(c: httpx.AsyncClient, post_id: str, max_bytes: int) -> str | None:
    """Return a public attachment candidate for the preview resolver to validate."""
    data = await _lookup(c, post_id, "", max_bytes=max_bytes)
    if data.get("type") != "status" or (data.get("author") or {}).get("protected"):
        return None
    for item in (data.get("media") or {}).get("all") or []:
        image = item.get("url") if item.get("type") == "photo" else item.get("thumbnail_url")
        if isinstance(image, str) and image:
            return image
    return None


def _x_syndication_token(status_id: str) -> str:
    """Generate the short token used by X's public embedded-post endpoint."""
    value = (int(status_id) / 1e15) * math.pi
    return js_number_to_string(value, 36).translate(str.maketrans(dict.fromkeys("0.")))


async def syndication(client: httpx.AsyncClient, status_id: str) -> object:
    body = bytearray()
    try:
        async with client.stream(
            "GET",
            "https://cdn.syndication.twimg.com/tweet-result",
            params={"id": status_id, "token": _x_syndication_token(status_id)},
        ) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > 256 * 1024:
                    return None
                body.extend(chunk)
        return json.loads(body)
    except (httpx.HTTPError, ValueError, TypeError, OverflowError):
        return None


async def _with_affiliation(c: httpx.AsyncClient, data: dict[str, Any], post: Post) -> Post:
    # FxEmbed omits X's business label. Only accept the original author's badge.
    author_id = str(data["author"].get("id") or "")
    post_id = str(data.get("id") or "")
    if not post.verified or not author_id or not post_id.isdigit():
        return post
    try:
        async with asyncio.timeout(2):
            payload = await syndication(c, post_id)
        if not isinstance(payload, dict) or payload.get("id_str") != post_id:
            return post
        user = payload.get("user")
        if not isinstance(user, dict) or user.get("id_str") != author_id:
            return post
        label = user.get("highlighted_label") or {}
        if label.get("user_label_type") != "BusinessLabel":
            return post
        url = label["badge"]["url"]
        if not isinstance(url, str):
            return post
        parts = urlsplit(url)
        if (parts.scheme == "https" and parts.netloc == "pbs.twimg.com"
                and parts.path.startswith("/profile_images/")):
            return replace(post, affiliation=parts._replace(query="", fragment="").geturl())
    except (TimeoutError, KeyError, TypeError, AttributeError, ValueError):
        pass
    return post


async def snapshot(url: str, fmt: MediaFormat, p: UserSharingSettings) -> Snapshot:
    target = x_target(url)
    if not target or target[1] != fmt.value:
        raise DownloadError("Choose an X post link or a numbered photo link.")
    post_id, _, index = target
    lang = p.x_language if not index and p.x_display != "original" else ""
    try:
        async with asyncio.timeout(22), client() as c:
            try:
                data = await _lookup(c, post_id, lang)
            except httpx.HTTPError:
                if not lang:
                    raise
                data = await _lookup(c, post_id, "")
            posts = [parse_post(data, lang)]
            sources = [data]
            if index:
                if index > len(posts[0].media) or posts[0].media[index - 1].kind != "photo":
                    raise DownloadError("This attachment is not a photo.")
            elif (quote := data.get("quote")) and quote.get("type") == "status":
                if (
                    lang
                    and quote.get("lang") != lang
                    and not quote.get("translation")
                    and str(quote.get("id", "")).isdigit()
                ):
                    try:
                        quote = await _lookup(c, str(quote["id"]), lang)
                    except (httpx.HTTPError, DownloadError):
                        pass
                if not (quote.get("author") or {}).get("protected"):
                    posts.append(parse_post(quote, lang))
                    sources.append(quote)
            if not index:
                posts = list(await asyncio.gather(*(
                    _with_affiliation(c, source, post)
                    for source, post in zip(sources, posts, strict=True)
                )))
            return Snapshot(tuple(posts), p.x_theme, p.x_display, lang, index)
    except (httpx.HTTPError, TimeoutError, KeyError, ValueError, TypeError, AttributeError) as exc:
        raise DownloadError(TEMPORARY, retryable=True) from exc


async def fetch_assets(
    s: Snapshot, root: Path, limit: int, abort: threading.Event, deadline: float
) -> None:
    remaining = limit * 4

    async def get(url: str, path: Path, cap: int) -> None:
        nonlocal remaining
        if (
            has_url_credentials(url)
            or urlsplit(url).scheme != "https"
            or urlsplit(url).hostname not in {"pbs.twimg.com", "video.twimg.com", "abs.twimg.com"}
        ):
            raise DownloadError("Unsupported X media address.")
        async with c.stream("GET", url) as r:
            r.raise_for_status()
            with path.open("wb") as f:
                async for chunk in r.aiter_bytes(65536):
                    remaining -= len(chunk)
                    if abort.is_set() or time.monotonic() >= deadline:
                        raise DownloadError("X download stopped.")
                    if remaining < 0 or f.tell() + len(chunk) > cap:
                        raise DownloadError("X media exceeds the download limit.")
                    f.write(chunk)

    try:
        async with asyncio.timeout(max(0.1, deadline - time.monotonic())), client() as c:
            for i, post in enumerate(s.posts):
                if post.avatar and not s.photo_index:
                    avatar = root / f"avatar{i}.jpg"
                    try:
                        await get(post.avatar, avatar, 2_000_000)
                    except (DownloadError, httpx.HTTPError):
                        avatar.unlink(missing_ok=True)
                if post.affiliation and not s.photo_index:
                    badge = root / f"affiliation{i}.png"
                    try:
                        async with asyncio.timeout(2):
                            await get(post.affiliation, badge, 512_000)
                    except (DownloadError, httpx.HTTPError, TimeoutError):
                        badge.unlink(missing_ok=True)
                for j, item in enumerate(post.media):
                    if s.photo_index and s.photo_index != j + 1:
                        continue
                    await get(item.url, root / f"asset{i}-{j}", limit * 4)
    except (httpx.HTTPError, TimeoutError) as exc:
        raise DownloadError(TEMPORARY, retryable=True) from exc
