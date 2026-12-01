"""Authorized episode selection and durable, serialized Telegram uploads."""

import dataclasses
import logging
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Tuple

from telegram_status_sync.cards import (
    CardError, UnavailableRecipient, escaped, object_value, size_label,
)


MAX_EPISODE_BYTES = 2_000_000_000
UPLOAD_TIMEOUT_SECONDS = 3600
LOGGER = logging.getLogger("episode-attachments")


def positive_id(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise CardError("Invalid episode or series selection.")
    return value


def records(value: object) -> List[Dict[str, object]]:
    if not isinstance(value, list):
        raise CardError("The media library returned an invalid response.")
    return [object_value(item) for item in value]


@dataclasses.dataclass(frozen=True)
class Episode:
    series_id: int
    file_id: int
    label: str
    path: Path
    size: int
    modified_ns: int

    @property
    def cache_key(self) -> str:
        return f"{self.series_id}:{self.file_id}:{self.size}:{self.modified_ns}"


class EpisodeCatalog:
    def __init__(
        self, get: Callable[[str], object], data_root: Path = Path("/data"),
    ) -> None:
        self.get = get
        self.data_root = data_root

    def series(self) -> List[Dict[str, object]]:
        return sorted(
            records(self.get("/series")),
            key=lambda item: str(item.get("title", "")).casefold(),
        )

    def available(self, series_id: int) -> List[Tuple[int, str, int]]:
        positive_id(series_id)
        episodes = records(self.get(f"/episode?seriesId={series_id}"))
        files = records(self.get(f"/episodefile?seriesId={series_id}"))
        grouped: Dict[int, List[str]] = {}
        for episode in episodes:
            file_id = episode.get("episodeFileId")
            if (
                episode.get("hasFile") is True
                and isinstance(file_id, int) and not isinstance(file_id, bool) and file_id > 0
            ):
                season = episode.get("seasonNumber")
                number = episode.get("episodeNumber")
                if not isinstance(season, int) or not isinstance(number, int):
                    raise CardError("The library returned invalid episode numbering.")
                grouped.setdefault(file_id, []).append(f"S{season:02d}E{number:02d}")
        available = []
        for file in files:
            file_id = positive_id(file.get("id"))
            if file_id not in grouped:
                continue
            size = file.get("size")
            if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
                raise CardError("The library returned an invalid episode size.")
            label = " + ".join(sorted(set(grouped[file_id])))
            available.append((file_id, label, size))
        return sorted(available, key=lambda item: item[1])

    def resolve(self, series_id: int, file_id: int) -> Episode:
        positive_id(series_id)
        positive_id(file_id)
        series = object_value(self.get(f"/series/{series_id}"))
        file = object_value(self.get(f"/episodefile/{file_id}"))
        if (
            positive_id(series.get("id")) != series_id
            or positive_id(file.get("id")) != file_id
            or positive_id(file.get("seriesId")) != series_id
        ):
            raise CardError("That episode does not belong to this series.")
        selected = next(
            (item for item in self.available(series_id) if item[0] == file_id), None,
        )
        if selected is None:
            raise CardError("That episode is not fully imported into the library yet.")
        if selected[2] > MAX_EPISODE_BYTES:
            raise CardError("This episode exceeds Telegram's 2000 MB attachment limit.")
        series_path, file_path = series.get("path"), file.get("path")
        if not isinstance(series_path, str) or not isinstance(file_path, str):
            raise CardError("The library did not return an episode file location.")
        try:
            root = self.data_root.resolve(strict=True)
            directory = Path(series_path).resolve(strict=True)
            path = Path(file_path).resolve(strict=True)
            directory.relative_to(root)
            path.relative_to(directory)
            if not path.is_file():
                raise CardError("The episode video is not available on disk.")
            stat = path.stat()
        except (OSError, ValueError) as error:
            raise CardError("The episode is unavailable or outside the media storage.") from error
        if stat.st_size != selected[2]:
            raise CardError("The episode file is still changing. Please try again later.")
        if stat.st_size <= 0 or stat.st_size > MAX_EPISODE_BYTES:
            raise CardError("The episode must be a complete file of at most 2000 MB.")
        title = str(series.get("title") or "TV series")
        return Episode(
            series_id, file_id, f"{title} - {selected[1]}", path,
            stat.st_size, stat.st_mtime_ns,
        )


@dataclasses.dataclass(frozen=True)
class Transfer:
    id: int
    recipient: str
    series_id: int
    file_id: int
    size: int
    modified_ns: int
    label: str


class TransferStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        with self.connection() as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS episode_transfers ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, recipient TEXT NOT NULL, "
                "series_id INTEGER NOT NULL,file_id INTEGER NOT NULL,size INTEGER NOT NULL,"
                "modified_ns INTEGER NOT NULL,label TEXT NOT NULL,state TEXT NOT NULL,"
                "updated_at REAL NOT NULL,error TEXT NOT NULL DEFAULT '',"
                "notify_after REAL NOT NULL DEFAULT 0,notify_attempts INTEGER NOT NULL DEFAULT 0)"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS episode_file_cache "
                "(cache_key TEXT PRIMARY KEY,telegram_file_id TEXT NOT NULL)"
            )

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        try:
            with closing(sqlite3.connect(self.path, timeout=10)) as connection, connection:
                yield connection
        except sqlite3.Error as error:
            raise CardError("Could not save or read the episode upload queue.") from error

    def enqueue(self, recipient: str, episode: Episode) -> bool:
        with self.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT id FROM episode_transfers WHERE recipient=? AND series_id=? "
                "AND file_id=? AND state IN ('queued','uploading')",
                (recipient, episode.series_id, episode.file_id),
            ).fetchone()
            if existing:
                return False
            connection.execute(
                "INSERT INTO episode_transfers "
                "(recipient,series_id,file_id,size,modified_ns,label,state,updated_at) "
                "VALUES (?,?,?,?,?,?,'queued',?)",
                (recipient, episode.series_id, episode.file_id, episode.size,
                 episode.modified_ns, episode.label, time.time()),
            )
        return True

    def recover_interrupted(self) -> None:
        with self.connection() as connection:
            connection.execute(
                "UPDATE episode_transfers SET state='uncertain',notify_after=0,"
                "error='The previous upload was interrupted. It may still arrive. "
                "If it does not, choose the episode again.' WHERE state='uploading'"
            )

    def claim(self) -> Optional[Transfer]:
        with self.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute(
                "SELECT 1 FROM episode_transfers WHERE state='uploading' LIMIT 1"
            ).fetchone():
                return None
            row = connection.execute(
                "SELECT id,recipient,series_id,file_id,size,modified_ns,label "
                "FROM episode_transfers WHERE state='queued' ORDER BY id LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            connection.execute(
                "UPDATE episode_transfers SET state='uploading',updated_at=? WHERE id=?",
                (time.time(), row[0]),
            )
        return Transfer(*row)

    def finish(self, transfer: Transfer, state: str, error: str = "") -> None:
        with self.connection() as connection:
            connection.execute(
                "UPDATE episode_transfers SET state=?,error=?,updated_at=?,notify_after=0 "
                "WHERE id=?", (state, error, time.time(), transfer.id),
            )

    def cached(self, key: str) -> Optional[str]:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT telegram_file_id FROM episode_file_cache WHERE cache_key=?", (key,),
            ).fetchone()
        return str(row[0]) if row else None

    def cache(self, key: str, file_id: str) -> None:
        with self.connection() as connection:
            connection.execute(
                "INSERT INTO episode_file_cache VALUES (?,?) "
                "ON CONFLICT(cache_key) DO UPDATE SET telegram_file_id=excluded.telegram_file_id",
                (key, file_id),
            )

    def notifications(self) -> List[Tuple[int, str, str]]:
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT id,recipient,error FROM episode_transfers "
                "WHERE state IN ('failed','uncertain') AND notify_after<=? ORDER BY id LIMIT 10",
                (time.time(),),
            ).fetchall()
        return rows

    def notification_done(self, transfer_id: int, retry: bool = False) -> None:
        with self.connection() as connection:
            if retry:
                connection.execute(
                    "UPDATE episode_transfers SET notify_attempts=notify_attempts+1,"
                    "notify_after=? WHERE id=?", (time.time() + 60, transfer_id),
                )
            else:
                connection.execute(
                    "UPDATE episode_transfers SET state='notified' WHERE id=?", (transfer_id,),
                )

    def upload_in_progress(self, now: float) -> bool:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT updated_at FROM episode_transfers WHERE state='uploading' LIMIT 1"
            ).fetchone()
        return bool(row and 0 <= now - row[0] <= UPLOAD_TIMEOUT_SECONDS + 60)

    def notifications_stuck(self) -> bool:
        with self.connection() as connection:
            return connection.execute(
                "SELECT 1 FROM episode_transfers WHERE state IN ('failed','uncertain') "
                "AND notify_attempts>=3 LIMIT 1"
            ).fetchone() is not None


