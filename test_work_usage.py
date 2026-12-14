#!/usr/bin/env python3
"""Work 月度额度数据链路的回归测试。"""

import base64
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import app


class FakeResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict:
        return self._payload


def make_jwt(issued_at: float, expires_at: float) -> str:
    def encode(data: dict) -> str:
        raw = json.dumps(data, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    header = encode({"alg": "none"})
    payload = encode({"aud": ["kimi.com"], "iat": issued_at, "exp": expires_at})
    return f"{header}.{payload}.c2lnbmF0dXJl"


def encode_varint(value: int) -> bytes:
    result = bytearray()
    while value >= 0x80:
        result.append((value & 0x7F) | 0x80)
        value >>= 7
    result.append(value)
    return bytes(result)


def snappy_literal(data: bytes) -> bytes:
    """生成测试用的 Snappy 流，生产代码仍需支持字面量和回引。"""
    result = bytearray(encode_varint(len(data)))
    offset = 0
    while offset < len(data):
        chunk = data[offset:offset + 65536]
        offset += len(chunk)
        length = len(chunk)
        if length <= 60:
            result.append((length - 1) << 2)
            count = 0
        else:
            count = 1 if length <= 256 else 2
            result.append((59 + count) << 2)
            result.extend((length - 1).to_bytes(count, "little"))
        result.extend(chunk)
    return bytes(result)


def leveldb_entry(key: bytes, value: bytes) -> bytes:
    return encode_varint(0) + encode_varint(len(key)) + encode_varint(len(value)) + key + value


def leveldb_block(entries: list[tuple[bytes, bytes]]) -> bytes:
    content = b"".join(leveldb_entry(key, value) for key, value in entries)
    return content + (0).to_bytes(4, "little") + (1).to_bytes(4, "little")


def stored_snappy_block(content: bytes) -> bytes:
    return snappy_literal(content) + b"\x01" + b"\x00" * 4


def write_compressed_sstable(path: Path, content: bytes) -> None:
    data = leveldb_block([(b"access_token", content)])
    stored_data = stored_snappy_block(data)
    data_handle = encode_varint(0) + encode_varint(len(stored_data) - 5)
    index = leveldb_block([(b"data", data_handle)])
    stored_index = stored_snappy_block(index)
    footer = encode_varint(0) + encode_varint(0)
    footer += encode_varint(len(stored_data)) + encode_varint(len(stored_index) - 5)
    footer = footer.ljust(40, b"\x00") + app.LEVELDB_MAGIC
    path.write_bytes(stored_data + stored_index + footer)


class WorkUsageTests(unittest.TestCase):
    def test_cli_monthly_ratio_is_preferred(self) -> None:
        client = app.KimiAPIClient()
        client._token = "cli-token"
        response = FakeResponse(200, {
            "usages": {"limit_month_total": {"used_ratio": 0.426, "reset_time": "2026-12-01T00:00:00Z"}},
        })
        with patch.object(app.requests, "get", return_value=response), patch.object(
            app.KimiAPIClient, "_read_work_token", side_effect=AssertionError("不应读取网页会话")
        ):
            work, code_month = client.fetch_work()
        self.assertAlmostEqual(work.percent, 42.6)
        self.assertIsNone(code_month)
        self.assertIsNone(client._work_error)

    def test_web_stats_are_used_when_cli_has_only_booster_wallet(self) -> None:
        client = app.KimiAPIClient()
        client._token = "cli-token"
        cli_response = FakeResponse(200, {
            "booster_wallet": {"balance": {"amount": "30000000000", "amountLeft": "7702512700"}},
        })
        web_response = FakeResponse(200, {
            "subscriptionBalance": {"amountUsedRatio": 0.5282, "expireTime": "2026-11-20T00:00:00Z"},
        })
        with patch.object(app.requests, "get", return_value=cli_response), patch.object(
            app.requests, "post", return_value=web_response
        ) as post, patch.object(app.KimiAPIClient, "_read_work_token", return_value="web-token"):
            work, _ = client.fetch_work()
        self.assertAlmostEqual(work.percent, 52.82)
        self.assertNotAlmostEqual(work.percent, 74.36)
        self.assertEqual(post.call_args.kwargs["headers"]["Cookie"], "kimi-auth=web-token")

    def test_snake_case_web_stats_are_supported(self) -> None:
        client = app.KimiAPIClient()
        client._token = None
        response = FakeResponse(200, {
            "subscription_balance": {"amount_used_ratio": 0.25, "expire_time": "2026-12-01T00:00:00Z"},
        })
        with patch.object(app.KimiAPIClient, "_read_work_token", return_value="web-token"), patch.object(
            app.requests, "post", return_value=response
        ):
            work, _ = client.fetch_work()
        self.assertEqual(work.percent, 25.0)

    def test_near_expiry_web_token_relaunches_desktop_in_background(self) -> None:
        client = app.KimiAPIClient()
        client._work_relaunch_count = 2
        now = time.time()
        token = make_jwt(now - 840, now + 60)
        response = FakeResponse(200, {
            "subscriptionBalance": {"amountUsedRatio": 0.25, "expireTime": "2026-12-01T00:00:00Z"},
        })
        with patch.object(app.KimiAPIClient, "_read_work_token", return_value=token), patch.object(
            app.requests, "post", return_value=response
        ), patch.object(client, "_relaunch_kimi_desktop", return_value=True) as relaunch:
            work, _ = client.fetch_work()
        self.assertEqual(work.percent, 25.0)
        relaunch.assert_called_once_with()
        self.assertEqual(client._work_relaunch_count, 0)

    def test_missing_web_token_is_renewed_and_request_retried(self) -> None:
        client = app.KimiAPIClient()
        response = FakeResponse(200, {
            "subscriptionBalance": {"amountUsedRatio": 0.35, "expireTime": "2026-12-01T00:00:00Z"},
        })
        with patch.object(
            app.KimiAPIClient, "_read_work_token", side_effect=[None, None, "renewed-token"]
        ), patch.object(client, "_renew_work_token", return_value="renewed-token") as renew, patch.object(
            app.requests, "post", return_value=response
        ) as post:
            work, _ = client.fetch_work()
        self.assertEqual(work.percent, 35.0)
        renew.assert_called_once_with()
        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer renewed-token")

    def test_unauthorized_web_token_is_renewed_and_request_retried(self) -> None:
        client = app.KimiAPIClient()
        unauthorized = FakeResponse(401, {})
        success = FakeResponse(200, {
            "subscriptionBalance": {"amountUsedRatio": 0.45, "expireTime": "2026-12-01T00:00:00Z"},
        })
        with patch.object(app.KimiAPIClient, "_read_work_token", return_value="web-token"), patch.object(
            client, "_renew_work_token", return_value="new-token"
        ) as renew, patch.object(app.requests, "post", side_effect=[unauthorized, success]) as post:
            work, _ = client.fetch_work()
        self.assertEqual(work.percent, 45.0)
        renew.assert_called_once_with(previous_token="web-token")
        self.assertEqual(post.call_count, 2)

    def test_failed_renewal_returns_recent_success_with_stale_label(self) -> None:
        client = app.KimiAPIClient()
        client._last_work = app.UsageInfo(
            label="Work 月度额度", used=66, limit=100, percent=66.0,
            reset_text="20天后", reset_epoch=None,
        )
        client._last_work_success_time = time.time()

        def fail_once():
            client._work_error = "凭证缺失"
            return None, None

        with patch.object(client, "_fetch_work_once", side_effect=fail_once), patch.object(
            client, "_read_work_token", return_value=None
        ), patch.object(client, "_renew_work_token", return_value=None):
            work, _ = client.fetch_work()
        self.assertEqual(work.percent, 66.0)
        self.assertIn("上次数据", work.reset_text)
        self.assertIsNone(client._work_error)

    def test_failed_renewal_does_not_use_expired_cache(self) -> None:
        client = app.KimiAPIClient()
        client._last_work = app.UsageInfo(
            label="Work 月度额度", used=66, limit=100, percent=66.0,
            reset_text="20天后", reset_epoch=None,
        )
        client._last_work_success_time = time.time() - client._work_cache_max_age - 1

        def fail_once():
            client._work_error = "凭证缺失"
            return None, None

        with patch.object(client, "_fetch_work_once", side_effect=fail_once), patch.object(
            client, "_read_work_token", return_value=None
        ), patch.object(client, "_renew_work_token", return_value=None):
            work, _ = client.fetch_work()
        self.assertIsNone(work)
        self.assertEqual(client._work_error, "凭证缺失")

    def test_renewal_waits_for_new_token(self) -> None:
        client = app.KimiAPIClient()
        with patch.object(client, "_relaunch_kimi_desktop", return_value=True), patch.object(
            client, "_read_work_token", side_effect=["old-token", "new-token"]
        ), patch.object(app.time, "sleep", return_value=None):
            self.assertEqual(client._renew_work_token(previous_token="old-token"), "new-token")

    def test_relaunch_uses_background_open(self) -> None:
        client = app.KimiAPIClient()
        with patch.object(app.subprocess, "run") as run:
            self.assertTrue(client._relaunch_kimi_desktop())
        run.assert_called_once_with(["open", "-g", "-a", "Kimi"], timeout=10, check=False)

    def test_leveldb_reader_ignores_refresh_and_expired_tokens(self) -> None:
        now = time.time()
        access = make_jwt(now - 10, now + 890)
        refresh = make_jwt(now - 10, now + 90 * 86400)
        expired = make_jwt(now - 1000, now - 100)
        with tempfile.TemporaryDirectory() as directory:
            leveldb = Path(directory)
            (leveldb / "000001.log").write_bytes(
                b"\x00access_token\x00" + expired.encode("ascii")
                + b"\x00refresh_token\x00" + refresh.encode("ascii")
                + b"\x00access_token\x00" + access.encode("ascii") + b"\x00"
            )
            with patch.object(app, "WORK_LEVELDB_DIR", leveldb), patch.object(
                app, "WORK_COOKIE_DB", leveldb / "missing-cookies"
            ):
                self.assertEqual(app.KimiAPIClient._read_work_token(), access)

    def test_leveldb_reader_reads_current_access_token_from_compressed_table(self) -> None:
        now = time.time()
        access = make_jwt(now - 10, now + 890)
        refresh = make_jwt(now - 10, now + 90 * 86400)
        expired = make_jwt(now - 1000, now - 100)
        with tempfile.TemporaryDirectory() as directory:
            leveldb = Path(directory)
            write_compressed_sstable(
                leveldb / "000002.ldb",
                b"\x00access_token\x00" + expired.encode("ascii")
                + b"\x00refresh_token\x00" + refresh.encode("ascii")
                + b"\x00access_token\x00" + access.encode("ascii") + b"\x00",
            )
            with patch.object(app, "WORK_LEVELDB_DIR", leveldb), patch.object(
                app, "WORK_COOKIE_DB", leveldb / "missing-cookies"
            ):
                self.assertEqual(app.KimiAPIClient._read_work_token(), access)

    def test_snappy_reader_handles_back_references(self) -> None:
        compressed = b"\x09\x08abc\x16\x03\x00"
        self.assertEqual(app._decompress_snappy(compressed), b"abcabcabc")


class PowerAwareWorkTests(unittest.TestCase):
    def test_inactive_fetch_uses_cache_without_touching_credentials(self) -> None:
        client = app.KimiAPIClient()
        client.work_activity_check = lambda: False
        client._last_work = app.UsageInfo(
            label="Work 月度额度", used=66, limit=100, percent=66.0,
            reset_text="20天后", reset_epoch=None,
        )
        client._last_work_success_time = time.time()
        with patch.object(
            client, "_fetch_work_once", side_effect=AssertionError("非工作状态不应请求额度")
        ), patch.object(
            client, "_read_work_token", side_effect=AssertionError("非工作状态不应读取网页令牌")
        ):
            work, _ = client.fetch_work()
        self.assertEqual(work.percent, 66.0)
        self.assertIn("上次数据", work.reset_text)

    def test_inactive_renewal_neither_relaunches_nor_polls_token(self) -> None:
        client = app.KimiAPIClient()
        client.work_activity_check = lambda: False
        with patch.object(client, "_relaunch_kimi_desktop") as relaunch, patch.object(
            client, "_read_work_token"
        ) as read_token:
            self.assertIsNone(client._renew_work_token())
        relaunch.assert_not_called()
        read_token.assert_not_called()

    def test_renewal_stops_polling_when_display_turns_off(self) -> None:
        client = app.KimiAPIClient()
        client.work_activity_check = unittest.mock.Mock(side_effect=[True, True, False])
        with patch.object(client, "_relaunch_kimi_desktop", return_value=True), patch.object(
            client, "_read_work_token", return_value=None
        ) as read_token, patch.object(app.time, "sleep", return_value=None):
            self.assertIsNone(client._renew_work_token())
        read_token.assert_called_once_with()

    def test_inactive_relaunch_does_not_open_desktop(self) -> None:
        client = app.KimiAPIClient()
        client.work_activity_check = lambda: False
        with patch.object(app.subprocess, "run") as run:
            self.assertFalse(client._relaunch_kimi_desktop())
        run.assert_not_called()

    def test_active_state_requires_running_system_and_visible_unlocked_screen(self) -> None:
        cases = [
            (True, False, True, False, True),
            (False, False, True, False, False),
            (True, True, True, False, False),
            (True, False, False, False, False),
            (True, False, True, True, False),
        ]
        for running, sleeping, screen_active, display_asleep, expected in cases:
            with self.subTest(
                running=running, sleeping=sleeping,
                screen_active=screen_active, display_asleep=display_asleep,
            ), patch.object(app.ScreenMonitor, "is_display_asleep", return_value=display_asleep):
                state = SimpleNamespace(
                    _running=running, _sleeping=sleeping, _screen_active=screen_active,
                )
                self.assertIs(app.KimiMonitorApp._is_active_work_state(state), expected)


class SingleInstanceTests(unittest.TestCase):
    def test_second_opener_cannot_acquire_lock_until_first_closes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            lock_path = Path(directory) / "instance.lock"
            with patch.object(app, "INSTANCE_LOCK_PATH", lock_path):
                first = app.acquire_single_instance_lock()
                self.assertIsNotNone(first)
                self.assertIsNone(app.acquire_single_instance_lock())
                first.close()
                third = app.acquire_single_instance_lock()
                self.assertIsNotNone(third)
                third.close()


if __name__ == "__main__":
    unittest.main()
