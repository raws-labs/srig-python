"""Serial interface over WebSocket."""

import base64
import codecs
import json
import re
import threading
import time
from collections import deque

import websockets.sync.client as ws_sync

from siliconrig.exceptions import SerialTimeout

_WS_CLOSE_TIMEOUT = 3


class Serial:
    """WebSocket-backed serial console for a siliconrig session.

    Connects to the coordinator's serial proxy and exposes a synchronous
    send/read/expect API suitable for pytest tests.
    """

    def __init__(self, ws_url: str, api_key: str) -> None:
        self._buf: deque[str] = deque()
        self._lock = threading.Lock()
        # One decoder across frames, so a character split between two
        # serial_data frames is decoded whole instead of as two U+FFFD.
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._closed = False
        # Why the reader thread stopped; None while it runs.
        self._ended: str | None = None

        # Flash completion is signalled by a ``flash_done`` frame on this same
        # serial WebSocket (the coordinator forwards it from the pod). We latch
        # it here so Session.flash() can wait for the real completion instead of
        # polling session state (which is already "active" and returns instantly).
        self._flash_event = threading.Event()
        self._flash_result: tuple[bool, str] | None = None
        # Output from before a flash's first ``flash_output`` line is the old
        # firmware's and is dropped; the pod forwards nothing from the old
        # firmware after that line, so everything later is the new one's boot.
        self._flash_armed = False
        self._flash_started = False

        # A power cycle ends with a ``power_cycle_done`` frame. The pod closes the
        # port before it cuts power and reopens it afterwards, so everything
        # before that frame is the old boot's output and is dropped when armed.
        self._power_event = threading.Event()
        self._power_result: tuple[bool, str] | None = None
        self._power_armed = False

        headers = {"X-API-Key": api_key}
        self._ws = ws_sync.connect(
            ws_url, additional_headers=headers, close_timeout=_WS_CLOSE_TIMEOUT
        )

        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    # -- flash completion -----------------------------------------------------

    def arm_flash(self) -> None:
        """Reset flash-completion state; call immediately before uploading."""
        self._flash_result = None
        self._flash_event.clear()
        if self._ended is not None:
            self._flash_event.set()  # no frame will come, so do not wait for one
        with self._lock:
            self._flash_armed = True
            self._flash_started = False

    def _drop_old_output(self) -> None:
        """Discard the old firmware's output once, at the boundary of an armed flash."""
        with self._lock:
            if self._flash_armed and not self._flash_started:
                self._buf.clear()
                # Drop any half character the old firmware left behind too.
                self._decoder.reset()
                self._flash_started = True

    def wait_flash(self, timeout: float) -> tuple[bool, str]:
        """Block until a ``flash_done`` frame arrives on the serial WS.

        Returns ``(success, error_message)``. Raises :class:`SerialTimeout` if
        no ``flash_done`` is received within *timeout* seconds or the
        connection ends first.
        """
        self._flash_event.wait(timeout)
        if self._flash_result is None:
            raise SerialTimeout(
                f"flash did not complete{self._cause(timeout)} (no flash_done received)."
            )
        return self._flash_result

    # -- power cycle completion -----------------------------------------------

    def arm_power_cycle(self) -> None:
        """Reset power-cycle state; call immediately before requesting one."""
        self._power_result = None
        self._power_event.clear()
        if self._ended is not None:
            self._power_event.set()
        with self._lock:
            self._power_armed = True

    def wait_power_cycle(self, timeout: float) -> tuple[bool, str]:
        """Block until a ``power_cycle_done`` frame arrives on the serial WS.

        Returns ``(success, error_message)``. Raises :class:`SerialTimeout` if
        none arrives within *timeout* seconds or the connection ends first.
        """
        self._power_event.wait(timeout)
        if self._power_result is None:
            raise SerialTimeout(
                f"power cycle did not complete{self._cause(timeout)} "
                "(no power_cycle_done received)."
            )
        return self._power_result

    # -- write ----------------------------------------------------------------

    def send(self, data: str) -> None:
        """Send a string to the board's UART."""
        b64 = base64.b64encode(data.encode("utf-8")).decode("ascii")
        msg = json.dumps({"type": "serial_data", "data": b64})
        self._ws.send(msg)

    # -- read -----------------------------------------------------------------

    def read(self, n: int = 4096, timeout: float = 5.0) -> str:
        """Read up to *n* characters from the receive buffer.

        Blocks until at least one character is available, *timeout* expires or
        the connection ends. A *timeout* of 0 checks the buffer once.
        Characters beyond *n* stay in the buffer for the next read.
        """
        deadline = time.monotonic() + timeout
        while True:
            # Decided before looking at the buffer, so the last look misses nothing.
            last = self._ended is not None or time.monotonic() >= deadline
            with self._lock:
                if self._buf:
                    text = "".join(self._buf)
                    self._buf.clear()
                    if len(text) > n:
                        self._buf.append(text[n:])
                    return text[:n]
            if last:
                raise SerialTimeout(f"No data received{self._cause(timeout)}")
            time.sleep(0.05)

    def read_until(self, pattern: str, timeout: float = 10.0) -> str:
        """Read until *pattern* appears in the accumulated output.

        Returns everything up to and including the matched text.
        Data after the match is preserved in the buffer for subsequent reads,
        and so is everything received when the pattern does not appear in time.
        """
        collected: list[str] = []
        deadline = time.monotonic() + timeout
        regex = re.compile(re.escape(pattern))

        while True:
            last = self._ended is not None or time.monotonic() >= deadline
            with self._lock:
                if self._buf:
                    collected.append("".join(self._buf))
                    self._buf.clear()

            full = "".join(collected)
            m = regex.search(full)
            if m:
                # Put unmatched remainder back into the buffer.
                remainder = full[m.end():]
                if remainder:
                    with self._lock:
                        self._buf.appendleft(remainder)
                return full[: m.end()]
            if last:
                break
            time.sleep(0.05)

        if full:
            with self._lock:
                self._buf.appendleft(full)
        raise SerialTimeout(
            f"Pattern {pattern!r} not found{self._cause(timeout)}. "
            f"Received so far: {full[-200:]!r}"
        )

    def expect(self, pattern: str, timeout: float = 10.0) -> str:
        """Assert that *pattern* appears within *timeout* seconds.

        Returns the matched output (same as ``read_until``).
        Raises ``SerialTimeout`` on failure.
        """
        return self.read_until(pattern, timeout=timeout)

    def flush(self) -> None:
        """Discard all buffered receive data."""
        with self._lock:
            self._buf.clear()

    # -- lifecycle ------------------------------------------------------------

    def close(self) -> None:
        """Disconnect the WebSocket."""
        self._closed = True
        self._ws.close()

    # -- internal -------------------------------------------------------------

    def _cause(self, timeout: float) -> str:
        """Why a wait gave up, as the tail of an error message."""
        if self._ended is not None:
            return f": serial connection ended ({self._ended})"
        return f" within {timeout}s"

    def _read_loop(self) -> None:
        """Background thread: read WebSocket frames into the buffer."""
        reason = "closed by the server"
        try:
            for raw in self._ws:
                if self._closed:
                    return
                try:
                    msg = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    continue
                if not isinstance(msg, dict):
                    continue
                mtype = msg.get("type")
                if mtype == "serial_data":
                    raw_data = msg.get("data", "")
                    try:
                        data = base64.b64decode(raw_data)
                    except (ValueError, TypeError):
                        text = raw_data
                    else:
                        text = self._decoder.decode(data)
                    # A frame can end mid-character and decode to nothing yet.
                    if text:
                        with self._lock:
                            self._buf.append(text)
                elif mtype == "flash_output":
                    self._drop_old_output()
                elif mtype == "flash_done":
                    # A pod that sent no flash_output: the boundary is flash_done.
                    self._drop_old_output()
                    with self._lock:
                        self._flash_armed = False
                    self._flash_result = (
                        bool(msg.get("success", False)),
                        str(msg.get("error", "") or ""),
                    )
                    self._flash_event.set()
                elif mtype == "power_cycle_done":
                    success = bool(msg.get("success", False))
                    with self._lock:
                        if self._power_armed and success:
                            self._buf.clear()
                            self._decoder.reset()
                        self._power_armed = False
                    self._power_result = (success, str(msg.get("error", "") or ""))
                    self._power_event.set()
        except Exception as exc:  # noqa: BLE001 - surfaced to the caller through _cause()
            reason = str(exc) or repr(exc)
        finally:
            # Bytes of a character that never finished still show up, as U+FFFD.
            tail = self._decoder.decode(b"", final=True)
            if tail:
                with self._lock:
                    self._buf.append(tail)
            self._ended = "closed by the client" if self._closed else reason
            self._flash_event.set()
            self._power_event.set()
