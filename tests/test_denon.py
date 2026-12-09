import socket
import threading
import time
import unittest
from unittest.mock import Mock, patch

from plexamp_avr.denon import (
    DenonClient, _Request, _backoff, build_zone_command, format_volume, normalize_zone, parse_volume,
)
from plexamp_avr.webhooks import WebhookDispatcher


class FakeAvrServer:
    """Accepts telnet connections, records commands and answers ZM? queries."""

    def __init__(self):
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.connections = []
        self.commands = []
        self.lock = threading.Condition()
        self.replies = {
            "ZM?": b"ZMON\r", "SI?": b"SIGAME\r", "MV?": b"MV20\rMVMAX 98\r",
            "MU?": b"MUOFF\r", "MS?": b"MSMOVIE\r",
            "Z2?": b"Z2OFF\rZ2CD\rZ230\r", "Z3?": b"Z3OFF\rZ3CD\rZ330\r",
            "Z2MU?": b"Z2MUOFF\r", "Z3MU?": b"Z3MUOFF\r",
        }
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return
            with self.lock:
                self.connections.append(connection)
                self.lock.notify_all()
            threading.Thread(target=self._serve, args=(connection,), daemon=True).start()

    def _serve(self, connection):
        buffer = b""
        while True:
            try:
                chunk = connection.recv(1024)
            except OSError:
                return
            if not chunk:
                return
            buffer += chunk
            while b"\r" in buffer:
                line, buffer = buffer.split(b"\r", 1)
                command = line.decode()
                with self.lock:
                    self.commands.append(command)
                    self.lock.notify_all()
                if command in self.replies:
                    try:
                        connection.sendall(self.replies[command])
                    except OSError:
                        return

    def wait(self, predicate, timeout=5):
        with self.lock:
            return self.lock.wait_for(predicate, timeout)

    def send(self, data):
        with self.lock:
            connection = self.connections[-1]
        connection.sendall(data)

    def drop(self):
        with self.lock:
            for connection in self.connections:
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                connection.close()

    def close(self):
        self.listener.close()
        self.drop()


class HelperTests(unittest.TestCase):
    def test_volume_parsing_and_formatting(self):
        self.assertEqual(parse_volume("45"), 45)
        self.assertEqual(parse_volume("455"), 45.5)
        self.assertEqual(parse_volume("05"), 5)
        self.assertIsNone(parse_volume("MAX 98"))
        self.assertEqual(format_volume(45), "45")
        self.assertEqual(format_volume(5.5), "055")
        self.assertEqual(format_volume(0), "00")
        with self.assertRaises(ValueError):
            format_volume(98.5)
        with self.assertRaises(ValueError):
            format_volume(20.5, allow_half=False)

    def test_zone_commands(self):
        self.assertEqual(build_zone_command("z1", "power", "on"), "ZMON")
        self.assertEqual(build_zone_command("z2", "power", "off"), "Z2OFF")
        self.assertEqual(build_zone_command("z1", "input", "media player"), "SIMEDIA PLAYER")
        self.assertEqual(build_zone_command("z3", "input", "SAT/CBL"), "Z3SAT/CBL")
        self.assertEqual(build_zone_command("z1", "volume", 50.5), "MV505")
        self.assertEqual(build_zone_command("z2", "volume", "down"), "Z2DOWN")
        self.assertEqual(build_zone_command("z3", "volume", 40), "Z340")
        self.assertEqual(build_zone_command("z1", "mute", True), "MUON")
        self.assertEqual(build_zone_command("z2", "mute", False), "Z2MUOFF")
        for mode, command in (
            ("movie", "MSMOVIE"),
            ("music", "MSMUSIC"),
            ("game", "MSGAME"),
            ("pure", "MSPURE DIRECT"),
        ):
            self.assertEqual(build_zone_command("z1", "sound-mode", mode), command)
        for action, value in (("input", "CD\rZMOFF"), ("input", "ON"), ("input", 1), ("mute", "on"),
                              ("volume", True), ("volume", "loud"), ("power", 1),
                              ("sound-mode", "invalid"), ("sound-mode", "movie\rZMOFF")):
            with self.subTest(action=action, value=value), self.assertRaises(ValueError):
                build_zone_command("z2", action, value)
        with self.assertRaises(ValueError):
            build_zone_command("z2", "sound-mode", "movie")

    def test_normalize_zone(self):
        self.assertEqual(normalize_zone("Z2"), "z2")
        self.assertEqual(normalize_zone("3"), "z3")
        self.assertIsNone(normalize_zone("z4"))


class DenonClientTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeAvrServer()
        self.addCleanup(self.server.close)
        self.client = DenonClient("127.0.0.1", self.server.port, timeout=2, reconnect_delay=0.1)
        self.addCleanup(self.client.stop)

    def test_commands_share_one_persistent_connection(self):
        self.assertEqual(self.client.power_state(), "ON")
        self.client.set_input("CD")
        self.client.set_volume(45)
        self.assertTrue(self.server.wait(lambda: "MV45" in self.server.commands))
        self.assertEqual(len(self.server.connections), 1)

    def test_stop_wakes_callers_waiting_for_a_connection(self):
        started = threading.Event()
        results = []
        with patch.object(self.client, "start", side_effect=started.set):
            waiter = threading.Thread(target=lambda: results.append(self.client.wait_connected(5)))
            waiter.start()
            self.assertTrue(started.wait(1))
            self.client.stop()
            waiter.join(timeout=1)
        self.assertFalse(waiter.is_alive())
        self.assertEqual(results, [False])

    def test_events_update_zone_state_and_notify_listeners(self):
        snapshots = []
        notified = threading.Condition()

        def listen(snapshot):
            with notified:
                snapshots.append(snapshot)
                notified.notify_all()

        self.client.add_listener(listen)
        self.assertTrue(self.client.wait_connected(2))
        with self.client._condition:
            self.assertTrue(self.client._condition.wait_for(lambda: not self.client._sync_pending, 2))
        self.server.send(b"ZMON\rSICD\rMV455\rMVMAX 98\rMUON\rMSMOVIE\rZ2OFF\rZ2TUNER\rZ230\rZ2CVFL 50\rZ3MUOFF\r")
        with notified:
            self.assertTrue(notified.wait_for(
                lambda: snapshots[-1]["zones"]["z1"]["muted"] is True, 2))
        zones = self.client.snapshot()["zones"]
        self.assertEqual(zones["z1"], {"power": "on", "input": "CD", "volume": 45.5, "muted": True, "sound_mode": "MOVIE"})
        self.assertEqual(zones["z2"], {"power": "off", "input": None, "volume": None, "muted": False, "sound_mode": None})
        self.server.send(b"PWSTANDBY\r")
        with notified:
            self.assertTrue(notified.wait_for(
                lambda: snapshots[-1]["zones"]["z1"]["power"] == "off", 2))

    def test_reconnects_after_connection_drops(self):
        self.assertTrue(self.client.wait_connected(2))
        self.assertTrue(self.server.wait(lambda: len(self.server.connections) == 1))
        self.server.drop()
        self.assertTrue(self.server.wait(lambda: len(self.server.connections) == 2))
        self.assertEqual(self.client.power_state(), "ON")

    def test_disconnect_cancels_restore_and_discards_stale_input(self):
        self.assertTrue(self.client.wait_connected(2))
        self.assertTrue(self.server.wait(lambda: "Z3MU?" in self.server.commands))
        for line in ("SICD", "MV40", "SITV", "MV20"):
            self.client._handle_line(line)
        self.client.send("SICD")
        pending = self.client._restores["z1"]
        self.server.drop()
        self.assertTrue(self.server.wait(lambda: len(self.server.connections) == 2))
        self.client._restore_volume("z1", pending)
        self.assertNotIn("z1", self.client._restores)
        with self.client._condition:
            self.assertTrue(self.client._condition.wait_for(
                lambda: self.client._zones["z1"].input == "GAME", 2))
        self.assertEqual(self.client._volumes["z1"]["CD"], 40)


