import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock

from telegram_status_sync.cards import CardMessenger, CardUpdate
from telegram_status_sync.actions import signature
from telegram_status_sync.sync import (
    Delivery,
    EVENT_SETTINGS,
    EventStore,
    MANAGED_NOTIFICATION_NAME,
    PermanentDeliveryError,
    ArrClient,
    QBittorrentClient,
    SONARR_EVENT_SETTINGS,
    SyncConfig,
    SyncError,
    TelegramNotifier,
    build_webhook_payload,
    deliver_due,
    event_dedupe_key,
    format_event,
    load_config,
    notify_download_states,
    read_authorized_chat_ids,
    recipient_digest,
    recover_arr_state,
    synchronize_webhook,
    webhook_matches,
)


def webhook_schema(app="radarr"):
    return {
        **{
            key: False for key in (
                EVENT_SETTINGS if app == "radarr" else SONARR_EVENT_SETTINGS
            )
        },
        "name": "",
        "implementationName": "Webhook",
        "implementation": "Webhook",
        "configContract": "WebhookSettings",
        "fields": [
            {"name": "url", "value": None},
            {"name": "method", "value": 1},
            {"name": "username", "value": None},
            {"name": "password", "value": None},
            {"name": "headers", "value": []},
        ],
        "tags": [],
    }


class FakeRadarrClient:
    app = "radarr"

    def __init__(self, notifications=None):
        self.existing = notifications or []
        self.created = []
        self.updated = []
        self.deleted = []

    def webhook_schema(self):
        return webhook_schema()

    def notifications(self):
        return self.existing

    def create(self, payload):
        self.created.append(payload)

    def update(self, notification_id, payload):
        self.updated.append((notification_id, payload))

    def delete(self, notification_id):
        self.deleted.append(notification_id)


class FakeNotifier:
    def __init__(self, failing_chat_id=None, unavailable_chat_id=None, store=None):
        self.failing_chat_id = failing_chat_id
        self.unavailable_chat_id = unavailable_chat_id
        self.messages = []
        self.edits = []
        self.store = store

    def post_form(self, *, url, operation, fields):
        if url.endswith("/editMessageText"):
            self.edits.append((fields["chat_id"], fields["text"]))
            return {"ok": True, "result": True}
        self.send("", fields["chat_id"], fields["text"])
        return {"ok": True, "result": {"message_id": len(self.messages)}}

    def update_card(self, config, chat_id, delivery):
        card = self.store.cards.apply(delivery.event_id, CardUpdate.decode(delivery.card_data))
        view = self.store.cards.view(card.update.key, recipient_digest(chat_id))
        CardMessenger(self, self.store.cards).publish(config.bot_token, chat_id, card, view, False)

    def send(self, bot_token, chat_id, message):
        if chat_id == self.unavailable_chat_id:
            raise PermanentDeliveryError("blocked")
        if chat_id == self.failing_chat_id:
            raise SyncError("blocked")
        self.messages.append((chat_id, message))


class PagedTransport:
    def __init__(self):
        self.urls = []

    def request_json(self, **kwargs):
        self.urls.append(kwargs["url"])
        page = int(kwargs["url"].split("page=")[1].split("&")[0])
        if page == 1:
            ids = range(500, 250, -1)
        else:
            ids = range(250, 0, -1)
        return {"records": [{"id": history_id} for history_id in ids]}


