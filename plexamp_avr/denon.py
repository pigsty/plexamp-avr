from __future__ import annotations

import json
import logging
import math
import os
import random
import re
import socket
import tempfile
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

LOGGER = logging.getLogger(__name__)

ZONES = ("z1", "z2", "z3")
# Denon recommends at least 50ms between commands.
COMMAND_INTERVAL_SECONDS = 0.05
VOLUME_RESTORE_SECONDS = 5.0
# The AVR may ignore volume commands briefly after an input switch.
VOLUME_RESTORE_ATTEMPTS = 3
VOLUME_RESTORE_RETRY_SECONDS = 1.0
INPUT_STATUS_TIMEOUT_SECONDS = 5.0
QUEUE_LIMIT = 100
QUERY_ATTEMPTS = 3
POLL_TIMEOUT_SECONDS = 0.5
BACKOFF_CAP_SECONDS = 30.0
# Number of recent AVR status updates and commands kept for the debug view.
HISTORY_SIZE = 25
# Zone 2/3 events that do not describe power, input, volume or mute.
_IGNORED_ZONE_EVENTS = ("CV", "CS", "HPF", "PS", "SLP", "STBY", "QUICK", "SMART", "HDA", "SS")
_INPUT_PATTERN = re.compile(r"[A-Z0-9][A-Z0-9 ./+\-]{0,31}")
_RESERVED_INPUTS = {"ON", "OFF", "UP", "DOWN", "MUON", "MUOFF"}

Listener = Callable[[dict[str, Any]], None]


@dataclass
class ZoneState:
    power: str | None = None
    input: str | None = None
    volume: float | None = None
    muted: bool | None = None
    sound_mode: str | None = None


@dataclass
class _VolumeRestore:
    target: str | None
    echo: str
    ready: bool = False
    restoring: float | None = None
    attempts: int = 0
    timer: _Request | None = None


@dataclass
class _Request:
    command: str = ""
    priority: int = 0
    generation: int = 0
    due: float = 0.0
    deadline: float = 0.0
    interval: float = 0.0
    attempts: int = 0
    max_attempts: int = 1
    timeout: float = 0.0
    sent_at: float = 0.0
    start_seq: int = 0
    query: bool = False
    bundle: bool = False
    replies: dict[str, str] = field(default_factory=dict)
    response_ready: bool = False
    action: Callable[[], None] | None = None
    callback: Callable[[_Request], None] | None = None
    guard: Callable[[], bool] | None = None
    suppress_power_restore: bool = False
    track: bool = True
    note: str | None = None
    done: bool = False
    ok: bool = False
    cancelled: bool = False
    error: ValueError | None = None

    def cancel(self) -> None:
        self.cancelled = True


def _backoff(base: float, attempt: int) -> float:
    ceiling = min(BACKOFF_CAP_SECONDS, base * 2 ** min(attempt - 1, 10))
    return random.uniform(ceiling * 0.8, ceiling)


def normalize_zone(zone: str) -> str | None:
    value = zone.strip().lower()
    if not value.startswith("z"):
        value = f"z{value}"
    return value if value in ZONES else None


def parse_volume(value: str) -> float | None:
    if not value.isdigit() or len(value) not in (2, 3):
        return None
    volume = float(value[:2])
    if len(value) == 3:
        volume += int(value[2]) / 10
    return volume


def format_volume(volume: float, allow_half: bool = True) -> str:
    if isinstance(volume, bool) or not isinstance(volume, (int, float)) or not 0 <= volume <= 98:
        raise ValueError("volume must be a number between 0 and 98")
    if not allow_half:
        if volume != int(volume):
            raise ValueError("volume must be a whole number for this zone")
        return f"{int(volume):02d}"
    whole, half = divmod(round(volume * 2), 2)
    return f"{whole:02d}5" if half else f"{whole:02d}"


def normalize_input(name: Any) -> str:
    if not isinstance(name, str):
        raise ValueError("input must be a string")
    value = name.strip().upper()
    if not _INPUT_PATTERN.fullmatch(value) or value in _RESERVED_INPUTS or value.isdigit():
        raise ValueError("invalid input name")
    return value


def _on_off(value: Any, field: str) -> str:
    if isinstance(value, bool):
        return "ON" if value else "OFF"
    if isinstance(value, str) and value.strip().lower() in {"on", "off"}:
        return value.strip().upper()
    raise ValueError(f"{field} must be \"on\" or \"off\"")


def describe_update(line: str) -> dict[str, Any] | None:
    """Classify an AVR event that drives webhooks or volume memory.

    Returns ``{"zone", "event", "value"}`` for power, input, volume and mute
    updates, or None for events the service ignores (sound mode, channel
    levels, ...).
    """
    if line == "PWSTANDBY":
        return {"zone": "all", "event": "power", "value": "standby"}
    head, value = line[:2], line[2:]
    if head == "ZM" and value in {"ON", "OFF"}:
        return {"zone": "z1", "event": "power", "value": value.lower()}
    if head == "SI" and value:
        return {"zone": "z1", "event": "input", "value": value}
    if head == "MV":
        volume = parse_volume(value)
        return None if volume is None else {"zone": "z1", "event": "volume", "value": volume}
    if head == "MU" and value in {"ON", "OFF"}:
        return {"zone": "z1", "event": "mute", "value": value.lower()}
    if head in {"Z2", "Z3"} and value:
        zone = head.lower()
        if value in {"ON", "OFF"}:
            return {"zone": zone, "event": "power", "value": value.lower()}
        if value in {"MUON", "MUOFF"}:
            return {"zone": zone, "event": "mute", "value": value[2:].lower()}
        if value.isdigit():
            volume = parse_volume(value)
            return None if volume is None else {"zone": zone, "event": "volume", "value": volume}
        if not value.startswith(_IGNORED_ZONE_EVENTS):
            return {"zone": zone, "event": "input", "value": value}
    return None


