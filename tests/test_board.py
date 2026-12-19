"""Tests for siliconrig.Board convenience wrapper."""

from unittest.mock import MagicMock, patch

import pytest

from siliconrig.board import Board
from siliconrig.exceptions import FlashError


class TestBoardContextManager:
    @patch("siliconrig.board.Client")
    def test_creates_session_and_flashes(self, MockClient):
        mock_client = MockClient.return_value
        mock_session = MagicMock()
        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_session)
        mock_ctx.__exit__ = MagicMock(return_value=False)
        mock_client.session.return_value = mock_ctx

        with Board("esp32-s3", firmware="app.bin", api_key="sk_test") as b:
            assert b.session is mock_session
            mock_session.flash.assert_called_once_with("app.bin")

        mock_client.close.assert_called_once()

    @patch("siliconrig.board.Client")
    def test_no_firmware_skips_flash(self, MockClient):
        mock_client = MockClient.return_value
        mock_session = MagicMock()
        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_session)
        mock_ctx.__exit__ = MagicMock(return_value=False)
        mock_client.session.return_value = mock_ctx

        with Board("esp32-s3", api_key="sk_test"):
            pass

        mock_session.flash.assert_not_called()

    @patch("siliconrig.session.Serial")
    @patch("siliconrig.client.httpx.Client")
    def test_failed_flash_ends_session(self, MockHttp, MockSerial, tmp_path):
        http = MockHttp.return_value
        http.post.return_value.json.return_value = {"id": "sess_1"}
        MockSerial.return_value.wait_flash.return_value = (False, "bad image")
        firmware = tmp_path / "app.bin"
        firmware.write_bytes(b"x")

        # The held exception keeps the frames alive, so garbage collection cannot end it.
        board = Board("esp32-s3", firmware=firmware, api_key="sk_test")
        with pytest.raises(FlashError) as held, board:
            pass
        http.delete.assert_called_once_with("/v1/sessions/sess_1")
        http.close.assert_called_once()
        assert "bad image" in str(held.value)


class TestBoardProxies:
    @patch("siliconrig.board.Client")
    def test_send_proxies_to_serial(self, MockClient):
        mock_client = MockClient.return_value
        mock_session = MagicMock()
        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_session)
        mock_ctx.__exit__ = MagicMock(return_value=False)
        mock_client.session.return_value = mock_ctx

        with Board("esp32-s3", api_key="sk_test") as b:
            b.send("test\n")
            mock_session.serial.send.assert_called_with("test\n")

            b.expect("OK")
            mock_session.serial.expect.assert_called_with("OK", timeout=10.0)

            b.flush()
            mock_session.serial.flush.assert_called_once()

            b.reset()
            mock_session.reset.assert_called_once()
