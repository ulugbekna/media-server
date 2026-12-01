#!/usr/bin/env python3
"""Compose Searcharr's existing handlers with media-server request controls."""

import asyncio
import html
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Dict, TypedDict

from telegram_status_sync.actions import signature
from telegram_status_sync.api import CLOUD_API, api_base, attachments_enabled


LOGGER = logging.getLogger("searcharr-ui")


class ActionResult(TypedDict, total=False):
    error: str
    notice: str
    text: str
    reply_markup: Dict[str, object]
    new_message: bool


def request_help_text(is_admin: bool, start_command: str) -> str:
    lines = [
        "<b>Requests and download cards</b>",
        "/requests - View shared movie and TV requests in your private bot chat.",
        "",
        "Each movie or series has one card which updates in place.",
        "<b>Details / Back</b> - Show or hide release names and technical information.",
        "<b>Refresh</b> - Check the latest download status.",
        "<b>Mute / Unmute alerts</b> - Change alerts for this request in your chat only. "
        "Muted cards still update.",
        "",
        "Routine progress edits the card without another message. "
        "Stopped downloads, errors and library imports get short alerts. "
        "Waiting-for-peers alerts require two continuous minutes.",
        "Download complete means the file may still need importing. "
        "Added to library does not confirm Plex has scanned it yet.",
        "",
        "<b>Pause and resume</b>",
    ]
    if attachments_enabled():
        lines[2:2] = [
            "/episodes - Choose completed episodes and receive the original video attachments.",
            "You can also tap Download episode on a TV request card. "
            "All authorized users can download; files are not compressed or split. "
            "The maximum is 2000 MB per file. Uploads run one at a time and may take "
            "several minutes. This does not start a new torrent download.",
        ]
    if is_admin:
        lines += [
            "As a Searcharr administrator, you can pause or resume eligible downloads "
            "from a request card. Confirm within 60 seconds, or choose Cancel.",
            "Only this request's incomplete downloads are affected; completed and "
            "seeding torrents are left alone. Resume is blocked when low-space "
            "protection or a stale disk guard makes it unsafe.",
        ]
    else:
        command = html.escape(start_command)
        lines += [
            "Download controls are available to Searcharr administrators only.",
            f"Sign in privately with <code>/{command} &lt;admin password&gt;</code>, "
            "then tap Refresh to reveal those buttons. Use the existing admin password, "
            "not the regular bot password.",
        ]
    return "\n".join(lines)


async def help_with_requests(update, context, bot):
    from bot.commands.help import help_command
    from bot.utils.auth import authenticated
    import settings

    await help_command(update, context, bot)
    role = authenticated(update.message.from_user.id)
    if role:
        await update.message.reply_text(
            request_help_text(role == 2, settings.searcharr_start_command_aliases[0]),
            parse_mode="HTML",
        )


