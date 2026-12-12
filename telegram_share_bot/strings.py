"""User-facing and operator-facing copy.

Edit this file to reword messages or prepare for translation later.
No locale switching is implemented — keep one language here.
"""

from __future__ import annotations

# --- Branding / defaults -----------------------------------------------------

BOT_DISPLAY_NAME = "telegram-share-bot"
FALLBACK_BOT_USERNAME = "YourBot"
EXAMPLE_MEDIA_URL = "https://example.com/video"

# --- Access control ----------------------------------------------------------

PROJECT_URL = "https://github.com/kullerQ/telegram-share-bot"
ACCESS_DENIED = (
    "👋 This bot is private.\n\n"
    "Interested in using it? The project is open source, so you can host your own bot:\n"
    f"{PROJECT_URL}"
)
INLINE_ACCESS_DENIED_TITLE = "This bot is private"
INLINE_ACCESS_DENIED_DESCRIPTION = f"Host your own open-source bot: {PROJECT_URL}"
RATE_LIMITED = "Too many downloads in progress. Please wait and try again."
DOWNLOADS_PER_MINUTE_LIMITED = (
    "You've reached the limit of {limit} download requests per minute. "
    "Please wait before trying again."
)
COOLDOWN_LIMITED = "Please wait a moment before requesting another download."
INLINE_RATE_LIMITED_TITLE = "Busy"
INLINE_RATE_LIMITED_DESCRIPTION = "Too many downloads in progress. Please wait."

START_MESSAGE = (
    "🎬 <b>{bot_name}</b>\n"
    "Turn a media link into a video or audio message.\n\n"
    "<b>Send here</b>\n"
    "Paste a link from YouTube, TikTok, Instagram, X, Reddit, or Facebook.\n\n"
    "<b>Also supported</b>\n"
    "• YouTube clips or full videos\n"
    "• TikTok photo slideshows and soundtracks, when available\n\n"
    "<b>Share in another chat</b>\n"
    "Type <code>@{bot_username} &lt;link&gt;</code> and pick a result.\n\n"
    "Use /settings for preferences or /help for examples."
)
HELP_MESSAGE = (
    "📖 <b>How to share</b>\n\n"
    "<b>In this chat</b>\n"
    "Paste a link. The bot uses your format choice, or asks you to choose Video or Audio.\n"
    "<code>/video &lt;link&gt;</code> or <code>/audio &lt;link&gt;</code> "
    "makes a choice for one send.\n\n"
    "<code>/post &lt;X post link&gt;</code> renders text and media together. "
    "Choose theme and translation in /settings.\n\n"
    "<b>Video quality</b>\n"
    "• Auto adjusts to the link and download speed.\n"
    "• Best tries the highest quality available (fail if it's >45MB).\n"
    "• Balanced aims for a good picture with a smaller download.\n"
    "Change your usual choice in /settings, or use "
    "<code>/video best &lt;link&gt;</code> (also auto or balanced) for one video.\n\n"
    "<b>YouTube clips</b>\n"
    "Add a range after the link: <code>&lt;link&gt; 1:20-2:05</code>. "
    "Then choose the clip or full video.\n\n"
    "<b>In another chat</b>\n"
    "Type <code>@{bot_username} &lt;link&gt;</code> and pick Video or Audio.\n\n"
    "<b>Captions</b>\n"
    "Choose Media title or Custom in /settings. For Custom, add text after "
    "the link or clip range.\n\n"
    "Send one media item at a time; playlists are not supported."
)

# --- Direct private-chat URL handling ----------------------------------------

DIRECT_URL_HINT = "Send a media URL, or use me inline: @{bot_username} <url>"
DIRECT_PREPARING = "Checking the media link…"
DIRECT_DOWNLOADING = "Downloading media…"
AUDIO_NORMALIZATION_FAILED = (
    "Could not adjust the audio volume. Please try again later."
)

CHECKING_AUDIO_VOLUME = "🔊 Checking audio volume…"

