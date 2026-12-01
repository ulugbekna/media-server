import io
import json
import sqlite3
import sys
import tempfile
import time
import unittest
import urllib.error
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from disk_guard.guard import GIB, IncidentState, StateStore
from searcharr_ui.searcharr import help_with_requests, request_action
from telegram_status_sync.actions import Controller, ensure_resume_safe, signature
from telegram_status_sync.cards import (
    Card, CardError, CardUpdate, Download, keyboard, render,
)
from telegram_status_sync.sync import (
    ArrClient, EventStore, QBittorrentClient, SyncConfig, TelegramNotifier, deliver_due,
    download_targets, notify_download_states, recipient_digest,
)


class TelegramApi:
    def __init__(self):
        self.calls = []
        self.edit_error = None

    def post_form(self, *, url, operation, fields):
        method = url.rsplit("/", 1)[-1]
        self.calls.append((method, fields))
        if method == "editMessageText" and self.edit_error:
            return self.edit_error
        return {"ok": True, "result": {"message_id": len(self.calls)}}

    def messages(self):
        return [fields for method, fields in self.calls if method == "sendMessage"]


class RequestCardTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = EventStore(self.root / "events.sqlite")
        self.database = self.root / "users.sqlite"
        with sqlite3.connect(self.database) as connection:
            connection.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, admin TEXT)")
            connection.executemany("INSERT INTO users VALUES (?,?)", [(10, "1"), (20, "")])
        self.api = TelegramApi()
        self.notifier = TelegramNotifier(self.api, self.store, self.database)
        self.config = SyncConfig("test-token", "http://radarr", "key")
        self.refresh = Mock()
        self.targets = Mock(return_value=["A" * 40])
        self.control = Mock()
        self.controller = Controller(
            self.store.cards, self.notifier.messenger, self.database,
            recipient_digest, self.refresh, self.targets, self.control,
        )
        self.counter = 0

    def update(self, state="downloading", progress=0.4):
        return CardUpdate(
            "radarr:1", "radarr", "A <movie> & friends (2026)", "queue",
            downloads=[Download(
                "A" * 40, state, progress, release="PRIVATE.RELEASE.1080p.mkv",
                quality="WEB-DL-1080p", size=5 * GIB, completed=2 * GIB,
                speed=2 * 1024**2, eta=120,
            )],
        )

    def deliver(self, update, users=("10",)):
        self.counter += 1
        self.store.enqueue(
            "fallback", [recipient_digest(user) for user in users],
            f"test:{self.counter}", card_data=update.encode(),
        )
        deliver_due(self.store, self.config, users, self.notifier)
        self.assertEqual(self.store.pending_count(), 0)

    def view(self, user="10"):
        return self.store.cards.view("radarr:1", recipient_digest(user))

    def action(self, action, user=10, token=None, **changes):
        view = self.view(str(user))
        payload = {
            "chat_id": user, "user_id": user, "message_id": view.message_id,
            "data": f"rq:{token or view.token}:{action}", "timestamp": time.time(),
            **changes,
        }
        body = json.dumps(payload).encode()
        return self.controller.handle(self.config.bot_token, body, signature(self.config.bot_token, body))

    def test_cards_escape_html_hide_release_names_and_edit_in_place(self):
        self.deliver(self.update())
        first = self.view().message_id
        message = self.api.messages()[0]
        self.assertIn("<b>A &lt;movie&gt; &amp; friends (2026)</b>", message["text"])
        self.assertIn("40%", message["text"])
        self.assertIn("2.0 GiB / 5.0 GiB", message["text"])
        self.assertIn("~2 min remaining", message["text"])
        self.assertNotIn("PRIVATE.RELEASE", message["text"])
        self.assertEqual(message["parse_mode"], "HTML")
        self.deliver(self.update(progress=0.5))
        self.assertEqual(len(self.api.messages()), 1)
        self.assertEqual(self.view().message_id, first)
        self.action("details")
        self.assertIn("PRIVATE.RELEASE", self.api.calls[-1][1]["text"])
        self.action("summary")
        self.assertNotIn("PRIVATE.RELEASE", self.api.calls[-1][1]["text"])
        self.action("refresh")
        self.refresh.assert_called_once()

    def test_existing_database_and_plain_pending_messages_survive_migration(self):
        path = self.root / "old.sqlite"
        with sqlite3.connect(path) as connection:
            connection.execute(
                "CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "message TEXT NOT NULL, created_at REAL NOT NULL)"
            )
            connection.execute("INSERT INTO events VALUES (1,'old <plain> alert',0)")
        migrated = EventStore(path)
        with sqlite3.connect(path) as connection:
            connection.execute(
                "INSERT INTO deliveries VALUES (1,?,0,0,0)", (recipient_digest("10"),),
            )
        deliver_due(migrated, self.config, ["10"], self.notifier)
        self.assertEqual(self.api.messages()[0]["text"], "old <plain> alert")
        self.assertNotIn("parse_mode", self.api.messages()[0])
        self.assertEqual(migrated.pending_count(), 0)

    def test_multiple_torrents_for_one_series_produce_one_persistent_card(self):
        torrents = {
            value: {"state": "downloading", "progress": 0.4}
            for value in ("A" * 40, "B" * 40)
        }
        records = [
            {"series": {"id": 2, "title": "Series"}, "downloadId": value}
            for value in torrents
        ]
        self.assertEqual(notify_download_states(
            "sonarr", records, torrents, self.store, [recipient_digest("10")],
        ), 1)
        deliver_due(self.store, self.config, ["10"], self.notifier)
        self.assertEqual(len(self.api.messages()), 1)
        self.assertEqual(len(self.store.cards.get("sonarr:2").active_downloads()), 2)

    def test_preferences_are_per_recipient_and_survive_restart(self):
        self.deliver(self.update(), ("10", "20"))
        self.action("mute", user=20)
        self.deliver(self.update("stopped"), ("10", "20"))
        self.assertEqual(len(self.api.messages()), 3)
        self.assertEqual(self.api.messages()[-1]["chat_id"], "10")
        restarted = EventStore(self.store.path)
        self.assertTrue(restarted.cards.view("radarr:1", recipient_digest("20")).muted)
        self.assertFalse(restarted.cards.view("radarr:1", recipient_digest("10")).muted)
        self.action("unmute", user=20)
        self.assertEqual(len(self.api.messages()), 3)

    def test_resolving_one_problem_does_not_repeat_another_downloads_alert(self):
        update = self.update("stopped")
        update.downloads.append(Download("B" * 40, "stopped", 0.3))
        self.deliver(update)
        update = self.update()
        update.downloads.append(Download("B" * 40, "stopped", 0.3))
        self.deliver(update)
        self.assertEqual(len(self.api.messages()), 1)
        update = self.update("stalled")
        update.checked_at = time.time() - 121
        update.downloads.append(Download("B" * 40, "stopped", 0.3))
        self.deliver(update)
        self.assertEqual(len(self.api.messages()), 2)
        self.assertIn("Waiting for peers for 2 minutes", self.api.messages()[-1]["text"])

    def test_stall_alert_requires_two_continuous_minutes_including_after_restart(self):
        update = self.update("stalled")
        update.checked_at = 100
        card = self.store.cards.apply(1, update)
        self.assertFalse(card.attention(219.99))
        self.assertTrue(card.attention(220))
        resumed = self.update()
        resumed.checked_at = 221
        self.store.cards.apply(2, resumed)
        update = self.update("stalled")
        update.checked_at = 300
        self.store.cards.apply(3, update)
        card = EventStore(self.store.path).cards.get("radarr:1")
        self.assertFalse(card.attention(419.99))
        self.assertTrue(card.attention(420))

    def test_tv_partial_import_keeps_other_episodes_in_progress(self):
        update = CardUpdate(
            "sonarr:1", "sonarr", "Example series", "queue",
            downloads=[Download("A", "downloaded", 1, episodes=["S01E01", "S01E02"])],
        )
        card = self.store.cards.apply(1, update)
        for event_id, episode in [(2, "S01E01"), (3, "S01E02")]:
            card = self.store.cards.apply(event_id, CardUpdate(
                "sonarr:1", "sonarr", "Example series", "download",
                download_id="A", import_id=str(event_id), episodes=[episode],
            ))
            if event_id == 2:
                self.assertEqual(len(card.active_downloads()), 1)
                self.assertIn("Other downloads are still in progress", render(card, self.view()))
        self.assertFalse(card.active_downloads())
        self.assertEqual(card.status()[1], "Episodes added to library")
        # A stale queue can still contain files which were just imported.
        self.assertFalse(self.store.cards.apply(4, update).active_downloads())
        # A delayed retry of an older event must not roll the card backwards.
        self.assertEqual(self.store.cards.apply(1, update).imported_files, ["2", "3"])

    def test_pause_resume_require_admin_and_a_single_use_confirmation(self):
        self.deliver(self.update(), ("10", "20"))
        member = self.view("20")
        self.assertNotIn("Pause downloads", json.dumps(keyboard(
            self.store.cards.get(member.key), member, False,
        )))
        with self.assertRaisesRegex(CardError, "administrators"):
            self.action("pause", user=20)
        self.action("pause")
        self.control.assert_not_called()
        pending = json.loads(self.view().pending)
        self.action(f"confirm:{pending['nonce']}")
        self.control.assert_called_once_with(["A" * 40], False)
        with self.assertRaisesRegex(CardError, "no longer valid"):
            self.action(f"confirm:{pending['nonce']}")
        self.control.assert_called_once()

    def test_role_revocation_changed_targets_and_expiry_block_confirmation(self):
        self.deliver(self.update())
        self.action("resume")
        pending = json.loads(self.view().pending)
        self.targets.return_value = ["B" * 40]
        with self.assertRaisesRegex(CardError, "Downloads changed"):
            self.action(f"confirm:{pending['nonce']}")
        self.control.assert_not_called()
        self.action("pause")
        view = self.view()
        pending = json.loads(view.pending)
        pending["expires"] = time.time() - 1
        view.pending = json.dumps(pending)
        self.store.cards.save_view(view)
        with self.assertRaisesRegex(CardError, "expired"):
            self.action(f"confirm:{pending['nonce']}")
        self.control.assert_not_called()
        self.action("pause")
        pending = json.loads(self.view().pending)
        with sqlite3.connect(self.database) as connection:
            connection.execute("UPDATE users SET admin='' WHERE id=10")
        with self.assertRaisesRegex(CardError, "administrators"):
            self.action(f"confirm:{pending['nonce']}")
        self.control.assert_not_called()

    def test_cross_user_forwarded_unsigned_and_expired_requests_are_rejected(self):
        self.deliver(self.update(), ("10", "20"))
        for changes in [
            {"user_id": 20}, {"chat_id": -10},
            {"message_id": 123456}, {"timestamp": time.time() - 61},
        ]:
            with self.subTest(changes=changes), self.assertRaises(CardError):
                self.action("pause", **changes)
        with self.assertRaisesRegex(CardError, "belong"):
            self.action("details", user=20, token=self.view().token)
        body = b'{"chat_id":10}'
        with self.assertRaisesRegex(CardError, "authenticated"):
            self.controller.handle("test-token", body, "wrong-signature")
        self.control.assert_not_called()

    def test_resume_obeys_exact_guard_thresholds_and_stale_state_fails_closed(self):
        state_path = self.root / "incident.json"
        with self.assertRaisesRegex(CardError, "initialized"):
            ensure_resume_safe(self.root, state_path)
        for active, free, allowed in [
            (False, 5 * GIB - 1, False), (False, 5 * GIB, True),
            (True, 10 * GIB - 1, False), (True, 10 * GIB, True),
        ]:
            with self.subTest(active=active, free=free):
                StateStore(state_path).save(IncidentState(
                    active=active, last_success_at=time.time(),
                ))
                with patch("telegram_status_sync.actions.shutil.disk_usage", return_value=Mock(free=free)):
                    if allowed:
                        ensure_resume_safe(self.root, state_path)
                    else:
                        with self.assertRaisesRegex(CardError, "low-space"):
                            ensure_resume_safe(self.root, state_path)
        StateStore(state_path).save(IncidentState(last_success_at=time.time() - 301))
        with self.assertRaisesRegex(CardError, "fresh"):
            ensure_resume_safe(self.root, state_path)

    def test_import_clears_resolved_warnings_without_claiming_plex_availability(self):
        update = self.update("downloaded", 1)
        update.warnings = ["Import blocked"]
        update.downloads[0].warnings = ["Import blocked"]
        card = self.store.cards.apply(1, update)
        card = self.store.cards.apply(2, CardUpdate(
            "radarr:1", "radarr", update.title, "download", download_id="A" * 40,
        ))
        self.assertEqual(card.status()[1], "Added to library")
        text = render(card, self.view())
        self.assertNotIn("Import blocked", text)
        self.assertIn("Plex may need its next library scan", text)

    def test_import_warning_filenames_are_only_shown_in_details(self):
        update = self.update()
        update.warnings = ["Import failed for PRIVATE.RELEASE.1080p.mkv"]
        card = self.store.cards.apply(1, update)
        view = self.view()
        self.assertNotIn("PRIVATE.RELEASE", render(card, view))
        view.details = True
        self.assertIn("PRIVATE.RELEASE", render(card, view))

    def test_deleted_card_is_replaced_but_other_api_errors_are_not_hidden(self):
        self.deliver(self.update())
        old_id = self.view().message_id
        self.api.edit_error = {
            "ok": False, "error_code": 400, "description": "Bad Request: message to edit not found",
        }
        self.deliver(self.update(progress=0.6))
        self.assertNotEqual(self.view().message_id, old_id)
        self.api.edit_error["description"] = "Bad Request: can't parse entities"
        count = len(self.api.messages())
        with self.assertRaisesRegex(CardError, "failed"):
            self.action("details")
        self.assertEqual(len(self.api.messages()), count)

    def test_details_stay_within_telegram_limit_and_keep_html_balanced(self):
        class TextParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.text = ""
                self.tags = []

            def handle_data(self, data):
                self.text += data

            def handle_starttag(self, tag, attrs):
                self.tags.append(tag)

            def handle_endtag(self, tag):
                self.assert_tag = self.tags.pop()
                if self.assert_tag != tag:
                    raise AssertionError("unbalanced HTML")

        update = self.update()
        update.title = "<&>" * 1000
        update.warnings = ["<&>" * 1000] * 8
        update.downloads = [
            Download(str(index), "downloading", 0.1, release="<&>" * 1000, quality="<&>" * 1000)
            for index in range(10)
        ]
        card = Card(update)
        view = self.view()
        view.details = True
        parser = TextParser()
        parser.feed(render(card, view))
        self.assertFalse(parser.tags)
        self.assertLessEqual(len(parser.text), 4096)

    def test_launcher_preserves_action_errors_and_signs_requests(self):
        error = urllib.error.HTTPError(
            "http://status/ui", 400, "Bad request", {}, io.BytesIO(b'{"error":"Admins only"}'),
        )
        with patch("urllib.request.urlopen", side_effect=error) as opener:
            result = request_action("secret", {"chat_id": 10, "user_id": 10})
        self.assertEqual(result, {"error": "Admins only"})
        request = opener.call_args.args[0]
        self.assertEqual(
            request.get_header("X-searcharr-signature"), signature("secret", request.data),
        )

    def test_live_targets_exclude_other_requests_completed_and_seeding_torrents(self):
        client = Mock()
        client.transport = Mock()
        card = Card(self.update())
        records = [
            {"movie": {"id": 1}, "downloadId": value}
            for value in ("A" * 40, "B" * 40, "C" * 40)
        ] + [{"movie": {"id": 2}, "downloadId": "D" * 40}]
        client.torrents.return_value = {
            value: {"hash": value, "state": state, "progress": progress}
            for value, state, progress in [
                ("A" * 40, "downloading", 0.4), ("B" * 40, "stoppedDL", 0.5),
                ("C" * 40, "uploading", 1), ("D" * 40, "downloading", 0.2),
            ]
        }
        with patch.object(ArrClient, "queue", return_value=records):
            self.assertEqual(download_targets(card, False, self.config, client), ["A" * 40])
            self.assertEqual(download_targets(card, True, self.config, client), ["B" * 40])

    def test_download_commands_use_post_and_do_not_automatically_replay(self):
        transport = Mock()
        client = QBittorrentClient("http://qbittorrent:8080", transport)
        for running, endpoint in [(False, "stop"), (True, "start")]:
            client.set_running(["A" * 40], running)
            args = transport.request.call_args.kwargs
            self.assertEqual(args["method"], "POST")
            self.assertTrue(args["url"].endswith("/torrents/" + endpoint))
            self.assertFalse(args["allow_retries"])
            self.assertIn(("A" * 40).encode(), args["body"])


