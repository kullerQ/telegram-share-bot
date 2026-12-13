#!/bin/sh
set -eu

image_ref="${1:?usage: smoke_docker_image.sh IMAGE_REF}"

docker run --rm -i \
    --env BOT_TOKEN=123456789:codex-image-smoke \
    --env STORAGE_CHAT_ID=-1001234567890 \
    --env ALLOW_PUBLIC=true \
    --env LOG_FILE=/app/logs/bot.log \
    --entrypoint /bin/sh \
    "$image_ref" \
    -eu -c '
        test "$(id -u)" -ne 0

        for directory in /app/downloads /app/data /app/logs; do
            test -d "$directory"
            test -w "$directory"
            marker="$directory/.image-smoke-$$"
            : > "$marker"
            rm "$marker"
        done

        python -c "from telegram_share_bot.logging_filters import configure_logging; configure_logging(); from telegram_share_bot.app import build_application; build_application()"
        test -f /app/downloads/media_cache.db
        test -f /app/data/user_settings.db
        test -f /app/logs/bot.log
        ffmpeg -hide_banner -version >/dev/null
        python -
    ' <<'PY'
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from telegram_share_bot.media.x_render import Layout
from telegram_share_bot.media.x_source import Snapshot

# Pango can silently substitute a missing face or draw placeholder boxes.
fonts = Path("/usr/share/fonts/noto")
for weight in ("Regular", "Bold"):
    for script in ("", "Arabic", "Hebrew", "Devanagari", "Thai", "CJK"):
        ext = "ttc" if script == "CJK" else "ttf"
        assert (fonts / f"NotoSans{script}-{weight}.{ext}").is_file(), (script, weight)
assert (fonts / "NotoColorEmoji.ttf").is_file()
assert not list(Path("/app/telegram_share_bot").rglob("*.pyc"))
assert not list(fonts.glob("NotoSerif*"))

with TemporaryDirectory() as tmp:
    snapshot = Snapshot((), "light", "full", "en")
    layout = Layout(snapshot, Path(tmp), time.monotonic() + 30, threading.Event())
    sample = "Zażółć Привіт 中文 日本語 한국어 مرحبا שלום नमस्ते สวัสดี 🌍"
    for bold in (False, True):
        image = layout.text(sample, 27, 700, bold=bold, wrap=True)
        assert image.getbbox(), "Empty X post text"
        # Fluent lacks regional indicators. Check for the Polish flag from Noto.
        flag = layout.text("\U0001f1f5\U0001f1f1", 27, 100, bold=bold)
        pixels = flag.get_flattened_data()
        assert any(r > 180 and g < 80 and b < 100 and a > 200 for r, g, b, a in pixels)
        assert any(min(r, g, b, a) > 230 for r, g, b, a in pixels)
        # Check for a shaded violet heart in author names and body text.
        heart = layout.text("\U0001f49c", 27, 100, bold=bold)
        violet = {
            (r, g, b) for r, g, b, a in heart.get_flattened_data()
            if a > 240 and b > 220 and b - r > 40 and b - g > 100
        }
        assert len(violet) > 50, ("Missing Fluent 3D emoji shading", bold)
PY