def build_zone_command(zone: str, action: str, value: Any) -> str:
    """Build the telnet command for a supported zone control."""
    main = zone == "z1"
    prefix = "" if main else zone.upper()
    if action == "power":
        return f"{'ZM' if main else prefix}{_on_off(value, 'power')}"
    if action == "input":
        return f"{'SI' if main else prefix}{normalize_input(value)}"
    if action == "volume":
        volume_prefix = "MV" if main else prefix
        if isinstance(value, str) and value.strip().lower() in {"up", "down"}:
            return f"{volume_prefix}{value.strip().upper()}"
        return f"{volume_prefix}{format_volume(value, allow_half=main)}"
    if action == "mute":
        if not isinstance(value, bool):
            raise ValueError("muted must be true or false")
        return f"{prefix}MU{'ON' if value else 'OFF'}"
    if action == "sound-mode":
        if not main:
            raise ValueError("sound mode is only available for the main zone")
        commands = {
            "movie": "MSMOVIE",
            "music": "MSMUSIC",
            "game": "MSGAME",
            "pure": "MSPURE DIRECT",
        }
        if not isinstance(value, str) or value not in commands:
            raise ValueError("mode must be movie, music, game or pure")
        return commands[value]
    raise ValueError(f"unknown action {action!r}")


class DenonClient:
    """Keeps a single persistent telnet connection to a Denon AVR.

    A background thread owns the connection, reconnects when it drops and
    tracks the power, input, volume and mute state of zones 1-3 from the
    events the AVR sends.
    """

    def __init__(
        self,
        address: str,
        port: int = 23,
        timeout: float = 2.0,
        reconnect_delay: float = 2.0,
        keepalive_seconds: float = 30.0,
        data_dir: str | Path | None = None,
        max_volume: int = 75,
        poll_interval_seconds: float = 30.0,
    ):
        if isinstance(max_volume, bool) or not isinstance(max_volume, int) or not 0 <= max_volume <= 98:
            raise ValueError("max_volume must be an integer between 0 and 98")
        self.max_volume = max_volume
        if (isinstance(poll_interval_seconds, bool) or not isinstance(poll_interval_seconds, (int, float))
                or not math.isfinite(poll_interval_seconds) or poll_interval_seconds < 0):
            raise ValueError("poll_interval_seconds must be finite and non-negative")
        self.poll_interval_seconds = poll_interval_seconds
        self.address = address
        self.port = port
        self.timeout = timeout
        self.reconnect_delay = reconnect_delay
        self.keepalive_seconds = keepalive_seconds
        self._zones = {zone: ZoneState() for zone in ZONES}
        self._connected = False
        self._socket: socket.socket | None = None
        self._condition = threading.Condition()
        self._send_lock = threading.RLock()
        self._start_lock = threading.Lock()
        self._writer_lock = threading.Lock()
        self._writer: threading.Thread | None = None
        self._queue: list[_Request] = []
        self._active: _Request | None = None
        self._abandoned_queries: list[_Request] = []
        self._executing: _Request | None = None
        self._generation = 0
        self._last_received = time.monotonic()
        self._received_valid = False
        self._next_poll = float("inf")
        self._refreshing = False
        self._sync_pending = False
        self._health_pending = False
        self._foreground_epoch = 0
        self._helpers = 0
        self._update_history: deque[dict[str, Any]] = deque(maxlen=HISTORY_SIZE)
        self._command_history: deque[dict[str, Any]] = deque(maxlen=HISTORY_SIZE)
        self._line_seq = 0
        self._last_send = 0.0
        self._listeners: list[Listener] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._volume_path = Path(data_dir) / "volumes.json" if data_dir is not None else None
        self._volumes: dict[str, dict[str, float]] = {zone: {} for zone in ZONES}
        self._restores: dict[str, _VolumeRestore] = {}
        self._unconfirmed_inputs: dict[str, str] = {}
        self._input_status_timers: dict[str, _Request] = {}
        # Input each zone was on when it powered off; only used to pick the
        # volume to restore at the next power-on, never published.
        self._power_off_inputs: dict[str, str] = {}
        self._superseded_inputs: dict[str, set[str]] = {}
        self._load_volumes()
        LOGGER.info("Denon client initialized with address: %s:%d (MAX_VOLUME=%s)",
                    self.address, self.port, self.max_volume)

    # Connection lifecycle -------------------------------------------------

    def start(self) -> None:
        with self._start_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._ensure_writer()
            self._thread = threading.Thread(target=self._run, name="denon-telnet", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._condition:
            self._cancel_restores()
            self._cancel_input_status_queries()
            self._invalidate_requests()
            sock = self._socket
            self._condition.notify_all()
        if sock is not None:
            self._shutdown(sock)
        if self._thread is not None:
            self._thread.join(timeout=5)
        if self._writer is not None:
            self._writer.join(timeout=5)

    @property
    def connected(self) -> bool:
        return self._connected

    def wait_connected(self, timeout: float) -> bool:
        self.start()
        with self._condition:
            self._condition.wait_for(lambda: self._connected or self._stop.is_set(), timeout)
            return self._connected and not self._stop.is_set()

    def _run(self) -> None:
        failures = 0
        while not self._stop.is_set():
            try:
                sock = socket.create_connection((self.address, self.port), self.timeout)
            except OSError as err:
                LOGGER.warning("Denon Telnet connection to %s:%d failed: %s", self.address, self.port, err)
                failures += 1
                self._stop.wait(_backoff(self.reconnect_delay, failures))
                continue
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            sock.settimeout(min(1.0, self.keepalive_seconds))
            with self._condition:
                if self._stop.is_set():
                    sock.close()
                    return
                self._socket = sock
                self._connected = True
                self._generation += 1
                self._last_received = time.monotonic()
                self._received_valid = False
                self._sync_pending = True
                self._next_poll = self._last_received + self.poll_interval_seconds if self.poll_interval_seconds else float("inf")
                self._begin_refresh(startup=True)
                self._condition.notify_all()
            LOGGER.info("Connected to Denon AVR at %s:%d", self.address, self.port)
            self._notify()
            try:
                self._read_loop(sock)
            except OSError as err:
                if not self._stop.is_set():
                    LOGGER.warning("Denon Telnet connection lost: %s", err)
            finally:
                with self._condition:
                    self._cancel_restores()
                    self._cancel_input_status_queries()
                    self._invalidate_requests()
                    self._unconfirmed_inputs.clear()
                    self._socket = None
                    self._connected = False
                    self._zones = {zone: ZoneState() for zone in ZONES}
                    self._power_off_inputs.clear()
                    self._condition.notify_all()
                sock.close()
                self._notify()
            failures = 1 if self._received_valid else failures + 1
            self._stop.wait(_backoff(self.reconnect_delay, failures))

    def _read_loop(self, sock: socket.socket) -> None:
        buffer = ""
        while not self._stop.is_set():
            try:
                chunk = sock.recv(4096)
            except socket.timeout:
                continue
            if not chunk:
                raise ConnectionError("connection closed by AVR")
            buffer += chunk.decode("ascii", errors="replace")
            *lines, buffer = buffer.split("\r")
            for line in lines:
                line = line.strip()
                if line:
                    self._handle_line(line, sock)
            if len(buffer) > 4096:
                buffer = ""

    @staticmethod
    def _shutdown(sock: socket.socket) -> None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    # One writer schedules all work; the reader never waits for a reply.

    def _ensure_writer(self) -> None:
        with self._writer_lock:
            if self._writer is None or not self._writer.is_alive():
                self._writer = threading.Thread(target=self._writer_loop, name="denon-writer", daemon=True)
                self._writer.start()

    def _complete(self, request: _Request, ok: bool) -> None:
        if request.done:
            return
        request.ok, request.done = ok, True
        self._condition.notify_all()
        if request.callback is not None:
            request.callback(request)

    def _invalidate_requests(self) -> None:
        self._generation += 1
        self._abandoned_queries.clear()
        requests, self._queue = self._queue, []
        if self._active is not None:
            requests.append(self._active)
            self._active = None
        if self._executing is not None:
            requests.append(self._executing)
        self._refreshing = False
        self._health_pending = False
        for request in requests:
            request.cancel()
            self._complete(request, False)

    def _enqueue(self, request: _Request, delay: float = 0.0) -> _Request:
        with self._condition:
            now = time.monotonic()
            request.generation = self._generation
            request.interval = delay
            request.due = now + delay
            if not request.deadline:
                budget = (request.timeout or self.timeout) * request.max_attempts + sum(
                    min(BACKOFF_CAP_SECONDS, 0.25 * 2 ** attempt)
                    for attempt in range(request.max_attempts - 1)
                )
                request.deadline = request.due + budget
            if self._stop.is_set() or len(self._queue) >= QUEUE_LIMIT:
                LOGGER.warning("AVR request %r rejected: stopped or queue full", request.command)
                self._record_command(request.command, False, "stopped or queue full")
                self._complete(request, False)
                return request
            if request.priority == 0:
                self._foreground_epoch += 1
                active = self._active
                if active is not None and active.priority >= 2:
                    # Preserve the reply boundary after freeing the writer for user commands.
                    if not active.response_ready:
                        self._abandoned_queries.append(active)
                    self._active = None
                    active.cancel()
                    self._complete(active, False)
            self._queue.append(request)
            self._condition.notify_all()
        self._ensure_writer()
        return request

    def _wait_request(self, request: _Request) -> bool:
        with self._condition:
            remaining = max(0.0, request.deadline - time.monotonic())
            if not self._condition.wait_for(lambda: request.done or self._stop.is_set(), remaining):
                request.cancel()
                LOGGER.warning("AVR request %r exceeded its deadline", request.command)
                self._record_command(request.command, False, "deadline exceeded")
                self._complete(request, False)
            if request.error is not None:
                raise request.error
            return request.ok

    def _busy(self) -> bool:
        return bool(self._helpers or
                    any(not request.done and not request.cancelled and request.priority < 2
                        for request in (*self._queue, self._active, self._executing) if request is not None))

    def _valid(self, request: _Request, *, check_guard: bool = True) -> bool:
        return (not request.cancelled and not self._stop.is_set()
                and request.generation == self._generation
                and (not check_guard or request.guard is None or request.guard()))

    def _query_request(self, command: str, *, priority: int = 0, bundle: bool = False,
                       callback: Callable[[_Request], None] | None = None,
                       guard: Callable[[], bool] | None = None, attempts: int = QUERY_ATTEMPTS,
                       timeout: float = 0.0) -> _Request:
        if "\r" in command or "\n" in command:
            raise ValueError("command must not contain line breaks")
        command.encode("ascii")
        with self._condition:
            if priority > 0:
                for existing in (*self._queue, self._active, self._executing):
                    if (existing is not None and existing.query and not existing.done
                            and self._valid(existing) and existing.command == command
                            and existing.bundle == bundle and existing.priority == priority
                            and existing.callback is callback and existing.guard is guard):
                        return existing
            return self._enqueue(_Request(
                command=command, query=True, bundle=bundle, priority=priority,
                max_attempts=attempts, timeout=timeout, callback=callback, guard=guard,
            ))

    def _begin_refresh(self, startup: bool = False) -> None:
        if self._refreshing:
            return
        self._refreshing = True
        generation, epoch = self._generation, self._foreground_epoch
        input_confirmed = False
        commands = deque(("ZM?", "Z2?", "Z3?"))
        if startup:
            commands.extend(("MU?", "MS?", "Z2MU?", "Z3MU?"))

        def valid() -> bool:
            return (generation == self._generation and epoch == self._foreground_epoch
                    and not self._stop.is_set() and not self._busy())

        def advance(previous: _Request | None = None) -> None:
            nonlocal input_confirmed
            if not valid():
                self._refreshing = False
                return
            if (previous is not None and previous.ok and previous.command == "ZM?"
                    and self._zones["z1"].power == "on"):
                commands.extend(("SI?", "MV?"))
            if previous is not None and previous.command == "SI?":
                reply = previous.replies.get("input")
                input_confirmed = previous.ok and reply == f"SI{self._zones['z1'].input}"
            while commands:
                command = commands.popleft()
                if command in {"SI?", "MV?"} and self._zones["z1"].power != "on":
                    continue
                if command == "MV?" and not input_confirmed:
                    continue
                self._query_request(
                    command, priority=2, bundle=command in {"Z2?", "Z3?"},
                    callback=advance, guard=valid,
                    attempts=1, timeout=min(self.timeout, POLL_TIMEOUT_SECONDS),
                )
                return
            self._refreshing = False
            if startup:
                self._sync_pending = False

        advance()

    def _maintenance(self, now: float) -> None:
        if not self._connected or self._stop.is_set():
            return
        if self._sync_pending and not self._refreshing and not self._busy():
            self._begin_refresh(startup=True)
        if now >= self._next_poll:
            self._next_poll = now + self.poll_interval_seconds if self.poll_interval_seconds else float("inf")
            if not self._busy():
                self._begin_refresh()
        if (now - self._last_received >= self.keepalive_seconds
                and not self._busy() and not self._health_pending):
            self._health_pending = True
            def health_complete(request: _Request) -> None:
                self._health_pending = False
                if (not request.ok and not request.cancelled and self._socket is not None and not self._stop.is_set()
                        and request.generation == self._generation
                        and time.monotonic() - self._last_received >= self.keepalive_seconds):
                    LOGGER.warning("AVR stopped responding to health queries")
                    sock = self._socket
                    self._socket = None
                    self._connected = False
                    self._invalidate_requests()
                    self._shutdown(sock)
            self._query_request("ZM?", priority=2, callback=health_complete,
                                guard=lambda: not self._busy())

    def _writer_loop(self) -> None:
        while not self._stop.is_set():
            with self._condition:
                now = time.monotonic()
                active = self._active
                if active is not None:
                    if not self._valid(active, check_guard=False) or now >= active.deadline:
                        self._active = None
                        if self._valid(active, check_guard=False) and not active.response_ready:
                            LOGGER.warning("AVR query %r failed after %d attempts: no reply",
                                           active.command, active.attempts)
                            self._record_command(active.command, False, "no reply")
                        self._complete(active, False)
                    elif active.response_ready:
                        self._active = None
                        self._complete(active, True)
                    elif now >= active.sent_at + (active.timeout or self.timeout):
                        self._active = None
                        if active.attempts < active.max_attempts and len(self._queue) < QUEUE_LIMIT:
                            active.due = now + _backoff(0.25, active.attempts)
                            self._queue.append(active)
                            self._condition.notify_all()
                        else:
                            reason = "queue full" if len(self._queue) >= QUEUE_LIMIT else "no reply"
                            LOGGER.warning("AVR query %r failed after %d attempts: %s",
                                           active.command, active.attempts, reason)
                            self._record_command(active.command, False, reason)
                            self._complete(active, False)
                for request in list(self._queue):
                    if not self._valid(request) or now >= request.deadline:
                        self._queue.remove(request)
                        if now >= request.deadline and not request.cancelled:
                            LOGGER.warning("AVR request %r expired in queue", request.command)
                            self._record_command(request.command, False, "expired in queue")
                        self._complete(request, False)
                self._maintenance(now)
                eligible = [request for request in self._queue if request.due <= now]
                if self._active is not None or not eligible:
                    self._condition.wait(0.02)
                    continue
                request = min(eligible, key=lambda item: item.priority)
                self._queue.remove(request)
                self._executing = request
            try:
                if request.action is not None:
                    request.action()
                    with self._condition:
                        self._complete(request, True)
                else:
                    self._write(request)
            except ValueError as err:
                LOGGER.warning("AVR request %r failed validation: %s", request.command, err)
                with self._condition:
                    request.error = err
                    self._complete(request, False)
            finally:
                with self._condition:
                    self._executing = None
                    self._condition.notify_all()

    def _write(self, request: _Request) -> None:
        with self._send_lock:
            wait = self._last_send + COMMAND_INTERVAL_SECONDS - time.monotonic()
            if wait > 0:
                self._stop.wait(wait)
            with self._condition:
                sock = self._socket
                if sock is None or not self._valid(request):
                    self._complete(request, False)
                    return
                command = self.limit_volume_command(request.command)
                request.command = command
                request.start_seq = self._line_seq
                request.sent_at = time.monotonic()
                request.attempts += 1
                request.replies.clear()
                request.response_ready = False
                if request.query:
                    self._active = request
                if request.track:
                    self._track_command(command, request.suppress_power_restore)
            update = describe_update(command)
            if update is not None and update["event"] == "volume":
                LOGGER.debug("Sending command to Denon AVR: %r (volume=%s, MAX_VOLUME=%s)",
                             command, update["value"], self.max_volume)
            else:
                LOGGER.debug("Sending command to Denon AVR: %r", command)
            try:
                sock.sendall((command + "\r").encode("ascii"))
            except OSError as err:
                LOGGER.warning("Denon Telnet command %r failed: %s", command, err)
                self._record_command(command, False, str(err))
                with self._condition:
                    if self._socket is sock and request.generation == self._generation:
                        self._cancel_restores("command send failed")
                        self._socket = None
                        self._connected = False
                        self._invalidate_requests()
                    self._complete(request, False)
                self._shutdown(sock)
            else:
                self._record_command(command, True, request.note)
                if not request.query:
                    with self._condition:
                        self._complete(request, True)
            finally:
                self._last_send = time.monotonic()

    # State tracking ------------------------------------------------------

    def add_listener(self, listener: Listener) -> None:
        self._listeners.append(listener)

    def remove_listener(self, listener: Listener) -> None:
        if listener in self._listeners:
            self._listeners.remove(listener)

    def snapshot(self) -> dict[str, Any]:
        with self._condition:
            return {
                "connected": self._connected,
                "zones": {zone: asdict(state) for zone, state in self._zones.items()},
                "saved_volumes": {zone: dict(volumes) for zone, volumes in self._volumes.items()},
            }

    def history(self) -> dict[str, list[dict[str, Any]]]:
        """Recent relevant status updates and sent commands, newest first."""
        with self._condition:
            return {
                "updates": [dict(entry) for entry in reversed(self._update_history)],
                "commands": [dict(entry) for entry in reversed(self._command_history)],
            }

    def _record_command(self, command: str, ok: bool, note: str | None = None) -> None:
        entry: dict[str, Any] = {"time": time.time(), "command": command, "ok": ok}
        if note:
            entry["note"] = note
        with self._condition:
            self._command_history.append(entry)

    def _notify(self) -> None:
        snapshot = self.snapshot()
        for listener in list(self._listeners):
            try:
                listener(snapshot)
            except Exception:  # pragma: no cover - defensive
                LOGGER.exception("Denon state listener failed")

    def _handle_line(self, line: str, source: socket.socket | None = None) -> None:
        LOGGER.debug("Received reply from Denon AVR: %r", line)
        with self._condition:
            if source is not None and self._socket is not source:
                return
            self._line_seq += 1
            update = describe_update(line)
            self._last_received = time.monotonic()
            if update is not None or line.startswith("MS"):
                self._received_valid = True
            if update is not None:
                self._update_history.append({"time": time.time(), "line": line, **update})
            staged = False
            changed = False
            for abandoned in self._abandoned_queries:
                if (self._line_seq > abandoned.start_seq
                        and self._matches(abandoned, line)):
                    key = update["event"] if update is not None else "reply"
                    abandoned.replies[key] = line
                    power_line = abandoned.replies.get("power", "")
                    if (not abandoned.bundle or power_line.endswith("OFF")
                            or (power_line.endswith("ON")
                                and "input" in abandoned.replies
                                and "volume" in abandoned.replies)):
                        self._abandoned_queries.remove(abandoned)
                    staged = True
                    break
            active = self._active
            if (not staged and active is not None and not (active.bundle and active.response_ready)
                    and self._line_seq > active.start_seq and self._matches(active, line)):
                key = update["event"] if update is not None else "reply"
                active.replies[key] = line
                if active.bundle:
                    staged = True
                    power_line = active.replies.get("power", "")
                    if power_line.endswith("OFF"):
                        active.response_ready = True
                        changed = self._accept_line(power_line)
                    elif power_line.endswith("ON"):
                        changed = self._accept_line(power_line)
                        if "input" in active.replies:
                            changed = self._accept_line(active.replies["input"]) or changed
                            if "volume" in active.replies:
                                changed = self._accept_line(active.replies["volume"]) or changed
                                active.response_ready = True
                else:
                    active.response_ready = True
            if not staged:
                changed = self._accept_line(line) or changed
            self._condition.notify_all()
        if changed:
            self._notify()

    @staticmethod
    def _matches(request: _Request, line: str) -> bool:
        update = describe_update(line)
        command = request.command
        if command == "MS?":
            return line.startswith("MS") and len(line) > 2
        if command == "PW?":
            return line in {"PWON", "PWSTANDBY"}
        known = {"ZM?", "SI?", "MV?", "MU?", "Z2?", "Z3?", "Z2MU?", "Z3MU?"}
        if command not in known:
            return line.startswith(command[:-1]) and len(line) >= len(command)
        if update is None:
            return False
        if command in {"Z2?", "Z3?"}:
            return (update["zone"] == command[:2].lower()
                    and update["event"] in ({"power", "input", "volume"} if request.bundle else {"power"}))
        expected = {
            "ZM?": ("z1", "power"), "SI?": ("z1", "input"),
            "MV?": ("z1", "volume"), "MU?": ("z1", "mute"),
            "Z2MU?": ("z2", "mute"), "Z3MU?": ("z3", "mute"),
        }.get(command)
        return expected == (update["zone"], update["event"])

    def _accept_line(self, line: str) -> bool:
        update = describe_update(line)
        if (update is not None and update["zone"] in ZONES
                and update["event"] in {"input", "volume"}
                and self._zones[update["zone"]].power == "off"):
            return False
        head, value = line[:2], line[2:]
        zone = "z1" if head == "SI" else head.lower()
        pending = self._restores.get(zone)
        superseded = (pending is not None and value != pending.target
                      and value in self._superseded_inputs.get(zone, set()))
        if superseded:
            self._superseded_inputs[zone].discard(value)
            return False
        changed = self._apply(line)
        self._volume_event(line)
        return changed

    # Volume memory --------------------------------------------------------

    def _load_volumes(self) -> None:
        if self._volume_path is None:
            return
        try:
            data = json.loads(self._volume_path.read_text())
            if not isinstance(data, dict):
                return
            for zone in ZONES:
                entries = data.get(zone, {})
                if not isinstance(entries, dict):
                    continue
                for name, volume in entries.items():
                    try:
                        name = normalize_input(name)
                        format_volume(volume, allow_half=zone == "z1")
                    except (ValueError, TypeError):
                        continue
                    self._volumes[zone][name] = volume
            LOGGER.info("Loaded %d saved volume level(s) from %s",
                        sum(len(volumes) for volumes in self._volumes.values()), self._volume_path)
            LOGGER.debug("Saved volume levels: %s", self._volumes)
        except FileNotFoundError:
            LOGGER.debug("No saved volume levels at %s yet", self._volume_path)
        except (OSError, ValueError):
            LOGGER.warning("Could not load remembered AVR volumes from %s", self._volume_path)

    def _remember_volume(self, zone: str, volume: float) -> None:
        name = self._zones[zone].input
        if name is None or zone in self._unconfirmed_inputs:
            return
        try:
            name = normalize_input(name)
            format_volume(volume, allow_half=zone == "z1")
        except ValueError:
            return
        if self._volumes[zone].get(name) == volume:
            return
        LOGGER.debug("Saving volume %s for %s input %s (was %s)",
                     volume, zone.upper(), name, self._volumes[zone].get(name))
        self._volumes[zone][name] = volume
        if self._volume_path is None:
            return
        staging = None
        try:
            self._volume_path.parent.mkdir(parents=True, exist_ok=True)
            descriptor, name = tempfile.mkstemp(prefix=".volumes-", suffix=".json", dir=self._volume_path.parent)
            staging = Path(name)
            with os.fdopen(descriptor, "w") as stream:
                json.dump(self._volumes, stream, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(staging, self._volume_path)
        except OSError:
            LOGGER.warning("Could not persist remembered AVR volumes to %s", self._volume_path)
            try:
                if staging is not None:
                    staging.unlink(missing_ok=True)
            except OSError:
                pass

    def _cancel_restore(self, zone: str, reason: str | None = None) -> None:
        self._superseded_inputs.pop(zone, None)
        pending = self._restores.pop(zone, None)
        if pending is not None and pending.timer is not None:
            pending.timer.cancel()
        if pending is not None and reason is not None:
            LOGGER.debug("Volume restore for %s input %s ended: %s", zone.upper(), pending.target, reason)

    def _cancel_restores(self, reason: str | None = None) -> None:
        for zone in list(self._restores):
            self._cancel_restore(zone, reason)

    def _cancel_input_status_query(self, zone: str) -> None:
        timer = self._input_status_timers.pop(zone, None)
        if timer is not None:
            timer.cancel()

    def _cancel_input_status_queries(self) -> None:
        for zone in list(self._input_status_timers):
            self._cancel_input_status_query(zone)

    def _schedule_input_status_query(self, zone: str) -> None:
        self._cancel_input_status_query(zone)

        def finished(request: _Request) -> None:
            if not request.ok and self._input_status_timers.get(zone) is request:
                self._input_status_timers.pop(zone)

        timer = _Request(
            priority=1, action=lambda: self._query_input_status(zone, timer),
            callback=finished,
        )
        self._input_status_timers[zone] = timer
        self._enqueue(timer, INPUT_STATUS_TIMEOUT_SECONDS)

    def _query_input_status(self, zone: str, timer: _Request) -> None:
        with self._condition:
            if self._input_status_timers.get(zone) is not timer or self._stop.is_set():
                return
            self._input_status_timers.pop(zone)
        query = "SI?" if zone == "z1" else f"{zone.upper()}?"
        LOGGER.info("No input status received from AVR for %s within %ss; querying once",
                    zone.upper(), INPUT_STATUS_TIMEOUT_SECONDS)
        self._query_request(query, priority=1,
                            guard=lambda: self._zones[zone].power != "off")

    def _schedule_restore(self, zone: str, pending: _VolumeRestore, delay: float) -> None:
        if pending.timer is not None:
            pending.timer.cancel()

        def finished(request: _Request) -> None:
            if (not request.ok and pending.timer is request
                    and self._restores.get(zone) is pending):
                self._cancel_restore(zone, "scheduled restore could not run")

        pending.timer = _Request(
            priority=1, action=lambda: self._restore_volume(zone, pending),
            guard=lambda: self._restores.get(zone) is pending,
            callback=finished,
        )
        self._enqueue(pending.timer, delay)

    def _track_command(self, command: str, suppress_power_restore: bool) -> None:
        if command == "PWSTANDBY":
            self._cancel_restores("standby command sent")
            self._cancel_input_status_queries()
            self._unconfirmed_inputs.clear()
            return
        head, value = command[:2], command[2:]
        zone = "z1" if head in {"SI", "ZM", "MV"} else head.lower()
        if zone not in ZONES or "?" in value:
            return
        if value == "OFF" and head in {"ZM", "Z2", "Z3"}:
            self._cancel_restore(zone, "power off command sent")
            self._cancel_input_status_query(zone)
            self._unconfirmed_inputs.pop(zone, None)
            return
        if head == "MV" or (head in {"Z2", "Z3"} and
                            (value.isdigit() or value in {"UP", "DOWN"})):
            self._cancel_restore(zone, f"manual volume command {command!r} sent")
            return
        power_on = value == "ON" and head in {"ZM", "Z2", "Z3"}
        if power_on and suppress_power_restore:
            self._cancel_restore(zone, "power-on helper will select the input")
            self._schedule_input_status_query(zone)
            LOGGER.debug("Power-on helper started for %s; waiting for its input selection before restoring volume",
                         zone.upper())
            # Guard power-on transition observations until the helper selects
            # its destination, without scheduling an outgoing-input restore.
            self._restores[zone] = _VolumeRestore(None, "")
            return
        if not power_on and head not in {"SI", "Z2", "Z3"}:
            return
        try:
            target = (self._unconfirmed_inputs.get(
                          zone, self._zones[zone].input or self._power_off_inputs.get(zone))
                      if power_on else normalize_input(value))
        except ValueError:
            return
        if not power_on and head in {"Z2", "Z3"} and (
                value.startswith(_IGNORED_ZONE_EVENTS) or value.startswith("MU")):
            return
        self._schedule_input_status_query(zone)
        superseded = set(self._superseded_inputs.get(zone, set()))
        unconfirmed = self._unconfirmed_inputs.get(zone)
        if unconfirmed is not None:
            superseded.add(unconfirmed)
        self._cancel_restore(zone, f"superseded by {command!r}")
        superseded.discard(target)
        if superseded:
            self._superseded_inputs[zone] = superseded
        if not power_on:
            self._unconfirmed_inputs[zone] = target
        pending = _VolumeRestore(target, command)
        self._restores[zone] = pending
        if target is None:
            LOGGER.info("Volume restore pending for %s after %r; input not known yet", zone.upper(), command)
        else:
            LOGGER.info("Volume restore pending for %s input %s after %r (saved volume: %s)",
                        zone.upper(), target, command, self._volumes[zone].get(target, "none"))
        LOGGER.debug("Waiting up to %ss for AVR echo %r before restoring %s volume",
                     VOLUME_RESTORE_SECONDS, command, zone.upper())
        self._schedule_restore(zone, pending, VOLUME_RESTORE_SECONDS)

    def _volume_event(self, line: str) -> None:
        if line == "PWSTANDBY":
            self._cancel_restores("AVR reported standby")
            self._cancel_input_status_queries()
            self._unconfirmed_inputs.clear()
            return
        head, value = line[:2], line[2:]
        zone = "z1" if head in {"SI", "ZM", "MV"} else head.lower()
        if zone not in ZONES:
            return
        if value == "OFF" and head in {"ZM", "Z2", "Z3"}:
            self._cancel_restore(zone, "AVR reported zone power off")
            self._cancel_input_status_query(zone)
            self._unconfirmed_inputs.pop(zone, None)
            return
        is_input = head == "SI" or (head in {"Z2", "Z3"} and value
                    and not value.isdigit() and value not in _RESERVED_INPUTS
                    and not value.startswith(_IGNORED_ZONE_EVENTS))
        if is_input:
            self._cancel_input_status_query(zone)
            self._unconfirmed_inputs.pop(zone, None)
        pending = self._restores.get(zone)
        if pending is not None and is_input and pending.target is not None and value != pending.target:
            LOGGER.info("Cancelled volume restore for %s: AVR switched to %s instead of %s",
                        zone.upper(), value, pending.target)
            self._cancel_restore(zone, f"AVR reported different input {value!r}")
            self._unconfirmed_inputs.pop(zone, None)
            pending = None
        if pending is not None:
            if pending.target is None and is_input:
                pending.target = self._zones[zone].input
                LOGGER.debug("Volume restore for %s now targets reported input %s", zone.upper(), pending.target)
            if line == pending.echo:
                LOGGER.debug("AVR echoed %r; %s volume restore is ready", line, zone.upper())
                pending.ready = True
            if pending.restoring is None and pending.ready and pending.target is not None:
                self._schedule_restore(zone, pending, 0)
        volume = parse_volume(value) if head == "MV" or (head in {"Z2", "Z3"} and value.isdigit()) else None
        if volume is None:
            return
        if pending is not None:
            if (pending.ready and pending.target is not None
                    and pending.target not in self._volumes[zone]
                    and self._zones[zone].input == pending.target
                    and zone not in self._unconfirmed_inputs):
                LOGGER.info("No saved volume for %s input %s; remembering current volume %s",
                            zone.upper(), pending.target, volume)
                self._cancel_restore(zone, "first use of input")
                self._remember_volume(zone, volume)
                return
            if pending.restoring != volume:
                LOGGER.debug("Ignoring %s volume %s while restore to %s is pending",
                             zone.upper(), volume, pending.restoring)
                return
            LOGGER.info("AVR confirmed restored volume %s for %s input %s", volume, zone.upper(), pending.target)
            self._cancel_restore(zone, "restore confirmed")
            if self._zones[zone].input != pending.target:
                return
        self._remember_volume(zone, volume)

    def _restore_volume(self, zone: str, pending: _VolumeRestore) -> None:
        if threading.current_thread() is not self._writer:
            request = self._enqueue(_Request(
                priority=1, action=lambda: self._restore_volume(zone, pending),
                guard=lambda: self._restores.get(zone) is pending,
            ))
            self._wait_request(request)
            return
        # Use the normal command lock so cancellation and restoration cannot
        # race a newer input/manual-volume command onto the wire.
        with self._send_lock:
            with self._condition:
                if self._restores.get(zone) is not pending or self._stop.is_set():
                    LOGGER.debug("Skipping outdated volume restore for %s input %s", zone.upper(), pending.target)
                    return
                pending.ready = True
                if pending.restoring is not None:
                    if pending.attempts >= VOLUME_RESTORE_ATTEMPTS:
                        LOGGER.info("AVR did not confirm restored volume %s for %s input %s after %d attempts",
                                    pending.restoring, zone.upper(), pending.target, pending.attempts)
                        self._cancel_restore(zone, "confirmation timed out")
                        return
                    state = self._zones[zone]
                    if state.power == "off" or (state.input is not None and state.input != pending.target):
                        self._cancel_restore(zone, "zone changed before retry")
                        return
                    LOGGER.info("AVR did not confirm restored volume %s for %s input %s; retrying (%d/%d)",
                                pending.restoring, zone.upper(), pending.target,
                                pending.attempts + 1, VOLUME_RESTORE_ATTEMPTS)
                if pending.target is None:
                    LOGGER.debug("Volume restore for %s waiting for the AVR to report its input", zone.upper())
                    return
                saved = self._volumes[zone].get(pending.target)
                if saved is None:
                    LOGGER.info("No saved volume for %s input %s; leaving volume unchanged",
                                zone.upper(), pending.target)
                    self._cancel_restore(zone, "no saved volume")
                    return
                volume = min(saved, self.max_volume)
                if volume != saved:
                    LOGGER.info("Saved volume %s for %s input %s exceeds MAX_VOLUME; restoring %s",
                                saved, zone.upper(), pending.target, volume)
                if self._socket is None:
                    LOGGER.info("Cannot restore %s volume for input %s: AVR not connected",
                                zone.upper(), pending.target)
                    self._cancel_restore(zone, "not connected")
                    return
                pending.restoring = volume
                command = build_zone_command(zone, "volume", volume)
                LOGGER.info("Restoring saved volume %s for %s input %s", volume, zone.upper(), pending.target)
                LOGGER.debug("Sending volume restore command to Denon AVR: %r", command)
                request = _Request(
                    command=command, priority=1, generation=self._generation,
                    track=False, note="volume restore",
                    guard=lambda: self._restores.get(zone) is pending,
                )
            self._write(request)
            with self._condition:
                if not request.ok:
                    self._cancel_restore(zone, "send failed")
                else:
                    pending.attempts += 1
                    if self._restores.get(zone) is pending:
                        self._schedule_restore(
                            zone, pending, _backoff(VOLUME_RESTORE_RETRY_SECONDS, pending.attempts)
                        )

    def _set(self, zone: str, field: str, value: Any) -> bool:
        state = self._zones[zone]
        if getattr(state, field) == value:
            return False
        setattr(state, field, value)
        return True

    def _set_input(self, zone: str, value: str) -> bool:
        self._power_off_inputs.pop(zone, None)
        return self._set(zone, "input", value)

    def _power_off(self, zone: str) -> bool:
        # Forget the input so the AVR's report at the next power-on is treated
        # as newly learned state rather than a change from a stale input.
        previous = self._zones[zone].input
        if previous is not None:
            self._power_off_inputs[zone] = previous
        powered = self._set(zone, "power", "off")
        cleared = self._set(zone, "input", None)
        return powered or cleared

    def _apply(self, line: str) -> bool:
        if line == "PWSTANDBY":
            return any([self._power_off(zone) for zone in ZONES])
        head, value = line[:2], line[2:]
        if head == "ZM" and value == "OFF":
            return self._power_off("z1")
        if head == "ZM" and value == "ON":
            return self._set("z1", "power", "on")
        if head == "SI" and value:
            return self._set_input("z1", value)
        if head == "MV":
            volume = parse_volume(value)
            return volume is not None and self._set("z1", "volume", volume)
        if head == "MU" and value in {"ON", "OFF"}:
            return self._set("z1", "muted", value == "ON")
        if head == "MS" and value:
            return self._set("z1", "sound_mode", value.upper())
        if head in {"Z2", "Z3"} and value:
            zone = head.lower()
            if value == "OFF":
                return self._power_off(zone)
            if value == "ON":
                return self._set(zone, "power", "on")
            if value in {"MUON", "MUOFF"}:
                return self._set(zone, "muted", value == "MUON")
            if value.isdigit():
                volume = parse_volume(value)
                return volume is not None and self._set(zone, "volume", volume)
            if not value.startswith(_IGNORED_ZONE_EVENTS):
                return self._set_input(zone, value)
        return False

    # Commands -------------------------------------------------------------

    def send(self, command: str) -> bool:
        return self._send(command)

    def limit_volume_command(self, command: str) -> str:
        prefix, value = command[:2], command[2:]
        if prefix not in {"MV", "Z2", "Z3"}:
            return command
        volume = parse_volume(value)
        zone = "z1" if prefix == "MV" else prefix.lower()
        if value in {"UP", "DOWN"}:
            with self._condition:
                current = self._zones[zone].volume
            if current is None:
                if value == "DOWN":
                    return command
                raise ValueError("cannot increase volume until the AVR reports its current volume")
            step = 0.5 if zone == "z1" else 1
            volume = max(0, current + (step if value == "UP" else -step))
        elif volume is None:
            return command
        return build_zone_command(zone, "volume", min(volume, self.max_volume))

    def _send(self, command: str, suppress_power_restore: bool = False) -> bool:
        """Send a raw command over the persistent connection."""
        if "\r" in command or "\n" in command:
            raise ValueError("command must not contain line breaks")
        self.limit_volume_command(command)
        (command + "\r").encode("ascii")
        if not self.wait_connected(self.timeout):
            LOGGER.warning("Denon Telnet command %r failed: not connected", command)
            self._record_command(command, False, "not connected")
            return False
        request = self._enqueue(_Request(command=command, suppress_power_restore=suppress_power_restore))
        return self._wait_request(request)

    def command(self, cmd: str, arg: str = "") -> list[str]:
        """Send a command; for queries (arg "?") wait for the matching reply."""
        if arg != "?":
            self.send(f"{cmd}{arg}")
            return []
        if not self.wait_connected(self.timeout):
            LOGGER.warning("Denon query %r failed: not connected", f"{cmd}{arg}")
            return []
        request = self._query_request(f"{cmd}{arg}")
        return list(request.replies.values()) if self._wait_request(request) else []

    def power_state(self) -> str:
        for reply in self.command("ZM", "?"):
            return reply[2:].upper()
        return "UNKNOWN"

    def input_name(self) -> str | None:
        for reply in self.command("SI", "?"):
            return reply[2:]
        return None

    def is_on(self) -> bool:
        return self.power_state() == "ON"

    def power_on(self) -> None:
        self.command("ZM", "ON")

    def standby(self) -> None:
        self.command("ZM", "OFF")

    def set_input(self, input_name: str) -> None:
        self.command("SI", input_name)

    def set_volume(self, volume: float) -> None:
        if volume > 98 or volume < 0:
            raise ValueError("volume must be between 0 and 98")
        self.command("MV", format_volume(volume))

    def power_on_and_configure(self, input_name: str, delay: float) -> None:
        with self._condition:
            self._helpers += 1
            self._cancel_restore("z1", "power-on helper started")
        try:
            if self._send("ZMON", suppress_power_restore=True):
                if not self._stop.wait(delay):
                    self.set_input(input_name)
        finally:
            with self._condition:
                self._helpers -= 1
                self._condition.notify_all()
