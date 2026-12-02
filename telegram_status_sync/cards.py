"""Persistent, per-user Telegram request cards and their presentation."""

import dataclasses
import hashlib
import html
import json
import logging
import math
import re
import secrets
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Protocol, Tuple

from telegram_status_sync.api import attachments_enabled, bot_url

STALL_ALERT_SECONDS = 120


class CardError(RuntimeError):
    """A card operation failed; safe to display without exposing credentials."""


class UnavailableRecipient(CardError):
    """Telegram cannot deliver to this recipient."""


class MissingMessage(CardError):
    """The user deleted a previously delivered card."""


def object_value(value: object) -> Dict[str, object]:
    if not isinstance(value, dict):
        raise CardError("Invalid request-card data.")
    return value


def string_list(value: object) -> List[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise CardError("Invalid request-card list.")
    return value


@dataclasses.dataclass
class Download:
    download_id: str
    state: str
    progress: float
    release: str = ""
    quality: str = ""
    episodes: List[str] = dataclasses.field(default_factory=list)
    warnings: List[str] = dataclasses.field(default_factory=list)
    size: float = 0
    completed: float = 0
    speed: float = 0
    eta: float = 0

    @classmethod
    def decode(cls, value: object) -> "Download":
        data = object_value(value)
        texts = {}
        for key in ("download_id", "state", "release", "quality"):
            field = data.get(key, "")
            if not isinstance(field, str):
                raise CardError("Invalid download description.")
            texts[key] = field
        numbers = {}
        for key in ("progress", "size", "completed", "speed", "eta"):
            field = data.get(key, 0)
            if isinstance(field, bool) or not isinstance(field, (int, float)):
                raise CardError("Invalid download measurement.")
            if not math.isfinite(field) or field < 0:
                raise CardError("Invalid download measurement.")
            numbers[key] = float(field)
        if numbers["progress"] > 1:
            raise CardError("Invalid download progress.")
        return cls(
            **texts, **numbers,
            episodes=string_list(data.get("episodes", [])),
            warnings=string_list(data.get("warnings", [])),
        )


@dataclasses.dataclass
class CardUpdate:
    key: str
    app: str
    title: str
    kind: str
    link: str = ""
    downloads: List[Download] = dataclasses.field(default_factory=list)
    download_id: str = ""
    episodes: List[str] = dataclasses.field(default_factory=list)
    warnings: List[str] = dataclasses.field(default_factory=list)
    import_id: str = ""
    checked_at: float = dataclasses.field(default_factory=time.time)

    def encode(self) -> str:
        return json.dumps(dataclasses.asdict(self), sort_keys=True)

    @classmethod
    def decode(cls, value: str) -> "CardUpdate":
        try:
            data = object_value(json.loads(value))
        except json.JSONDecodeError as error:
            raise CardError("Invalid stored request-card update.") from error
        texts = {}
        for key in ("key", "app", "title", "kind", "link", "download_id", "import_id"):
            field = data.get(key, "")
            if not isinstance(field, str):
                raise CardError("Invalid request-card description.")
            texts[key] = field
        downloads = data.get("downloads", [])
        checked_at = data.get("checked_at")
        if not isinstance(downloads, list) or not isinstance(checked_at, (int, float)):
            raise CardError("Invalid request-card snapshot.")
        return cls(
            **texts, downloads=[Download.decode(item) for item in downloads],
            episodes=string_list(data.get("episodes", [])),
            warnings=string_list(data.get("warnings", [])),
            checked_at=float(checked_at),
        )


@dataclasses.dataclass
class Card:
    update: CardUpdate
    imports: Dict[str, List[str]] = dataclasses.field(default_factory=dict)
    imported_files: List[str] = dataclasses.field(default_factory=list)
    state_since: Dict[str, Tuple[str, float]] = dataclasses.field(default_factory=dict)

    def merge(self, update: CardUpdate) -> None:
        previous = {item.download_id: item for item in self.update.downloads}
        if update.kind == "queue":
            downloads = update.downloads
            update.warnings = sorted({
                warning for item in downloads for warning in item.warnings
            })
        else:
            downloads = list(previous.values())
            if update.kind == "grab" and update.download_id not in previous:
                downloads.append(Download(
                    update.download_id, "found", 0, episodes=update.episodes,
                ))
            if update.kind == "download":
                identity = update.import_id or update.download_id
                if identity and identity not in self.imported_files:
                    self.imported_files.append(identity)
                self.imports[update.download_id] = sorted(
                    set(self.imports.get(update.download_id, [])) | set(update.episodes)
                )
            if update.kind == "download":
                update.warnings = sorted({
                    warning for item in self.active_downloads() for warning in item.warnings
                })
            elif update.kind != "manualinteractionrequired":
                update.warnings = self.update.warnings
        for item in downloads:
            state = self.state_since.get(item.download_id)
            if state is None or state[0] != item.state:
                self.state_since[item.download_id] = (item.state, update.checked_at)
        update.downloads = downloads
        self.update = update

    def active_downloads(self) -> List[Download]:
        active = []
        for item in self.update.downloads:
            if item.download_id in self.imports:
                imported = self.imports[item.download_id]
                if self.update.app == "radarr" or (
                    item.episodes and set(item.episodes).issubset(imported)
                ):
                    continue
            active.append(item)
        return active

    def attention(self, now: float) -> str:
        problems = []
        for item in self.active_downloads():
            if item.state in {"error", "missing files", "stopped", "unavailable"}:
                problems.append(f"{item.download_id}:{item.state}")
            elif item.state == "stalled":
                since = self.state_since[item.download_id][1]
                if now - since >= STALL_ALERT_SECONDS:
                    problems.append(f"{item.download_id}:stalled")
        problems.extend(self.update.warnings)
        return json.dumps(sorted(problems)) if problems else ""

    def status(self) -> Tuple[str, str]:
        downloads = self.active_downloads()
        if self.update.warnings:
            return "\u26a0\ufe0f", "Needs attention"
        priorities = [
            ("error", "\u26a0\ufe0f", "Download error"),
            ("missing files", "\u26a0\ufe0f", "Files missing"),
            ("unavailable", "\u2753", "Download not found in qBittorrent"),
            ("stopped", "\u23f8\ufe0f", "Stopped"),
            ("stalled", "\u23f3", "Waiting for peers"),
            ("downloading", "\u2b07\ufe0f", "Downloading"),
            ("fetching metadata", "\u23f3", "Fetching torrent information"),
            ("queued", "\u23f3", "Queued"),
            ("checking files", "\U0001f50e", "Checking files"),
            ("allocating space", "\u23f3", "Preparing storage"),
            ("moving files", "\u23f3", "Moving files"),
            ("downloaded", "\U0001f4e5", "Download complete \u00b7 Waiting for import"),
            ("found", "\U0001f50e", "Torrent found"),
            ("unknown", "\u2753", "Download state unknown"),
        ]
        for state, icon, label in priorities:
            if any(item.state == state for item in downloads):
                return icon, label
        if self.imported_files:
            label = "Added to library" if self.update.app == "radarr" else "Episodes added to library"
            return "\u2705", label
        if self.update.kind == "queue":
            return "\u2753", "No active download"
        return "\u23f3", "Waiting for a release"

    def encode(self) -> str:
        return json.dumps({
            "update": self.update.encode(), "imports": self.imports,
            "imported_files": self.imported_files, "state_since": self.state_since,
        }, sort_keys=True)

    @classmethod
    def decode(cls, value: str) -> "Card":
        try:
            data = object_value(json.loads(value))
            update = data.get("update")
            if not isinstance(update, str):
                raise CardError("Invalid stored request card.")
            imports = {
                key: string_list(items)
                for key, items in object_value(data.get("imports")).items()
            }
            states = {}
            for key, item in object_value(data.get("state_since")).items():
                if (
                    not isinstance(item, list) or len(item) != 2
                    or not isinstance(item[0], str) or not isinstance(item[1], (int, float))
                ):
                    raise CardError("Invalid stored download-state timestamp.")
                states[key] = (item[0], float(item[1]))
            return cls(
                CardUpdate.decode(update), imports,
                string_list(data.get("imported_files")), states,
            )
        except json.JSONDecodeError as error:
            raise CardError("Invalid stored request card.") from error


@dataclasses.dataclass
class View:
    token: str
    key: str
    recipient: str
    message_id: Optional[int] = None
    details: bool = False
    muted: bool = False
    signature: str = ""
    attention: str = ""
    imports: int = 0
    pending: str = ""


class CardStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.RLock()
        with self.connection() as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS request_cards "
                "(card_key TEXT PRIMARY KEY, app TEXT NOT NULL, "
                "payload TEXT NOT NULL, event_id INTEGER NOT NULL)"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS card_views "
                "(token TEXT PRIMARY KEY, card_key TEXT NOT NULL, recipient TEXT NOT NULL, "
                "payload TEXT NOT NULL, UNIQUE(card_key, recipient))"
            )

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        try:
            with closing(sqlite3.connect(self.path, timeout=10)) as connection:
                with connection:
                    yield connection
        except sqlite3.Error as error:
            raise CardError("Could not save or read request-card state.") from error

    def apply(self, event_id: int, update: CardUpdate) -> Card:
        with self.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT payload,event_id FROM request_cards WHERE card_key=?", (update.key,),
            ).fetchone()
            card = Card.decode(row[0]) if row else Card(update)
            if row is None or event_id > row[1]:
                card.merge(update)
                connection.execute(
                    "INSERT INTO request_cards VALUES (?,?,?,?) "
                    "ON CONFLICT(card_key) DO UPDATE SET "
                    "payload=excluded.payload,event_id=excluded.event_id",
                    (update.key, update.app, card.encode(), event_id),
                )
            return card

    def get(self, key: str) -> Card:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT payload FROM request_cards WHERE card_key=?", (key,),
            ).fetchone()
        if row is None:
            raise CardError("This request is no longer available.")
        return Card.decode(row[0])

    def cards(self, app: Optional[str] = None) -> List[Card]:
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT payload FROM request_cards "
                "WHERE (? IS NULL OR app=?) ORDER BY event_id DESC",
                (app, app),
            ).fetchall()
        return [Card.decode(row[0]) for row in rows]

    def view(self, key: str, recipient: str) -> View:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT payload FROM card_views WHERE card_key=? AND recipient=?",
                (key, recipient),
            ).fetchone()
        if row:
            return self.decode_view(row[0])
        return View(secrets.token_urlsafe(12), key, recipient)

    @staticmethod
    def decode_view(payload: str) -> View:
        try:
            data = object_value(json.loads(payload))
            return View(**data)
        except (json.JSONDecodeError, TypeError) as error:
            raise CardError("Invalid stored request-card preferences.") from error

    def by_token(self, token: str, recipient: str) -> View:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT payload FROM card_views WHERE token=? AND recipient=?",
                (token, recipient),
            ).fetchone()
        if row is None:
            raise CardError("This card does not belong to your chat.")
        return self.decode_view(row[0])

    def save_view(self, view: View) -> None:
        with self.connection() as connection:
            connection.execute(
                "INSERT INTO card_views VALUES (?,?,?,?) "
                "ON CONFLICT(card_key,recipient) DO UPDATE SET payload=excluded.payload",
                (view.token, view.key, view.recipient, json.dumps(dataclasses.asdict(view))),
            )


