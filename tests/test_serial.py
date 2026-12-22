"""Tests for siliconrig.Serial."""

import base64
import json
import time
from unittest.mock import patch

import pytest

from siliconrig.exceptions import SerialTimeout
from siliconrig.serial import Serial


@pytest.fixture
def serial_conn(fake_ws):
    with patch("siliconrig.serial.ws_sync.connect", return_value=fake_ws):
        s = Serial("ws://localhost/serial", "sk_test")
        yield s, fake_ws
        s.close()


class TestSend:
    def test_sends_json_frame(self, serial_conn):
        serial, ws = serial_conn
        serial.send("hello\n")
        sent = json.loads(ws._sent[-1])
        assert sent["type"] == "serial_data"
        assert base64.b64decode(sent["data"]).decode() == "hello\n"


class TestRead:
    def test_reads_buffered_data(self, serial_conn):
        serial, ws = serial_conn
        ws.inject("serial_data", "boot ok\n")
        time.sleep(0.15)
        result = serial.read(timeout=1)
        assert "boot ok" in result

    def test_timeout_raises(self, serial_conn):
        serial, _ = serial_conn
        with pytest.raises(SerialTimeout):
            serial.read(timeout=0.2)

    def test_keeps_what_is_past_n_for_the_next_read(self, serial_conn):
        serial, ws = serial_conn
        ws.inject("serial_data", base64.b64encode(b"0123456789").decode())
        time.sleep(0.15)
        assert serial.read(4, timeout=1) == "0123"
        assert serial.read(4, timeout=1) == "4567"
        assert serial.read(timeout=1) == "89"

    def test_zero_timeout_returns_buffered_data(self, serial_conn):
        serial, ws = serial_conn
        ws.inject("serial_data", "boot ok\n")
        time.sleep(0.15)
        assert serial.expect("boot", timeout=0) == "boot"
        assert serial.read(timeout=0) == " ok\n"


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


class TestSplitCharacters:
    """A character can arrive split across two or more serial_data frames."""

    def test_two_byte_character_split_across_frames(self, serial_conn):
        serial, ws = serial_conn
        data = "temp 25.0\u00b0C\n".encode()
        cut = data.index(b"\xc2") + 1
        ws.inject("serial_data", _b64(data[:cut]))
        ws.inject("serial_data", _b64(data[cut:]))
        time.sleep(0.15)
        assert serial.expect("25.0\u00b0C", timeout=1) == "temp 25.0\u00b0C"

    def test_three_byte_character_split_three_ways(self, serial_conn):
        serial, ws = serial_conn
        data = "price \u20ac5\n".encode()
        start = data.index(b"\xe2")
        for part in (data[: start + 1], data[start + 1 : start + 2], data[start + 2 :]):
            ws.inject("serial_data", _b64(part))
        time.sleep(0.15)
        assert serial.read(timeout=1) == "price \u20ac5\n"

    def test_unfinished_character_at_the_end_shows_as_replacement(self, serial_conn):
        serial, ws = serial_conn
        ws.inject("serial_data", _b64(b"ok \xe2\x82"))
        time.sleep(0.15)
        ws.close()
        time.sleep(0.15)
        assert serial.read(timeout=1) == "ok \ufffd"


class TestConnectionEnds:
    def test_buffered_data_first_then_fails_at_once(self, serial_conn):
        serial, ws = serial_conn
        ws.inject("serial_data", "boot ok\n")
        time.sleep(0.15)
        ws.close()
        time.sleep(0.15)
        start = time.monotonic()
        with pytest.raises(SerialTimeout, match="closed by the server"):
            serial.expect("NEVER", timeout=5)
        assert serial.read(timeout=5) == "boot ok\n"
        with pytest.raises(SerialTimeout, match="closed by the server"):
            serial.read(timeout=5)
        assert time.monotonic() - start < 1

    @pytest.mark.parametrize("close_first", [True, False])
    def test_wait_flash_fails_at_once(self, serial_conn, close_first):
        serial, ws = serial_conn
        if close_first:
            ws.close()
            time.sleep(0.15)
        serial.arm_flash()
        ws.close()
        start = time.monotonic()
        with pytest.raises(SerialTimeout, match="closed by the server"):
            serial.wait_flash(timeout=5)
        assert time.monotonic() - start < 1


