"""Application entrypoint."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from pathlib import Path

import httpx
from telegram.constants import ChatType
from telegram.error import NetworkError, TelegramError, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChosenInlineResultHandler,
    CommandHandler,
    ContextTypes,
    ExtBot,
    InlineQueryHandler,
    JobQueue,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest

from telegram_share_bot import strings
from telegram_share_bot.admin import Panel, owners
from telegram_share_bot.alerts import Alerts, PollHealth
from telegram_share_bot.config import (
    DEFAULT_MAX_CONCURRENT_DOWNLOADS,
    DEFAULT_UPLOAD_TIMEOUT_SECONDS,
    Settings,
    load_settings,
)
from telegram_share_bot.handlers import (
    audio_command,
    cancel_callback,
    chosen_inline_result,
    clip_choice_callback,
    direct_format_callback,
    help_command,
    inline_query,
    post_command,
    private_choice_cancel_callback,
    retry_inline_callback,
    settings_callback,
    settings_command,
    start_command,
    url_message,
    video_command,
)
from telegram_share_bot.logging_filters import configure_logging
from telegram_share_bot.media.jobs import cleanup_stale_downloads
from telegram_share_bot.media.work import MediaWorkSupervisor
from telegram_share_bot.monitoring import History
from telegram_share_bot.platforms.previews import PreviewResolver
from telegram_share_bot.proxy.runtime import ProxyRuntime, close_proxy, configure_proxy
from telegram_share_bot.storage.media_cache import MediaCache
from telegram_share_bot.storage.user_settings import UserSettingsStore

App = Application[
    ExtBot[None],
    ContextTypes.DEFAULT_TYPE,
    dict[str, object],
    dict[str, object],
    dict[str, object],
    JobQueue[ContextTypes.DEFAULT_TYPE],
]

_MEDIA_MAINTENANCE_TASK = "media_maintenance_task"
_MEDIA_MAINTENANCE_STOP = "media_maintenance_stop"
_MEDIA_MAINTENANCE_INTERVAL_SECONDS = 300
_PREVIEW_RESOLVER = "preview_resolver"


def _polling_failure_category(error: Exception | None) -> str | None:
    if type(error) is not NetworkError and type(error) is not TimedOut:
        return None
    cause = error.__cause__
    if isinstance(cause, (httpx.NetworkError, httpx.TimeoutException, httpx.RemoteProtocolError)):
        return type(cause).__name__
    # Telegram may return a gateway error without a transport cause. The reviewed
    # polling logs also include connection failures retaining only a class prefix.
    if cause is None and type(error) is NetworkError:
        message = error.message.casefold()
        if message == "bad gateway":
            return "BadGateway"
        if message.startswith(("httpx.connecterror:", "connecterror:")):
            return "ConnectError"
    return None


async def _log_application_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    error = context.error
    # run_polling forwards getUpdates failures without an update, job, or task coroutine.
    if update is None and context.job is None and context.coroutine is None:
        category = _polling_failure_category(error)
        if category is not None:
            logging.getLogger(__name__).warning("Telegram polling failure (%s)", category)
            return
    logging.getLogger(__name__).error("Unhandled Telegram application error", exc_info=error)


async def _validate_storage_chat(application: App, settings: Settings) -> None:
    """Ensure STORAGE_CHAT_ID is reachable and private unless opted out."""
    try:
        chat = await application.bot.get_chat(settings.storage_chat_id)
    except TelegramError as exc:
        raise RuntimeError(strings.CONFIG_STORAGE_CHAT_UNREACHABLE) from exc

    if settings.allow_shared_storage:
        return
    if chat.type != ChatType.PRIVATE:
        raise RuntimeError(strings.CONFIG_STORAGE_CHAT_NOT_PRIVATE)


async def _maintain_downloads(
    download_dir: Path,
    stop_event: asyncio.Event,
    media_cache: MediaCache | None = None,
) -> None:
    """Periodically maintain download work and the optional media cache."""
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=_MEDIA_MAINTENANCE_INTERVAL_SECONDS)
        except TimeoutError:
            try:
                removed = await asyncio.to_thread(cleanup_stale_downloads, download_dir)
                if removed:
                    logging.getLogger(__name__).info(
                        "Removed %s stale download director%s",
                        removed,
                        "y" if removed == 1 else "ies",
                    )
                if media_cache is not None:
                    await _maintain_media_cache(media_cache)
            except Exception:
                logging.getLogger(__name__).warning(
                    "Periodic download cleanup failed", exc_info=True
                )


async def _maintain_media_cache(cache: MediaCache) -> None:
    """Keep optional cache metadata bounded and remove legacy credential keys."""
    try:
        rows_pruned, credential_rows_removed = await cache.maintain()
    except Exception:
        logging.getLogger(__name__).warning(
            "Periodic media-cache maintenance failed", exc_info=True
        )
        return
    if rows_pruned or credential_rows_removed:
        logging.getLogger(__name__).info(
            "Media-cache maintenance removed %s least-recently-used rows and "
            "%s credential-bearing rows",
            rows_pruned,
            credential_rows_removed,
        )


async def _post_init(application: App) -> None:
    """Run startup housekeeping and fetch bot identity if needed."""
    settings = application.bot_data.get("settings")
    download_dir = getattr(settings, "download_dir", None)
    if isinstance(download_dir, Path):
        try:
            removed = await asyncio.to_thread(cleanup_stale_downloads, download_dir)
        except Exception:
            logging.getLogger(__name__).warning("Startup download cleanup failed", exc_info=True)
            removed = 0
        if removed:
            logging.getLogger(__name__).info(
                "Removed %s stale download director%s on startup",
                removed,
                "y" if removed == 1 else "ies",
            )

    if application.bot._bot_user is None:
        for attempt in range(1, 4):
            try:
                await application.bot.get_me()
                break
            except Exception:
                if attempt == 3:
                    raise
                await asyncio.sleep(1.0)

    if isinstance(settings, Settings):
        await _validate_storage_chat(application, settings)
    panel = application.bot_data.get("admin_panel")
    if isinstance(panel, Panel):
        logging.getLogger("telegram_share_bot").addHandler(panel.events)
    history = application.bot_data.get("history")
    if isinstance(history, History):
        history.task = asyncio.create_task(history.run(), name="monitoring-history")
    alerts = application.bot_data.get("alerts")
    if isinstance(alerts, Alerts):
        alerts.task = asyncio.create_task(alerts.run(application.bot), name="monitoring-alerts")
    media_cache = application.bot_data.get("media_cache")
    if isinstance(media_cache, MediaCache):
        await _maintain_media_cache(media_cache)
    preview_resolver = application.bot_data.get(_PREVIEW_RESOLVER)
    if isinstance(preview_resolver, PreviewResolver):
        await preview_resolver.start()
    if isinstance(download_dir, Path):
        stop_event = asyncio.Event()
        application.bot_data[_MEDIA_MAINTENANCE_STOP] = stop_event
        application.bot_data[_MEDIA_MAINTENANCE_TASK] = asyncio.create_task(
            _maintain_downloads(
                download_dir,
                stop_event,
                media_cache if isinstance(media_cache, MediaCache) else None,
            ),
            name="media-download-maintenance",
        )


async def _shutdown_resources(application: App) -> None:
    preview_resolver = application.bot_data.get(_PREVIEW_RESOLVER)
    stop_event = application.bot_data.get(_MEDIA_MAINTENANCE_STOP)
    task = application.bot_data.get(_MEDIA_MAINTENANCE_TASK)
    try:
        if isinstance(preview_resolver, PreviewResolver):
            await preview_resolver.close()
    finally:
        if isinstance(stop_event, asyncio.Event):
            stop_event.set()
        if isinstance(task, asyncio.Task):
            with contextlib.suppress(asyncio.CancelledError):
                await task


async def _post_shutdown(application: App) -> None:
    try:
        alerts = application.bot_data.get("alerts")
        if isinstance(alerts, Alerts):
            await alerts.close()
        panel = application.bot_data.get("admin_panel")
        if isinstance(panel, Panel):
            logging.getLogger("telegram_share_bot").removeHandler(panel.events)
            for session in panel.sessions.values():
                session.stop()
        await _shutdown_resources(application)
        history = application.bot_data.get("history")
        if isinstance(history, History) and history.task:
            history.stop.set()
            await history.task
    finally:
        runtime = application.bot_data.get("proxy_runtime")
        if isinstance(runtime, ProxyRuntime):
            await asyncio.to_thread(close_proxy, runtime)


def build_application() -> App:
    settings = load_settings()
    # Explicit fields keep tests/embedders with older settings objects direct by default.
    proxy_url = getattr(settings, "http_proxy", None)
    proxy_url = proxy_url if isinstance(proxy_url, str) else None
    dns_url = getattr(settings, "proxy_dns_url", None)
    runtime = configure_proxy(
        proxy_url,
        dns_protection=getattr(settings, "proxy_dns_protection", True) is not False,
        **({"dns_url": dns_url} if isinstance(dns_url, str) else {}),
    )
    try:
        application = _build_application(settings, runtime.client_proxy_url if runtime else None)
    except BaseException:
        close_proxy(runtime)
        raise
    application.bot_data["proxy_runtime"] = runtime
    if runtime is not None:
        logging.getLogger(__name__).log(
            logging.INFO if runtime.dns_protection else logging.WARNING,
            "Outbound proxy enabled; DNS destination protection=%s; direct fallback disabled",
            "enabled"
            if runtime.dns_protection
            else "disabled (proxy must enforce safe destinations)",
        )
    return application


def _build_application(settings: Settings, proxy_url: str | None) -> App:
    raw_upload_timeout = getattr(settings, "upload_timeout_seconds", DEFAULT_UPLOAD_TIMEOUT_SECONDS)
    try:
        upload_timeout = float(raw_upload_timeout)
    except (TypeError, ValueError):
        upload_timeout = float(DEFAULT_UPLOAD_TIMEOUT_SECONDS)

    poll = PollHealth()
    application: App = (
        Application.builder()
        .token(settings.bot_token)
        .concurrent_updates(True)
        .request(
            HTTPXRequest(
                proxy=proxy_url,
                connect_timeout=15.0,
                read_timeout=30.0,
                write_timeout=20.0,
                media_write_timeout=upload_timeout,
                pool_timeout=5.0,
                httpx_kwargs={"trust_env": False},
            )
        )
        .get_updates_request(
            HTTPXRequest(
                connection_pool_size=1,
                proxy=proxy_url,
                connect_timeout=15.0,
                read_timeout=30.0,
                write_timeout=20.0,
                pool_timeout=5.0,
                httpx_kwargs={"trust_env": False, "event_hooks": {"response": [poll.response]}},
            )
        )
        .post_init(_post_init)
        .post_shutdown(_post_shutdown)
        .build()
    )
    application.bot_data["settings"] = settings
    application.bot_data["media_cache"] = MediaCache(
        settings.cache_db_path, normalize_audio=settings.normalize_quiet_audio
    )
    user_settings_db_path = getattr(settings, "user_settings_db_path", None)
    if isinstance(user_settings_db_path, Path):
        application.bot_data["user_settings"] = UserSettingsStore(user_settings_db_path)
        admins = owners()
        if admins or os.getenv("MONITORING_ENABLED", "false").lower() == "true":
            history = History(user_settings_db_path.with_name("monitoring.db"))
            application.bot_data["history"] = history
            if admins:
                panel = Panel(admins, history)
                application.bot_data["admin_panel"] = panel
                if os.getenv("MONITORING_ALERTS", "true").lower() == "true":
                    application.bot_data["alerts"] = Alerts(panel, poll)
                application.add_handler(
                    CommandHandler("admin", panel.open, filters=filters.ChatType.PRIVATE)
                )
                application.add_handler(CallbackQueryHandler(panel.callback, pattern=r"^adm:"))
    raw_concurrency = getattr(
        settings, "max_concurrent_downloads", DEFAULT_MAX_CONCURRENT_DOWNLOADS
    )
    try:
        concurrency = int(raw_concurrency)
    except (TypeError, ValueError):
        concurrency = DEFAULT_MAX_CONCURRENT_DOWNLOADS
    # 0 preserves the documented unlimited-parallelism opt-out.
    application.bot_data["media_work_supervisor"] = MediaWorkSupervisor(
        concurrency,
        max_waiters=4 * concurrency if concurrency > 0 else 0,
    )
    application.bot_data[_PREVIEW_RESOLVER] = PreviewResolver()

    application.add_error_handler(_log_application_error)
    application.add_handler(CommandHandler("post", post_command, filters=filters.ChatType.PRIVATE))
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(
        CommandHandler("settings", settings_command, filters=filters.ChatType.PRIVATE)
    )
    application.add_handler(CallbackQueryHandler(settings_callback, pattern=r"^settings:"))
    application.add_handler(
        CommandHandler("audio", audio_command, filters=filters.ChatType.PRIVATE)
    )
    application.add_handler(
        CommandHandler("video", video_command, filters=filters.ChatType.PRIVATE)
    )
    application.add_handler(InlineQueryHandler(inline_query))
    application.add_handler(ChosenInlineResultHandler(chosen_inline_result))
    application.add_handler(
        CallbackQueryHandler(retry_inline_callback, pattern=r"^(retry|fallback):")
    )
    application.add_handler(CallbackQueryHandler(cancel_callback, pattern=r"^cancel:"))
    application.add_handler(
        CallbackQueryHandler(private_choice_cancel_callback, pattern=r"^direct-cancel:")
    )
    application.add_handler(
        CallbackQueryHandler(
            direct_format_callback,
            pattern=r"^(video|video-best|video-balanced|audio|post):",
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            clip_choice_callback,
            pattern=r"^(clipaudio|fullaudio|clip|full|clip-best|clip-balanced|full-best|full-balanced):",
        )
    )
    application.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,
            url_message,
        )
    )
    return application


def main() -> None:
    configure_logging()
    application = build_application()
    logging.getLogger(__name__).info(strings.STARTUP_POLLING)
    try:
        _run_polling(application)
    finally:
        runtime = application.bot_data.get("proxy_runtime")
        if isinstance(runtime, ProxyRuntime):
            close_proxy(runtime)


def _run_polling(application: App) -> None:
    application.run_polling(
        allowed_updates=[
            "message",
            "inline_query",
            "chosen_inline_result",
            "callback_query",
        ],
        drop_pending_updates=True,
        bootstrap_retries=5,
    )


if __name__ == "__main__":
    main()
