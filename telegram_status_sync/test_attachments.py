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
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock, patch

from searcharr_ui.searcharr import request_help_text
from telegram_status_sync.actions import Controller, signature
from telegram_status_sync.api import api_base, bot_url
from telegram_status_sync.attachments import (
    MAX_EPISODE_BYTES, EpisodeCatalog, EpisodeService, TransferStore,
)
from telegram_status_sync.cards import CardError, CardMessenger, CardUpdate, keyboard
from telegram_status_sync.sync import EventStore, recipient_digest


class EpisodeAttachmentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.data = self.root / "data"
        self.series_path = self.data / "series"
        self.series_path.mkdir(parents=True)
        self.video = self.series_path / "episode.mkv"
        self.video.write_bytes(b"synthetic-video-data")
        self.size = self.video.stat().st_size
        self.file_series_id = 1
        self.file_path = self.video
        self.has_file = True
        self.catalog = EpisodeCatalog(self.get, self.data)
        self.jobs = TransferStore(self.root / "uploads.sqlite")
        self.allowed = {recipient_digest("20"): "20"}
        self.calls = []
        self.service = EpisodeService(
            self.jobs, self.catalog, lambda: self.allowed, self.send, Mock(),
        )

    def get(self, path):
        series = {"id": 1, "title": "Example <series>", "path": str(self.series_path)}
        file = {
            "id": 11, "seriesId": self.file_series_id,
            "path": str(self.file_path), "size": self.size,
        }
        if path == "/series":
            return [series]
        if path == "/series/1":
            return series
        if path == "/episodefile/11":
            return file
        if path == "/episodefile?seriesId=1":
            return [file]
        if path == "/episode?seriesId=1":
            return [{
                "id": 3, "seasonNumber": 1, "episodeNumber": 2,
                "episodeFileId": 11, "hasFile": self.has_file,
            }]
        raise CardError("Unknown test library item.")

    def send(self, method, fields, upload):
        self.calls.append((method, fields, upload))
        if method == "sendDocument":
            return {"document": {"file_id": "cached-telegram-file", "file_size": self.size}}
        return {}

    def state(self):
        with sqlite3.connect(self.jobs.path) as connection:
            return connection.execute(
                "SELECT state FROM episode_transfers ORDER BY id DESC LIMIT 1"
            ).fetchone()[0]

    def test_completed_episode_is_selected_by_id_and_sent_as_original_attachment(self):
        page = self.service.episodes(1)
        self.assertIn("Example &lt;series&gt;", page["text"])
        self.assertIn("rq:download:1:11", json.dumps(page["reply_markup"]))
        self.service.queue(recipient_digest("20"), 1, 11)
        self.assertTrue(self.service.process_one())
        self.assertEqual(self.state(), "sent")
        method, fields, long_upload = self.calls[-1]
        self.assertEqual(method, "sendDocument")
        self.assertEqual(fields["document"], self.video.resolve().as_uri())
        self.assertIn("S01E02", fields["caption"])
        self.assertTrue(long_upload)

    def test_double_click_is_deduplicated_and_later_requests_reuse_telegram_file_id(self):
        recipient = recipient_digest("20")
        self.service.queue(recipient, 1, 11)
        self.assertIn("already queued", self.service.queue(recipient, 1, 11)["notice"])
        self.service.process_one()
        self.service.queue(recipient, 1, 11)
        self.service.process_one()
        documents = [fields for method, fields, _ in self.calls if method == "sendDocument"]
        self.assertEqual(len(documents), 2)
        self.assertEqual(documents[1]["document"], "cached-telegram-file")
        self.assertEqual(sum(method == "sendMessage" for method, _, _ in self.calls), 1)

    def test_exact_attachment_limit_and_incomplete_file_checks(self):
        with self.video.open("wb") as file:
            file.truncate(MAX_EPISODE_BYTES)
        self.size = MAX_EPISODE_BYTES
        self.assertEqual(self.catalog.resolve(1, 11).size, MAX_EPISODE_BYTES)
        self.size += 1
        with self.assertRaisesRegex(CardError, "2000 MB"):
            self.catalog.resolve(1, 11)
        self.size = self.video.stat().st_size - 1
        with self.assertRaisesRegex(CardError, "still changing"):
            self.catalog.resolve(1, 11)
        self.has_file = False
        with self.assertRaisesRegex(CardError, "fully imported"):
            self.catalog.resolve(1, 11)

    def test_cross_series_paths_and_symlink_escape_are_rejected(self):
        self.file_series_id = 2
        with self.assertRaisesRegex(CardError, "belong"):
            self.catalog.resolve(1, 11)
        self.file_series_id = 1
        outside = self.root / "not-media.mkv"
        outside.write_bytes(b"synthetic-video-data")
        self.file_path = outside
        with self.assertRaisesRegex(CardError, "outside"):
            self.catalog.resolve(1, 11)
        link = self.series_path / "escaped.mkv"
        link.symlink_to(outside)
        self.file_path = link
        with self.assertRaisesRegex(CardError, "outside"):
            self.catalog.resolve(1, 11)

    def test_revoked_user_and_replaced_file_are_not_uploaded(self):
        self.service.queue(recipient_digest("20"), 1, 11)
        self.allowed.clear()
        self.service.process_one()
        self.assertEqual(self.state(), "revoked")
        self.assertEqual(self.calls, [])
        self.allowed[recipient_digest("20")] = "20"
        self.service.queue(recipient_digest("20"), 1, 11)
        self.video.write_bytes(b"a different complete episode")
        self.size = self.video.stat().st_size
        self.service.process_one()
        self.assertEqual(self.state(), "failed")
        self.assertEqual(self.calls, [])
        self.service.notify_failures()
        self.assertIn("replaced", self.calls[-1][1]["text"])

    def test_uploads_are_serialized_and_interrupted_uploads_are_not_automatically_replayed(self):
        episode = self.catalog.resolve(1, 11)
        self.jobs.enqueue(recipient_digest("20"), episode)
        claimed = self.jobs.claim()
        self.assertIsNotNone(claimed)
        self.assertIsNone(TransferStore(self.jobs.path).claim())
        self.assertTrue(self.jobs.upload_in_progress(time.time() + 1800))
        self.assertFalse(self.jobs.upload_in_progress(time.time() + 4000))
        restarted = TransferStore(self.jobs.path)
        restarted.recover_interrupted()
        self.assertIsNone(restarted.claim())
        self.assertEqual(self.state(), "uncertain")
        self.service.notify_failures()
        self.assertIn("may still arrive", self.calls[-1][1]["text"])
        self.assertEqual(self.state(), "notified")

    def test_telegram_must_confirm_the_complete_file_size_and_failures_are_reported(self):
        def partial(method, fields, upload):
            if method == "sendDocument":
                return {"document": {"file_id": "incomplete", "file_size": 1}}
            return self.send(method, fields, upload)

        self.service.send = partial
        self.service.queue(recipient_digest("20"), 1, 11)
        self.service.process_one()
        self.assertEqual(self.state(), "failed")
        self.assertIsNone(self.jobs.cached(self.catalog.resolve(1, 11).cache_key))
        self.service.notify_failures()
        self.assertIn("complete episode file size", self.calls[-1][1]["text"])
        self.assertFalse(self.service.process_one())

    def test_upload_timeout_does_not_replay_the_document_request(self):
        document_calls = []

        def timeout(method, fields, upload):
            if method == "sendDocument":
                document_calls.append(fields)
                raise CardError("Upload timed out; delivery is uncertain.")
            return self.send(method, fields, upload)

        self.service.send = timeout
        self.service.queue(recipient_digest("20"), 1, 11)
        self.service.process_one()
        self.assertFalse(self.service.process_one())
        self.assertEqual(len(document_calls), 1)
        self.service.notify_failures()
        self.assertIn("uncertain", self.calls[-1][1]["text"])

    def test_telegram_rejection_reason_survives_failure_notification_without_secrets(self):
        events = EventStore(self.root / "cards.sqlite")
        transport = Mock()
        token = "123456789:BOT_SECRET"
        private_chat = "987654321"
        private_document = "file:///data/private-episode.mkv"
        transport.post_form.return_value = {
            "ok": False, "error_code": 400,
            "description": (
                "Bad Request: upload temporarily rejected\n"
                f"{token} {private_chat} {private_document} "
                "https://example.test/secret?credential=PRIVATE"
            ),
        }
        messenger = CardMessenger(transport, events.cards)

        def rejected(method, fields, upload):
            if method == "sendDocument":
                return messenger.call(token, method, {
                    "chat_id": private_chat, "document": private_document,
                })
            return self.send(method, fields, upload)

        self.service.send = rejected
        self.service.queue(recipient_digest("20"), 1, 11)
        self.service.process_one()
        self.service.notify_failures()
        message = self.calls[-1][1]["text"]
        self.assertIn("Bad Request: upload temporarily rejected", message)
        for secret in [token, private_chat, private_document, "PRIVATE", "example.test"]:
            self.assertNotIn(secret, message)
        transport.post_form.assert_called_once()
        self.assertFalse(self.service.process_one())

    def test_authorized_regular_users_can_browse_and_queue_without_changing_request_card(self):
        events = EventStore(self.root / "cards.sqlite")
        database = self.root / "users.sqlite"
        with sqlite3.connect(database) as connection:
            connection.execute("CREATE TABLE users (id INTEGER,admin TEXT)")
            connection.execute("INSERT INTO users VALUES (20,'')")
        controller = Controller(
            events.cards, Mock(), database, recipient_digest, Mock(),
            Mock(), Mock(), self.service,
        )

        def action(data, user=20, message_id=0):
            body = json.dumps({
                "chat_id": user, "user_id": user, "message_id": message_id,
                "data": data, "timestamp": time.time(),
            }).encode()
            return controller.handle("token", body, signature("token", body))

        self.assertIn("Download an episode", action("rq:library:0")["text"])
        action("rq:download:1:11")
        self.assertEqual(self.state(), "queued")
        with self.assertRaisesRegex(CardError, "authenticate"):
            action("rq:download:1:11", user=99)
        card = events.cards.apply(1, CardUpdate("sonarr:1", "sonarr", "Series", "seriesadd"))
        view = events.cards.view("sonarr:1", recipient_digest("20"))
        view.message_id = 42
        events.cards.save_view(view)
        self.assertTrue(action(f"rq:{view.token}:episodes", message_id=42)["new_message"])
        self.assertEqual(events.cards.by_token(view.token, view.recipient).message_id, 42)
        with patch.dict(os.environ, {"TELEGRAM_EPISODE_ATTACHMENTS": "true"}):
            self.assertIn("Download episode", json.dumps(keyboard(card, view, False)))
            self.assertIn("/episodes", request_help_text(False, "start"))

    def test_local_api_origin_is_validated_without_allowing_embedded_credentials(self):
        with patch.dict(os.environ, {"TELEGRAM_BOT_API_URL": "http://telegram-bot-api:8081/"}):
            self.assertEqual(bot_url("TOKEN", "sendDocument"), "http://telegram-bot-api:8081/botTOKEN/sendDocument")
        for origin in ["file:///etc", "http://name:secret@host", "http://host/?token=x"]:
            with self.subTest(origin=origin), patch.dict(os.environ, {"TELEGRAM_BOT_API_URL": origin}):
                with self.assertRaises(ValueError):
                    api_base()

    def test_running_service_routes_episode_picker_to_background_attachment_upload(self):
        test = self
        documents = []
        notifications = {"radarr": [], "sonarr": []}

        class FakeApi(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def respond(self, value):
                body = json.dumps(value).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                app, path = self.path[1:].split("/api/v3", 1)
                endpoint = urlsplit(path).path
                if endpoint == "/notification/schema":
                    from telegram_status_sync.test_sync import webhook_schema
                    self.respond([webhook_schema(app)])
                elif endpoint == "/notification":
                    self.respond(notifications[app])
                elif endpoint in {"/queue", "/history"}:
                    self.respond({"records": []})
                else:
                    self.respond(test.get(path))

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if self.path.endswith("/notification"):
                    app = self.path.split("/")[1]
                    notifications[app].append({**json.loads(body), "id": 1})
                    self.respond(notifications[app][-1])
                    return
                fields = {key: items[0] for key, items in parse_qs(body.decode()).items()}
                if self.path.endswith("/sendDocument"):
                    documents.append(fields)
                    self.respond({
                        "ok": True, "result": {
                            "document": {"file_id": "integration-file", "file_size": test.size},
                        },
                    })
                else:
                    self.respond({"ok": True, "result": {"message_id": 1}})

        api = ThreadingHTTPServer(("127.0.0.1", 0), FakeApi)
        threading.Thread(target=api.serve_forever, daemon=True).start()
        self.addCleanup(api.server_close)
        self.addCleanup(api.shutdown)
        api_url = f"http://127.0.0.1:{api.server_port}"
        settings = self.root / "settings.py"
        settings.write_text(
            'tgram_token = "test-token"\n'
            + "\n".join(
                f'{app}_enabled = True\n{app}_url = "{api_url}/{app}"\n{app}_api_key = "key"'
                for app in ("radarr", "sonarr")
            ),
        )
        database = self.root / "users.sqlite"
        with sqlite3.connect(database) as connection:
            connection.execute("CREATE TABLE users (id INTEGER,admin TEXT)")
            connection.execute("INSERT INTO users VALUES (20,'')")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        bootstrap = """
import sys
from pathlib import Path
from telegram_status_sync import sync
catalog = sync.EpisodeCatalog
sync.EpisodeCatalog = lambda get: catalog(get, Path(sys.argv[1]))
sync.QBittorrentClient.torrents = lambda self: {}
raise SystemExit(sync.main(sys.argv[2:]))
"""
        process = subprocess.Popen([
            sys.executable, "-c", bootstrap, str(self.data),
            "--settings-path", str(settings), "--database-path", str(database),
            "--state-path", str(self.root / "service.sqlite"),
            "--sync-heartbeat-path", str(self.root / "sync-heartbeat"),
            "--worker-heartbeat-path", str(self.root / "worker-heartbeat"),
            "--episode-heartbeat-path", str(self.root / "episode-heartbeat"),
            "--listen-port", str(port), "--poll-seconds", "1",
        ], cwd=Path(__file__).resolve().parents[1], env={
            **os.environ, "PYTHONDONTWRITEBYTECODE": "1",
            "TELEGRAM_BOT_API_URL": api_url, "TELEGRAM_EPISODE_ATTACHMENTS": "true",
        }, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

        def cleanup():
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            process.stdout.close()

        self.addCleanup(cleanup)

        def wait_for(predicate):
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    self.fail(process.stdout.read().decode())
                if predicate():
                    return
                time.sleep(0.05)
            self.fail("Running attachment service did not reach expected state")

        wait_for(lambda: (self.root / "sync-heartbeat").exists())

        def action(data):
            body = json.dumps({
                "chat_id": 20, "user_id": 20, "data": data, "timestamp": time.time(),
            }).encode()
            request = urllib.request.Request(
                f"http://127.0.0.1:{port}/ui", data=body,
                headers={"X-Searcharr-Signature": signature("test-token", body)},
            )
            with urllib.request.urlopen(request, timeout=5) as response:
                return json.load(response)

        self.assertIn("Download an episode", action("rq:library:0")["text"])
        self.assertIn("S01E02", json.dumps(action("rq:episodes:1:0")))
        self.assertIn("queued", action("rq:download:1:11")["notice"])
        wait_for(lambda: len(documents) == 1)
        self.assertEqual(documents[0]["document"], self.video.resolve().as_uri())
        self.assertEqual(documents[0]["chat_id"], "20")
        wait_for(lambda: (self.root / "episode-heartbeat").exists())


if __name__ == "__main__":
    unittest.main()