class TestReadUntil:
    def test_finds_pattern(self, serial_conn):
        serial, ws = serial_conn
        ws.inject("serial_data", "loading... ")
        ws.inject("serial_data", "Ready\n")
        time.sleep(0.15)
        result = serial.read_until("Ready", timeout=2)
        assert "Ready" in result

    def test_timeout_shows_received(self, serial_conn):
        serial, ws = serial_conn
        ws.inject("serial_data", "partial")
        time.sleep(0.15)
        with pytest.raises(SerialTimeout, match="partial"):
            serial.read_until("NEVER", timeout=0.3)

    def test_timeout_keeps_received_for_the_next_read(self, serial_conn):
        serial, ws = serial_conn
        ws.inject_raw({"type": "serial_data", "data": base64.b64encode(b"B ready, C st").decode()})
        with pytest.raises(SerialTimeout):
            serial.expect("A ready", timeout=0.3)
        ws.inject_raw({"type": "serial_data", "data": base64.b64encode(b"arted").decode()})
        assert serial.expect("B ready", timeout=1) == "B ready"
        assert serial.expect("C started", timeout=1) == ", C started"


class TestExpect:
    def test_expect_is_read_until(self, serial_conn):
        serial, ws = serial_conn
        ws.inject("serial_data", "System ready\n")
        time.sleep(0.15)
        result = serial.expect("ready", timeout=2)
        assert "ready" in result


class TestClose:
    def test_closes_websocket(self, serial_conn):
        serial, ws = serial_conn
        serial.close()
        assert ws._closed


class TestFlush:
    def test_clears_buffer(self, serial_conn):
        serial, ws = serial_conn
        ws.inject("serial_data", "noise")
        time.sleep(0.15)
        serial.flush()
        with pytest.raises(SerialTimeout):
            serial.read(timeout=0.2)


