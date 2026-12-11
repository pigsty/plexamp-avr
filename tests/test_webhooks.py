import json
import queue
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from plexamp_avr.denon import DenonClient
from plexamp_avr.web import WebServer
from plexamp_avr.webhooks import HOST_CONCURRENCY, HOST_QUEUE_LIMIT, QUEUE_LIMIT, RESULT_LIMIT, STALE_SECONDS, TagStore, WebhookDispatcher, WebhookStore, validate_webhook, zone_events


def hook(**overrides):
    data = {"name": "Amp", "zone": "z1", "event": "power", "value": "off", "method": "POST", "url": "http://127.0.0.1:1/x"}
    data.update(overrides)
    return data


def zones(**overrides):
    result = {zone: {"power": "on", "input": "CD", "volume": 40.0, "muted": False} for zone in ("z1", "z2", "z3")}
    for zone, values in overrides.items():
        result[zone] = {**result[zone], **values}
    return result


class RecordingHandler(BaseHTTPRequestHandler):
    def _handle(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        body = self.rfile.read(length)
        self.server.requests.put((self.command, self.path, self.headers.get("Content-Type"), body))
        self.server.request_headers.put(dict(self.headers.items()))
        status = 404 if self.path == "/missing" else 200
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_PUT = do_POST = _handle

    def log_message(self, format, *args):
        pass


class Receiver:
    def __init__(self):
        self.server = HTTPServer(("127.0.0.1", 0), RecordingHandler)
        self.server.requests = queue.Queue()
        self.server.request_headers = queue.Queue()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class ValidationTests(unittest.TestCase):
    def test_display_name_is_optional_and_normalized(self):
        self.assertEqual(validate_webhook(hook())["displayName"], "")
        self.assertEqual(validate_webhook(hook(displayName="  Lights off  "))["displayName"], "Lights off")
        self.assertEqual(validate_webhook(hook(displayName=" " * 5))["displayName"], "")
        self.assertEqual(validate_webhook(hook(displayName="x" * 100))["displayName"], "x" * 100)

    def test_normalizes_values(self):
        result = validate_webhook(hook(zone="2", event="input", value=" cd ", method="put", url=" https://h/p ", headers={"X-Test": " yes "}))
        self.assertEqual(result["zone"], "z2")
        self.assertEqual(result["value"], "CD")
        self.assertEqual(result["method"], "PUT")
        self.assertEqual(result["url"], "https://h/p")
        self.assertEqual(result["headers"], {"X-Test": " yes "})
        self.assertEqual(validate_webhook(hook())["headers"], {})
        self.assertTrue(result["enabled"])
        self.assertFalse(result["favorite"])
        self.assertTrue(validate_webhook(hook(favorite=True))["favorite"])
        self.assertEqual(validate_webhook(hook(event="input", value=""))["value"], "")
        self.assertEqual(validate_webhook(hook(event="mute", value=True))["value"], "on")

    def test_rejects_invalid_values(self):
        for overrides in (
            {"zone": "z4"},
            {"event": "volume"},
            {"value": "maybe"},
            {"value": ""},
            {"method": "DELETE"},
            {"url": "ftp://host/x"},
            {"url": "file:///etc/passwd"},
            {"url": "http://host/a b"},
            {"url": "http://user:pass@<ip>/hook"},
            {"url": "http://host:not-a-port/hook"},
            {"url": "not a url"},
            {"enabled": "yes"},
            {"favorite": "yes"},
            {"favorite": 1},
            {"favorite": None},
            {"favoriteOrder": -1},
            {"favoriteOrder": True},
            {"favoriteOrder": 0.5},
            {"favoriteWidth": 0},
            {"favoriteWidth": 3},
            {"favoriteWidth": True},
            {"favoriteWidth": "2"},
            {"displayName": None},
            {"displayName": 1},
            {"displayName": "x" * 101},
            {"body": 5},
            {"headers": []},
            {"headers": {"Bad Header": "value"}},
            {"headers": {"X-Test": "bad\r\nInjected: yes"}},
            {"headers": {"X-Test": 5}},
            {"event": "input", "value": "CD\rZMOFF"},
        ):
            with self.subTest(overrides=overrides):
                with self.assertRaises(ValueError):
                    validate_webhook(hook(**overrides))


class StoreTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name) / "store"

    def test_persists_webhooks(self):
        store = WebhookStore(self.directory)
        self.assertEqual(store.list(), [])
        created = store.create(hook(headers={"X-Test": "persisted"}))
        second = store.create(hook(name="Second", zone="z2"))
        updated = store.update(created["id"], hook(name="Renamed"))
        self.assertEqual(updated["name"], "Renamed")
        self.assertIsNone(store.update("ffff", hook()))
        reloaded = WebhookStore(self.directory)
        self.assertEqual(reloaded.list(), [updated, second])
        self.assertTrue(reloaded.delete(second["id"]))
        self.assertFalse(reloaded.delete(second["id"]))
        self.assertEqual(WebhookStore(self.directory).list(), [updated])
        path = self.directory / "webhooks.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        path.chmod(0o644)
        reloaded.create(hook())
        self.assertEqual(path.stat().st_mode & 0o777, 0o644)

    def test_skips_invalid_entries_and_fixes_ids(self):
        self.directory.mkdir()
        (self.directory / "webhooks.json").write_text(json.dumps({"webhooks": [
            {"id": "abc", **hook()}, {"id": "abc", **hook()}, {"id": "../x", **hook()}, {"zone": "bad"},
        ]}))
        store = WebhookStore(self.directory)
        ids = [item["id"] for item in store.list()]
        self.assertEqual(len(ids), 3)
        self.assertEqual(ids[0], "abc")
        self.assertEqual(len(set(ids)), 3)

    def test_favorites_persist_and_can_be_removed(self):
        store = WebhookStore(self.directory)
        created = store.create(hook(favorite=True))
        self.assertTrue(WebhookStore(self.directory).get(created["id"])["favorite"])
        store.update(created["id"], hook(favorite=False))
        self.assertFalse(WebhookStore(self.directory).get(created["id"])["favorite"])

    def test_display_name_persists_and_can_be_updated_or_removed(self):
        store = WebhookStore(self.directory)
        created = store.create(hook(displayName="Lights", favorite=True))
        self.assertEqual(WebhookStore(self.directory).get(created["id"])["displayName"], "Lights")
        store.update(created["id"], hook(displayName="New label", favorite=True))
        self.assertEqual(WebhookStore(self.directory).get(created["id"])["displayName"], "New label")
        store.update(created["id"], hook())
        self.assertEqual(WebhookStore(self.directory).get(created["id"])["displayName"], "")

    def test_legacy_webhooks_default_to_not_favorite(self):
        self.directory.mkdir()
        (self.directory / "webhooks.json").write_text(json.dumps({
            "webhooks": [{"id": "abc", **hook()}],
        }))
        self.assertFalse(WebhookStore(self.directory).get("abc")["favorite"])
        self.assertEqual(WebhookStore(self.directory).get("abc")["displayName"], "")
        self.assertEqual(WebhookStore(self.directory).get("abc")["favoriteOrder"], 0)
        self.assertEqual(WebhookStore(self.directory).get("abc")["favoriteWidth"], 1)

    def test_replace_favorites_persists_presentation_and_preserves_actions(self):
        store = WebhookStore(self.directory)
        first = store.create(hook(favorite=True))
        removed = store.create(hook(favorite=True, enabled=False))
        added = store.create(hook(name="Added", headers={"X-Test": "keep"}))
        result = store.replace_favorites([
            {"id": added["id"], "displayName": " New label ", "favoriteWidth": 2},
            {"id": first["id"], "displayName": "", "favoriteWidth": 1},
        ])
        self.assertEqual(WebhookStore(self.directory).list(), result)
        self.assertEqual(store.get(added["id"]), {
            **added, "favorite": True, "displayName": "New label", "favoriteWidth": 2,
        })
        self.assertEqual(store.get(first["id"])["favoriteOrder"], 1)
        self.assertEqual(store.get(removed["id"]), {**removed, "favorite": False})
        store.replace_favorites([])
        self.assertTrue(all(not item["favorite"] for item in store.list()))

    def test_replace_favorites_rejects_invalid_batches_without_partial_updates(self):
        store = WebhookStore(self.directory)
        created = store.create(hook(favorite=True))
        valid = {"id": created["id"], "displayName": "New", "favoriteWidth": 2}
        for invalid in (
            None, {}, [None], [{"id": []}], [valid, valid],
            [valid, {**valid, "id": "ffff"}],
            [valid, {"id": created["id"]}],
            [{**valid, "displayName": "x" * 101}],
            [{**valid, "favoriteWidth": False}],
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    store.replace_favorites(invalid)
                self.assertEqual(store.list(), [created])
                self.assertEqual(WebhookStore(self.directory).list(), [created])

    def test_failed_favorite_save_keeps_existing_state(self):
        store = WebhookStore(self.directory)
        created = store.create(hook(favorite=True))
        with patch("plexamp_avr.webhooks._write_json", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                store.replace_favorites([])
        self.assertEqual(store.list(), [created])
        self.assertEqual(WebhookStore(self.directory).list(), [created])


class EventTests(unittest.TestCase):
    def test_detects_changes(self):
        before = zones()
        after = zones(z1={"power": "off"}, z2={"input": "TUNER", "volume": 41.0}, z3={"muted": True})
        self.assertEqual(
            zone_events(before, after),
            [("z1", "power", "off"), ("z2", "input", "TUNER"), ("z3", "mute", "on")],
        )

    def test_ignores_initial_state(self):
        unknown = {zone: {"power": None, "input": None, "volume": None, "muted": None} for zone in ("z1", "z2", "z3")}
        self.assertEqual(zone_events(unknown, zones()), [])


class DispatcherTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = WebhookStore(temporary.name)
        self.receiver = Receiver()
        self.addCleanup(self.receiver.close)
        self.dispatcher = WebhookDispatcher(self.store, timeout=2)
        self.dispatcher.start()
        self.addCleanup(self.dispatcher.stop)

    def test_calls_matching_webhooks_and_logs_status(self):
        url = self.receiver.url
        self.store.create(hook(name="Z1 off", url=f"{url}/z1off", body='{"a": 1}'))
        self.store.create(hook(name="Z1 on", value="on", url=f"{url}/z1on"))
        self.store.create(hook(name="Disabled", enabled=False, url=f"{url}/disabled"))
        self.store.create(hook(name="Z2 CD", zone="z2", event="input", value="CD", method="PUT", url=f"{url}/z2cd", body="text"))
        self.store.create(hook(name="Z2 any", zone="z2", event="input", value="", method="GET", url=f"{url}/z2any", body="ignored"))
        self.store.create(hook(name="Missing", zone="z3", event="mute", value="on", url=f"{url}/missing"))

        with self.assertLogs("plexamp_avr.webhooks", level="INFO") as logs:
            self.dispatcher.handle_snapshot({"zones": zones(z2={"input": "TUNER"})})
            self.dispatcher.handle_snapshot({"zones": zones(z1={"power": "off"}, z2={"input": "CD"}, z3={"muted": True})})
            received = [self.receiver.server.requests.get(timeout=5) for _ in range(4)]
            self.dispatcher.stop()
        self.assertEqual(sorted(received, key=lambda request: request[1]), [
            ("POST", "/missing", None, b""),
            ("POST", "/z1off", "application/json", b'{"a": 1}'),
            ("GET", "/z2any", None, b""),
            ("PUT", "/z2cd", "text/plain; charset=utf-8", b"text"),
        ])
        self.assertTrue(self.receiver.server.requests.empty())
        output = "\n".join(logs.output)
        self.assertIn(f"INFO:plexamp_avr.webhooks:Webhook 'Z1 off' (Z1 power off): POST {url}/z1off -> 200", output)
        self.assertIn(f"Webhook 'Z2 CD' (Z2 input CD): PUT {url}/z2cd -> 200", output)
        self.assertIn(f"INFO:plexamp_avr.webhooks:Webhook 'Missing' (Z3 mute on): POST {url}/missing -> 404", output)

    def test_sends_custom_headers(self):
        webhook = self.store.create(hook(
            url=f"{self.receiver.url}/headers",
            headers={"Authorization": "Bearer abc", "X-Webhook": "projector"},
        ))

        self.assertEqual(self.dispatcher.call(webhook, "Z1 power off"), 200)
        self.receiver.server.requests.get(timeout=5)
        received_headers = self.receiver.server.request_headers.get(timeout=5)
        self.assertEqual(received_headers["Authorization"], "Bearer abc")
        self.assertEqual(received_headers["X-Webhook"], "projector")

    def test_manual_call_ignores_enabled_and_does_not_trigger_other_hooks(self):
        webhook = self.store.create(hook(
            enabled=False, favorite=True, url=f"{self.receiver.url}/manual",
            method="PUT", body='{"manual": true}', headers={"X-Test": "manual"},
        ))
        self.store.create(hook(url=f"{self.receiver.url}/automatic"))
        previous = self.dispatcher._previous
        with self.assertLogs("plexamp_avr.webhooks", level="INFO") as logs:
            self.assertTrue(self.dispatcher.trigger_manual(webhook))
            self.assertEqual(self.receiver.server.requests.get(timeout=5), (
                "PUT", "/manual", "application/json", b'{"manual": true}',
            ))
            self.dispatcher.stop()
        self.assertEqual(self.receiver.server.request_headers.get(timeout=5)["X-Test"], "manual")
        self.assertTrue(self.receiver.server.requests.empty())
        self.assertIs(self.dispatcher._previous, previous)
        self.assertTrue(any("(manual)" in line for line in logs.output))

    def test_manual_call_reports_a_full_queue(self):
        dispatcher = WebhookDispatcher(self.store)
        for number in range(QUEUE_LIMIT // HOST_QUEUE_LIMIT):
            webhook = hook(url=f"http://host{number}.example/x")
            for _ in range(HOST_QUEUE_LIMIT):
                self.assertTrue(dispatcher.trigger_manual(webhook))
        self.assertFalse(dispatcher.trigger_manual(hook(url="http://other.example/x")))

    def test_one_slow_host_cannot_fill_the_queue_for_others(self):
        dispatcher = WebhookDispatcher(self.store)
        webhook = hook(url="http://down.example/x")
        for _ in range(HOST_QUEUE_LIMIT):
            self.assertTrue(dispatcher.trigger_manual(webhook))
        self.assertFalse(dispatcher.trigger_manual(webhook))
        self.assertTrue(dispatcher.trigger_manual(hook(url="http://healthy.example/x")))

    def test_same_host_runs_concurrently_but_each_hook_stays_ordered(self):
        dispatcher = WebhookDispatcher(self.store)
        names = [f"hook-{number}" for number in range(HOST_CONCURRENCY + 1)]
        started = {name: threading.Event() for name in names}
        release = {name: threading.Event() for name in names}
        running, lock = [], threading.Lock()
        peak = []

        def call(webhook, event):
            name = webhook["name"]
            with lock:
                running.append(name)
                peak.append(len(running))
            started[name].set()
            self.assertTrue(release[name].wait(5))
            with lock:
                running.remove(name)
            return 200

        dispatcher.call = call
        dispatcher.start()
        self.addCleanup(dispatcher.stop)
        for event in release.values():
            self.addCleanup(event.set)
        for name in names:
            dispatcher.trigger_manual({**hook(name=name, url="http://example.com/x"), "id": name})
        for name in names[:HOST_CONCURRENCY]:
            self.assertTrue(started[name].wait(2), f"{name} did not start")
        self.assertFalse(started[names[-1]].wait(0.1))
        with lock:
            self.assertEqual(sorted(running), sorted(names[:HOST_CONCURRENCY]))
        self.assertLessEqual(max(peak), HOST_CONCURRENCY)
        release[names[0]].set()
        self.assertTrue(started[names[-1]].wait(2), "queued hook did not start after a slot opened")

    def test_newer_event_replaces_pending_call_for_same_hook(self):
        dispatcher = WebhookDispatcher(self.store)
        webhook = self.store.create(hook(event="input", value=""))
        dispatcher.trigger("z1", "input", "CD")
        dispatcher.trigger("z1", "input", "NET")
        queued = [item for group in dispatcher._queues.values() for item in group]
        self.assertEqual([item[1] for item in queued], ["Z1 input NET"])
        self.assertEqual(dispatcher._queued, 1)

    def test_stale_calls_are_dropped_and_complete_their_result(self):
        dispatcher = WebhookDispatcher(self.store)
        dispatcher.call = Mock(return_value=200)
        self.assertTrue(dispatcher.trigger_manual(hook(), "a" * 32))
        with patch("plexamp_avr.webhooks.time.monotonic", return_value=time.monotonic() + STALE_SECONDS + 1):
            with self.assertLogs("plexamp_avr.webhooks", level="WARNING"):
                with dispatcher._condition:
                    self.assertIsNone(dispatcher._take())
        dispatcher.call.assert_not_called()
        self.assertEqual(dispatcher.result("a" * 32)["status"], None)
        self.assertEqual(dispatcher._queued, 0)

    def test_destinations_run_concurrently_but_preserve_order(self):
        dispatcher = WebhookDispatcher(self.store)
        first_started, release, other_started = threading.Event(), threading.Event(), threading.Event()
        calls = []

        def call(webhook, event):
            calls.append(webhook["name"])
            if webhook["name"] == "first":
                first_started.set()
                self.assertTrue(release.wait(5))
            if webhook["name"] == "other":
                other_started.set()
            return 200

        dispatcher.call = call
        dispatcher.start()
        self.addCleanup(dispatcher.stop)
        self.addCleanup(release.set)
        dispatcher.trigger_manual({**hook(name="first", url="http://EXAMPLE.com/a"), "id": "1"})
        self.assertTrue(first_started.wait(2))
        dispatcher.trigger_manual({**hook(name="second", url="http://example.com:80/b"), "id": "1"})
        dispatcher.trigger_manual(hook(name="other", url="http://example.com:81/c"))
        self.assertTrue(other_started.wait(2))
        self.assertNotIn("second", calls)
        release.set()
        dispatcher.stop()
        self.assertLess(calls.index("first"), calls.index("second"))

    def test_result_is_correlated_and_expires(self):
        dispatcher = WebhookDispatcher(self.store)
        self.assertTrue(dispatcher.trigger_manual(hook(), "a" * 32))
        self.assertEqual(dispatcher.result("a" * 32), {"state": "pending"})
        self.assertFalse(dispatcher.trigger_manual(hook(), "a" * 32))
        dispatcher.call = Mock(return_value=503)
        dispatcher.start()
        dispatcher.stop()
        result = dispatcher.result("a" * 32)
        self.assertEqual((result["state"], result["status"]), ("completed", 503))
        with patch("plexamp_avr.webhooks.time.time", return_value=result["completed_at"] + 300):
            self.assertIsNone(dispatcher.result("a" * 32))

    def test_https_default_port_and_result_capacity(self):
        dispatcher = WebhookDispatcher(self.store)
        first = hook(url="https://EXAMPLE.com/a")
        second = hook(url="https://example.com:443/b")
        self.assertTrue(dispatcher.trigger_manual(first))
        self.assertTrue(dispatcher.trigger_manual(second))
        self.assertEqual(len(dispatcher._queues), 1)
        with dispatcher._condition:
            dispatcher._results = {
                f"{number:032x}": {"state": "pending"} for number in range(RESULT_LIMIT)
            }
        self.assertFalse(dispatcher.trigger_manual(first, "f" * 32))

    def test_unexpected_worker_failure_completes_result_and_unblocks_group(self):
        dispatcher = WebhookDispatcher(self.store)
        dispatcher.call = Mock(side_effect=[RuntimeError("boom"), 200])
        self.assertTrue(dispatcher.trigger_manual(hook(), "a" * 32))
        self.assertTrue(dispatcher.trigger_manual(hook(), "b" * 32))
        with self.assertLogs("plexamp_avr.webhooks", level="ERROR"):
            dispatcher.start()
            dispatcher.stop()
        self.assertIsNone(dispatcher.result("a" * 32)["status"])
        self.assertEqual(dispatcher.result("b" * 32)["status"], 200)

    def test_url_userinfo_becomes_basic_auth_and_is_redacted_from_logs(self):
        url = f"http://test-user:p%40ss@127.0.0.1:{self.receiver.server.server_port}/auth"
        webhook = self.store.create(hook(url=url))

        with self.assertLogs("plexamp_avr.webhooks", level="INFO") as logs:
            self.assertEqual(self.dispatcher.call(webhook, "Z1 power off"), 200)

        self.receiver.server.requests.get(timeout=5)
        received_headers = self.receiver.server.request_headers.get(timeout=5)
        self.assertEqual(received_headers["Authorization"], "Basic dGVzdC11c2VyOnBAc3M=")
        self.assertNotIn("test-user", "\n".join(logs.output))
        self.assertNotIn("p%40ss", "\n".join(logs.output))

    def test_invalid_url_encoding_is_reported_not_raised(self):
        webhook = validate_webhook(hook(url=f"{self.receiver.url}/caf\N{LATIN SMALL LETTER E WITH ACUTE}"))
        with self.assertLogs("plexamp_avr.webhooks", level="INFO") as logs:
            result = self.dispatcher.call(webhook, "Z1 power off")
        self.assertIsNone(result)
        self.assertTrue(any("-> failed" in line for line in logs.output))
        self.assertTrue(self.receiver.server.requests.empty())

    def test_api_command_does_not_repeat_recent_avr_event(self):
        self.store.create(hook(url=f"{self.receiver.url}/api-off"))
        self.dispatcher.handle_snapshot({"zones": zones()})
        self.dispatcher.handle_snapshot({"zones": zones(z1={"power": "off"})})

        self.assertEqual(self.receiver.server.requests.get(timeout=5)[1], "/api-off")
        self.dispatcher.handle_command("z1", "power", "off")
        self.assertTrue(self.receiver.server.requests.empty())

    def test_app_power_on_triggers_input_hook_after_fresh_input_report(self):
        self.store.create(hook(event="input", value="CD", url=f"{self.receiver.url}/input-cd"))
        self.dispatcher.handle_snapshot({"zones": zones(z1={"power": "off", "input": None})})

        self.dispatcher.handle_command("z1", "power", "on")
        self.dispatcher.handle_snapshot({"zones": zones(z1={"power": "on", "input": "CD"})})

        self.assertEqual(self.receiver.server.requests.get(timeout=5)[1], "/input-cd")
        self.assertTrue(self.receiver.server.requests.empty())

    def test_input_hook_uses_fresh_input_after_power_off_not_stale_input(self):
        self.store.create(hook(event="input", value="", url=f"{self.receiver.url}/input"))
        self.store.create(hook(value="on", url=f"{self.receiver.url}/power-on"))
        avr = DenonClient("unused")
        avr.add_listener(self.dispatcher.handle_snapshot)
        self.dispatcher.handle_snapshot(avr.snapshot())
        for line in ("ZMON", "SITV", "ZMOFF", "ZMON", "SICD"):
            avr._handle_line(line)
            if line == "SICD":
                for _ in range(3):
                    if self.receiver.server.requests.get(timeout=5)[1] == "/input":
                        break
                else:
                    self.fail("fresh input after power-on did not trigger its hook")
        avr._handle_line("SIGAME")
        for _ in range(3):
            if self.receiver.server.requests.get(timeout=5)[1] == "/input":
                break
        else:
            self.fail("subsequent input change did not trigger its hook")
        self.dispatcher.stop()
        self.assertEqual(sorted(entry["event"] for entry in self.dispatcher.history()),
                         ["Z1 input CD", "Z1 input GAME", "Z1 power on"])

    def test_history_records_recent_calls_newest_first(self):
        url = f"http://user:secret@127.0.0.1:{self.receiver.server.server_port}/ok"
        ok = validate_webhook(hook(name="Ok", url=url))
        self.dispatcher.call(ok, "Z1 power off")
        self.dispatcher.call(validate_webhook(hook(name="Down", url="http://127.0.0.1:1/x")), "manual")
        history = self.dispatcher.history()
        self.assertEqual([(entry["name"], entry["event"], entry["status"]) for entry in history],
                         [("Down", "manual", None), ("Ok", "Z1 power off", 200)])
        self.assertTrue(history[0]["error"])
        self.assertNotIn("secret", json.dumps(history))
        for _ in range(30):
            self.dispatcher.call(ok, "manual")
        self.assertEqual(len(self.dispatcher.history()), 25)

    def test_logs_connection_failures(self):
        with self.assertLogs("plexamp_avr.webhooks", level="INFO") as logs:
            self.assertIsNone(self.dispatcher.call(validate_webhook(hook(url="http://127.0.0.1:1/x")), "Z1 power off"))
        self.assertIn("INFO:plexamp_avr.webhooks:Webhook 'Amp' (Z1 power off): POST http://127.0.0.1:1/x -> failed", logs.output)
        self.assertIn("failed", logs.output[0])


class FakeAvr:
    def __init__(self):
        self.commands = []

    def add_listener(self, listener):
        pass

    def remove_listener(self, listener):
        pass

    def send(self, command):
        self.commands.append(command)
        return True

    def history(self):
        return {"updates": [{"line": "SICD"}], "commands": [{"command": "SICD"}]}


class ApiTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = temporary.name
        self.store = WebhookStore(self.directory)
        self.dispatcher = WebhookDispatcher(self.store)
        self.dispatcher.start()
        self.addCleanup(self.dispatcher.stop)
        self.dispatcher.handle_snapshot({"zones": zones()})
        self.avr = FakeAvr()
        self.server = WebServer(
            self.avr,
            "127.0.0.1",
            0,
            ("MPLAY", "BD"),
            self.store,
            {"MPLAY": "Apple TV"},
            self.dispatcher.handle_command,
            webhook_trigger=self.dispatcher.trigger_manual,
            webhook_history=self.dispatcher.history,
            webhook_trigger_result=self.dispatcher.trigger_manual,
            webhook_result=self.dispatcher.result,
        )
        self.server.start()
        self.addCleanup(self.server.stop)

    def request(self, method, path, body=None, content_type="application/json"):
        data = None if body is None else json.dumps(body).encode()
        request = Request(f"http://127.0.0.1:{self.server.port}{path}", data=data, method=method)
        if data is not None:
            request.add_header("Content-Type", content_type)
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except HTTPError as err:
            return err.code, json.loads(err.read())

    def test_crud(self):
        self.assertEqual(self.request("GET", "/api/webhooks"), (200, {"webhooks": []}))
        status, created = self.request("POST", "/api/webhooks", hook())
        self.assertEqual(status, 201)
        path = f"/api/webhooks/{created['id']}"
        self.assertEqual(self.request("GET", path), (200, created))
        status, updated = self.request("PUT", path, hook(value="on", method="GET"))
        self.assertEqual(status, 200)
        self.assertEqual((updated["value"], updated["method"]), ("on", "GET"))
        self.assertEqual(self.request("GET", "/api/webhooks"), (200, {"webhooks": [updated]}))
        saved = json.loads((Path(self.directory) / "webhooks.json").read_text())
        self.assertEqual(saved, {"webhooks": [updated]})
        self.assertEqual(self.request("DELETE", path), (200, {"deleted": created["id"]}))
        self.assertEqual(self.request("GET", path)[0], 404)
        self.assertEqual(self.request("GET", "/api/webhooks"), (200, {"webhooks": []}))

    def test_inputs_api_includes_aliases_without_replacing_input_names(self):
        self.assertEqual(
            self.request("GET", "/api/inputs"),
            (200, {"inputs": ["MPLAY", "BD"], "aliases": {"MPLAY": "Apple TV"}}),
        )

    def test_favorite_can_be_created_updated_and_reloaded_via_api(self):
        status, created = self.request("POST", "/api/webhooks", hook(favorite=True))
        self.assertEqual(status, 201)
        self.assertTrue(created["favorite"])
        self.assertEqual(WebhookStore(self.directory).get(created["id"]), created)
        path = f"/api/webhooks/{created['id']}"
        status, updated = self.request("PUT", path, hook(favorite=False))
        self.assertEqual(status, 200)
        self.assertFalse(updated["favorite"])
        self.assertEqual(WebhookStore(self.directory).get(created["id"]), updated)
        self.assertEqual(self.request("POST", "/api/webhooks", hook(favorite="true"))[0], 400)

    def test_display_name_round_trips_via_api(self):
        status, created = self.request("POST", "/api/webhooks", hook(displayName=" Lights "))
        self.assertEqual(status, 201)
        self.assertEqual(created["displayName"], "Lights")
        path = f"/api/webhooks/{created['id']}"
        self.assertEqual(self.request("GET", path), (200, created))
        status, updated = self.request("PUT", path, hook(displayName="New label"))
        self.assertEqual(status, 200)
        self.assertEqual(updated["displayName"], "New label")
        self.assertEqual(self.request("GET", "/api/webhooks"), (200, {"webhooks": [updated]}))
        self.assertEqual(WebhookStore(self.directory).get(created["id"]), updated)
        self.assertEqual(self.request("POST", "/api/webhooks", hook(displayName=False))[0], 400)

    def test_favorites_api(self):
        first = self.store.create(hook(favorite=True))
        second = self.store.create(hook())
        payload = {"favorites": [
            {"id": second["id"], "displayName": "Second", "favoriteWidth": 2},
            {"id": first["id"], "displayName": "First", "favoriteWidth": 1},
        ]}
        status, data = self.request("PUT", "/api/webhooks/favorites", payload)
        self.assertEqual(status, 200)
        self.assertEqual(data["webhooks"], WebhookStore(self.directory).list())
        self.assertEqual(self.store.get(first["id"])["favoriteOrder"], 1)
        self.assertEqual(self.store.get(second["id"])["favoriteWidth"], 2)
        self.assertEqual(self.request("GET", "/api/webhooks/favorites")[0], 405)
        self.assertEqual(self.request("POST", "/api/webhooks/favorites", payload)[0], 405)
        for invalid in ({}, {"favorites": None}, {"favorites": [{"id": "ffff"}]}):
            self.assertEqual(self.request("PUT", "/api/webhooks/favorites", invalid)[0], 400)
        with patch.object(self.store, "_save", side_effect=OSError("disk full")):
            with self.assertLogs("plexamp_avr.web", level="ERROR"):
                self.assertEqual(self.request("PUT", "/api/webhooks/favorites", payload)[0], 500)
        self.assertEqual(self.request("PUT", "/api/webhooks/favorites", {"favorites": []})[0], 200)
        self.assertFalse(any(item["favorite"] for item in self.store.list()))

    def test_manual_trigger_calls_only_the_selected_saved_webhook_without_avr_commands(self):
        receiver = Receiver()
        self.addCleanup(receiver.close)
        self.store.create(hook(url=f"{receiver.url}/other"))
        for favorite in (False, True):
            with self.subTest(favorite=favorite):
                webhook = self.store.create(hook(
                    enabled=False, favorite=favorite, url=f"{receiver.url}/manual",
                ))
                path = f"/api/webhooks/{webhook['id']}/trigger"
                self.assertEqual(self.request("POST", path, {}), (202, {"triggered": webhook["id"]}))
                self.assertEqual(receiver.server.requests.get(timeout=5)[1], "/manual")
        self.assertEqual(self.avr.commands, [])
        self.assertTrue(receiver.server.requests.empty())

    def test_manual_trigger_result_reports_actual_http_status(self):
        receiver = Receiver()
        self.addCleanup(receiver.close)
        webhook = self.store.create(hook(url=f"{receiver.url}/missing"))
        request_id = "a" * 32
        path = f"/api/webhooks/{webhook['id']}/trigger"
        self.assertEqual(self.request("POST", path, {"requestId": request_id}),
                         (202, {"triggered": webhook["id"], "requestId": request_id}))
        deadline = time.monotonic() + 5
        while True:
            status, result = self.request("GET", f"/api/webhook-results/{request_id}")
            self.assertEqual(status, 200)
            if result["state"] == "completed":
                break
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        self.assertEqual(result["status"], 404)
        self.assertLessEqual(result["completed_at"], result["server_time"])
        self.assertEqual(self.request("GET", f"/api/webhook-results/{'b' * 32}")[0], 404)
        self.assertEqual(self.request("POST", path, {"requestId": request_id})[0], 503)
        self.assertEqual(self.request("POST", path, {"requestId": "invalid"})[0], 400)

    def test_manual_trigger_errors_do_not_dispatch(self):
        webhook = self.store.create(hook())
        path = f"/api/webhooks/{webhook['id']}/trigger"
        trigger = Mock(return_value=True)
        self.server.webhook_trigger = trigger
        for method in ("GET", "HEAD", "PUT", "DELETE"):
            with self.subTest(method=method):
                request = Request(f"http://127.0.0.1:{self.server.port}{path}", method=method)
                with self.assertRaises(HTTPError) as error:
                    urlopen(request, timeout=5)
                self.assertEqual(error.exception.code, 405)
                self.assertEqual(error.exception.headers["Allow"], "POST")
                error.exception.close()
        cases = (
            ("/api/webhooks/abc/trigger", {}, "application/json", 404),
            (path, {"url": "http://different.local"}, "application/json", 400),
            (path, [], "application/json", 400),
            (path, {}, "text/plain", 415),
            (path, None, "application/json", 415),
            ("/api/webhooks/not-an-id/trigger", {}, "application/json", 404),
        )
        for url, body, content_type, expected in cases:
            with self.subTest(url=url, body=body):
                self.assertEqual(self.request("POST", url, body, content_type)[0], expected)
        trigger.assert_not_called()
        trigger.return_value = False
        self.assertEqual(self.request("POST", path, {})[0], 503)
        trigger.assert_called_once_with(webhook)
        self.server.webhook_trigger = None
        self.assertEqual(self.request("POST", path, {})[0], 503)
        self.server.webhooks = None
        self.assertEqual(self.request("POST", path, {})[0], 404)

    def test_api_commands_fire_webhooks_and_avr_echoes_do_not_duplicate_them(self):
        receiver = Receiver()
        self.addCleanup(receiver.close)
        self.store.create(hook(url=f"{receiver.url}/api-off"))
        self.store.create(hook(event="input", value="MPLAY", url=f"{receiver.url}/api-input"))
        self.store.create(hook(event="mute", value="on", url=f"{receiver.url}/api-mute"))

        current_zones = zones()
        commands = (
            ("power", {"power": "off"}, "ZMOFF", "/api-off", {"power": "off"}),
            ("input", {"input": "MPLAY"}, "SIMPLAY", "/api-input", {"input": "MPLAY"}),
            ("mute", {"muted": True}, "MUON", "/api-mute", {"muted": True}),
        )
        for action, body, command, expected_path, state_change in commands:
            with self.subTest(action=action):
                status, response = self.request("POST", f"/api/zones/z1/{action}", body)
                self.assertEqual(status, 202)
                self.assertEqual(response["command"], command)
                self.assertEqual(receiver.server.requests.get(timeout=5)[1], expected_path)
                self.assertEqual(self.avr.commands[-1], command)

                current_zones["z1"].update(state_change)
                self.dispatcher.handle_snapshot({"zones": current_zones})
                self.assertTrue(receiver.server.requests.empty())

    def test_debug_history_api(self):
        self.dispatcher.call(validate_webhook(hook(url="http://127.0.0.1:1/x")), "manual")
        status, body = self.request("GET", "/api/debug/history")
        self.assertEqual(status, 200)
        self.assertEqual(body["avr_updates"], [{"line": "SICD"}])
        self.assertEqual(body["avr_commands"], [{"command": "SICD"}])
        self.assertEqual([entry["url"] for entry in body["webhooks"]], ["http://127.0.0.1:1/x"])

    def test_serves_pwa_install_assets(self):
        for path, expected_type in (
            ("/manifest.webmanifest", "application/manifest+json"),
            ("/sw.js", "text/javascript"),
            ("/apple-touch-icon.png", "image/png"),
            ("/icon-192.png", "image/png"),
            ("/icon-512.png", "image/png"),
        ):
            with self.subTest(path=path), urlopen(f"http://127.0.0.1:{self.server.port}{path}", timeout=5) as response:
                self.assertEqual(response.status, 200)
                self.assertTrue(response.headers["Content-Type"].startswith(expected_type))
                self.assertTrue(response.read())

        with urlopen(f"http://127.0.0.1:{self.server.port}/", timeout=5) as response:
            page = response.read().decode()
        self.assertIn('name="apple-mobile-web-app-capable" content="yes"', page)
        self.assertIn('rel="apple-touch-icon" href="/apple-touch-icon.png"', page)
        self.assertIn('rel="manifest" href="/manifest.webmanifest"', page)

    def test_errors(self):
        cases = (
            ("POST", "/api/webhooks", hook(url="ftp://x"), "application/json", 400),
            ("POST", "/api/webhooks", hook(), "text/plain", 415),
            ("PUT", "/api/webhooks/abc", hook(), "application/json", 404),
            ("DELETE", "/api/webhooks/abc", None, "application/json", 404),
            ("DELETE", "/api/webhooks", None, "application/json", 405),
            ("POST", "/api/webhooks/abc", hook(), "application/json", 405),
            ("GET", "/api/webhooks/not-an-id", None, "application/json", 404),
            ("PUT", "/api/zones/z1/power", {"power": "on"}, "application/json", 404),
        )
        for method, path, body, content_type, expected in cases:
            with self.subTest(method=method, path=path):
                status, response = self.request(method, path, body, content_type)
                self.assertEqual(status, expected)
                self.assertIn("error", response)

    def test_logs_api_requests_and_invalid_reasons(self):
        with self.assertLogs("plexamp_avr.web", level="INFO") as logs:
            self.request("GET", "/api/webhooks")
            self.request("POST", "/api/webhooks", hook(url="ftp://x"))

        output = "\n".join(logs.output)
        self.assertIn("INFO:plexamp_avr.web:API request GET /api/webhooks from 127.0.0.1", output)
        self.assertIn(
            "WARNING:plexamp_avr.web:Invalid API request POST /api/webhooks -> 400: "
            "url must be an absolute http:// or https:// URL",
            output,
        )


if __name__ == "__main__":
    unittest.main()


class TagTests(unittest.TestCase):
    def test_tags_persist_and_normalize(self):
        with tempfile.TemporaryDirectory() as directory:
            store = TagStore(directory)
            self.assertEqual(store.replace({"cd": ["Music", "music", " tv "], "NET": []}), {"CD": ["music", "tv"]})
            self.assertEqual(TagStore(directory).tags_for("CD"), ["music", "tv"])
            for bad in ({"CD": ["bad tag"]}, {"CD": "music"}, {"CD": [1]}):
                with self.assertRaises(ValueError):
                    store.replace(bad)

    def test_tag_webhook_matches_tagged_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            store, tags = WebhookStore(directory), TagStore(directory)
            tags.replace({"CD": ["music"], "NET": ["music"], "TV": ["video"]})
            hook_data = {"zone": "z1", "event": "input", "value": "tag:Music", "url": "http://example.invalid/x"}
            self.assertEqual(store.create(hook_data)["value"], "tag:music")
            dispatcher = WebhookDispatcher(store, tags=tags)
            for input_name in ("CD", "NET", "TV"):
                dispatcher.trigger("z1", "input", input_name)
            queued = [item for group in dispatcher._queues.values() for item in group]
            # The second tagged input supersedes the first pending call of the same hook.
            self.assertEqual([(item[0]["value"], item[1]) for item in queued], [("tag:music", "Z1 input NET")])
            with self.assertRaises(ValueError):
                validate_webhook({**hook_data, "value": "tag:bad tag"})