def escaped(value: str, limit: int = 250) -> str:
    return html.escape(value[:limit] + ("\u2026" if len(value) > limit else ""))


def size_label(value: float) -> str:
    return f"{value / 1024**3:.1f} GiB" if value >= 1024**3 else f"{value / 1024**2:.0f} MiB"


def render(card: Card, view: View) -> str:
    update = card.update
    media_icon = "\U0001f3ac" if update.app == "radarr" else "\U0001f4fa"
    icon, status = card.status()
    lines = [f"{media_icon} <b>{escaped(update.title, 180)}</b>", f"{icon} <b>{status}</b>"]
    downloads = card.active_downloads()
    if downloads:
        total_size = sum(item.size for item in downloads)
        progress = (
            sum(item.progress * item.size for item in downloads) / total_size
            if total_size > 0 else sum(item.progress for item in downloads) / len(downloads)
        )
        filled = min(10, int(progress * 10))
        lines += [
            "",
            "\u25b0" * filled + "\u25b1" * (10 - filled) + f"  {progress:.0%}",
        ]
        measurements = []
        if total_size:
            measurements.append(
                f"{size_label(sum(item.completed for item in downloads))} / {size_label(total_size)}"
            )
        active = [item for item in downloads if item.state == "downloading" and item.speed > 0]
        if active:
            measurements.append(f"{sum(item.speed for item in active) / 1024**2:.1f} MiB/s")
            if len(active) == len(downloads) and all(0 < item.eta < 8640000 for item in active):
                minutes = max(1, round(max(item.eta for item in active) / 60))
                measurements.append(f"~{minutes} min remaining")
        if measurements:
            lines.append(" \u00b7 ".join(measurements))
        if len(downloads) > 1:
            lines.append(f"{len(downloads)} downloads in this request")
    if card.imported_files:
        if update.app == "sonarr":
            imported = sorted({episode for values in card.imports.values() for episode in values})
            lines.append(f"{len(imported) or len(card.imported_files)} episode(s) added to library")
            if downloads:
                lines.append("Other downloads are still in progress.")
        else:
            lines.append("Plex may need its next library scan.")
    if update.warnings:
        warning = "The media manager needs attention. Open Details for the reason."
        if any(
            phrase in text.lower() for text in update.warnings
            for phrase in ("not enough free space", "no space left", "disk full")
        ):
            warning = "Not enough free storage to finish this request."
        lines += ["", warning]
    if view.details:
        lines += ["", "<b>Download details</b>"]
        for item in downloads[:5]:
            label = item.release or ", ".join(item.episodes) or "Download"
            lines.append(escaped(label, 220))
            lines.append(escaped(f"{item.quality + ' / ' if item.quality else ''}{item.state}"))
        for warning in update.warnings[:5]:
            lines.append(escaped(warning, 220))
        if len(downloads) > 5:
            lines.append(f"+{len(downloads) - 5} more downloads")
    checked = time.strftime("%H:%M %Z", time.localtime(update.checked_at))
    lines += ["", f"<i>Checked {escaped(checked)}" + (" \u00b7 Alerts muted" if view.muted else "") + "</i>"]
    if view.pending:
        pending = object_value(json.loads(view.pending))
        action = "Resume" if pending.get("running") else "Pause"
        hashes = string_list(pending.get("hashes"))
        lines += ["", f"<b>{action} {len(hashes)} download(s) for this request?</b>"]
    return "\n".join(lines)


