"""Compose a post once, with transparent slots for moving media."""

from __future__ import annotations

import asyncio
import logging
import math
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from PIL import Image, ImageDraw, ImageOps

from telegram_share_bot.diagnostics import codecs, record

from .duration import ensure_full_media_duration
from .models import DownloadedMedia, DownloadError, MediaKind
from .transcode import _probe_video_file, _run_bounded_clip_ffmpeg
from .x_source import Poll, Post, Snapshot, fetch_assets

log = logging.getLogger(__name__)
WIDTH = 1080
PAD = 30
FPS = 30


def count(n: int) -> str:
    for size, label in ((10**9, "B"), (10**6, "M"), (1000, "K")):
        if n >= size:
            return f"{n / size:.1f}".removesuffix(".0") + label
    return str(n)


def photo(path: Path) -> Image.Image:
    with Image.open(path, formats=("JPEG", "PNG", "WEBP", "GIF")) as im:
        if im.width * im.height > 32_000_000:
            raise DownloadError("X image is too large to render.")
        return ImageOps.exif_transpose(im).convert("RGB")


def mask(size: tuple[int, int], radius: int) -> Image.Image:
    w, h = size
    result = Image.new("L", (w * 2, h * 2))
    ImageDraw.Draw(result).rounded_rectangle((0, 0, w * 2 - 1, h * 2 - 1), radius * 2, 255)
    return result.resize(size, Image.Resampling.LANCZOS)


def verification_badge(size: int, background: str) -> Image.Image:
    # Overlapping lobes keep the scalloped outline smooth at quote size.
    badge = Image.new("RGBA", (128, 128))
    draw = ImageDraw.Draw(badge)
    blue = "#1d9bf0"
    draw.ellipse((10, 10, 118, 118), blue)
    for i in range(10):
        angle = math.tau * i / 10
        x = 64 + round(43 * math.sin(angle))
        y = 64 + round(43 * math.cos(angle))
        draw.ellipse((x - 20, y - 20, x + 20, y + 20), blue)
    draw.line([(35, 65), (55, 84), (94, 43)], background, 12, joint="curve")
    return badge.resize((size, size), Image.Resampling.LANCZOS)


def icon(i: int, color: str) -> Image.Image:
    im = Image.new("RGBA", (96, 96))
    d = ImageDraw.Draw(im)

    def line(*points: tuple[int, int]) -> None:
        d.line(points, color, 8, joint="curve")

    if i == 0:
        d.rounded_rectangle((8, 13, 87, 74), 30, outline=color, width=8)
        d.rectangle((46, 62, 70, 75), fill=(0, 0, 0, 0))
        line((46, 70), (46, 87), (73, 66))
    elif i == 1:
        line((1, 34), (18, 17), (35, 34))
        line((18, 18), (18, 66), (26, 75), (53, 75))
        line((61, 62), (78, 79), (95, 62))
        line((78, 78), (78, 30), (70, 21), (43, 21))
    elif i == 2:
        # Mirror the two contours so the lobes meet at a V and the sides
        # taper smoothly to the tip, even at small Telegram preview sizes.
        def contour(half: list[tuple[int, int]]) -> list[tuple[int, int]]:
            return half + [(95 - x, y) for x, y in reversed(half)]

        outer = [
            (47, 22),
            (42, 17),
            (36, 14),
            (30, 13),
            (23, 14),
            (17, 17),
            (12, 22),
            (9, 28),
            (8, 35),
            (9, 43),
            (12, 51),
            (17, 58),
            (24, 66),
            (34, 74),
            (47, 83),
        ]
        inner = [
            (47, 33),
            (38, 24),
            (34, 22),
            (30, 21),
            (25, 22),
            (21, 24),
            (18, 28),
            (16, 35),
            (17, 42),
            (20, 49),
            (25, 56),
            (33, 64),
            (47, 74),
        ]
        d.polygon(contour(outer), fill=color)
        d.polygon(contour(inner), fill=(0, 0, 0, 0))
    else:
        line((20, 87), (20, 16), (24, 12), (72, 12), (76, 16), (76, 87), (48, 68), (20, 87))
    return im.resize((36, 36), Image.Resampling.LANCZOS)