class VolumeMemoryTests(unittest.TestCase):
    def setUp(self):
        self.client = DenonClient("unused")
        self.client._socket = Mock()
        self.client._connected = True
        self.client.wait_connected = Mock(return_value=True)
        self.socket = self.client._socket
        self.addCleanup(self.client.stop)
        self.clock = patch("plexamp_avr.denon.COMMAND_INTERVAL_SECONDS", 0)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def commands(self):
        return [call.args[0].decode().strip() for call in self.socket.sendall.call_args_list]

    def observe(self, *lines):
        for line in lines:
            self.client._handle_line(line)

    def seed(self, prefix="SI", volume_prefix="MV"):
        self.observe(prefix + "CD", volume_prefix + "40", prefix + "TV", volume_prefix + "20")

    def finish(self, zone="z1"):
        pending = self.client._restores[zone]
        self.client._restore_volume(zone, pending)

    def test_numeric_volume_commands_are_capped_in_all_zones(self):
        for maximum in (0, 65, 75, 98):
            self.client.max_volume = maximum
            for zone, prefix in (("z1", "MV"), ("z2", "Z2"), ("z3", "Z3")):
                with self.subTest(maximum=maximum, zone=zone):
                    self.client.send(prefix + "98")
                    self.assertEqual(self.commands()[-1], prefix + f"{maximum:02d}")
                    self.client.send(prefix + "00")
                    self.assertEqual(self.commands()[-1], prefix + "00")

    def test_relative_volume_commands_respect_ceiling_and_zone_step(self):
        for zone, prefix in (("z1", "MV"), ("z2", "Z2"), ("z3", "Z3")):
            for current, direction, expected in (
                (74, "UP", "745" if zone == "z1" else "75"),
                (75, "UP", "75"),
                (80, "UP", "75"),
                (80, "DOWN", "75"),
                (75, "DOWN", "745" if zone == "z1" else "74"),
                (0, "DOWN", "00"),
            ):
                with self.subTest(zone=zone, current=current, direction=direction):
                    self.observe(prefix + f"{current:02d}")
                    self.client.send(prefix + direction)
                    self.assertEqual(self.commands()[-1], prefix + expected)

    def test_unknown_volume_cannot_be_increased_but_can_be_decreased(self):
        for prefix in ("MV", "Z2", "Z3"):
            with self.subTest(prefix=prefix):
                with self.assertRaisesRegex(ValueError, "current volume"):
                    self.client.send(prefix + "UP")
                self.client.send(prefix + "DOWN")
                self.assertEqual(self.commands()[-1], prefix + "DOWN")

    def test_remembered_volume_above_limit_is_restored_at_limit(self):
        for zone, input_prefix, volume_prefix in (("z1", "SI", "MV"), ("z2", "Z2", "Z2"), ("z3", "Z3", "Z3")):
            with self.subTest(zone=zone):
                self.observe(input_prefix + "CD", volume_prefix + "85", input_prefix + "TV", volume_prefix + "20")
                self.client.send(input_prefix + "CD")
                self.observe(input_prefix + "CD")
                self.assertTrue(self.wait(lambda: self.commands()[-1] == volume_prefix + "75"))
                self.assertEqual(self.commands()[-1], volume_prefix + "75")
                self.assertEqual(self.client._restores[zone].restoring, 75)
                self.observe(volume_prefix + "75")
                self.assertEqual(self.client._volumes[zone]["CD"], 75)

    def test_set_volume_uses_ceiling(self):
        self.client.set_volume(85)
        self.assertEqual(self.commands()[-1], "MV75")

    def test_restore_retries_with_backoff_up_to_three_attempts(self):
        self.seed()
        with patch.object(self.client, "_schedule_restore") as schedule, patch(
                "plexamp_avr.denon.random.uniform", side_effect=lambda low, high: high):
            self.client.send("SICD")
            self.observe("SICD")
            for _ in range(4):
                self.finish()
        self.assertEqual(self.commands(), ["SICD", "MV40", "MV40", "MV40"])
        self.assertEqual([call.args[2] for call in schedule.call_args_list[-3:]], [1.0, 2.0, 4.0])
        self.assertNotIn("z1", self.client._restores)

    def test_confirmed_restore_stops_retries(self):
        self.seed()
        with patch.object(self.client, "_schedule_restore"):
            self.client.send("SICD")
            self.observe("SICD")
            self.finish()
            pending = self.client._restores["z1"]
            self.observe("MV40")
            self.client._restore_volume("z1", pending)
        self.assertEqual(self.commands(), ["SICD", "MV40"])

    def test_restore_retry_stops_when_input_changes_or_power_turns_off(self):
        for change in (lambda: self.observe("SIDVD"), lambda: self.observe("ZMOFF"),
                       lambda: self.client.send("SITV"), lambda: self.client.send("ZMOFF")):
            with self.subTest(change=change):
                self.client._socket.reset_mock()
                self.observe("ZMON", "SICD", "MV40", "SITV", "MV20")
                with patch.object(self.client, "_schedule_restore"):
                    self.client.send("SICD")
                    self.observe("SICD")
                    self.finish()
                    pending = self.client._restores["z1"]
                    change()
                    self.client._restore_volume("z1", pending)
                self.assertEqual(self.commands().count("MV40"), 1)
                self.assertIsNot(self.client._restores.get("z1"), pending)

    def test_half_step_wire_volume_is_capped_as_decoded_value(self):
        for maximum, expected in ((28, "MV28"), (29, "MV285")):
            with self.subTest(maximum=maximum):
                self.client.max_volume = maximum
                with self.assertLogs("plexamp_avr.denon", level="DEBUG") as logs:
                    self.client.send("MV285")
                self.assertEqual(self.commands()[-1], expected)
                self.assertLessEqual(parse_volume(expected[2:]), maximum)
                self.assertTrue(any(f"MAX_VOLUME={maximum}" in line for line in logs.output))

    def test_half_step_restore_respects_limit_after_input_or_power_on(self):
        for command in ("SICD", "ZMON"):
            for maximum, expected in ((28, "MV28"), (29, "MV285")):
                with self.subTest(command=command, maximum=maximum):
                    self.client.max_volume = maximum
                    self.observe("SICD", "MV285")
                    if command == "SICD":
                        self.observe("SITV")
                    with patch.object(self.client, "_schedule_restore"):
                        self.client.send(command)
                        self.finish()
                    self.assertEqual(self.commands()[-1], expected)
                    self.assertLessEqual(parse_volume(self.commands()[-1][2:]), maximum)
                    self.observe(expected)

    def test_input_timeout_restores_without_blocking_or_reassigning_cached_volume(self):
        self.seed()
        started = time.monotonic()
        self.assertTrue(self.client.send("SICD"))
        self.assertLess(time.monotonic() - started, 1)
        pending = self.client._restores["z1"]
        self.assertEqual(pending.timer.interval, 5)
        self.observe("MV25")
        self.assertEqual(self.client._volumes["z1"], {"CD": 40, "TV": 20})
        self.finish()
        self.assertEqual(self.commands(), ["SICD", "MV40"])
        self.observe("MV40")
        self.assertEqual(self.client._volumes["z1"]["TV"], 20)

    def test_matching_echo_restores_early_even_if_input_unchanged(self):
        self.seed()
        with patch("plexamp_avr.denon.VOLUME_RESTORE_SECONDS", .2):
            self.client.send("SITV")
        self.observe("SITV")
        self.assertTrue(self.wait(lambda: "MV20" in self.commands()))
        self.observe("MV20")
        self.assertNotIn("z1", self.client._restores)

    @staticmethod
    def wait(predicate):
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(.005)
        return False

    def test_real_timeout_without_echo(self):
        self.seed()
        with patch("plexamp_avr.denon.VOLUME_RESTORE_SECONDS", .03):
            self.client.send("SICD")
            self.assertTrue(self.wait(lambda: "MV40" in self.commands()))

    def test_transition_events_do_not_overwrite_destination(self):
        self.seed()
        self.client.send("SICD")
        # Hold the command lock to simulate several events in one AVR packet.
        with self.client._send_lock:
            self.observe("SICD", "MV20", "MV25")
            self.assertEqual(self.client._volumes["z1"]["CD"], 40)
        self.assertTrue(self.wait(lambda: "MV40" in self.commands()))
        self.observe("MV40", "MV45")
        self.assertEqual(self.client._volumes["z1"]["CD"], 45)

    def test_unchanged_volume_event_is_recorded_for_first_use_input(self):
        self.observe("SICD", "MV40")
        self.client.send("SIGAME")
        self.observe("SIGAME")
        self.assertTrue(self.wait(lambda: not self.client._restores))
        self.observe("MV40")
        self.assertEqual(self.client._volumes["z1"], {"CD": 40, "GAME": 40})
        self.assertEqual(self.commands(), ["SIGAME"])

    def test_first_use_volume_in_same_packet_as_input_echo_is_remembered(self):
        self.observe("SITV", "MV20")
        self.client.send("SIGAME")
        with self.client._send_lock:
            self.observe("SIGAME", "MV30")
            self.assertEqual(self.client._volumes["z1"], {"TV": 20, "GAME": 30})
            self.assertNotIn("z1", self.client._restores)
        self.assertEqual(self.commands(), ["SIGAME"])

    def test_first_use_volume_before_input_echo_is_not_remembered(self):
        self.observe("SITV", "MV20")
        self.client.send("SIGAME")
        self.observe("MV30")
        self.assertEqual(self.client._volumes["z1"], {"TV": 20})
        with self.client._send_lock:
            self.observe("SIGAME", "MV30")
            self.assertEqual(self.client._volumes["z1"], {"TV": 20, "GAME": 30})

    def test_all_zones_restore_independently(self):
        for zone, prefix, volume_prefix in (("z1", "SI", "MV"), ("z2", "Z2", "Z2"), ("z3", "Z3", "Z3")):
            self.seed(prefix, volume_prefix)
            self.client.send(prefix + "CD")
            self.finish(zone)
            self.assertIn(volume_prefix + "40", self.commands())
            self.observe(prefix + "CD", volume_prefix + "40")

    def test_power_on_current_input_and_unknown_input(self):
        self.seed()
        self.client.send("ZMON")
        self.finish()
        self.assertIn("MV20", self.commands())
        self.client._cancel_restores()
        self.client._zones["z1"].input = None
        self.client.send("ZMON")
        self.finish()
        pending = self.client._restores["z1"]
        self.assertTrue(pending.ready)
        self.assertIsNone(pending.target)
        self.observe("SICD")
        self.assertTrue(self.wait(lambda: "MV40" in self.commands()))

    def test_power_on_after_unconfirmed_input_uses_destination(self):
        self.seed()
        self.client.send("SICD")
        self.client.send("ZMON")
        self.finish()
        self.assertEqual(self.commands(), ["SICD", "ZMON", "MV40"])

    def test_cold_start_does_not_restore_or_attribute_volume_before_input(self):
        self.observe("MV35", "ZMON", "SICD")
        self.assertEqual(self.client._volumes["z1"], {})
        self.assertEqual(self.commands(), [])
        self.observe("MV35")
        self.assertEqual(self.client._volumes["z1"]["CD"], 35)

    def test_rapid_switch_and_manual_volume_cancel_outdated_restore(self):
        self.seed()
        self.client.send("SICD")
        old = self.client._restores["z1"]
        self.client.send("SITV")
        self.client._restore_volume("z1", old)
        self.client.send("MV30")
        self.observe("SITV", "MV30")
        self.assertEqual(self.commands(), ["SICD", "SITV", "MV30"])
        self.assertEqual(self.client._volumes["z1"]["TV"], 30)

    def test_unsolicited_different_input_cancels_restore_in_each_zone(self):
        for zone, input_prefix, volume_prefix in (("z1", "SI", "MV"), ("z2", "Z2", "Z2"), ("z3", "Z3", "Z3")):
            with self.subTest(zone=zone):
                self.seed(input_prefix, volume_prefix)
                self.client.send(input_prefix + "CD")
                pending = self.client._restores[zone]
                self.observe(input_prefix + "DVD", volume_prefix + "18")
                self.client._restore_volume(zone, pending)
                self.assertNotIn(zone, self.client._restores)
                self.assertEqual(self.client._volumes[zone]["CD"], 40)
                self.assertEqual(self.client._volumes[zone]["DVD"], 18)
                self.assertNotIn(volume_prefix + "40", self.commands())

    def test_superseded_command_echo_does_not_cancel_latest_restore(self):
        self.seed()
        self.client.send("SICD")
        self.client.send("SITV")
        pending = self.client._restores["z1"]
        self.observe("SICD", "MV25")
        self.assertIs(self.client._restores["z1"], pending)
        self.assertEqual(self.client.snapshot()["zones"]["z1"]["input"], "TV")
        self.assertEqual(self.client._volumes["z1"]["CD"], 40)
        self.observe("SITV")
        self.assertTrue(self.wait(lambda: "MV20" in self.commands()))
        self.observe("MV20")
        self.assertNotIn("z1", self.client._restores)

    def test_acknowledged_input_is_not_treated_as_a_superseded_echo(self):
        self.seed()
        with patch.object(self.client, "_schedule_restore"):
            self.client.send("SICD")
            self.observe("SICD")
            self.assertTrue(self.client._restores["z1"].ready)
            self.client.send("SITV")
            pending = self.client._restores["z1"]
            self.observe("SICD", "MV18")
        self.client._restore_volume("z1", pending)
        self.assertNotIn("z1", self.client._restores)
        self.assertEqual(self.client.snapshot()["zones"]["z1"]["input"], "CD")
        self.assertEqual(self.client._volumes["z1"]["CD"], 18)
        self.assertEqual(self.commands(), ["SICD", "SITV"])

    def test_superseded_input_echo_is_ignored_only_once(self):
        self.seed()
        with patch.object(self.client, "_schedule_restore"):
            self.client.send("SICD")
            self.client.send("SITV")
            pending = self.client._restores["z1"]
            self.observe("SICD")
            self.assertIs(self.client._restores["z1"], pending)
            self.assertEqual(self.client.snapshot()["zones"]["z1"]["input"], "TV")
            self.observe("SICD", "MV18")
        self.client._restore_volume("z1", pending)
        self.assertNotIn("z1", self.client._restores)
        self.assertEqual(self.client._volumes["z1"]["CD"], 18)
        self.assertEqual(self.commands(), ["SICD", "SITV"])

    def test_authoritative_input_clears_marker_after_manual_volume_cancel(self):
        self.seed()
        self.client.send("SICD")
        self.client.send("MV35")
        self.observe("SIDVD", "MV18")
        self.assertNotIn("z1", self.client._unconfirmed_inputs)
        self.assertEqual(self.client._volumes["z1"]["DVD"], 18)
        self.client.send("ZMON")
        self.finish()
        self.assertEqual(self.commands(), ["SICD", "MV35", "ZMON", "MV18"])

    def test_unsolicited_input_during_restore_cancels_recording_gate(self):
        self.seed()
        self.client.send("SICD")
        self.finish()
        self.observe("SIDVD", "MV18")
        self.assertNotIn("z1", self.client._restores)
        self.assertEqual(self.client._volumes["z1"]["DVD"], 18)
        self.assertEqual(self.client._volumes["z1"]["CD"], 40)

    def test_manual_volume_before_input_echo_does_not_corrupt_old_input(self):
        self.seed()
        self.client.send("SICD")
        self.client.send("MV35")
        self.observe("MV35")
        self.assertEqual(self.client._volumes["z1"]["TV"], 20)
        self.observe("SICD", "MV35")
        self.assertEqual(self.client._volumes["z1"]["CD"], 35)

    def test_off_standby_and_stop_cancel(self):
        self.seed()
        for cancel in (lambda: self.client.send("ZMOFF"),
                       lambda: self.observe("ZMOFF"),
                       lambda: self.client.send("PWSTANDBY"),
                       lambda: self.observe("PWSTANDBY"),
                       self.client.stop):
            self.client.send("SICD")
            old = self.client._restores["z1"]
            cancel()
            self.client._restore_volume("z1", old)
            self.assertNotIn("z1", self.client._restores)
        self.assertNotIn("MV40", self.commands())

    def test_combined_helper_does_not_restore_outgoing_input(self):
        self.seed()

        def echo_power(payload):
            if payload == b"ZMON\r":
                self.observe("ZMON", "MV60")

        self.socket.sendall.side_effect = echo_power
        self.client.power_on_and_configure("CD", .01)
        self.assertEqual(self.commands(), ["ZMON", "SICD"])
        self.assertEqual(self.client._volumes["z1"], {"CD": 40, "TV": 20})
        self.finish()
        self.assertEqual(self.commands()[-1], "MV40")

    def test_combined_helper_does_not_select_input_after_power_send_failure(self):
        self.socket.sendall.side_effect = OSError("disconnected")
        with self.assertLogs("plexamp_avr.denon", level="WARNING"):
            self.client.power_on_and_configure("CD", 0)
        self.assertEqual(self.commands(), ["ZMON"])
        self.assertEqual(self.client._helpers, 0)

    def test_stop_interrupts_power_on_delay_without_selecting_input(self):
        helper = threading.Thread(target=self.client.power_on_and_configure, args=("CD", 5))
        helper.start()
        self.assertTrue(self.wait(lambda: "ZMON" in self.commands()))
        self.client.stop()
        helper.join(timeout=1)
        self.assertFalse(helper.is_alive())
        self.assertEqual(self.commands(), ["ZMON"])
        self.assertEqual(self.client._helpers, 0)

    def test_restore_send_failure_is_handled(self):
        self.seed()
        self.client.send("SICD")
        self.client._socket.sendall.side_effect = OSError("disconnected")
        self.finish()
        self.assertNotIn("z1", self.client._restores)

    def test_commands_and_restores_share_the_writer_thread(self):
        threads = []
        self.seed()
        self.socket.sendall.side_effect = lambda payload: threads.append(threading.current_thread().name)
        self.client.send("SICD")
        self.finish()
        self.assertEqual(threads, ["denon-writer", "denon-writer"])

    def test_old_socket_write_failure_does_not_invalidate_new_connection(self):
        new_socket = Mock()

        def reconnect_then_fail(payload):
            with self.client._condition:
                self.client._socket = new_socket
                self.client._generation += 1
            raise OSError("old connection closed")

        self.socket.sendall.side_effect = reconnect_then_fail
        with self.assertLogs("plexamp_avr.denon", level="WARNING"):
            self.assertFalse(self.client.send("MUON"))
        self.assertIs(self.client._socket, new_socket)
        self.assertTrue(self.client.connected)
        self.assertEqual(new_socket.shutdown.call_count, 0)

    def test_restoration_preserves_command_spacing(self):
        self.seed()
        times = []
        self.client._socket.sendall.side_effect = lambda payload: times.append(time.monotonic())
        with patch("plexamp_avr.denon.COMMAND_INTERVAL_SECONDS", .02):
            self.client.send("SICD")
            self.finish()
        self.assertGreaterEqual(times[1] - times[0], .019)

    def test_concurrent_input_commands_leave_only_last_wire_target_pending(self):
        self.seed()
        threads = [threading.Thread(target=self.client.send, args=(command,))
                   for command in ("SICD", "SITV", "SIGAME") * 5]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        commands = self.commands()
        self.assertEqual(len(commands), 15)
        pending = self.client._restores["z1"]
        self.assertEqual(pending.echo, commands[-1])
        self.assertEqual(pending.target, commands[-1][2:])

    def test_input_command_queries_status_once_after_timeout(self):
        self.client.send("SICD")
        timer = self.client._input_status_timers["z1"]

        self.client._query_input_status("z1", timer)
        self.client._query_input_status("z1", timer)

        self.assertTrue(self.wait(lambda: "SI?" in self.commands()))
        self.assertEqual(self.commands(), ["SICD", "SI?"])

    def test_input_status_cancels_delayed_query(self):
        self.client.send("SICD")
        timer = self.client._input_status_timers["z1"]

        self.observe("SICD")
        self.client._query_input_status("z1", timer)

        self.assertEqual(self.commands(), ["SICD"])

    def test_superseded_input_command_does_not_trigger_early_query(self):
        self.client.send("SICD")
        previous_timer = self.client._input_status_timers["z1"]
        self.client.send("SITV")
        current_timer = self.client._input_status_timers["z1"]

        self.client._query_input_status("z1", previous_timer)
        self.assertEqual(self.commands(), ["SICD", "SITV"])

        self.client._query_input_status("z1", current_timer)

        self.assertTrue(self.wait(lambda: "SI?" in self.commands()))
        self.assertEqual(self.commands(), ["SICD", "SITV", "SI?"])

    def test_power_on_queries_input_status_after_timeout(self):
        self.client.send("ZMON")
        timer = self.client._input_status_timers["z1"]

        self.client._query_input_status("z1", timer)

        self.assertTrue(self.wait(lambda: "SI?" in self.commands()))
        self.assertEqual(self.commands(), ["ZMON", "SI?"])

    def test_power_off_clears_input_but_next_power_on_restores_previous_input_volume(self):
        self.seed()
        self.observe("Z2CD", "Z2ON", "Z3TV", "Z3ON", "ZMOFF", "Z2OFF")
        zones = self.client.snapshot()["zones"]
        self.assertEqual((zones["z1"]["power"], zones["z1"]["input"]), ("off", None))
        self.assertEqual((zones["z2"]["power"], zones["z2"]["input"]), ("off", None))
        self.assertEqual(zones["z3"]["input"], "TV")
        self.observe("PWSTANDBY")
        self.assertIsNone(self.client.snapshot()["zones"]["z3"]["input"])
        # The input before power-off still selects the volume to restore.
        with self.assertLogs("plexamp_avr.denon", level="INFO") as logs:
            self.client.send("ZMON")
            self.observe("ZMON")
            self.assertTrue(self.wait(lambda: "MV20" in self.commands()))
            self.observe("MV20")
        output = "\n".join(logs.output)
        self.assertIn("Volume restore pending for Z1 input TV after 'ZMON' (saved volume: 20.0)", output)
        self.assertIn("Restoring saved volume 20.0 for Z1 input TV", output)
        self.assertIn("AVR confirmed restored volume 20.0 for Z1 input TV", output)
        self.assertIsNone(self.client.snapshot()["zones"]["z1"]["input"])
        self.observe("SITV")
        self.assertEqual(self.client._volumes["z1"], {"CD": 40, "TV": 20})

    def test_restore_logging_levels(self):
        self.seed()
        self.client.max_volume = 30
        self.observe("SICD", "MV80", "SITV")
        with self.assertLogs("plexamp_avr.denon", level="DEBUG") as logs:
            self.client.send("SICD")
            self.observe("SICD")
            self.assertTrue(self.wait(lambda: "MV30" in self.commands()))
        info = [line for line in logs.output if line.startswith("INFO")]
        debug = [line for line in logs.output if line.startswith("DEBUG")]
        self.assertTrue(any("exceeds MAX_VOLUME; restoring 30" in line for line in info))
        self.assertTrue(any("AVR echoed 'SICD'" in line for line in debug))
        with self.assertLogs("plexamp_avr.denon", level="INFO") as logs:
            self.client.send("SIGAME")
            with self.client._send_lock:
                self.observe("SIGAME", "MV30")
        self.assertTrue(any("No saved volume for Z1 input GAME; remembering current volume 30" in line
                            for line in logs.output))

    def test_history_keeps_relevant_updates_and_sent_commands(self):
        self.seed()
        self.observe("ZMON", "SICD", "MSMOVIE", "MVMAX 98", "MV405", "MUON", "Z2CVFL 50", "Z2TV", "Z330", "PWSTANDBY")
        self.client.send("SICD")
        self.finish()
        updates = self.client.history()["updates"]
        self.assertEqual([entry["line"] for entry in updates[:7]],
                         ["PWSTANDBY", "Z330", "Z2TV", "MUON", "MV405", "SICD", "ZMON"])
        self.assertEqual({key: updates[4][key] for key in ("zone", "event", "value")},
                         {"zone": "z1", "event": "volume", "value": 40.5})
        commands = self.client.history()["commands"]
        self.assertEqual([(entry["command"], entry.get("note")) for entry in commands],
                         [("MV405", "volume restore"), ("SICD", None)])
        for _ in range(30):
            self.observe("MV20")
            self.client.send("MV20")
        self.assertEqual(len(self.client.history()["updates"]), 25)
        self.assertEqual(len(self.client.history()["commands"]), 25)


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        spacing = patch("plexamp_avr.denon.COMMAND_INTERVAL_SECONDS", .001)
        spacing.start()
        self.addCleanup(spacing.stop)
        self.server = FakeAvrServer()
        self.addCleanup(self.server.close)
        self.client = DenonClient(
            "127.0.0.1", self.server.port, timeout=.15, reconnect_delay=.02,
            poll_interval_seconds=0,
        )
        self.addCleanup(self.client.stop)
        self.assertTrue(self.client.wait_connected(2))
        self.assertTrue(self.wait(lambda: not self.client._sync_pending))

    def wait(self, predicate, timeout=2):
        with self.client._condition:
            return self.client._condition.wait_for(predicate, timeout)

    def tick(self):
        with self.client._condition:
            self.client._next_poll = time.monotonic()
            self.client._maintenance(time.monotonic())
            self.client._condition.notify_all()

    def test_poll_refreshes_on_zones_and_orders_bundled_input_before_volume(self):
        self.server.replies.update({
            "ZM?": b"ZMOFF\r",
            "Z2?": b"Z231\rZ2TV\rZ2ON\r",
            "Z3?": b"Z3OFF\rZ3TV\rZ335\r",
        })
        self.client._handle_line("Z2ON")
        self.client._handle_line("Z2CD")
        self.client._handle_line("Z220")
        baseline = len(self.server.commands)
        self.tick()
        self.assertTrue(self.wait(lambda: not self.client._refreshing))
        self.assertEqual(self.server.commands[baseline:], ["ZM?", "Z2?", "Z3?"])
        zones = self.client.snapshot()["zones"]
        self.assertIsNone(zones["z1"]["input"])
        self.assertEqual((zones["z2"]["input"], zones["z2"]["volume"]), ("TV", 31))
        self.assertIsNone(zones["z3"]["input"])
        self.assertIsNone(zones["z3"]["volume"])
        self.assertEqual(self.client._volumes["z2"], {"CD": 20, "TV": 31})

    def test_completed_bundle_does_not_reapply_cached_volume_to_later_input(self):
        self.client._handle_line("Z2ON")
        self.client._handle_line("Z2CD")
        self.client._handle_line("Z220")
        self.server.replies["Z2?"] = b""
        baseline = self.server.commands.count("Z2?")
        self.tick()
        self.assertTrue(self.server.wait(lambda: self.server.commands.count("Z2?") > baseline))
        self.server.send(b"Z2ON\rZ2CD\rZ220\rZ2TV\r")
        self.assertTrue(self.wait(lambda: not self.client._refreshing))
        self.assertEqual(self.client._zones["z2"].input, "TV")
        self.assertEqual(self.client._volumes["z2"], {"CD": 20})

    def test_periodic_polling_runs_despite_continuous_events(self):
        self.server.replies["SI?"] = b"SICD\r"
        baseline = self.server.commands.count("ZM?")
        with self.client._condition:
            self.client.poll_interval_seconds = .04
            self.client._next_poll = time.monotonic() + .04
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and self.client._zones["z1"].input != "CD":
            self.server.send(b"MUOFF\r")
            time.sleep(.005)
        self.assertEqual(self.client._zones["z1"].input, "CD")
        self.assertGreater(self.server.commands.count("ZM?"), baseline)
        self.assertEqual(len(self.server.connections), 1)

    def test_poll_discovered_input_hook_fires_once_and_deduplicates_command_echo(self):
        dispatcher = WebhookDispatcher(Mock())
        dispatcher.trigger = Mock()
        dispatcher.handle_snapshot({"zones": {}})
        dispatcher.handle_snapshot(self.client.snapshot())
        self.client.add_listener(dispatcher.handle_snapshot)
        self.server.replies["SI?"] = b"SICD\r"
        self.tick()
        self.assertTrue(self.wait(lambda: not self.client._refreshing))
        dispatcher.trigger.assert_called_once_with("z1", "input", "CD")
        self.tick()
        self.assertTrue(self.wait(lambda: not self.client._refreshing))
        dispatcher.trigger.assert_called_once_with("z1", "input", "CD")
        dispatcher.handle_command("z1", "input", "TV")
        self.server.replies["SI?"] = b"SITV\r"
        self.tick()
        self.assertTrue(self.wait(lambda: not self.client._refreshing))
        self.assertEqual(dispatcher.trigger.call_count, 2)

    def test_reconnect_learning_does_not_fire_input_hook(self):
        dispatcher = WebhookDispatcher(Mock())
        dispatcher.trigger = Mock()
        dispatcher.handle_snapshot(self.client.snapshot())
        self.client.add_listener(dispatcher.handle_snapshot)
        self.server.replies["SI?"] = b"SICD\r"
        self.server.drop()
        self.assertTrue(self.server.wait(lambda: len(self.server.connections) == 2))
        self.assertTrue(self.wait(lambda: not self.client._sync_pending
                                  and self.client._zones["z1"].input == "CD"))
        dispatcher.trigger.assert_not_called()

    def test_busy_tick_is_discarded_not_queued(self):
        baseline = len(self.server.commands)
        with self.client._condition:
            self.client.poll_interval_seconds = 10
            self.client._helpers += 1
            self.tick()
            self.client._helpers -= 1
            self.client._maintenance(time.monotonic())
            self.assertFalse(self.client._refreshing)
            self.assertEqual(self.client._queue, [])
        self.assertEqual(self.server.commands[baseline:], [])
        self.tick()
        self.assertTrue(self.wait(lambda: not self.client._refreshing))
        self.assertEqual(self.server.commands[baseline:], ["ZM?", "Z2?", "Z3?", "SI?", "MV?"])

    def test_foreground_command_abandons_remaining_poll_after_current_reply(self):
        self.server.replies["ZM?"] = b""
        baseline = len(self.server.commands)
        self.tick()
        self.assertTrue(self.server.wait(lambda: len(self.server.commands) > baseline))
        request = self.client._enqueue(_Request(command="MUON"))
        self.server.send(b"ZMON\r")
        self.assertTrue(self.client._wait_request(request))
        self.assertTrue(self.server.wait(lambda: "MUON" in self.server.commands[baseline:]))
        self.assertTrue(self.wait(lambda: not self.client._refreshing))
        self.assertEqual(self.server.commands[baseline:], ["ZM?", "MUON"])

    def test_foreground_query_skips_poll_and_matches_only_valid_volume(self):
        self.server.replies["MV?"] = b"MVMAX 98\r"
        baseline = len(self.server.commands)
        request = self.client._query_request("MV?")
        self.assertTrue(self.server.wait(lambda: len(self.server.commands) > baseline))
        self.tick()
        self.assertFalse(self.client._refreshing)
        self.assertFalse(request.done)
        self.server.send(b"MV285\r")
        self.assertTrue(self.client._wait_request(request))
        self.assertEqual(request.replies, {"volume": "MV285"})
        self.assertEqual(self.server.commands[baseline:], ["MV?"])

    def test_query_ignores_reply_before_actual_dispatch(self):
        self.server.replies["MV?"] = b""
        baseline = len(self.server.commands)
        with self.client._condition:
            request = self.client._query_request("MV?")
            self.client._handle_line("MV10")
        self.assertTrue(self.server.wait(lambda: len(self.server.commands) > baseline))
        self.assertFalse(request.done)
        self.server.send(b"MV22\r")
        self.assertTrue(self.client._wait_request(request))
        self.assertEqual(request.replies, {"volume": "MV22"})

    def test_status_query_retries_three_times_with_backoff(self):
        self.server.replies["MV?"] = b"MVMAX 98\r"
        delays = []

        def backoff(base, attempt):
            delays.append((base, attempt))
            return .005 * 2 ** (attempt - 1)

        with patch("plexamp_avr.denon._backoff", side_effect=backoff), self.assertLogs(
                "plexamp_avr.denon", level="WARNING"):
            self.assertEqual(self.client.command("MV", "?"), [])
        self.assertEqual(self.server.commands.count("MV?"), 4)  # startup plus three attempts
        self.assertEqual(delays, [(.25, 1), (.25, 2)])

    def test_fragmented_bundle_waits_for_power_and_both_fields(self):
        self.server.replies["Z2?"] = b""
        baseline = self.server.commands.count("Z2?")
        self.tick()
        self.assertTrue(self.server.wait(lambda: self.server.commands.count("Z2?") > baseline))
        self.server.send(b"Z231\rZ2T")
        self.assertTrue(self.wait(lambda: self.client._active is not None
                                  and "volume" in self.client._active.replies))
        self.assertIsNone(self.client._zones["z2"].input)
        self.server.send(b"V\rZ2ON\r")
        self.assertTrue(self.wait(lambda: not self.client._refreshing))
        self.assertEqual(self.client._zones["z2"].input, "TV")
        self.assertEqual(self.client._volumes["z2"]["TV"], 31)

    def test_power_off_mid_refresh_skips_z1_followups(self):
        self.server.replies["Z2?"] = b""
        baseline = len(self.server.commands)
        self.tick()
        self.assertTrue(self.server.wait(lambda: "Z2?" in self.server.commands[baseline:]))
        self.server.send(b"ZMOFF\rZ2OFF\r")
        self.assertTrue(self.wait(lambda: not self.client._refreshing))
        self.assertEqual(self.server.commands[baseline:], ["ZM?", "Z2?", "Z3?"])

    def test_missing_main_input_reply_does_not_assign_volume_to_stale_input(self):
        self.server.replies["SI?"] = b""
        self.server.replies["MV?"] = b"MV90\r"
        baseline = len(self.server.commands)
        with self.client._condition:
            self.client.timeout = .03
        with patch("plexamp_avr.denon._backoff", return_value=.005), self.assertLogs(
                "plexamp_avr.denon", level="WARNING"):
            self.tick()
            self.assertTrue(self.wait(lambda: not self.client._refreshing))
        self.assertNotIn("MV?", self.server.commands[baseline:])
        self.assertEqual(self.client._volumes["z1"]["GAME"], 20)

    def test_bundled_input_is_published_without_waiting_for_volume(self):
        self.server.replies["Z2?"] = b"Z2ON\rZ2TV\r"
        self.tick()
        self.assertTrue(self.wait(lambda: self.client._zones["z2"].input == "TV"))
        self.assertIsNone(self.client._zones["z2"].volume)
        self.server.send(b"Z231\r")
        self.assertTrue(self.wait(lambda: not self.client._refreshing))
        self.assertEqual(self.client._volumes["z2"]["TV"], 31)

    def test_disconnected_generation_does_not_replay_queued_user_command(self):
        self.server.replies["MV?"] = b""
        baseline = len(self.server.commands)
        query = self.client._query_request("MV?")
        self.assertTrue(self.server.wait(lambda: len(self.server.commands) > baseline))
        command = self.client._enqueue(_Request(command="MUON"))
        self.server.drop()
        self.assertFalse(self.client._wait_request(query))
        self.assertFalse(self.client._wait_request(command))
        self.assertTrue(self.server.wait(lambda: len(self.server.connections) == 2))
        self.assertNotIn("MUON", self.server.commands[baseline:])

    def test_stop_wakes_query_waiter_and_cancels_delayed_work(self):
        self.server.replies["MV?"] = b""
        query = self.client._query_request("MV?")
        delayed = self.client._enqueue(_Request(command="MUON"), delay=10)
        self.client.stop()
        self.assertFalse(self.client._wait_request(query))
        self.assertFalse(self.client._wait_request(delayed))
        self.assertFalse(self.client._writer.is_alive())
        self.assertFalse(self.client._thread.is_alive())
        self.assertNotIn("MUON", self.server.commands)

    def test_queue_overflow_and_expiry_fail_without_sending(self):
        with self.client._condition, self.assertLogs("plexamp_avr.denon", level="WARNING"):
            for _ in range(100):
                self.client._enqueue(_Request(command="MUON", priority=1), delay=10)
            rejected = self.client._enqueue(_Request(command="MUON"))
        self.assertTrue(rejected.done)
        self.assertFalse(rejected.ok)
        for request in self.client._queue:
            request.cancel()
        self.assertTrue(self.wait(lambda: not self.client._queue))
        with self.assertLogs("plexamp_avr.denon", level="WARNING"):
            expired = self.client._enqueue(_Request(
                command="MUON", deadline=time.monotonic() + .03,
            ), delay=10)
            self.assertFalse(self.client._wait_request(expired))
        self.assertNotIn("MUON", self.server.commands)

    def test_runnable_foreground_commands_keep_fifo_order_ahead_of_background(self):
        baseline = len(self.server.commands)
        with self.client._condition:
            background = self.client._enqueue(_Request(command="MSMOVIE", priority=2))
            first = self.client._enqueue(_Request(command="MUON"))
            second = self.client._enqueue(_Request(command="MUOFF"))
        for request in (first, second, background):
            self.assertTrue(self.client._wait_request(request))
        self.assertTrue(self.server.wait(lambda: len(self.server.commands) >= baseline + 3))
        self.assertEqual(self.server.commands[baseline:], ["MUON", "MUOFF", "MSMOVIE"])

    def test_backoff_remains_capped_and_jittered_after_many_failures(self):
        with patch("plexamp_avr.denon.random.uniform", side_effect=lambda low, high: low) as jitter:
            self.assertEqual(_backoff(2, 1000), 24)
        jitter.assert_called_once_with(24, 30)

    def test_foreground_command_preempts_unanswered_poll(self):
        self.server.replies["ZM?"] = b""
        baseline = len(self.server.commands)
        self.tick()
        self.assertTrue(self.server.wait(lambda: "ZM?" in self.server.commands[baseline:]))
        started = time.monotonic()
        self.assertTrue(self.client.send("MUON"))
        self.assertLess(time.monotonic() - started, self.client.timeout / 2)
        self.assertTrue(self.server.wait(lambda: "MUON" in self.server.commands[baseline:]))
        self.assertTrue(self.wait(lambda: not self.client._refreshing))
        self.assertEqual(self.server.commands[baseline:], ["ZM?", "MUON"])

    def test_poll_queries_use_short_single_attempt(self):
        self.server.replies["ZM?"] = b""
        baseline = len(self.server.commands)
        self.client.timeout = 2
        started = time.monotonic()
        with self.assertLogs("plexamp_avr.denon", level="WARNING"):
            self.tick()
            self.assertTrue(self.wait(lambda: not self.client._refreshing, timeout=1.5))
        self.assertLess(time.monotonic() - started, self.client.timeout)
        self.assertEqual(self.server.commands[baseline:].count("ZM?"), 1)

    def test_canceled_zone_bundle_replies_do_not_change_saved_volume_or_restore(self):
        self.server.replies["ZM?"] = b"ZMON\r"
        self.server.replies["Z2?"] = b""
        self.client._zones["z2"].power = "on"
        self.client._zones["z2"].input = "CD"
        self.client._zones["z2"].volume = 20
        self.client._volumes["z2"]["CD"] = 20
        baseline = self.server.commands.count("Z2?")
        self.tick()
        self.assertTrue(self.server.wait(lambda: self.server.commands.count("Z2?") > baseline))
        sequence = self.client._line_seq
        self.server.send(b"Z2ON\r")
        self.assertTrue(self.wait(lambda: self.client._line_seq > sequence))
        command = self.client._enqueue(_Request(command="Z2TV"))
        self.assertTrue(self.client._wait_request(command))
        pending = self.client._restores["z2"]

        sequence = self.client._line_seq
        self.server.send(b"Z231\rZ2TV\r")
        self.assertTrue(self.wait(lambda: self.client._line_seq >= sequence + 2))

        self.assertEqual(self.client._volumes["z2"], {"CD": 20})
        self.assertIs(self.client._restores["z2"], pending)
        self.assertEqual(self.client._zones["z2"].input, "CD")

    def test_canceled_input_query_reply_does_not_cancel_new_restore(self):
        self.server.replies["ZM?"] = b"ZMON\r"
        self.server.replies["SI?"] = b""
        baseline = self.server.commands.count("SI?")
        self.tick()
        self.assertTrue(self.server.wait(lambda: self.server.commands.count("SI?") > baseline))
        command = self.client._enqueue(_Request(command="SITV"))
        self.assertTrue(self.client._wait_request(command))
        pending = self.client._restores["z1"]

        sequence = self.client._line_seq
        self.server.send(b"SIGAME\r")
        self.assertTrue(self.wait(lambda: self.client._line_seq > sequence))

        self.assertIs(self.client._restores["z1"], pending)
        self.assertEqual(pending.target, "TV")

    def test_invalid_queries_cannot_inject_commands(self):
        with self.assertRaises(ValueError):
            self.client.command("ZM\rZMOFF", "?")

    def test_identical_background_queries_coalesce_but_foreground_callers_do_not(self):
        self.server.replies["MV?"] = b""
        baseline = len(self.server.commands)
        with self.client._condition:
            first = self.client._query_request("MV?", priority=1)
            duplicate = self.client._query_request("MV?", priority=1)
        self.assertIs(first, duplicate)
        self.assertTrue(self.server.wait(lambda: len(self.server.commands) > baseline))
        with self.client._condition:
            foreground = self.client._query_request("MV?")
        self.assertIsNot(first, foreground)
        self.server.send(b"MV21\r")
        self.assertTrue(self.client._wait_request(first))
        self.assertTrue(self.server.wait(lambda: len(self.server.commands) >= baseline + 2))
        self.server.send(b"MV22\r")
        self.assertTrue(self.client._wait_request(foreground))
        self.assertEqual(first.replies, {"volume": "MV21"})
        self.assertEqual(foreground.replies, {"volume": "MV22"})

    def test_disabled_polls_still_probe_liveness_but_not_while_busy(self):
        baseline = len(self.server.commands)
        with self.client._condition:
            self.client.keepalive_seconds = .02
            self.client._helpers += 1
        time.sleep(.1)
        self.assertEqual(self.server.commands[baseline:], [])
        self.assertEqual(len(self.server.connections), 1)
        with self.client._condition:
            self.client._helpers -= 1
            self.client._condition.notify_all()
        self.assertTrue(self.server.wait(lambda: len(self.server.commands) > baseline))
        self.assertEqual(set(self.server.commands[baseline:]), {"ZM?"})
        self.assertEqual(len(self.server.connections), 1)

    def test_silent_periodic_polls_do_not_starve_connection_health_checks(self):
        for command in self.server.replies:
            self.server.replies[command] = b""
        with self.client._condition:
            self.client.timeout = .03
            self.client.poll_interval_seconds = .03
            self.client.keepalive_seconds = .03
            self.client._next_poll = time.monotonic()
        with patch("plexamp_avr.denon._backoff", return_value=.005), self.assertLogs(
                "plexamp_avr.denon", level="WARNING"):
            self.assertTrue(self.server.wait(lambda: len(self.server.connections) >= 2))

    def test_health_deadline_disconnects_after_sustained_receive_inactivity(self):
        self.server.replies["ZM?"] = b""
        baseline = self.server.commands.count("ZM?")
        with self.client._condition:
            self.client.keepalive_seconds = .02
            self.client._last_received = time.monotonic() - 1
            self.client._next_poll = float("inf")
            self.client._maintenance(time.monotonic())
        self.assertTrue(self.server.wait(
            lambda: self.server.commands.count("ZM?") > baseline))
        with self.assertLogs("plexamp_avr.denon", level="WARNING"):
            with self.client._condition:
                request = self.client._active
                self.assertIsNotNone(request)
                self.assertEqual(request.attempts, 1)
                request.deadline = time.monotonic() - 1
                self.client._condition.notify_all()
            self.assertTrue(self.server.wait(lambda: len(self.server.connections) >= 2))

    def test_ambiguous_failure_is_not_replayed(self):
        original_socket = self.client._socket
        with patch.object(self.client, "_socket") as sock:
            sock.sendall.side_effect = OSError("ambiguous write")
            with self.assertLogs("plexamp_avr.denon", level="WARNING"):
                self.assertFalse(self.client.send("MUON"))
            self.assertEqual(sock.sendall.call_count, 1)
        # Restore the real socket so stop() also wakes the reader.
        self.client._socket = original_socket
        original_socket.shutdown(socket.SHUT_RDWR)


if __name__ == "__main__":
    unittest.main()