def keyboard(card: Card, view: View, admin: bool) -> Dict[str, object]:
    def button(text: str, action: str) -> Dict[str, str]:
        return {"text": text, "callback_data": f"rq:{view.token}:{action}"}

    if view.pending:
        pending = object_value(json.loads(view.pending))
        nonce = pending.get("nonce")
        return {"inline_keyboard": [[
            button("Confirm", f"confirm:{nonce}"), button("Cancel", "cancel"),
        ]]}
    rows = [[
        button("Back" if view.details else "Details", "summary" if view.details else "details"),
        button("Refresh", "refresh"),
    ], [button("Unmute alerts" if view.muted else "Mute alerts", "unmute" if view.muted else "mute")]]
    if admin:
        downloads = card.active_downloads()
        controls = []
        if any(item.state in {"downloading", "stalled", "queued", "fetching metadata", "checking files"} for item in downloads):
            controls.append(button("Pause downloads", "pause"))
        if any(item.state == "stopped" for item in downloads):
            controls.append(button("Resume downloads", "resume"))
        if controls:
            rows.append(controls)
    if card.update.app == "sonarr" and attachments_enabled():
        rows.append([button("Download episode", "episodes")])
    if card.update.link:
        rows.append([{"text": "Movie / series information", "url": card.update.link}])
    return {"inline_keyboard": rows}


