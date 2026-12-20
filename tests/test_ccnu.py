"""核心逻辑、配置、任务管理与 HTTP 服务的轻量测试（假客户端，不访问网络）。"""

from __future__ import annotations

import base64
import datetime as dt
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from ccnu import config
from ccnu.client import CCNULibraryClient, decrypt_hmac_key, is_session_expired_response
from ccnu.core import (
    AES_IV,
    AES_KEY,
    ALL_AREAS,
    CLOSE_MINUTE,
    MAIN_AREAS,
    NANHU_AREAS,
    OPEN_MINUTE,
    attempt_book_once,
    end_current_reservation,
    end_reservation_by_id,
    filter_excluded_seats,
    find_reservation_for_date,
    format_minute,
    format_reservation_status,
    is_reservation_in_use,
    natural_sort_key,
    normalize_future_start,
    parse_at_time,
    parse_date,
    parse_time_to_minute,
    pick_seat,
    reservation_date,
    resolve_areas,
    validate_booking_time,
)
from ccnu.gui.manager import BookingTaskManager
from ccnu.gui.server import create_server


def tomorrow_str() -> str:
    return (dt.date.today() + dt.timedelta(days=1)).strftime("%Y-%m-%d")


class CoreTest(unittest.TestCase):
    def test_parse_date_and_times(self) -> None:
        today = dt.date.today()
        self.assertEqual(parse_date("today"), today.strftime("%Y-%m-%d"))
        self.assertEqual(parse_date("明天"), (today + dt.timedelta(days=1)).strftime("%Y-%m-%d"))
        self.assertEqual(parse_date("2026-12-20"), "2026-12-20")
        self.assertEqual(parse_time_to_minute("now"), -1)
        self.assertEqual(parse_time_to_minute("07:30"), 450)
        self.assertEqual(parse_time_to_minute("480"), 480)
        for bad in ("2026/12/20",):
            with self.assertRaises(ValueError):
                parse_date(bad)
        for bad in ("25:00", "08:99", "8点"):
            with self.assertRaises(ValueError):
                parse_time_to_minute(bad)
        with self.assertRaises(ValueError):
            parse_time_to_minute("now", allow_now=False)
        now = dt.datetime(2026, 12, 19, 10, 0, 0)
        self.assertEqual(parse_at_time("18:00", now), dt.datetime(2026, 12, 19, 18, 0, 0))
        self.assertEqual(parse_at_time("18:00:05", now), dt.datetime(2026, 12, 19, 18, 0, 5))
        for bad in ("", "18", "18:00:00:00", "aa:bb", "25:00", "18:60", "18:00:60"):
            with self.assertRaises(ValueError):
                parse_at_time(bad, now)

    def test_validate_and_format(self) -> None:
        today = dt.date.today().strftime("%Y-%m-%d")
        tomorrow = tomorrow_str()
        validate_booking_time(today, -1, CLOSE_MINUTE)
        validate_booking_time(tomorrow, OPEN_MINUTE, CLOSE_MINUTE)
        with self.assertRaises(ValueError):
            validate_booking_time(tomorrow, -1, CLOSE_MINUTE)
        with self.assertRaises(ValueError) as err:
            validate_booking_time(tomorrow, OPEN_MINUTE - 30, CLOSE_MINUTE)
        self.assertIn("开馆", str(err.exception))
        with self.assertRaises(ValueError) as err2:
            validate_booking_time(tomorrow, OPEN_MINUTE, CLOSE_MINUTE + 30)
        self.assertIn("闭馆", str(err2.exception))
        with self.assertRaises(ValueError):
            validate_booking_time(today, 600, 600)
        self.assertEqual(normalize_future_start(today, -1), -1)
        self.assertEqual(normalize_future_start(tomorrow, -1), OPEN_MINUTE)
        self.assertEqual(format_minute(-1), "现在(now)")
        self.assertEqual(format_minute(450), "07:30")
        self.assertEqual(format_reservation_status("check_in"), "使用中")
        self.assertEqual(format_reservation_status(""), "未知")
        self.assertEqual(sorted(["N100", "N20", "N3"], key=natural_sort_key), ["N3", "N20", "N100"])

    def test_resolve_areas(self) -> None:
        self.assertEqual((len(NANHU_AREAS), len(MAIN_AREAS), len(ALL_AREAS)), (8, 17, 25))
        self.assertEqual([a.alias for a in resolve_areas(["8", "2f-booth"])], ["2f-open", "2f-booth"])
        self.assertEqual(resolve_areas(["二楼开敞"])[0].alias, "2f-open")
        self.assertEqual(resolve_areas(["主馆图书馆九楼"])[0].alias, "main-9f-read")
        self.assertEqual(resolve_areas([NANHU_AREAS[0].room_id])[0].alias, "1f-open")
        self.assertEqual(len(resolve_areas(["2f-open", "8"])), 1)
        self.assertEqual(len(resolve_areas([], campus="main")), 17)
        with self.assertRaises(ValueError):
            resolve_areas(["不存在区域"])

    def test_pick_seat(self) -> None:
        seats = [{"id": "1", "label": "N2001"}, {"id": "2", "label": "N2002"}, {"id": "3", "label": "N2003"}]
        self.assertEqual([s["label"] for s in filter_excluded_seats(seats, ["n2002"])], ["N2001", "N2003"])
        self.assertEqual(pick_seat(seats, ["N2003"])["label"], "N2003")
        self.assertEqual(pick_seat(seats, ["N9999", "n2002"])["label"], "N2002")
        self.assertEqual(pick_seat(seats, ["N2002"], ["N2002"])["label"], "N2001")
        self.assertIsNone(pick_seat(seats, [], ["N2001", "N2002", "N2003"]))

    def test_attempt_book_once(self) -> None:
        class FakeClient:
            def __init__(self, seats, responses=None, captcha=False):
                self.seats, self.responses, self.captcha, self.booked = seats, list(responses or []), captcha, []

            def check_captcha_required(self):
                return self.captcha

            def get_free_seats(self, *_args):
                return list(self.seats)

            def book_seat(self, seat_id, *_args, **_kwargs):
                self.booked.append(seat_id)
                return self.responses.pop(0) if self.responses else {"status": True}

        seats = [{"id": "1", "label": "N2001"}, {"id": "2", "label": "N2002"}]
        done, msg = attempt_book_once(FakeClient(seats, captcha=True), [NANHU_AREAS[7]], "2026-12-20", 480, 1320, [])
        self.assertTrue(done)
        self.assertIn("验证码", msg)

        client = FakeClient(seats)
        done, msg = attempt_book_once(client, [NANHU_AREAS[7]], "2026-12-20", 480, 1320, ["N2002"], dry_run=True)
        self.assertTrue(done and "N2002" in msg and not client.booked)

        client = FakeClient(seats, [{"status": False, "message": "座位已被预约"}, {"status": True}])
        done, msg = attempt_book_once(client, [NANHU_AREAS[7]], "2026-12-20", 480, 1320, ["N2001"])
        self.assertTrue(done and "预约成功" in msg and client.booked == ["1", "2"])

        done, msg = attempt_book_once(
            FakeClient(seats, [{"status": False, "message": "您已有预约"}]),
            [NANHU_AREAS[7]], "2026-12-20", 480, 1320, [],
        )
        self.assertTrue(done and "预约中止" in msg)

        done, msg = attempt_book_once(FakeClient([]), [NANHU_AREAS[7]], "2026-12-20", 480, 1320, [])
        self.assertFalse(done)
        self.assertIn("所选区域当前均无可用座位", msg)

    def test_reservations(self) -> None:
        self.assertTrue(is_reservation_in_use({"status": "CHECK_IN"}))
        self.assertTrue(is_reservation_in_use({"status": "OTHER", "isSign": True}))
        self.assertFalse(is_reservation_in_use({"status": "RESERVE"}))
        self.assertEqual(reservation_date({"makeDateStr": "2026-12-20"}), "2026-12-20")
        ms = int(dt.datetime(2026, 12, 20, 8, 0).timestamp() * 1000)
        self.assertEqual(reservation_date({"makeDate": ms}), "2026-12-20")

        cur = {"id": "cur", "status": "CHECK_IN", "makeDateStr": "2026-12-19"}
        last = [
            {"id": "old", "status": "FINISH", "makeDateStr": "2026-12-20"},
            {"id": "next", "status": "RESERVE", "makeDateStr": "2026-12-20"},
        ]
        self.assertEqual(find_reservation_for_date(cur, last, "2026-12-19")["id"], "cur")
        self.assertEqual(find_reservation_for_date(cur, last, "2026-12-20")["id"], "next")
        self.assertIsNone(find_reservation_for_date(cur, last, "2026-12-22"))

        class FakeReservationClient:
            def __init__(self):
                self.calls = []

            def get_current_reservations(self):
                return cur, [{"id": "r2", "status": "RESERVE", "makeDateStr": "2026-12-20"}]

            def cancel_reservation(self, rid):
                self.calls.append(("cancel", rid))
                return {"status": True}

            def stop_reservation(self):
                self.calls.append(("stop", None))
                return {"status": True}

        c = FakeReservationClient()
        end_reservation_by_id(c, "cur")
        end_reservation_by_id(c, "r2")
        end_reservation_by_id(c, "unknown")
        self.assertEqual(c.calls, [("stop", None), ("cancel", "r2"), ("cancel", "unknown")])
        end_current_reservation(c, {"id": "r1", "status": "RESERVE"})
        self.assertEqual(c.calls[-1], ("cancel", "r1"))
        with self.assertRaises(ValueError):
            end_reservation_by_id(c, " ")

    def test_decrypt_hmac_key(self) -> None:
        plain = "super-secret-hmac-key".encode()
        padder = sym_padding.PKCS7(128).padder()
        padded = padder.update(plain) + padder.finalize()
        encryptor = Cipher(algorithms.AES(AES_KEY), modes.CBC(AES_IV)).encryptor()
        encrypted = encryptor.update(padded) + encryptor.finalize()
        self.assertEqual(decrypt_hmac_key(base64.b64encode(encrypted).decode()), plain.decode())