class TestWaitFlash:
    """Flash completion is signalled by a flash_done frame on the serial WS,
    not by polling session state (which is already 'active')."""

    def test_returns_on_success(self, serial_conn):
        serial, ws = serial_conn
        serial.arm_flash()
        ws.inject_raw({"type": "flash_done", "success": True, "error": ""})
        success, err = serial.wait_flash(timeout=2)
        assert success is True
        assert err == ""

    def test_returns_failure_with_error(self, serial_conn):
        serial, ws = serial_conn
        serial.arm_flash()
        ws.inject_raw({"type": "flash_done", "success": False, "error": "exit status 255"})
        success, err = serial.wait_flash(timeout=2)
        assert success is False
        assert err == "exit status 255"

    def test_timeout_when_no_flash_done(self, serial_conn):
        serial, _ = serial_conn
        serial.arm_flash()
        with pytest.raises(SerialTimeout, match="flash did not complete"):
            serial.wait_flash(timeout=0.3)

    def test_serial_data_buffers_after_flash_done(self, serial_conn):
        serial, ws = serial_conn
        serial.arm_flash()
        ws.inject_raw({"type": "flash_done", "success": True, "error": ""})
        serial.wait_flash(timeout=2)
        ws.inject("serial_data", "boot banner ready\n")  # post-flash boot output
        time.sleep(0.15)
        assert "boot banner ready" in serial.read(timeout=1)

    def test_keeps_boot_output_after_first_flash_output(self, serial_conn):
        serial, ws = serial_conn
        ws.inject("serial_data", "old firmware DONE\n")
        time.sleep(0.1)
        serial.arm_flash()
        ws.inject("serial_data", "old firmware still running\n")
        ws.inject_raw({"type": "flash_output", "line": "st-flash 1.9.0"})
        ws.inject("serial_data", "boot banner\n")
        ws.inject_raw({"type": "flash_output", "line": "Flash written and verified!"})
        ws.inject_raw({"type": "flash_done", "success": True, "error": ""})
        serial.wait_flash(timeout=2)
        out = serial.read(timeout=1)
        assert "boot banner" in out
        assert "old firmware" not in out

    def test_drops_old_output_without_flash_output(self, serial_conn):
        serial, ws = serial_conn
        serial.arm_flash()
        ws.inject("serial_data", "old firmware\n")
        ws.inject_raw({"type": "flash_done", "success": True, "error": ""})
        serial.wait_flash(timeout=2)
        ws.inject("serial_data", "boot banner\n")
        time.sleep(0.15)
        out = serial.read(timeout=1)
        assert "boot banner" in out
        assert "old firmware" not in out

    def test_old_firmware_half_character_is_dropped(self, serial_conn):
        serial, ws = serial_conn
        serial.arm_flash()
        ws.inject("serial_data", _b64(b"old firmware 25.0\xc2"))
        ws.inject_raw({"type": "flash_output", "line": "st-flash 1.9.0"})
        ws.inject("serial_data", _b64(b"boot banner\n"))
        ws.inject_raw({"type": "flash_done", "success": True, "error": ""})
        serial.wait_flash(timeout=2)
        assert serial.read(timeout=1) == "boot banner\n"

    def test_arm_flash_resets_previous_result(self, serial_conn):
        serial, ws = serial_conn
        serial.arm_flash()
        ws.inject_raw({"type": "flash_done", "success": True, "error": ""})
        serial.wait_flash(timeout=2)
        # A second flash on the same session must not see the stale result.
        serial.arm_flash()
        with pytest.raises(SerialTimeout):
            serial.wait_flash(timeout=0.3)


class TestPowerCycle:
    def test_drops_old_output_and_keeps_the_new_boot(self, serial_conn):
        serial, ws = serial_conn
        ws.inject("serial_data", _b64(b"old boot Ready\n"))
        time.sleep(0.15)
        serial.arm_power_cycle()
        ws.inject_raw({"type": "power_cycle_done", "success": True, "error": ""})
        assert serial.wait_power_cycle(timeout=2) == (True, "")
        ws.inject("serial_data", _b64(b"new boot Ready\n"))
        assert serial.expect("Ready", timeout=1) == "new boot Ready"

    def test_failure_keeps_output(self, serial_conn):
        serial, ws = serial_conn
        ws.inject("serial_data", _b64(b"still running\n"))
        time.sleep(0.15)
        serial.arm_power_cycle()
        ws.inject_raw({"type": "power_cycle_done", "success": False, "error": "no usb_port"})
        assert serial.wait_power_cycle(timeout=2) == (False, "no usb_port")
        assert serial.read(timeout=1) == "still running\n"

    def test_unarmed_power_cycle_keeps_output(self, serial_conn):
        serial, ws = serial_conn
        ws.inject("serial_data", _b64(b"before\n"))
        ws.inject_raw({"type": "power_cycle_done", "success": True, "error": ""})
        time.sleep(0.15)
        assert serial.read(timeout=1) == "before\n"

    def test_times_out_or_fails_when_the_connection_ends(self, serial_conn):
        serial, ws = serial_conn
        serial.arm_power_cycle()
        with pytest.raises(SerialTimeout, match="power cycle did not complete within"):
            serial.wait_power_cycle(timeout=0.3)
        serial.arm_power_cycle()
        ws.close()
        start = time.monotonic()
        with pytest.raises(SerialTimeout, match="closed by the server"):
            serial.wait_power_cycle(timeout=5)
        assert time.monotonic() - start < 1