class BotHelpTests(unittest.IsolatedAsyncioTestCase):
    async def check_help(self, role):
        original = AsyncMock()
        reply = AsyncMock()
        update = SimpleNamespace(message=SimpleNamespace(
            from_user=SimpleNamespace(id=10), reply_text=reply,
        ))
        with patch.dict(sys.modules, {
            "bot.commands.help": SimpleNamespace(help_command=original),
            "bot.utils.auth": SimpleNamespace(authenticated=Mock(return_value=role)),
            "settings": SimpleNamespace(searcharr_start_command_aliases=["begin"]),
        }):
            await help_with_requests(update, None, None)
        original.assert_awaited_once_with(update, None, None)
        return reply

    async def test_unauthenticated_help_keeps_upstream_sign_in_guidance_only(self):
        reply = await self.check_help(0)
        reply.assert_not_awaited()

    async def test_regular_user_help_covers_cards_and_admin_sign_in(self):
        reply = await self.check_help(1)
        reply.assert_awaited_once()
        text = reply.await_args.args[0]
        for expected in ["/requests", "Details / Back", "Refresh", "Mute / Unmute", "two continuous minutes"]:
            self.assertIn(expected, text)
        self.assertIn("/begin &lt;admin password&gt;", text)
        self.assertIn("administrators only", text)
        self.assertEqual(reply.await_args.kwargs["parse_mode"], "HTML")

    async def test_admin_help_explains_confirmation_and_storage_safeguards(self):
        reply = await self.check_help(2)
        text = reply.await_args.args[0]
        for expected in ["Confirm within 60 seconds", "Cancel", "seeding", "low-space", "stale disk guard"]:
            self.assertIn(expected, text)
        self.assertNotIn("&lt;admin password&gt;", text)


if __name__ == "__main__":
    unittest.main()