OPTIMIZING_FOR_TELEGRAM = "Optimizing for Telegram…"
DIRECT_UPLOADING = "Sending media to Telegram…"
DIRECT_FORMAT_PROMPT = "Choose what to send:"
DIRECT_CANCEL_BUTTON = "Cancel"
DIRECT_CANCELLED = "Cancelled."
DIRECT_CLIP_FORMAT_PROMPT = "Choose a clip or full media:"
DIRECT_VIDEO_BUTTON = "▶ Video · {quality}"
DIRECT_VIDEO_QUALITY_BUTTON = "▶ Video · {quality}"
DIRECT_BEST_VIDEO_BUTTON = "✨ Video · Best"
DIRECT_BALANCED_VIDEO_BUTTON = "⚡ Video · Balanced"
DIRECT_AUDIO_BUTTON = "♫ Audio"
DIRECT_CLIP_VIDEO_BUTTON = "✂ Clip · {quality}"
CLIP_VIDEO_QUALITY_BUTTON = "✂ Clip · {quality}"
DIRECT_CLIP_BEST_VIDEO_BUTTON = "✂ Clip · Best"
DIRECT_CLIP_BALANCED_VIDEO_BUTTON = "✂ Clip · Balanced"
DIRECT_CLIP_AUDIO_BUTTON = "✂ Audio clip"
DIRECT_FULL_VIDEO_BUTTON = "▶ Full · {quality}"
FULL_VIDEO_QUALITY_BUTTON = "▶ Full · {quality}"
DIRECT_FULL_BEST_VIDEO_BUTTON = "▶ Full · Best"
DIRECT_FULL_BALANCED_VIDEO_BUTTON = "▶ Full · Balanced"
DIRECT_FULL_AUDIO_BUTTON = "♫ Full audio"
DIRECT_VIDEO_USAGE = "Send /video <link>, /video best <link>, or /video balanced <link>."
DIRECT_AUDIO_USAGE = "Send /audio followed by a media link."
DIRECT_COMMAND_PRIVATE_ONLY = "Use /audio and /video in a private chat with the bot."
DIRECT_DOWNLOAD_FAILED = "Could not download that media."
DIRECT_SEND_FAILED = "Something went wrong while sending the media."
DIRECT_CACHED_SEND_FAILED = (
    "Telegram could not send the saved media just now. Send the link again to retry."
)
DIRECT_UPLOAD_FAILED = (
    "Could not upload the media to Telegram (network error). Please try again."
)
DIRECT_UPLOAD_REJECTED = "Telegram rejected this media upload. Try a different format or link."
DIRECT_CLIP_PROMPT = (
    "YouTube time range detected ({range_label}).\n"
    "Choose clip or full video:"
)
DIRECT_CLIP_EXPIRED = "That choice expired. Send the link again."
DIRECT_CLIP_CHOICE_ANSWER = "Got it"

# --- Personal settings -------------------------------------------------------

SETTINGS_MESSAGE = (
    "⚙️ <b>Settings</b>\n"
    "Tap a button below to change an option.\n\n"
    "<b>Video quality</b>\n"
    "{quality_auto}\n{quality_best}\n{quality_balanced}\n\n"
    "<b>Caption</b>\n"
    "{caption_custom}\n{caption_title}{caption_note}\n\n"
    "<b>Default format</b> <i>(direct messages to this bot only)</i>\n"
    "{format_unspecified}\n{format_video}\n{format_audio}\n\n"
    "Reset to default restores Auto, Not specified, and the bot's usual caption choice."
)
SETTINGS_SAVED = "Saved"
SETTINGS_INVALID_CHOICE = "That settings choice is invalid. Open /settings again."
SETTINGS_NOT_YOURS = "These settings belong to another user."

# --- Inline query (fast answer) ----------------------------------------------

INLINE_EMPTY_TITLE = "Paste a media URL"
INLINE_EMPTY_DESCRIPTION = (
    "Type a YouTube, Twitter/X, etc. link after the bot username."
)