class TelegramStatusSyncTests(unittest.TestCase):
    def _temporary_path(self, name):
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        return Path(temporary_directory.name) / name

    def _settings_file(self):
        path = self._temporary_path("settings.py")
        path.write_text(
            "\n".join(
                [
                    'tgram_token = "bot-secret"',
                    "radarr_enabled = True",
                    'radarr_url = "http://radarr:7878/"',
                    'radarr_api_key = "radarr-secret"',
                ]
            ),
            encoding="utf-8",
        )
        return path

    def _database_file(self, users):
        path = self._temporary_path("searcharr.db")
        with sqlite3.connect(path) as connection:
            connection.execute(
                "CREATE TABLE users (id INTEGER, username TEXT, admin TEXT)"
            )
            connection.executemany(
                "INSERT INTO users VALUES (?, ?, ?)",
                [(user_id, "user", "") for user_id in users],
            )
        return path

    def test_loads_settings_and_unique_authorized_users(self):
        config = load_config(self._settings_file())
        self.assertEqual(config.bot_token, "bot-secret")
        self.assertEqual(config.radarr_url, "http://radarr:7878")
        self.assertEqual(
            read_authorized_chat_ids(self._database_file([20, 10, 20])),
            ["10", "20"],
        )

    def test_builds_untagged_internal_lifecycle_webhook(self):
        payload = build_webhook_payload(webhook_schema())
        fields = {field["name"]: field["value"] for field in payload["fields"]}
        self.assertEqual(payload["name"], MANAGED_NOTIFICATION_NAME)
        self.assertEqual(payload["tags"], [])
        self.assertTrue(payload["onMovieAdded"])
        self.assertTrue(payload["onGrab"])
        self.assertTrue(payload["onDownload"])
        self.assertTrue(payload["onUpgrade"])
        self.assertTrue(payload["onManualInteractionRequired"])
        self.assertEqual(
            fields["url"],
            "http://telegram-status-sync:8081/radarr",
        )

    def test_tagged_or_duplicate_managed_webhooks_are_reconciled(self):
        desired = build_webhook_payload(webhook_schema())
        desired["id"] = 3
        tagged = {**desired, "tags": [99]}
        duplicate = {**desired, "id": 7, "name": "Renamed by user"}
        client = FakeRadarrClient([tagged, duplicate])

        result = synchronize_webhook(client)

        self.assertEqual(result.removed, 1)
        self.assertEqual(result.updated, 1)
        self.assertEqual(client.deleted, [7])
        self.assertFalse(webhook_matches(tagged, desired))

    def test_formats_grab_import_and_manual_action(self):
        movie = {"title": "WALL-E", "year": 2008, "tmdbId": 10681}
        self.assertIn(
            "Torrent found: WALL-E (2008)",
            format_event(
                {
                    "eventType": "Grab",
                    "movie": movie,
                    "release": {"quality": "Remux-2160p"},
                }
            ),
        )
        self.assertIn(
            "Added to library: WALL-E (2008)",
            format_event(
                {
                    "eventType": "Download",
                    "movie": movie,
                    "movieFile": {"quality": "Remux-2160p"},
                    "isUpgrade": False,
                }
            ),
        )
        self.assertIn(
            "Reason: Not enough free space",
            format_event(
                {
                    "eventType": "ManualInteractionRequired",
                    "movie": movie,
                    "downloadStatusMessages": [
                        {"messages": ["Not enough free space"]}
                    ],
                }
            ),
        )

    def test_manual_webhook_and_queue_messages_share_dedupe_key(self):
        webhook_payload = {
            "eventType": "ManualInteractionRequired",
            "downloadId": "ABC",
            "downloadStatusMessages": [
                {"title": "empty", "messages": []},
                {"title": "problem", "messages": ["Needs import"]},
            ],
        }
        queue_payload = {
            "eventType": "ManualInteractionRequired",
            "downloadId": "ABC",
            "downloadStatusMessages": [
                {"title": "problem", "messages": ["Needs import"]}
            ],
        }

        self.assertEqual(
            event_dedupe_key(webhook_payload),
            event_dedupe_key(queue_payload),
        )

    def test_added_requests_do_not_claim_a_torrent_was_found(self):
        for payload in [
            {"eventType": "MovieAdded", "movie": {"id": 1, "title": "WALL-E"}},
            {"eventType": "SeriesAdd", "series": {"id": 1, "title": "Severance"}},
        ]:
            with self.subTest(event=payload["eventType"]):
                message = format_event(payload)
                self.assertIn("Waiting for a release", message)
                self.assertNotIn("Torrent found", message)

    def test_event_is_durable_until_each_recipient_succeeds(self):
        state_path = self._temporary_path("events.sqlite")
        store = EventStore(state_path)
        digest_10 = recipient_digest("10")
        digest_20 = recipient_digest("20")
        store.enqueue(
            "Ready",
            [digest_10, digest_20],
            "download:abc",
            clock=lambda: 100,
        )

        first = deliver_due(
            store,
            SyncConfig("token", "http://radarr:7878", "key"),
            ["10", "20"],
            FakeNotifier(failing_chat_id="10"),
            clock=lambda: 100,
        )
        self.assertEqual(first.delivered, 1)
        self.assertEqual(first.failed, 1)
        self.assertEqual(store.pending_count(), 1)

        second = deliver_due(
            EventStore(state_path),
            SyncConfig("token", "http://radarr:7878", "key"),
            ["10", "20"],
            FakeNotifier(),
            clock=lambda: 103,
        )
        self.assertEqual(second.delivered, 1)
        self.assertEqual(store.pending_count(), 0)

    def test_revoked_recipient_is_removed_from_pending_event(self):
        store = EventStore(self._temporary_path("events.sqlite"))
        store.enqueue(
            "Ready",
            [recipient_digest("10"), recipient_digest("20")],
            "download:abc",
            clock=lambda: 100,
        )

        result = deliver_due(
            store,
            SyncConfig("token", "http://radarr:7878", "key"),
            ["20"],
            FakeNotifier(),
            clock=lambda: 100,
        )

        self.assertEqual(result.revoked, 1)
        self.assertEqual(result.delivered, 1)
        self.assertEqual(store.pending_count(), 0)

    def test_pending_delivery_is_atomically_claimed(self):
        state_path = self._temporary_path("events.sqlite")
        first_store = EventStore(state_path)
        first_store.enqueue(
            "Ready",
            [recipient_digest("10")],
            "download:abc",
            clock=lambda: 100,
        )

        self.assertEqual(len(first_store.due(100)), 1)
        self.assertEqual(len(EventStore(state_path).due(100)), 0)

    def test_unavailable_recipient_is_abandoned_without_sticking_health(self):
        store = EventStore(self._temporary_path("events.sqlite"))
        store.enqueue(
            "Ready",
            [recipient_digest("10")],
            "download:abc",
            clock=lambda: 100,
        )

        result = deliver_due(
            store,
            SyncConfig("token", "http://radarr:7878", "key"),
            ["10"],
            FakeNotifier(unavailable_chat_id="10"),
            clock=lambda: 100,
        )

        self.assertEqual(result.abandoned, 1)
        self.assertEqual(store.pending_count(), 0)

    def test_recipient_cache_survives_live_database_outage(self):
        state_path = self._temporary_path("events.sqlite")
        store = EventStore(state_path)
        expected = [recipient_digest("10"), recipient_digest("20")]
        store.cache_recipients(expected)

        self.assertEqual(EventStore(state_path).cached_recipients(), expected)

    def test_history_recovery_is_baselined_then_deduplicated(self):
        class HistoryClient:
            app = "radarr"

            def __init__(self):
                self.records = [
                    {
                        "id": 1,
                        "eventType": "grabbed",
                        "downloadId": "ABC",
                        "movie": {
                            "id": 9,
                            "title": "WALL-E",
                            "year": 2008,
                            "tmdbId": 10681,
                        },
                        "quality": {"quality": {"name": "Remux-2160p"}},
                    }
                ]

            def history_since(self, last_history_id):
                if last_history_id is None:
                    return self.records
                return [
                    record
                    for record in self.records
                    if record["id"] > last_history_id
                ]

            def queue(self):
                return []

        store = EventStore(self._temporary_path("events.sqlite"))
        client = HistoryClient()
        recipients = [recipient_digest("10")]

        self.assertEqual(
            recover_arr_state(client, store, recipients, client.queue()),
            0,
        )
        client.records.append(
            {
                "id": 2,
                "eventType": "downloadFolderImported",
                "downloadId": "ABC",
                "movie": {
                    "id": 9,
                    "title": "WALL-E",
                    "year": 2008,
                    "tmdbId": 10681,
                },
                "quality": {"quality": {"name": "Remux-2160p"}},
            }
        )

        self.assertEqual(
            recover_arr_state(client, store, recipients, client.queue()),
            1,
        )
        self.assertEqual(
            recover_arr_state(client, store, recipients, client.queue()),
            0,
        )
        self.assertEqual(store.pending_count(), 1)

    def test_history_paginates_until_persisted_cursor(self):
        transport = PagedTransport()
        client = ArrClient(
            SyncConfig("token", "http://radarr:7878", "key"),
            transport,
        )

        records = client.history_since(100)

        self.assertEqual(len(records), 400)
        self.assertEqual(records[0]["id"], 500)
        self.assertEqual(records[-1]["id"], 101)
        self.assertEqual(len(transport.urls), 2)

    def test_sonarr_configuration_and_webhook_are_independent(self):
        path = self._settings_file()
        with path.open("a", encoding="utf-8") as settings:
            settings.write(
                '\nsonarr_enabled = True\nsonarr_url = "http://sonarr:8989"\n'
                'sonarr_api_key = "sonarr-secret"\n'
            )
        config = load_config(path)
        transport = Mock()
        transport.request_json.return_value = {"records": []}
        client = ArrClient(config, transport, "sonarr")
        client.queue()
        self.assertIn(
            "http://sonarr:8989/api/v3/queue?",
            transport.request_json.call_args.kwargs["url"],
        )
        self.assertIn(
            "includeEpisode=true",
            transport.request_json.call_args.kwargs["url"],
        )
        payload = build_webhook_payload(webhook_schema("sonarr"), "sonarr")
        self.assertTrue(payload["onSeriesAdd"])
        self.assertTrue(payload["onDownload"])
        self.assertFalse(payload["onImportComplete"])
        self.assertNotIn("onMovieAdded", payload)
        self.assertTrue(webhook_matches(payload, payload))
        client = FakeRadarrClient([{"id": 9, **payload}])
        client.app = "sonarr"
        client.webhook_schema = lambda: webhook_schema("sonarr")
        self.assertEqual(synchronize_webhook(client).created, 0)
        self.assertEqual(client.updated, [])

    def test_sonarr_imports_in_one_season_pack_are_not_deduplicated_away(self):
        from telegram_status_sync.sync import _history_payload

        payload = {
            "eventType": "Download", "downloadId": "ABC",
            "series": {"id": 1, "title": "Severance", "year": 2022},
            "episodes": [{"id": 2, "seasonNumber": 1, "episodeNumber": 2}],
            "episodeFile": {"id": 10, "quality": "HDTV-1080p"},
        }
        second = {**payload, "episodeFile": {"id": 11}}
        self.assertNotEqual(
            event_dedupe_key(payload, "sonarr"),
            event_dedupe_key(second, "sonarr"),
        )
        self.assertIn("Severance (2022) - S01E02", format_event(payload))
        recovered = _history_payload({
            "eventType": "downloadFolderImported", "downloadId": "ABC",
            "series": payload["series"], "episode": payload["episodes"][0],
            "data": {"fileId": "10"},
        })
        self.assertEqual(
            event_dedupe_key(payload, "sonarr"),
            event_dedupe_key(recovered, "sonarr"),
        )
        self.assertNotEqual(
            event_dedupe_key({"eventType": "Grab", "downloadId": "ABC"}),
            event_dedupe_key({"eventType": "Grab", "downloadId": "ABC"}, "sonarr"),
        )

    def test_download_transitions_survive_restarts_and_notify_again_on_resume(self):
        path = self._temporary_path("events.sqlite")
        store = EventStore(path)
        torrent_hash = "A" * 40
        record = {
            "downloadId": torrent_hash.lower(),
            "movie": {"id": 9, "title": "WALL-E", "year": 2008},
        }
        torrents = {torrent_hash: {"state": "downloading", "progress": 0.25}}
        recipients = [recipient_digest("10")]
        self.assertEqual(
            notify_download_states("radarr", [record], torrents, store, recipients), 1
        )
        torrents[torrent_hash]["progress"] = 0.4
        self.assertEqual(
            notify_download_states(
                "radarr", [record], torrents, EventStore(path), recipients,
            ), 1,
        )
        torrents[torrent_hash]["state"] = "stoppedDL"
        self.assertEqual(
            notify_download_states("radarr", [record], torrents, store, recipients), 1
        )
        torrents[torrent_hash]["state"] = "downloading"
        self.assertEqual(
            notify_download_states("radarr", [record], torrents, store, recipients), 1
        )
        notifier = FakeNotifier(store=store)
        deliver_due(store, SyncConfig("token", "http://radarr", "key"), ["10"], notifier)
        self.assertEqual(len(notifier.messages), 2)
        self.assertEqual(len(notifier.edits), 3)
        self.assertIn("<b>WALL-E (2008)</b>", notifier.messages[0][1])
        self.assertIn("25%", notifier.messages[0][1])
        self.assertIn("Stopped", notifier.messages[1][1])
        self.assertIn("Downloading", notifier.edits[-1][1])

    def test_torrent_states_do_not_confuse_download_completion_with_import(self):
        torrent_hash = "B" * 40
        record = {"downloadId": torrent_hash, "movie": {"id": 1, "title": "Example"}}
        for state, progress, headline in [
            ("queuedDL", 0, "Queued"),
            ("metaDL", 0, "Fetching torrent information"),
            ("stalledDL", 0.5, "Waiting for peers"),
            ("pausedDL", 0.5, "Stopped"),
            ("error", 1, "Download error"),
            ("missingFiles", 1, "Files missing"),
            ("uploading", 1, "Waiting for import"),
            ("stoppedUP", 1, "Waiting for import"),
            ("checkingDL", 0.3, "Checking files"),
            ("forcedDL", 0.2, "Downloading"),
        ]:
            with self.subTest(state=state):
                store = EventStore(self._temporary_path("events.sqlite"))
                notify_download_states(
                    "radarr", [record],
                    {torrent_hash: {"state": state, "progress": progress}},
                    store, [recipient_digest("10")],
                )
                notifier = FakeNotifier(store=store)
                deliver_due(
                    store, SyncConfig("token", "http://radarr", "key"), ["10"], notifier,
                )
                self.assertIn(headline, notifier.messages[0][1])
                self.assertNotIn("Ready to watch", notifier.messages[0][1])

    def test_tv_queue_groups_season_pack_and_tracks_missing_torrent(self):
        torrent_hash = "C" * 40
        records = [
            {
                "downloadId": torrent_hash,
                "series": {"id": 1, "title": "Severance", "year": 2022},
                "episode": {"seasonNumber": 1, "episodeNumber": episode},
            }
            for episode in [1, 2]
        ]
        store = EventStore(self._temporary_path("events.sqlite"))
        recipients = [recipient_digest("10")]
        self.assertEqual(
            notify_download_states("sonarr", records, {}, store, recipients), 1
        )
        self.assertEqual(
            notify_download_states(
                "sonarr", records,
                {torrent_hash: {"state": "downloading", "progress": 0.1}},
                store, recipients,
            ), 1,
        )
        notifier = FakeNotifier(store=store)
        deliver_due(store, SyncConfig("token", "http://radarr", "key"), ["10"], notifier)
        self.assertIn("Download not found", notifier.messages[0][1])
        self.assertEqual(len(notifier.messages), 1)
        self.assertIn("Downloading", notifier.edits[0][1])
        self.assertEqual(
            store.cards.get("sonarr:1").active_downloads()[0].episodes, ["S01E01", "S01E02"],
        )
        self.assertEqual(
            notify_download_states(
                "sonarr",
                [{**record, "trackedDownloadState": "imported"} for record in records],
                {}, store, recipients,
            ), 1,
        )

    def test_qbittorrent_fallback_remembers_endpoint_and_rejects_bad_data(self):
        transport = Mock()
        transport.request_json.side_effect = [
            SyncError("offline"),
            [{"hash": "a" * 40, "state": "stoppedDL", "progress": 0.1}],
            [],
        ]
        client = QBittorrentClient("http://gluetun:8080,http://qbittorrent:8080", transport)
        self.assertIn("A" * 40, client.torrents())
        self.assertEqual(client.torrents(), {})
        self.assertEqual(
            transport.request_json.call_args.kwargs["url"],
            "http://qbittorrent:8080/api/v2/torrents/info",
        )
        transport.request_json.side_effect = None
        transport.request_json.return_value = {"not": "torrents"}
        with self.assertRaises(SyncError):
            client.torrents()

    def test_invalid_torrent_states_are_rejected(self):
        from telegram_status_sync.sync import _torrent_state

        for torrent in [
            {"state": "downloading", "progress": float("nan")},
            {"state": "downloading", "progress": 2},
            {"state": "new-unsupported-state", "progress": 0},
            {"state": "downloading"},
        ]:
            with self.subTest(torrent=torrent), self.assertRaises(SyncError):
                _torrent_state(torrent)

    def test_running_service_delivers_movie_tv_transitions_and_survives_restart(self):
        messages = []
        edits = []
        notifications = {"radarr": [], "sonarr": []}
        queues = {"radarr": [], "sonarr": []}
        histories = {"radarr": [], "sonarr": []}
        qbit_outage = threading.Event()
        qbit_failed = threading.Event()
        movie_hash, tv_hash = "A" * 40, "B" * 40
        torrents = [
            {"hash": value, "state": "downloading", "progress": 0.25}
            for value in (movie_hash, tv_hash)
        ]

        class ApiHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def respond(self, payload):
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                path = urllib.parse.urlsplit(self.path).path
                app = path.split("/")[1]
                if path == "/api/v2/torrents/info":
                    if qbit_outage.is_set():
                        self.send_error(503)
                        qbit_failed.set()
                    else:
                        self.respond(torrents)
                elif path.endswith("/notification/schema"):
                    self.respond([webhook_schema(app)])
                elif path.endswith("/notification"):
                    self.respond(notifications[app])
                elif path.endswith("/queue"):
                    self.respond({"records": queues[app]})
                elif path.endswith("/history"):
                    self.respond({"records": histories[app]})
                else:
                    self.send_error(404)

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if self.path.endswith("/sendMessage"):
                    messages.append(urllib.parse.parse_qs(body.decode())["text"][0])
                    self.respond({"ok": True, "result": {"message_id": len(messages)}})
                elif self.path.endswith("/editMessageText"):
                    edits.append(urllib.parse.parse_qs(body.decode())["text"][0])
                    self.respond({"ok": True, "result": True})
                else:
                    app = self.path.split("/")[1]
                    payload = json.loads(body)
                    payload["id"] = 1
                    notifications[app].append(payload)
                    self.respond(payload)

        api = ThreadingHTTPServer(("127.0.0.1", 0), ApiHandler)
        thread = threading.Thread(target=api.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(api.server_close)
        self.addCleanup(api.shutdown)
        api_url = f"http://127.0.0.1:{api.server_port}"
        root = self._temporary_path("service")
        root.mkdir()
        settings = root / "settings.py"
        settings.write_text(
            'tgram_token = "test-token"\n'
            + "\n".join(
                f'{app}_enabled = True\n{app}_url = "{api_url}/{app}"\n'
                f'{app}_api_key = "test-key"\n'
                for app in ("radarr", "sonarr")
            ),
            encoding="utf-8",
        )
        database = self._database_file([10])
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        service_url = f"http://127.0.0.1:{port}"
        bootstrap = """
import sys
import urllib.request
from telegram_status_sync import sync
original_transport = sync.HttpTransport
def local_opener(request, **kwargs):
    if request.full_url.startswith("https://api.telegram.org/"):
        request = urllib.request.Request(
            sys.argv[1] + "/" + request.full_url.rsplit("/", 1)[-1],
            data=request.data, headers=dict(request.header_items()),
            method=request.method,
        )
    return urllib.request.urlopen(request, **kwargs)
class LocalTransport(original_transport):
    def __init__(self):
        super().__init__(opener=local_opener, attempts=1, timeout_seconds=2)
sync.HttpTransport = LocalTransport
raise SystemExit(sync.main(sys.argv[2:]))
"""
        command = [
            sys.executable, "-c", bootstrap, api_url,
            "--settings-path", str(settings), "--database-path", str(database),
            "--state-path", str(root / "events.sqlite"),
            "--sync-heartbeat-path", str(root / "sync-heartbeat"),
            "--worker-heartbeat-path", str(root / "worker-heartbeat"),
            "--listen-port", str(port), "--poll-seconds", "1",
        ]
        processes = []

        def stop(process):
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)

        def cleanup():
            for process in processes:
                stop(process)
                process.stdout.close()

        self.addCleanup(cleanup)

        def start():
            process = subprocess.Popen(
                command,
                cwd=Path(__file__).resolve().parents[1],
                env={
                    **os.environ, "PYTHONDONTWRITEBYTECODE": "1",
                    "TELEGRAM_STATUS_QBITTORRENT_URLS": api_url,
                },
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            )
            processes.append(process)
            return process

        process = start()

        def wait_for(predicate):
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    self.fail(process.stdout.read().decode())
                if predicate():
                    return
                time.sleep(0.05)
            self.fail(f"Timed out waiting for status service; messages: {messages}")

        wait_for(lambda: (root / "sync-heartbeat").exists())
        with urllib.request.urlopen(service_url + "/health", timeout=2) as response:
            self.assertEqual(response.status, 200)
        self.assertEqual(len(notifications["sonarr"]), 1)
        self.assertEqual(
            next(
                field["value"] for field in notifications["sonarr"][0]["fields"]
                if field["name"] == "url"
            ),
            "http://telegram-status-sync:8081/sonarr",
        )
        movie = {"id": 9, "title": "WALL-E", "year": 2008}
        series = {"id": 1, "title": "Severance", "year": 2022}

        def webhook(app, payload):
            request = urllib.request.Request(
                service_url + "/" + app, data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(request, timeout=2) as response:
                self.assertEqual(response.status, 200)

        for app, media, download_id in [
            ("radarr", {"movie": movie}, movie_hash),
            ("sonarr", {"series": series}, tv_hash),
        ]:
            webhook(app, {"eventType": "Grab", "downloadId": download_id, **media})
        wait_for(lambda: len(messages) == 2)
        self.assertTrue(all("<b>Torrent found</b>" in message for message in messages))
        queues["radarr"] = [{"movie": movie, "downloadId": movie_hash}]
        queues["sonarr"] = [
            {
                "series": series, "downloadId": tv_hash,
                "episode": {"seasonNumber": 1, "episodeNumber": number},
            }
            for number in [1, 2]
        ]
        for index, (state, headline) in enumerate([
            ("downloading", "Downloading"),
            ("stoppedDL", "Stopped"),
            ("error", "Download error"),
            ("stalledDL", "Waiting for peers"),
            ("downloading", "Downloading"),
            ("uploading", "Waiting for import"),
        ]):
            for torrent in torrents:
                torrent["state"] = state
                torrent["progress"] = 1 if state == "uploading" else 0.25
            wait_for(lambda: len(edits) >= 2 + 2 * index)
            self.assertTrue(all(
                headline in message for message in edits[-2:]
            ))
        self.assertEqual(len(messages), 6)
        self.assertFalse(any("Ready to watch:" in message for message in messages))
        with sqlite3.connect(root / "events.sqlite") as connection:
            row = connection.execute(
                "SELECT payload FROM card_views WHERE card_key='radarr:9'",
            ).fetchone()
        view = json.loads(row[0])

        def ui_action(data):
            body = json.dumps({
                "chat_id": 10, "user_id": 10, "message_id": view["message_id"],
                "data": data, "timestamp": time.time(),
            }).encode()
            return urllib.request.Request(
                service_url + "/ui", data=body,
                headers={"X-Searcharr-Signature": signature("test-token", body)},
            )

        with urllib.request.urlopen(ui_action("rq:list:0"), timeout=2) as response:
            self.assertIn("WALL-E", json.load(response)["text"])
        with urllib.request.urlopen(ui_action(f"rq:{view['token']}:details"), timeout=2) as response:
            self.assertEqual(response.status, 200)
        with self.assertRaises(urllib.error.HTTPError) as denied:
            urllib.request.urlopen(ui_action(f"rq:{view['token']}:pause"), timeout=2)
        self.assertIn("administrators", json.load(denied.exception)["error"])
        denied.exception.close()
        stop(process)
        old_heartbeat = (root / "sync-heartbeat").stat().st_mtime_ns
        process = start()
        wait_for(lambda: (root / "sync-heartbeat").stat().st_mtime_ns > old_heartbeat)
        first_heartbeat = (root / "sync-heartbeat").stat().st_mtime_ns
        wait_for(lambda: (root / "sync-heartbeat").stat().st_mtime_ns > first_heartbeat)
        self.assertEqual(len(messages), 6)
        recovery_heartbeat = (root / "sync-heartbeat").stat().st_mtime_ns
        qbit_outage.set()
        wait_for(qbit_failed.is_set)
        for file_id in [1, 2]:
            webhook("sonarr", {
                "eventType": "Download", "downloadId": tv_hash, "series": series,
                "episodes": [{"seasonNumber": 1, "episodeNumber": file_id}],
                "episodeFile": {"id": file_id},
            })
        wait_for(lambda: len(messages) == 8)
        self.assertTrue(all("Episodes added to library" in message for message in messages[-2:]))
        for file_id in [1, 2]:
            histories["sonarr"].append({
                "id": file_id, "eventType": "downloadFolderImported",
                "downloadId": tv_hash, "series": series,
                "episode": {"seasonNumber": 1, "episodeNumber": file_id},
                "data": {"fileId": str(file_id)},
            })
        qbit_outage.clear()
        wait_for(lambda: (root / "sync-heartbeat").stat().st_mtime_ns > recovery_heartbeat)
        self.assertEqual(len(messages), 8)


if __name__ == "__main__":
    unittest.main()
