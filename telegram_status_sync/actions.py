"""Authenticated UI actions, separate from Searcharr's Telegram update reader."""

import hashlib
import hmac
import json
import math
import secrets
import shutil
import sqlite3
import time
import urllib.parse
from pathlib import Path
from contextlib import closing
from typing import Callable, Dict, List, Optional

from telegram_status_sync.attachments import EpisodeService
from telegram_status_sync.cards import (
    Card, CardError, CardMessenger, CardStore, escaped, object_value, string_list,
)


def signature(token: str, body: bytes) -> str:
    return hmac.new(token.encode(), body, hashlib.sha256).hexdigest()


def user_role(database: Path, chat_id: str) -> int:
    uri = "file:" + urllib.parse.quote(str(database), safe="/:") + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection:
            row = connection.execute(
                "SELECT admin FROM users WHERE id=?", (chat_id,),
            ).fetchone()
    except sqlite3.Error as error:
        raise CardError("Could not verify bot permissions. Please try again.") from error
    return (2 if row[0] else 1) if row else 0


def ensure_resume_safe(data_path: Path, state_path: Path) -> None:
    from disk_guard.guard import GuardError, StateStore, incident_phase

    try:
        if not state_path.is_file():
            raise CardError("Resume blocked: the disk guard has not initialized its state.")
        state = StateStore(state_path).load()
        if not 0 <= time.time() - state.last_success_at <= 300 or state.last_success_at <= 0:
            raise CardError("Resume blocked: the disk guard is not reporting a fresh check.")
        free_bytes = shutil.disk_usage(data_path).free
        if incident_phase(free_bytes, state.active) != "normal" and not (
            state.active and incident_phase(free_bytes, state.active) == "recover"
        ):
            raise CardError(
                "Resume blocked by low-space protection. Free storage and try again."
            )
    except (OSError, GuardError) as error:
        raise CardError("Resume blocked: storage protection could not be verified.") from error