class ClientSessionTest(unittest.TestCase):
    class FakeResp:
        def __init__(self, status_code=200, payload=None, content_type="application/json", url="https://kjyy.ccnu.edu.cn/api", history=None):
            self.status_code = status_code
            self.payload = payload
            self.headers = {"Content-Type": content_type}
            self.url = url
            self.history = history or []

        def json(self):
            return self.payload

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    def _client_returning(self, resp):
        client = CCNULibraryClient()
        client.token = "fake-token"
        client.session.post = lambda *a, **k: resp
        return client

    def test_session_expired_variants_raise_permission_error(self) -> None:
        cases = [
            (200, {"status": False, "code": "20003"}),
            (200, {"status": False, "code": 20003, "message": "token访问过期"}),
            (200, {"status": False, "code": 401}),
            (200, {"status": False, "message": "登录已过期，请重新登录"}),
            (200, {"status": False, "msg": "token 已失效"}),
            (401, None),
            (403, None),
            (200, None, "text/html; charset=utf-8"),
        ]
        for case in cases:
            resp = self.FakeResp(*case)
            with self.assertRaises(PermissionError):
                self._client_returning(resp).api_post("/static/frontApi/user/getUserInfo", {})
        self.assertFalse(is_session_expired_response({"status": True}))
        self.assertFalse(is_session_expired_response({"status": False, "message": "座位已被预约"}))

    def test_refresh_session_updates_user_info(self) -> None:
        resp = self.FakeResp(payload={"status": True, "data": {"username": "u9", "fullName": "用户"}})
        client = self._client_returning(resp)
        self.assertEqual(client.refresh_session()["username"], "u9")
        self.assertEqual(client.user_info["fullName"], "用户")


class ConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "config.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_legacy_migration_and_accounts(self) -> None:
        config.write_config(
            {"username": "u1", "password": "p1", "preferred_seats": ["N2001"], "excluded_seats": ["N2003"]},
            self.path,
        )
        cfg = config.load_gui_config(self.path)
        self.assertEqual(cfg["accounts"][0]["preferred_seats"], ["N2001"])
        self.assertEqual(cfg["preferred_seats"], ["N2001"])
        accounts = config.normalize_accounts(
            [{"username": "u1", "password": "p1"}, {"username": "u1", "password": "p2"}, {"username": "u2", "enabled": False}]
        )
        self.assertEqual([a["username"] for a in accounts], ["u1", "u2"])
        self.assertFalse(accounts[1]["enabled"])

    def test_save_mirror_and_prefs(self) -> None:
        saved = config.save_gui_config(
            {
                "active_username": "u2",
                "campus": "main",
                "accounts": [
                    {"username": "u1", "password": "p1", "enabled": False, "preferred_seats": ["A1"]},
                    {"username": "u2", "password": "p2", "label": "二号", "enabled": True, "preferred_seats": ["B1"], "excluded_seats": ["B2"]},
                ],
            },
            self.path,
        )
        self.assertEqual((saved["username"], saved["preferred_seats"], saved["campus"]), ("u2", ["B1"], "main"))
        self.assertEqual(config.save_gui_config({"campus": "bad"}, self.path)["campus"], "nanhu")

        updated = config.update_account_prefs("u2", ["n9", "N9"], ["X1"], path=self.path)
        self.assertEqual(updated["preferred_seats"], ["n9"])
        u2 = next(a for a in updated["accounts"] if a["username"] == "u2")
        self.assertEqual((u2["preferred_seats"], u2["excluded_seats"]), (["n9"], ["X1"]))
        self.assertEqual(config.update_account_prefs("", ["A8"], [], path=self.path)["preferred_seats"], ["A8"])
        with self.assertRaises(ValueError):
            config.update_account_prefs("missing", [], [], path=self.path)

        acc = config.activate_account("u2", path=self.path)
        self.assertEqual(acc["label"], "二号")
        self.assertEqual(config.load_gui_config(self.path)["password"], "p2")
        with self.assertRaises(ValueError):
            config.activate_account("missing", path=self.path)

    def test_invalid_json_and_atomic_write(self) -> None:
        config.write_config({"username": "u1", "password": "p1"}, self.path)
        self.assertEqual([p.name for p in self.path.parent.iterdir() if p.name.endswith(".tmp")], [])
        self.path.write_text("{bad json", encoding="utf-8")
        with self.assertRaises(ValueError) as ctx:
            config.load_config(self.path)
        self.assertIn("不是合法的 JSON", str(ctx.exception))