@dataclass
class Asset:
    path: Path
    width: int
    height: int
    seconds: float
    sound: bool


@dataclass
class Slot:
    x: int
    y: int
    width: int
    height: int
    items: list[Asset]


class Layout:
    def __init__(self, s: Snapshot, root: Path, deadline: float, abort: threading.Event):
        self.s = s
        self.root = root
        self.deadline = deadline
        self.abort = abort
        self.bg, self.fg, self.muted, self.border = (
            ("#ffffff", "#0f1419", "#536471", "#cfd9de")
            if s.theme == "light"
            else ("#000000", "#e7e9ea", "#989fa5", "#2f3336")
        )
        self.slots: list[Slot] = []
        self.scroll: tuple[int, int, int] | None = None
        self.parts: list[tuple[int, int, Image.Image]] = []

    def text(
        self,
        value: str,
        size: int,
        width: int,
        *,
        bold: bool = False,
        muted: bool = False,
        wrap: bool = False,
    ) -> Image.Image:
        if self.abort.is_set() or time.monotonic() > self.deadline:
            raise DownloadError("Rendering stopped.")
        if len(value) > 25000 or value.count("\n") > 480:
            raise DownloadError("This post is too long to render.")
        source = self.root / "label.txt"
        source.write_text(value.replace("\x00", ""), encoding="utf-8")
        target = self.root / "label.png"
        cmd = [
            "pango-view",
            "-q",
            "--pixels",
            "--margin=0",
            "--background=transparent",
            "--foreground=" + (self.muted if muted else self.fg),
            f"--font=Noto Sans {'Bold ' if bold else ''}{size}",
            "--width=" + str(width),
            "--wrap=word-char",
            "--output=" + str(target),
        ]
        if not wrap:
            cmd += ["--single-par", "--ellipsize=end", "--height=-1"]
        subprocess.run(
            [*cmd, str(source)],
            check=True,
            timeout=min(8, max(0.1, self.deadline - time.monotonic())),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        with Image.open(target) as im:
            if im.height > 24000:
                raise DownloadError("This post is too long to render.")
            return im.convert("RGBA")

    def author(self, p: Post, i: int, y: int, x: int, w: int) -> int:
        side = 72 if not i else 56
        a = self.root / f"avatar{i}.jpg"
        avatar = Image.new("RGB", (side, side), "#536471")
        if a.exists():
            try:
                avatar = ImageOps.fit(photo(a), (side, side))
            except (OSError, ValueError, DownloadError):
                pass
        avatar.putalpha(mask(avatar.size, side // 2))
        self.parts.append((x, y, avatar))
        tx = x + side + 14
        size = 25 if not i else 21
        badges = []
        if p.verified:
            badges.append(verification_badge(size, self.bg))
        affiliation = self.root / f"affiliation{i}.png"
        if p.affiliation and affiliation.exists():
            try:
                logo = ImageOps.fit(photo(affiliation), (size, size), Image.Resampling.LANCZOS)
                logo.putalpha(mask(logo.size, size // 5))
                badges.append(logo)
            except (OSError, ValueError, DownloadError):
                pass
        gap = 7
        available = w - side - 20 - len(badges) * (size + gap)
        name = self.text(p.author, 27 if not i else 23, available, bold=True)
        self.parts.append((tx, y - 2, name))
        right = tx + (name.getbbox() or (0, 0, 0, 0))[2]
        for badge in badges:
            self.parts.append((right + gap, y + (name.height - size) // 2 - 2, badge))
            right += size + gap
        self.parts.append(
            (
                tx,
                y + side // 2 - 2,
                self.text("@" + p.handle, 26 if not i else 21, w - side - 20, muted=True),
            )
        )
        return y + side + 18

    def body(self, p: Post, i: int, y: int, x: int, w: int) -> int:
        labels = []
        if p.text and (not p.translation or self.s.display != "translated"):
            labels.append((p.text, False))
        if p.translation:
            labels.extend([("Translated from " + p.source_language, True), (p.translation, False)])
        rendered = []
        total = 0
        for value, muted in labels:
            label = self.text(value, 23 if muted else (28 if i else 31), w, muted=muted, wrap=True)
            rendered.append((total, label))
            total += label.height + (10 if muted else 20)
        if total > 1170 and self.scroll is None:
            if total > 24000:
                raise DownloadError("This post is too long to render.")
            height = 760
            background = Image.new("RGB", (w, total), self.bg)
            for offset, label in rendered:
                background.paste(label, (0, offset), label)
            background.save(self.root / "scroll.png")
            self.scroll = (x, y, total - height)
            return y + height + 20
        for offset, label in rendered:
            self.parts.append((x, y + offset, label))
        return y + total

    def poll(self, poll: Poll, y: int, x: int, w: int) -> int:
        total = poll.votes
        fill = "#cfd9de" if self.s.theme == "light" else "#4d4d4d"
        for label, votes in poll.choices:
            fraction = votes / total if total else 0
            name = self.text(label, 28, w - 220, wrap=True)
            percent = self.text(f"{fraction:.1%}", 28, 140)
            percent = percent.crop(percent.getbbox())
            h = max(84, name.height + 32)
            bar = Image.new("RGBA", (w, h), self.bg)
            bar.paste(fill, (0, 0, round(w * fraction), h))
            bar.putalpha(mask(bar.size, h // 2))
            ImageDraw.Draw(bar).rounded_rectangle(
                (0, 0, w - 1, h - 1), h // 2, outline=self.border, width=2
            )
            self.parts.extend(
                [
                    (x, y, bar),
                    (x + 32, y + (h - name.height) // 2, name),
                    (x + w - 32 - percent.width, y + (h - percent.height) // 2, percent),
                ]
            )
            y += h + 14
        summary = f"{total:,} vote" if total == 1 else f"{total:,} votes"
        if poll.status:
            summary += " · " + poll.status
        footer = self.text(summary, 25, w, muted=True)
        self.parts.append((x, y, footer))
        return y + footer.height + 22

    def attachments(self, p: Post, i: int, y: int, x: int, w: int) -> int:
        if not p.media:
            return y
        items = []
        for j, item in enumerate(p.media):
            path = self.root / f"asset{i}-{j}"
            if item.kind == "photo":
                im = photo(path)
                path = path.with_suffix(".png")
                im.thumbnail((2048, 2048))
                im.save(path)
                items.append(Asset(path, *im.size, 2.0, False))
            else:
                with path.open("rb") as f:
                    if f.read(8)[4:] != b"ftyp":
                        raise DownloadError("Unsupported X video container.")
                probe = _probe_video_file(path, self.deadline)
                if probe.duration <= 0:
                    raise DownloadError("Could not read the X video duration.")
                items.append(
                    Asset(
                        path,
                        *probe.display_dimensions,
                        probe.duration,
                        probe.audio_codec is not None,
                    )
                )
        ratio = max(it.height / it.width for it in items)
        h = max(120, min(1600, round(w * ratio / 2) * 2))
        if len(items) == 1 and items[0].path.suffix == ".png":
            frame = ImageOps.pad(photo(items[0].path), (w, h), color=self.bg)
            frame.putalpha(mask((w, h), 28))
            self.parts.append((x, y, frame))
        else:
            self.slots.append(Slot(x, y, w, h, items))
        return y + h + 18

    def compose(self) -> Image.Image:
        y = 26
        quote_y = 0
        for i, p in enumerate(self.s.posts):
            if i:
                quote_y = y
                y += 20
            x = PAD + i * 20
            w = WIDTH - 2 * x
            y = self.author(p, i, y, x, w)
            y = self.body(p, i, y, x, w)
            if p.poll:
                y = self.poll(p.poll, y, x, w)
            y = self.attachments(p, i, y, x, w)
        if y > 4800:
            raise DownloadError("This combination of quoted content is too tall to render.")
        if quote_y:
            y += 18
        p = self.s.posts[0]
        stamp = (
            datetime.fromtimestamp(p.timestamp, UTC)
            .strftime("%I:%M %p · %b %d, %Y UTC")
            .lstrip("0")
            if p.timestamp
            else ""
        )
        if p.counts[0] is not None:
            stamp += (" · " if stamp else "") + count(p.counts[0]) + " Views"
        if stamp:
            self.parts.append((PAD, y, self.text(stamp, 26, WIDTH - 2 * PAD, muted=True)))
            y += 55
        stats = [(i, count(n)) for i, n in enumerate(p.counts[1:]) if n is not None]
        canvas = Image.new("RGBA", (WIDTH, (y + (82 if stats else 12) + 1) // 2 * 2), self.bg)
        d = ImageDraw.Draw(canvas)
        if quote_y:
            d.rounded_rectangle(
                (PAD, quote_y, WIDTH - PAD, y - (73 if stamp else 18)),
                28,
                outline=self.border,
                width=2,
            )
        if stats:
            d.line((PAD, y, WIDTH - PAD, y), self.border, 2)
            for k, (i, n) in enumerate(stats):
                label = self.text(n, 24, 150, muted=True)
                label = label.crop(label.getbbox())
                x = 38 + round((WIDTH - 76 - 48 - label.width) * k / max(1, len(stats) - 1))
                self.parts.extend(
                    [(x, y + 22, icon(i, self.muted)), (x + 48, y + 40 - label.height // 2, label)]
                )
        for x, y, part in self.parts:
            canvas.paste(part, (x, y), part)
        for slot in self.slots:
            size = (slot.width, slot.height)
            canvas.paste(
                (0, 0, 0, 0),
                (slot.x, slot.y, slot.x + slot.width, slot.y + slot.height),
                mask(size, 28),
            )
        if self.scroll:
            x, y, _ = self.scroll
            canvas.paste((0, 0, 0, 0), (x, y, WIDTH - x, y + 760))
        return canvas


def movie(layout: Layout, canvas: Image.Image, limit: int, max_seconds: int) -> DownloadedMedia:
    root = layout.root
    canvas.save(root / "frame.png")
    duration = 0.0
    if layout.scroll:
        duration = 3 + layout.scroll[2] / 42
    for slot in layout.slots:
        duration += sum(a.seconds for a in slot.items)
    record(
        f"Rendered video: {duration:.2f}s · scrolling: {bool(layout.scroll)} · "
        f"carousel: {any(len(slot.items) > 1 for slot in layout.slots)}"
    )
    ensure_full_media_duration(duration, max_seconds)
    seconds = math.ceil(duration)
    w, h = canvas.size
    args = [
        "ffmpeg",
        "-nostdin",
        "-y",
        "-v",
        "error",
        "-filter_complex_threads",
        "2",
        "-i",
        str(root / "frame.png"),
    ]
    filters = [f"color=c=black:s={w}x{h}:r={FPS}:d={duration}[base0]"]
    source = 0
    base = 0
    start = 0.0
    audio = []

    def overlay(stream: str, x: int, y: int) -> None:
        nonlocal base
        filters.append(f"[base{base}][{stream}]overlay={x}:{y}:format=auto[base{base + 1}]")
        base += 1

    # Repeat a decoded frame instead of decoding tall PNGs for every output frame.
    repeat = f"loop=loop=-1:size=1:start=0,setpts=N/({FPS}*TB),"
    if layout.scroll:
        x, y, travel = layout.scroll
        source += 1
        args += ["-threads", "1", "-framerate", str(FPS), "-i", str(root / "scroll.png")]
        filters.append(
            f"[{source}:v]{repeat}crop=iw:760:0:'min({travel},max(0,(t-1.5)*42))':exact=1[scroll]"
        )
        overlay("scroll", x, y)
        start = 3 + travel / 42
    for slot in layout.slots:
        sw, sh = slot.width, slot.height
        stream = ""
        offset = 0.0
        for j, a in enumerate(slot.items):
            source += 1
            still = a.path.suffix == ".png"
            # Bound decoder threads when FFmpeg opens a whole carousel at once.
            args += ["-threads", "1"]
            if still:
                args += ["-framerate", str(FPS)]
            args += ["-protocol_whitelist", "file", "-i", str(a.path)]
            transition = 0.32 if j and still and slot.items[j - 1].path.suffix == ".png" else 0
            chain = (
                f"[{source}:v]scale={sw}:{sh}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
                f"pad={sw}:{sh}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={FPS},format=yuv420p,"
                f"{repeat if still else ''}trim=duration={a.seconds + transition},"
                "settb=AVTB,setpts=PTS-STARTPTS"
            )
            if len(slot.items) > 1:
                for dot in range(len(slot.items)):
                    dx = sw // 2 + (dot - len(slot.items) / 2) * 20
                    color = "white" if dot == j else "gray"
                    chain += f",drawbox=x={int(dx)}:y={sh - 33}:w=12:h=12:color={color}:t=fill"
            filters.append(chain + f"[v{source}]")
            if a.sound:
                delay = round((start + offset) * 1000)
                filters.append(
                    f"[{source}:a]atrim=duration={a.seconds},asetpts=PTS-STARTPTS,adelay={delay}:all=1[a{source}]"
                )
                audio.append(f"[a{source}]")
            if j:
                join = (
                    f"xfade=transition=slideleft:duration={transition}:offset={offset - transition}"
                    if transition
                    else "concat=n=2:v=1:a=0"
                )
                filters.append(f"[{stream}][v{source}]{join},settb=AVTB[j{source}]")
                stream = f"j{source}"
            else:
                stream = f"v{source}"
            offset += a.seconds
        filters.append(f"[{stream}]tpad=start_mode=clone:start_duration={start}[slot{source}]")
        overlay(f"slot{source}", slot.x, slot.y)
        start += offset
    overlay("0:v", 0, 0)
    if audio:
        filters.append("".join(audio) + f"amix=inputs={len(audio)}:normalize=0,apad[outa]")
    out = root / "post.mp4"
    bitrate = min(5500000, int(limit * 7.2 / duration) - (128000 if audio else 0))
    if bitrate < 160000:
        raise DownloadError("This rendered post exceeds the upload limit.")
    args += ["-filter_complex", ";".join(filters), "-map", f"[base{base}]"]
    if audio:
        args += ["-map", "[outa]", "-c:a", "aac", "-b:a", "128k"]
    args += [
        "-t",
        str(duration),
        "-c:v",
        "libx264",
        "-threads",
        "3",
        "-preset",
        "veryfast",
        "-crf",
        "19",
        "-maxrate",
        str(bitrate),
        "-bufsize",
        str(bitrate),
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        str(out),
    ]
    _run_bounded_clip_ffmpeg(
        args,
        out,
        deadline=layout.deadline,
        abort_event=layout.abort,
        source_limit=limit,
        timeout_seconds=max(1, int(layout.deadline - time.monotonic())),
    )
    probe = _probe_video_file(out, layout.deadline)
    codecs(probe.video_codec, probe.audio_codec)
    if probe.display_dimensions != (w, h) or abs(probe.duration - duration) > 0.5:
        raise DownloadError("Could not verify the rendered X video.")
    return DownloadedMedia(
        out, "Post by @" + layout.s.posts[0].handle, MediaKind.VIDEO, seconds, w, h
    )


def render(
    s: Snapshot, root: Path, limit: int, max_seconds: int, deadline: float, abort: threading.Event
) -> DownloadedMedia:
    try:
        asyncio.run(fetch_assets(s, root, limit, abort, deadline))
        if s.photo_index:
            image = photo(root / f"asset0-{s.photo_index - 1}")
            image.thumbnail((4096, 4096))
        else:
            layout = Layout(s, root, deadline, abort)
            image = layout.compose()
            if layout.slots or layout.scroll:
                return movie(layout, image, limit, max_seconds)
        out = root / "post.jpg"
        image.convert("RGB").save(out, quality=94, subsampling=0)
        if out.stat().st_size > min(limit, 9_900_000):
            raise DownloadError("This photo exceeds the upload limit.")
        return DownloadedMedia(
            out, "Post by @" + s.posts[0].handle, MediaKind.PHOTO, None, *image.size
        )
    except DownloadError:
        raise
    except Exception as exc:
        log.warning("X composition failed category=%s", type(exc).__name__, exc_info=True)
        raise DownloadError("Could not render this X post.") from exc