class EpisodeService:
    def __init__(
        self, store: TransferStore, catalog: EpisodeCatalog,
        authorized: Callable[[], Dict[str, str]],
        send: Callable[[str, Dict[str, str], bool], object],
        heartbeat: Callable[[], None],
    ) -> None:
        self.store = store
        self.catalog = catalog
        self.authorized = authorized
        self.send = send
        self.heartbeat = heartbeat
        self.wake = threading.Event()

    def library(self, page: int) -> Dict[str, object]:
        series = self.catalog.series()
        page = min(page, max(0, (len(series) - 1) // 8))
        rows = [[{
            "text": str(item.get("title") or "TV series")[:60],
            "callback_data": f"rq:episodes:{positive_id(item.get('id'))}:0",
        }] for item in series[page * 8:(page + 1) * 8]]
        navigation = []
        if page:
            navigation.append({"text": "Previous", "callback_data": f"rq:library:{page - 1}"})
        if (page + 1) * 8 < len(series):
            navigation.append({"text": "Next", "callback_data": f"rq:library:{page + 1}"})
        if navigation:
            rows.append(navigation)
        text = "<b>Download an episode</b>\nChoose a series from your server's library."
        if not series:
            text += "\nNo series are in Sonarr yet. Add one with /series."
        return {"text": text, "reply_markup": {"inline_keyboard": rows}}

    def episodes(self, series_id: int, page: int = 0) -> Dict[str, object]:
        available = self.catalog.available(series_id)
        page = min(page, max(0, (len(available) - 1) // 8))
        series = object_value(self.catalog.get(f"/series/{series_id}"))
        text = f"<b>{escaped(str(series.get('title') or 'TV series'))}</b>\n"
        text += "Choose a completed episode to receive its original video file."
        if not available:
            text += "\nNo completed episodes have been imported yet."
        rows = [[{
            "text": f"{label[:45]} \u00b7 {size_label(size)}",
            "callback_data": f"rq:download:{series_id}:{file_id}",
        }] for file_id, label, size in available[page * 8:(page + 1) * 8]]
        navigation = []
        if page:
            navigation.append({"text": "Previous", "callback_data": f"rq:episodes:{series_id}:{page - 1}"})
        if (page + 1) * 8 < len(available):
            navigation.append({"text": "Next", "callback_data": f"rq:episodes:{series_id}:{page + 1}"})
        if navigation:
            rows.append(navigation)
        rows.append([{"text": "Series library", "callback_data": "rq:library:0"}])
        return {"text": text, "reply_markup": {"inline_keyboard": rows}}

    def queue(self, recipient: str, series_id: int, file_id: int) -> Dict[str, object]:
        episode = self.catalog.resolve(series_id, file_id)
        added = self.store.enqueue(recipient, episode)
        self.wake.set()
        return {"notice": (
            "Episode queued. I'll send the attachment here; large files can take several minutes."
            if added else "This episode is already queued or uploading for you."
        )}

    def process_one(self) -> bool:
        transfer = self.store.claim()
        if transfer is None:
            return False
        try:
            chat_id = self.authorized().get(transfer.recipient)
            if chat_id is None:
                self.store.finish(transfer, "revoked")
                return True
            episode = self.catalog.resolve(transfer.series_id, transfer.file_id)
            if episode.size != transfer.size or episode.modified_ns != transfer.modified_ns:
                raise CardError("The episode was replaced after you selected it. Choose it again.")
            cached = self.store.cached(episode.cache_key)
            if not cached:
                self.send("sendMessage", {
                    "chat_id": chat_id, "text": (
                        f"Uploading {episode.label[:200]} ({size_label(episode.size)}). "
                        "I'll send the original file here. This may take several minutes."
                    ),
                }, False)
            result = object_value(self.send("sendDocument", {
                "chat_id": chat_id,
                "document": cached or episode.path.as_uri(),
                "caption": episode.label[:900],
                "disable_content_type_detection": "true",
            }, True))
            document = object_value(result.get("document"))
            telegram_file_id = document.get("file_id")
            if not isinstance(telegram_file_id, str) or not telegram_file_id:
                raise CardError("Telegram did not confirm delivery of the episode attachment.")
            if document.get("file_size") != episode.size:
                raise CardError("Telegram did not confirm the complete episode file size.")
            self.store.cache(episode.cache_key, telegram_file_id)
            self.store.finish(transfer, "sent")
            LOGGER.info("episode attachment delivered")
        except CardError as error:
            self.store.finish(
                transfer, "failed",
                f"Episode attachment could not be confirmed: {error} "
                "If Telegram later delivers it, do not request it again.",
            )
            LOGGER.error("episode attachment failed: %s", error)
        return True

    def notify_failures(self) -> None:
        recipients = self.authorized()
        for transfer_id, recipient, message in self.store.notifications():
            try:
                chat_id = recipients.get(recipient)
                if chat_id is not None:
                    self.send("sendMessage", {"chat_id": chat_id, "text": message[:3500]}, False)
                self.store.notification_done(transfer_id)
            except UnavailableRecipient:
                LOGGER.warning("episode recipient is unavailable; abandoning the notification")
                self.store.notification_done(transfer_id)
            except CardError as error:
                LOGGER.error("episode failure notification failed: %s", error)
                self.store.notification_done(transfer_id, retry=True)

    def run(self) -> None:
        self.store.recover_interrupted()
        while True:
            try:
                self.heartbeat()
                self.notify_failures()
                if self.process_one():
                    continue
            except CardError as error:
                LOGGER.error("episode upload worker failed: %s", error)
            self.wake.wait(2)
            self.wake.clear()