INLINE_NO_URL_TITLE = "No URL found"
INLINE_NO_URL_DESCRIPTION = "Include a full http(s) link in the inline query."

INLINE_PENDING_TITLE = "▶ Send {media_type}"
INLINE_PENDING_VIDEO_TITLE = "▶ Send video"
INLINE_PENDING_AUDIO_TITLE = "♫ Send audio"
INLINE_PENDING_CLIP_TITLE = "✂ Send clip {range_label}"
INLINE_PENDING_VIDEO_CLIP_TITLE = "✂ Send video clip {range_label}"
INLINE_PENDING_AUDIO_CLIP_TITLE = "♫ Send audio clip {range_label}"
INLINE_PENDING_FULL_TITLE = "▶ Send full video"
INLINE_PENDING_FULL_AUDIO_TITLE = "♫ Send full audio"
INLINE_QUALITY_BEST_SUFFIX = " · Best"
INLINE_QUALITY_BALANCED_SUFFIX = " · Balanced"
INLINE_QUALITY_AUTO_DETAIL = "Auto"
INLINE_QUALITY_BEST_DETAIL = "Best"
INLINE_QUALITY_BALANCED_DETAIL = "Balanced"
INLINE_PENDING_MESSAGE = "Checking the media link…\n{url}"
INLINE_PENDING_CLIP_MESSAGE = "Checking clip {range_label}…\n{url}"
INLINE_CANCEL_BUTTON = "Cancel"
INLINE_CANCELLED = "Cancelled."
INLINE_CANCEL_ANSWER = "Cancelled"
INLINE_RETRY_BUTTON = "Try again"
INLINE_RETRY_CLIP_BUTTON = "Retry clip"
INLINE_SEND_FULL_BUTTON = "Send full video"
INLINE_RETRY_ANSWER = "Retrying…"
INLINE_RETRY_EXPIRED = "This request has expired. Send the link again."
INLINE_ALREADY_PREPARING = "This media is already being prepared."

# --- After user chooses an inline result -------------------------------------

INLINE_CHOSEN_NO_URL = "No URL found in the query."
INLINE_PROGRESS = "{message}\n{url}"
INLINE_DOWNLOADING = "Downloading media…\n{url}"
INLINE_UPLOADING = "Sending media to Telegram…\n{url}"
INLINE_CHOSEN_DOWNLOAD_FAILED = "Download failed."
INLINE_CHOSEN_UPLOAD_FAILED = (
    "Could not upload the media to Telegram (network error). Please try again."
)
INLINE_CHOSEN_UPLOAD_REJECTED = DIRECT_UPLOAD_REJECTED
INLINE_CHOSEN_CACHED_SEND_FAILED = (
    "Telegram could not send the saved media just now. Tap Try again to retry."
)
INLINE_CHOSEN_PREPARE_FAILED = "Something went wrong while preparing the media."

# --- Download errors (shown to users) ----------------------------------------