class FormTransport(Protocol):
    def post_form(self, *, url: str, operation: str, fields: Dict[str, str]) -> object: ...


class CardMessenger:
    def __init__(self, transport: FormTransport, store: CardStore) -> None:
        self.transport = transport
        self.store = store

    def call(self, token: str, method: str, fields: Dict[str, str]) -> object:
        result = self.transport.post_form(
            url=bot_url(token, method),
            operation=f"Telegram request-card {method}", fields=fields,
        )
        response = object_value(result)
        if response.get("ok") is not True:
            code = response.get("error_code")
            description = str(response.get("description", "")).lower()
            if method == "editMessageText" and code == 400:
                if "message is not modified" in description:
                    return True
                if "message to edit not found" in description or "message can't be edited" in description:
                    raise MissingMessage("The previous card is no longer editable.")
            if code == 403 or (code == 400 and "chat not found" in description):
                raise UnavailableRecipient("This recipient is unavailable.")
            reason = response.get("description")
            if isinstance(reason, str) and reason.strip():
                sensitive = [token, fields.get("chat_id", ""), fields.get("document", "")]
                for value in sorted(filter(None, sensitive), key=len, reverse=True):
                    reason = reason.replace(value, "[redacted]")
                reason = re.sub(r"https?://\S+", "[url]", reason)
                reason = " ".join(reason.split())[:300]
                raise CardError(f"Telegram {method} failed (error {code}): {reason}")
            raise CardError(f"Telegram {method} failed (error {code}).")
        return response.get("result")

    def publish(self, token: str, chat_id: str, card: Card, view: View, admin: bool) -> None:
        if view.pending:
            pending = object_value(json.loads(view.pending))
            if float(pending.get("expires", 0)) < time.time():
                view.pending = ""
        text = render(card, view)
        markup = json.dumps(keyboard(card, view, admin))
        signature = hashlib.sha256((text + markup).encode()).hexdigest()
        fields = {
            "chat_id": chat_id, "text": text, "parse_mode": "HTML",
            "link_preview_options": '{"is_disabled":true}', "reply_markup": markup,
        }
        attention = card.attention(time.time())
        current_problems = set(string_list(json.loads(attention))) if attention else set()
        previous_problems = set(string_list(json.loads(view.attention))) if view.attention else set()
        new_problems = current_problems - previous_problems
        fresh_import = len(card.imported_files) > view.imports
        alert = bool(new_problems) or fresh_import
        first = view.message_id is None
        if not first and signature != view.signature:
            try:
                self.call(token, "editMessageText", {
                    **fields, "message_id": str(view.message_id),
                })
            except MissingMessage:
                # Deletion is recoverable, unlike malformed HTML or bad API requests.
                logging.getLogger("telegram-status-sync").warning(
                    "a deleted request card will be replaced"
                )
                first = True
        if first:
            result = object_value(self.call(token, "sendMessage", {
                **fields, "disable_notification": str(view.muted or not alert).lower(),
            }))
            message_id = result.get("message_id")
            if isinstance(message_id, bool) or not isinstance(message_id, int):
                raise CardError("Telegram did not return a request-card message ID.")
            view.message_id = message_id
        view.signature = signature
        self.store.save_view(view)
        if alert and not first and not view.muted:
            icon, status = "\u26a0\ufe0f", "Import needs attention"
            for state, label in [
                ("error", "Download error"),
                ("missing files", "Files missing"),
                ("unavailable", "Download not found in qBittorrent"),
                ("stopped", "Stopped"),
                ("stalled", "Waiting for peers for 2 minutes"),
            ]:
                if any(problem.endswith(":" + state) for problem in new_problems):
                    status = label
                    break
            if fresh_import:
                icon = "\u2705"
                status = (
                    "Added to library" if card.update.app == "radarr"
                    else "Episodes added to library"
                )
                if card.active_downloads():
                    status += " \u00b7 Other downloads are still in progress"
                if new_problems:
                    status += " \u00b7 A download needs attention"
            self.call(token, "sendMessage", {
                "chat_id": chat_id, "parse_mode": "HTML",
                "text": f"{icon} <b>{escaped(card.update.title, 180)}</b>\n{status}",
                "reply_parameters": json.dumps({
                    "message_id": view.message_id, "allow_sending_without_reply": True,
                }),
                "disable_notification": "false",
            })
        view.attention = attention
        view.imports = len(card.imported_files)
        self.store.save_view(view)