def request_action(token: str, payload: Dict[str, object]) -> ActionResult:
    body = json.dumps({**payload, "timestamp": time.time()}, sort_keys=True).encode()
    request = urllib.request.Request(
        os.environ.get("SEARCHARR_STATUS_URL", "http://telegram-status-sync:8081") + "/ui",
        data=body,
        headers={
            "Content-Type": "application/json",
            "X-Searcharr-Signature": signature(token, body),
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            result = json.load(response)
    except urllib.error.HTTPError as error:
        try:
            result = json.load(error)
        except ValueError:
            LOGGER.error("request-control service returned HTTP %d", error.code)
            return {"error": "Request controls are unavailable. Please try again shortly."}
        finally:
            error.close()
    except (urllib.error.URLError, OSError, ValueError):
        LOGGER.error("request-control service is unavailable")
        return {"error": "Request controls are unavailable. Please try again shortly."}
    if not isinstance(result, dict):
        LOGGER.error("request-control service returned an invalid response")
        return {"error": "Could not read the request status. Please try again."}
    if isinstance(result.get("error"), str):
        return {"error": result["error"]}
    if isinstance(result.get("text"), str) and isinstance(result.get("reply_markup"), dict):
        return {
            "text": result["text"], "reply_markup": result["reply_markup"],
            "new_message": result.get("new_message") is True,
        }
    if isinstance(result.get("notice"), str):
        return {"notice": result["notice"]}
    LOGGER.error("request-control service returned an incomplete response")
    return {"error": "Could not read the request status. Please try again."}


def main():
    # These are the application modules from the pinned Searcharr image.
    # Compose its public handlers; do not modify or monkey-patch the dependency.
    sys.path.insert(0, "/app")
    from config.settings_loader import load_settings
    settings = load_settings()
    from bot.searcharr_bot import SearcharrBot
    from bot.commands import register_commands
    from bot.callbacks import main_callback_handler
    from bot.utils.log import configure_logging
    from telegram import BotCommand, InlineKeyboardMarkup
    from telegram.error import TelegramError
    from telegram.ext import ApplicationBuilder, CallbackQueryHandler, CommandHandler

    configure_logging(False, True)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        base = api_base()
    except ValueError as error:
        LOGGER.error("%s", error)
        return 2
    reserved = {"requests", "episodes"} if attachments_enabled() else {"requests"}
    if any(reserved.intersection(getattr(settings, name, [])) for name in (
        "searcharr_help_command_aliases", "searcharr_start_command_aliases",
        "searcharr_users_command_aliases", "sonarr_series_command_aliases",
        "radarr_movie_command_aliases",
    )):
        LOGGER.error("a Searcharr alias conflicts with a reserved request command")
        return 2
    expected_sonarr = settings.sonarr_enabled
    expected_radarr = settings.radarr_enabled
    bot = SearcharrBot(settings.tgram_token)
    if (expected_sonarr and bot.sonarr is None) or (expected_radarr and bot.radarr is None):
        LOGGER.error("an enabled Searcharr service failed to initialize")
        return 1

    async def ui_callback(update, context):
        query = update.callback_query
        if query is None or query.message is None:
            if query:
                await query.answer("Use the card in your private bot chat.", show_alert=True)
            return
        result = await asyncio.to_thread(request_action, settings.tgram_token, {
            "chat_id": query.message.chat.id, "user_id": query.from_user.id,
            "message_id": query.message.message_id, "data": query.data,
        })
        if result.get("error"):
            await query.answer(result["error"], show_alert=True)
        elif "text" in result:
            markup = InlineKeyboardMarkup.de_json(result["reply_markup"], context.bot)
            if result.get("new_message"):
                await query.message.reply_text(result["text"], parse_mode="HTML", reply_markup=markup)
            else:
                await query.edit_message_text(result["text"], parse_mode="HTML", reply_markup=markup)
            await query.answer()
        else:
            await query.answer(result.get("notice", ""))

    async def list_command(update, context, data):
        result = await asyncio.to_thread(request_action, settings.tgram_token, {
            "chat_id": update.effective_chat.id, "user_id": update.effective_user.id,
            "message_id": 0, "data": data,
        })
        if result.get("error"):
            await update.effective_message.reply_text(result["error"])
        else:
            await update.effective_message.reply_text(
                result["text"], parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup.de_json(result["reply_markup"], context.bot),
            )

    async def menu(application):
        commands = [BotCommand("requests", "View request status")]
        if bot.radarr:
            commands.append(BotCommand(settings.radarr_movie_command_aliases[0], "Find a movie"))
        if bot.sonarr:
            commands.append(BotCommand(settings.sonarr_series_command_aliases[0], "Find a TV series"))
            if attachments_enabled():
                commands.append(BotCommand("episodes", "Download completed episodes"))
        commands.append(BotCommand(settings.searcharr_help_command_aliases[0], "How to use this bot"))
        try:
            await application.bot.set_my_commands(commands)
        except TelegramError as error:
            LOGGER.error("could not update the Telegram command menu (%s)", type(error).__name__)

    async def on_error(update, context):
        LOGGER.error("bot handler failed (%s)", type(context.error).__name__)
        if update and update.callback_query:
            await update.callback_query.answer("Something went wrong. Please try again.", show_alert=True)
        elif update and update.effective_message:
            await update.effective_message.reply_text("Something went wrong. Please try again.")

    builder = ApplicationBuilder().token(settings.tgram_token).job_queue(None).post_init(menu)
    if base != CLOUD_API:
        builder.base_url(base + "/bot").base_file_url(base + "/file/bot").local_mode(True)
    application = builder.build()
    application.add_handler(CommandHandler(
        "requests", lambda update, context: list_command(update, context, "rq:list:0"),
    ))
    if attachments_enabled():
        application.add_handler(CommandHandler(
            "episodes", lambda update, context: list_command(update, context, "rq:library:0"),
        ))
    application.add_handler(CallbackQueryHandler(ui_callback, pattern=r"^rq:"))
    for command in settings.searcharr_help_command_aliases:
        application.add_handler(CommandHandler(
            command, lambda update, context: help_with_requests(update, context, bot),
        ))
    register_commands(application, bot)
    application.add_handler(CallbackQueryHandler(main_callback_handler(bot)))
    application.add_error_handler(on_error)
    if "--check" not in sys.argv:
        application.run_polling()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