DOWNLOAD_NO_FILE = "Download finished but no file was found."
DOWNLOAD_EXTRACT_FAILED = "Could not extract media from that URL."
AUDIO_UNAVAILABLE = "No compatible audio stream is available for this link."
VIDEO_UNAVAILABLE = "No video is available for this link. Choose Audio instead."
DOWNLOAD_AUDIO_FFMPEG_MISSING = "ffmpeg is required to prepare native Telegram audio."
DOWNLOAD_AUDIO_CONVERT_FAILED = "Could not prepare audio for Telegram."
DOWNLOAD_PLAYLIST_UNSUPPORTED = (
    "Playlists and empty media results are not supported. Send one video or post at a time."
)
DOWNLOAD_EMPTY_FILE = "Downloaded file is empty."
DOWNLOAD_FIT_FFMPEG_MISSING = "ffmpeg is required to fit this video within Telegram's size limit."
DOWNLOAD_FIT_FFMPEG_FAILED = "Could not optimize the video for Telegram delivery."
DOWNLOAD_BEST_QUALITY_FAILED = (
    "The best source quality could not be delivered within Telegram's limit. "
    "Try Auto or Balanced quality."
)
DOWNLOAD_TOO_LARGE = (
    "File is too large ({size_mb} MB). Max is {max_mb} MB."
)
DOWNLOAD_EXCEEDS_LIMIT = "File exceeds the {max_mb} MB limit."
DOWNLOAD_FAILED_GENERIC = "Download failed."
DOWNLOAD_FAILED_RETRYABLE = "Download failed. Please try again later."
DOWNLOAD_SLOW_SOURCE = "This video source is too slow. Try Balanced quality."
DOWNLOAD_TIMED_OUT = "Download timed out after {timeout_seconds} seconds."
DOWNLOAD_BUSY = "The bot is handling many media requests right now. Please try again shortly."
DOWNLOAD_UNSAFE_URL = "Unsafe or internal URLs are not allowed."
DOWNLOAD_HOST_NOT_ALLOWED = "That media host is not allowed."
DOWNLOAD_HTTPS_REQUIRED = "Only HTTPS media URLs are allowed."
DOWNLOAD_FAILED_INCOMPLETE = (
    "Download was aborted or incomplete (file may exceed limits)."
)
DOWNLOAD_LIVE_UNSUPPORTED = "Live streams cannot be downloaded."
DOWNLOAD_MEDIA_TOO_LONG = (
    "Media exceeds the {duration_limit} duration limit. "
    "Choose a shorter clip when available."
)
DOWNLOAD_CLIP_TOO_LONG = (
    "Clips longer than {max_minutes} minutes are not supported. "
    "Choose full video, or use a shorter range."
)
DOWNLOAD_CLIP_OUT_OF_BOUNDS = "That time range is outside the video length."
DOWNLOAD_CLIP_FFMPEG_MISSING = (
    "ffmpeg is required to download YouTube clips."
)
SLIDESHOW_FFMPEG_MISSING = (
    "ffmpeg is required to compile TikTok photo posts into video."
)
SLIDESHOW_NO_IMAGES = "No images found in that TikTok photo post."
SLIDESHOW_BUILD_FAILED = "Could not build a slideshow video from that photo post."

# --- Config / startup (operator-facing) --------------------------------------

CONFIG_MISSING_BOT_TOKEN = (
    "Set BOT_TOKEN in .env (create a bot with @BotFather, then /setinline)."
)
CONFIG_MISSING_STORAGE_CHAT_ID = (
    "Set STORAGE_CHAT_ID in .env to a private chat the bot can write to "
    "(your user id after /start works). Do not use a shared group/channel."
)
CONFIG_STORAGE_CHAT_ID_NOT_INT = "STORAGE_CHAT_ID must be an integer."
CONFIG_MISSING_ACCESS_CONTROL = (
    "Set ALLOWED_USER_IDS to a comma-separated list of Telegram user ids, "
    "or set ALLOW_PUBLIC=true to intentionally allow everyone."
)
CONFIG_STORAGE_CHAT_NOT_PRIVATE = (
    "STORAGE_CHAT_ID must be a private chat (your user id). "
    "For a shared group/channel set ALLOW_SHARED_STORAGE=true "
    "(not recommended — downloaded media is visible there)."
)
CONFIG_STORAGE_CHAT_UNREACHABLE = (
    "Bot cannot access STORAGE_CHAT_ID. Open a private chat with the bot "
    "and /start, or fix the id."
)
STARTUP_POLLING = "Starting telegram-share-bot (polling)"

# --- Internal errors that may surface to users -------------------------------

TELEGRAM_VIDEO_METADATA_FAILED = (
    "Telegram could not preserve this media's proportions. Please try again."
)
TELEGRAM_NO_FILE_ID = "Telegram did not return a usable file_id."