class FakeClient:
    def __init__(self, free_seats=None, book_response=None, reservations=(None, [])):
        self.user_info = {"username": "u1", "fullName": "测试用户"}
        self.token = "fake-token"
        self.free_seats = [{"id": "s1", "label": "N2001"}] if free_seats is None else list(free_seats)
        self.book_response = book_response or {"status": True, "message": "ok"}
        self.reservations = reservations
        self.book_calls, self.stop_calls, self.cancel_calls = [], 0, []
        self.refresh_calls = 0
        self.refresh_error = None

    def check_captcha_required(self, timeout=None):
        return False

    def refresh_session(self):
        self.refresh_calls += 1
        if self.refresh_error is not None:
            raise self.refresh_error
        return self.user_info

    def get_free_seats(self, *_args, **_kwargs):
        return list(self.free_seats)

    def get_all_seats(self, *_args, **_kwargs):
        return list(self.free_seats)

    def book_seat(self, seat_id, make_date, start_min, end_min, cap_token="capToken", timeout=None):
        self.book_calls.append((seat_id, make_date, start_min, end_min))
        return self.book_response

    def get_current_reservations(self):
        return self.reservations

    def cancel_reservation(self, rid):
        self.cancel_calls.append(rid)
        return {"status": True, "message": "取消成功"}

    def stop_reservation(self):
        self.stop_calls += 1
        return {"status": True, "message": "已结束"}


class ManagerTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg_path = Path(self._tmp.name) / "config.json"
        self._orig_cfg_path = config.CONFIG_PATH
        config.CONFIG_PATH = self.cfg_path
        config.save_gui_config(
            {
                "active_username": "u1",
                "campus": "nanhu",
                "default_areas": ["2f-open"],
                "accounts": [{
                    "username": "u1", "password": "p1", "label": "主号",
                    "enabled": True, "preferred_seats": ["N2001"], "excluded_seats": [],
                }],
            },
            self.cfg_path,
        )
        self.manager = BookingTaskManager()
        self.notify_calls = []
        self._patch = mock.patch(
            "ccnu.gui.manager.notify_success",
            side_effect=lambda *a, **k: self.notify_calls.append(a),
        )
        self._patch.start()

    def tearDown(self) -> None:
        self._patch.stop()
        self.manager.stop_task()
        config.CONFIG_PATH = self._orig_cfg_path
        self._tmp.cleanup()

    def _use(self, fake: FakeClient) -> None:
        self.manager._login_account_with_retry = lambda *a, **k: fake  # type: ignore[method-assign]

    def _wait(self, timeout: float = 5.0) -> dict:
        if self.manager._task_thread is not None:
            self.manager._task_thread.join(timeout=timeout)
        return self.manager.get_state()

    def test_invalid_params_and_initial_state(self) -> None:
        self.assertEqual(self.manager.get_state()["status"], "idle")
        with self.assertRaises(ValueError):
            self.manager.start_booking_task({"date": "bad"}, is_snipe=False)
        with self.assertRaises(ValueError):
            self.manager.start_booking_task({"date": tomorrow_str(), "start": "now", "end": "22:00"}, is_snipe=False)

    def test_dry_run_then_real_booking(self) -> None:
        fake = FakeClient()
        self._use(fake)
        self.manager.start_booking_task(
            {"date": tomorrow_str(), "start": "08:00", "end": "22:00", "areas": ["2f-open"],
             "dry_run": True, "total_duration": 5, "interval": 0.02},
            is_snipe=False,
        )
        state = self._wait()
        self.assertEqual(state["status"], "success")
        self.assertIn("演练成功", state["summary"])
        self.assertEqual((fake.book_calls, self.notify_calls), ([], []))
        self.assertEqual([l["msg"] for l in state["logs"]].count(state["summary"]), 1)

        self.manager.start_booking_task(
            {"date": tomorrow_str(), "start": "08:00", "end": "22:00", "areas": ["2f-open"],
             "prefer": ["N2001"], "dry_run": False, "total_duration": 5, "interval": 0.02},
            is_snipe=False,
        )
        state = self._wait()
        self.assertEqual(state["status"], "success")
        self.assertEqual([c[0] for c in fake.book_calls], ["s1"])
        self.assertEqual(len(self.notify_calls), 1)

    def test_watch_limits_and_replacement(self) -> None:
        fake = FakeClient(free_seats=[{"id": "s1", "label": "N2001"}])
        self._use(fake)
        self.manager.start_booking_task(
            {"date": tomorrow_str(), "start": "08:00", "end": "22:00", "areas": ["2f-open"],
             "watch_targets": ["N2001"], "dry_run": True, "total_duration": 5000, "interval": 20},
            is_watch=True,
        )
        state = self._wait()
        self.assertEqual(state["status"], "success")
        self.assertEqual(self.manager.total_duration, 5000.0)
        logs = "\n".join(l["msg"] for l in state["logs"])
        self.assertIn("扫描间隔 20.0s", logs)
        self.assertIn("总时长 5000s", logs)

        cur = {"id": "r1", "status": "CHECK_IN", "seatLabel": "N1001", "makeDateStr": tomorrow_str()}
        fake = FakeClient(free_seats=[{"id": "s2", "label": "N2001"}], reservations=(cur, []))
        self._use(fake)
        self.manager.start_booking_task(
            {"date": tomorrow_str(), "start": "08:00", "end": "22:00", "areas": ["2f-open"],
             "watch_targets": ["N2001"], "dry_run": False, "total_duration": 5, "interval": 0.02},
            is_watch=True,
        )
        state = self._wait()
        self.assertEqual(state["status"], "success")
        self.assertIn("蹲点换座成功", state["summary"])
        self.assertEqual((fake.stop_calls, fake.cancel_calls, [c[0] for c in fake.book_calls]), (1, [], ["s2"]))

        cur_reserve = {"id": "r2", "status": "RESERVE", "seatLabel": "N1001", "makeDateStr": tomorrow_str()}
        fake = FakeClient(free_seats=[{"id": "s2", "label": "N2001"}], reservations=(None, [cur_reserve]))
        self._use(fake)
        self.manager.start_booking_task(
            {"date": tomorrow_str(), "start": "08:00", "end": "22:00", "areas": ["2f-open"],
             "watch_targets": ["N2001"], "dry_run": False, "total_duration": 5, "interval": 0.02},
            is_watch=True,
        )
        state = self._wait()
        self.assertEqual(state["status"], "success")
        self.assertEqual((fake.stop_calls, fake.cancel_calls), (0, ["r2"]))

    def test_watch_periodic_session_refresh(self) -> None:
        fake = FakeClient(free_seats=[])
        self._use(fake)
        with mock.patch("ccnu.gui.workers.SESSION_KEEPALIVE_INTERVAL", 0.02):
            self.manager.start_booking_task(
                {"date": tomorrow_str(), "start": "08:00", "end": "22:00", "areas": ["2f-open"],
                 "watch_targets": ["N2001"], "dry_run": True, "total_duration": 0, "interval": 0.02},
                is_watch=True,
            )
            deadline = time.monotonic() + 3.0
            while fake.refresh_calls == 0 and time.monotonic() < deadline:
                time.sleep(0.01)
            state = self.manager.stop_task()
            self.manager._task_thread.join(timeout=2.0)
        self.assertGreaterEqual(fake.refresh_calls, 1)
        self.assertEqual(state["status"], "stopped")
        logs = "\n".join(l["msg"] for l in state["logs"])
        self.assertIn("定时会话保活成功", logs)

    def test_watch_session_expired_triggers_relogin(self) -> None:
        old_fake = FakeClient(free_seats=[])
        old_fake.refresh_error = PermissionError("登录会话已过期")
        new_fake = FakeClient(free_seats=[])
        login_calls = []

        def fake_login(username, password, tag, force_relogin=False):
            login_calls.append(force_relogin)
            return new_fake if force_relogin else old_fake

        self.manager._login_account_with_retry = fake_login
        with mock.patch("ccnu.gui.workers.SESSION_KEEPALIVE_INTERVAL", 0.02):
            self.manager.start_booking_task(
                {"date": tomorrow_str(), "start": "08:00", "end": "22:00", "areas": ["2f-open"],
                 "watch_targets": ["N2001"], "dry_run": True, "total_duration": 0, "interval": 0.02},
                is_watch=True,
            )
            deadline = time.monotonic() + 3.0
            while new_fake.refresh_calls == 0 and time.monotonic() < deadline:
                time.sleep(0.01)
            state = self.manager.stop_task()
            self.manager._task_thread.join(timeout=2.0)
        logs = "\n".join(l["msg"] for l in state["logs"])
        self.assertIn("定时检查发现登录会话已过期", logs)
        self.assertIn("会话已自动续期成功", logs)
        self.assertIn(True, login_calls)

    def test_watch_expired_relogin_failure_stops_task(self) -> None:
        old_fake = FakeClient(free_seats=[])
        old_fake.refresh_error = PermissionError("会话已失效")

        def fake_login(username, password, tag, force_relogin=False):
            return old_fake if not force_relogin else None

        self.manager._login_account_with_retry = fake_login
        with mock.patch("ccnu.gui.workers.SESSION_KEEPALIVE_INTERVAL", 0.01):
            self.manager.start_booking_task(
                {"date": tomorrow_str(), "start": "08:00", "end": "22:00", "areas": ["2f-open"],
                 "watch_targets": ["N2001"], "dry_run": True, "total_duration": 0, "interval": 0.02},
                is_watch=True,
            )
            self.manager._task_thread.join(timeout=3.0)
        state = self.manager.get_state()
        self.assertEqual(state["status"], "failed")
        self.assertIn("会话过期且重新登录失败", state["summary"])
        logs = "\n".join(l["msg"] for l in state["logs"])
        self.assertIn("定时检查发现登录会话已过期", logs)

    def test_concurrent_task_and_stop(self) -> None:
        self._use(FakeClient(free_seats=[]))
        self.manager.start_booking_task(
            {"date": tomorrow_str(), "start": "08:00", "end": "22:00", "areas": ["2f-open"],
             "total_duration": 0, "interval": 0.05},
            is_snipe=False,
        )
        with self.assertRaises(RuntimeError):
            self.manager.start_booking_task({"date": tomorrow_str(), "start": "08:00", "end": "22:00"}, is_snipe=False)
        state = self.manager.stop_task()
        self.assertEqual((state["status"], state["summary"]), ("stopped", "任务已手动停止"))
        if self.manager._task_thread is not None:
            self.manager._task_thread.join(timeout=3.0)
            self.assertFalse(self.manager._task_thread.is_alive())

    def test_config_save_invalidates_client_and_prefs(self) -> None:
        self.manager._client = FakeClient()
        self.manager._client_username = "u1"
        self.manager.save_config({
            "active_username": "u1",
            "accounts": [{"username": "u1", "password": "new-pass", "label": "主号", "enabled": True}],
        })
        self.assertIsNone(self.manager._client)
        self.assertIsNone(self.manager._client_username)
        self.assertEqual(self.manager.active_username(), "")
        updated = self.manager.update_account_prefs("u1", ["N9"], ["N8"])
        self.assertEqual((updated["preferred_seats"], updated["excluded_seats"]), (["N9"], ["N8"]))


class ServerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = FakeClient()
        self.client.reservations = (
            {"id": "r1", "status": "CHECK_IN", "seatLabel": "N1001"},
            [{"id": "r2", "status": "RESERVE", "seatLabel": "N2001"}],
        )
        self.saved, self.stopped = [], 0
        client, manager = self.client, self

        class FakeManager:
            def load_config(self):
                return {"username": "u1", "accounts": [], "campus": "nanhu"}

            def active_username(self):
                return "u1"

            def with_client(self, fn):
                return fn(client)

            def get_state(self):
                return {"status": "idle", "logs": [], "telemetry": {}}

            def stop_task(self):
                manager.stopped += 1
                return {"status": "stopped", "logs": [], "telemetry": {}}

            def save_config(self, data):
                manager.saved.append(data)
                return {"username": "u1", "accounts": [], "default_areas": [], "campus": "nanhu"}

        self.manager = FakeManager()
        self.server = create_server(self.manager, host="127.0.0.1", port=0)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2.0)

    def _req(self, path: str, payload=None):
        data = None if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(
            self.base + path, data=data, method="POST" if payload is not None else "GET",
            headers={"Content-Type": "application/json"} if payload is not None else {},
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.headers.get("Content-Type", ""), resp.read()
        except urllib.error.HTTPError as err:
            try:
                return err.code, err.headers.get("Content-Type", ""), err.read()
            finally:
                err.close()

    def test_static_assets_and_traversal(self) -> None:
        status, ctype, body = self._req("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        html = body.decode()
        self.assertIn("/static/styles.css", html)
        self.assertIn("/static/app.js", html)

        status, ctype, _ = self._req("/static/styles.css")
        self.assertEqual((status, "text/css" in ctype), (200, True))
        status, ctype, body = self._req("/static/app.js")
        self.assertEqual((status, "javascript" in ctype, "endReservation" in body.decode()), (200, True, True))
        status, _, body = self._req("/static/%2e%2e/config.json")
        self.assertEqual(status, 404)
        self.assertFalse(json.loads(body.decode())["ok"])

    def test_api_routes(self) -> None:
        status, _, body = self._req("/api/config")
        data = json.loads(body.decode())
        self.assertEqual((status, data["active_username"], len(data["areas"])), (200, "u1", 25))

        status, _, body = self._req("/api/status")
        data = json.loads(body.decode())
        self.assertEqual((status, data["current_in_use"], data["current"]["id"]), (200, True, "r1"))

        status, _, body = self._req("/api/reservation/end", {"id": "r1"})
        self.assertEqual((status, json.loads(body.decode())["ok"], self.client.stop_calls), (200, True, 1))
        status, _, body = self._req("/api/reservation/end", {"id": "r2"})
        self.assertEqual((status, self.client.cancel_calls), (200, ["r2"]))
        status, _, body = self._req("/api/reservation/end", {})
        self.assertEqual(status, 400)
        self.assertIn("缺少预约 ID", json.loads(body.decode())["error"])

        status, _, body = self._req("/api/cancel", {"id": "r2"})
        self.assertEqual(status, 200)
        status, _, body = self._req("/api/task/state")
        self.assertEqual(json.loads(body.decode())["state"]["status"], "idle")
        status, _, body = self._req("/api/task/stop", {})
        self.assertEqual((status, self.stopped), (200, 1))
        status, _, body = self._req("/api/config", {"campus": "main"})
        self.assertEqual((status, self.saved[-1]["campus"]), (200, "main"))
        status, _, body = self._req("/api/not-exist")
        self.assertEqual((status, json.loads(body.decode())["ok"]), (404, False))

    def test_invalid_json_body(self) -> None:
        req = urllib.request.Request(
            self.base + "/api/config", data=b"{not json",
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        try:
            self.assertEqual(ctx.exception.code, 400)
            self.assertFalse(json.loads(ctx.exception.read().decode())["ok"])
        finally:
            ctx.exception.close()


if __name__ == "__main__":
    unittest.main()
