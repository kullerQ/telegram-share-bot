# syntax=docker/dockerfile:1

# ---------------------------------------------------------------------------
# Builder: install Python deps into an isolated venv (kept out of the final
# image's build tooling / pip caches).
# ---------------------------------------------------------------------------
ARG FFMPEG_VERSION=9.0.1
FROM python:3.11-alpine AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /build

RUN apk add --no-cache binutils \
    && python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && pip uninstall -y pip setuptools wheel \
    && find /opt/venv -type d \( -name "__pycache__" -o -name "tests" -o -name "test" \) -prune -exec rm -rf {} + \
    && find /opt/venv -type f \( -name "*.pyc" -o -name "*.pyo" \) -delete \
    && find /opt/venv -type f -name "*.so" -exec sh -c 'for file do strip --strip-unneeded "$file" 2>/dev/null || true; done' sh {} +

# ---------------------------------------------------------------------------
# Compress static ffmpeg with UPX (~4x smaller; same codecs).
# Source: mwader/static-ffmpeg (hardened static PIE, multi-arch).
# The ffmpeg binary also verifies streams before videos are sent to Telegram.
# ---------------------------------------------------------------------------
FROM mwader/static-ffmpeg:${FFMPEG_VERSION} AS ffmpeg-src
FROM alpine:3.21 AS ffmpeg

COPY --from=ffmpeg-src /ffmpeg /ffmpeg
RUN apk add --no-cache upx \
    && upx --best --lzma /ffmpeg

# ---------------------------------------------------------------------------
# Keep font tooling and the full fallback font out of the runtime image.
FROM python:3.11-alpine AS emoji
WORKDIR /build
RUN apk add --no-cache font-noto-emoji \
    && pip install --no-cache-dir fonttools==4.62.1
# Prefer Fluent 3D artwork for emoji runs. Noto covers missing glyphs.
ADD --checksum=sha256:92fa8afa61db3d73cfba98441f1a723dbc7eec3adeda755bd2ea17a9d804ea6b --chmod=0644 \
    https://raw.githubusercontent.com/wasi-master/wmkeyboard-addon-repository/8339ee23e4fa813353aaf0a68dc6b336d1b068b3/fonts/fluent-emoji.ttf \
    /usr/share/fonts/FluentEmojiColor.ttf
ADD --checksum=sha256:8f3735cda1f92a779d78af67cf86066bb1f07143dc22f2ac29394d9bc57ab21a \
    https://www.unicode.org/Public/18.0.0/emoji/emoji-test.txt emoji-test.txt
COPY scripts/subset_emoji.py .
RUN python subset_emoji.py

# ---------------------------------------------------------------------------
# Runtime: Alpine Python + compressed static ffmpeg (no apt multimedia stack).
# ---------------------------------------------------------------------------
FROM python:3.11-alpine

LABEL org.opencontainers.image.source="https://github.com/kullerQ/telegram-share-bot"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    LOG_FILE=/app/logs/bot.log \
    PATH="/opt/venv/bin:$PATH"

COPY --from=ffmpeg /ffmpeg /usr/local/bin/ffmpeg

WORKDIR /app

COPY --from=emoji /usr/share/fonts/FluentEmojiColor.ttf /usr/share/fonts/FluentEmojiColor.ttf
COPY --from=emoji /build/NotoColorEmoji.ttf /usr/share/fonts/noto/NotoColorEmoji.ttf
COPY 99-x-emoji.conf /etc/fonts/conf.d/99-x-emoji.conf

# X posts use Noto Sans regular and bold, including real CJK bold for author names.
# Prune in the install layer so unused faces never enter the image.
RUN apk add --no-cache pango-tools font-noto font-noto-cjk \
        font-noto-arabic font-noto-hebrew font-noto-devanagari font-noto-thai \
    && find /usr/share/fonts/noto -type f \
        ! -name 'NotoSans*-Regular.ttf' ! -name 'NotoSans*-Bold.ttf' \
        ! -name 'NotoSansCJK-Regular.ttc' ! -name 'NotoSansCJK-Bold.ttc' \
        ! -name 'NotoColorEmoji.ttf' -delete \
    && fc-cache -f

RUN addgroup -g 1000 appgroup \
    && adduser -u 1000 -G appgroup -s /sbin/nologin -D appuser \
    && mkdir -p /app/downloads /app/data /app/logs \
    && chown -R appuser:appgroup /app

COPY --from=builder /opt/venv /opt/venv
ARG BOT_REVISION=unknown
ARG FFMPEG_VERSION
ENV BOT_REVISION=$BOT_REVISION FFMPEG_VERSION=$FFMPEG_VERSION
COPY VERSION /app/VERSION
COPY --chown=appuser:appgroup telegram_share_bot /app/telegram_share_bot

USER appuser

CMD ["python", "-m", "telegram_share_bot"]