class Controller:
    def __init__(
        self, store: CardStore, messenger: CardMessenger, database: Path,
        digest: Callable[[str], str], refresh: Callable[[], None],
        targets: Callable[[Card, bool], List[str]],
        control: Callable[[List[str], bool], None],
        episodes: Optional[EpisodeService] = None,
    ) -> None:
        self.store = store
        self.messenger = messenger
        self.database = database
        self.digest = digest
        self.refresh = refresh
        self.targets = targets
        self.control = control
        self.episodes = episodes

    def handle(self, token: str, body: bytes, signed: str) -> Dict[str, object]:
        if not hmac.compare_digest(signature(token, body), signed):
            raise CardError("The UI request could not be authenticated.")
        try:
            request = object_value(json.loads(body))
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise CardError("Invalid UI request.") from error
        timestamp = request.get("timestamp")
        if (
            isinstance(timestamp, bool) or not isinstance(timestamp, (int, float))
            or not math.isfinite(timestamp)
            or abs(time.time() - timestamp) > 60
        ):
            raise CardError("This UI request expired. Please try again.")
        chat_id, sender = request.get("chat_id"), request.get("user_id")
        if (
            isinstance(chat_id, bool) or not isinstance(chat_id, int)
            or isinstance(sender, bool) or not isinstance(sender, int)
            or chat_id <= 0 or sender != chat_id
        ):
            raise CardError("Use request controls in your private chat with the bot.")
        role = user_role(self.database, str(chat_id))
        if role == 0:
            raise CardError("Please authenticate with /start before using request controls.")
        data = request.get("data")
        if not isinstance(data, str) or len(data) > 64:
            raise CardError("Invalid request control.")
        parts = data.split(":")
        if len(parts) not in {3, 4} or parts[0] != "rq":
            raise CardError("Unknown request control.")
        if parts[1] == "list":
            if not parts[2].isdigit():
                raise CardError("Invalid requests page.")
            return self.overview(int(parts[2]))
        if parts[1] in {"library", "episodes", "download"}:
            if self.episodes is None:
                raise CardError("Episode attachments are not enabled on this server.")
            if not all(item.isdigit() for item in parts[2:]):
                raise CardError("Invalid episode selection.")
            if parts[1] == "library" and len(parts) == 3:
                return self.episodes.library(int(parts[2]))
            if parts[1] == "episodes" and len(parts) == 4:
                return self.episodes.episodes(int(parts[2]), int(parts[3]))
            if parts[1] == "download" and len(parts) == 4:
                return self.episodes.queue(
                    self.digest(str(chat_id)), int(parts[2]), int(parts[3]),
                )
            raise CardError("Invalid episode selection.")

        with self.store.lock:
            view = self.store.by_token(parts[1], self.digest(str(chat_id)))
            if request.get("message_id") != view.message_id:
                raise CardError("This is an old card. Use the latest card in this chat.")
            card = self.store.get(view.key)
            action = parts[2]
            notice = ""
            if action == "episodes":
                if self.episodes is None or card.update.app != "sonarr":
                    raise CardError("Episode attachments are not enabled for this request.")
                series_id = card.update.key.split(":")[-1]
                if not series_id.isdigit():
                    raise CardError("This request has no series identifier.")
                return {**self.episodes.episodes(int(series_id)), "new_message": True}
            elif action in {"details", "summary"}:
                view.details = action == "details"
            elif action in {"mute", "unmute"}:
                view.muted = action == "mute"
                notice = "Alerts muted. This card will still update." if view.muted else "Alerts enabled."
                # Unmuting does not replay alerts from the muted interval.
                view.attention = card.attention(time.time())
                view.imports = len(card.imported_files)
            elif action == "refresh":
                self.refresh()
                notice = "Checking the latest download status..."
            elif action in {"pause", "resume"}:
                if role != 2:
                    raise CardError("Only Searcharr administrators can change downloads.")
                running = action == "resume"
                hashes = self.targets(card, running)
                if not hashes:
                    raise CardError("There are no eligible downloads for this action. Refresh the card.")
                view.pending = json.dumps({
                    "running": running, "hashes": sorted(hashes),
                    "nonce": secrets.token_urlsafe(8), "expires": time.time() + 60,
                })
            elif action == "cancel":
                view.pending = ""
                notice = "Cancelled. No downloads were changed."
            elif action == "confirm":
                if role != 2:
                    raise CardError("Only Searcharr administrators can change downloads.")
                if not view.pending or len(parts) != 4:
                    raise CardError("This confirmation is no longer valid.")
                pending = object_value(json.loads(view.pending))
                if (
                    pending.get("nonce") != parts[3]
                    or float(pending.get("expires", 0)) < time.time()
                ):
                    view.pending = ""
                    self.store.save_view(view)
                    raise CardError("Confirmation expired. Please try again.")
                running = pending.get("running")
                if not isinstance(running, bool):
                    raise CardError("Invalid download confirmation.")
                hashes = sorted(string_list(pending.get("hashes")))
                if sorted(self.targets(card, running)) != hashes:
                    view.pending = ""
                    self.store.save_view(view)
                    self.refresh()
                    raise CardError("Downloads changed. Refresh and confirm again.")
                # Consume the confirmation before the network call. An ambiguous
                # timeout must not replay a shared-server operation automatically.
                view.pending = ""
                self.store.save_view(view)
                try:
                    self.control(hashes, running)
                finally:
                    self.refresh()
                notice = "Resume requested; checking actual state." if running else "Pause requested; checking actual state."
            else:
                raise CardError("Unknown request control.")
            self.store.save_view(view)
            self.messenger.publish(token, str(chat_id), card, view, role == 2)
            return {"notice": notice}

    def overview(self, page: int) -> Dict[str, object]:
        cards = self.store.cards()
        cards.sort(key=lambda card: not bool(card.active_downloads()))
        pages = max(1, (len(cards) + 7) // 8)
        page = min(page, pages - 1)
        lines = ["<b>Your server's requests</b>", ""]
        for card in cards[page * 8:(page + 1) * 8]:
            icon, status = card.status()
            lines += [f"{icon} <b>{escaped(card.update.title, 150)}</b>", status, ""]
        if not cards:
            lines.append("No tracked requests yet. Use /movie or /series to add one.")
        lines.append(f"<i>Page {page + 1} of {pages} \u00b7 Shared with authorized users</i>")
        buttons = []
        if page:
            buttons.append({"text": "Previous", "callback_data": f"rq:list:{page - 1}"})
        if page + 1 < pages:
            buttons.append({"text": "Next", "callback_data": f"rq:list:{page + 1}"})
        return {
            "text": "\n".join(lines),
            "reply_markup": {"inline_keyboard": [buttons] if buttons else []},
        }
