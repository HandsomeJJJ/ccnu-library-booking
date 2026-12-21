"""核心逻辑、配置、任务管理与 HTTP 服务的轻量测试（假客户端，不访问网络）。"""

from __future__ import annotations

import base64
import datetime as dt
import json
import re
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
from ccnu.gui.workers import consecutive_pair_label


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
        self.assertEqual(format_reservation_status("STOP"), "已结束")
        self.assertEqual(format_reservation_status("AWAY"), "暂离")
        self.assertEqual(format_reservation_status("SOMETHING_UNKNOWN"), "未知状态")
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
        self.assertFalse(is_reservation_in_use({"status": "STOP", "isSign": 1}))
        self.assertFalse(is_reservation_in_use({"status": "CANCEL", "isSign": 1}))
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

        g = config.update_global_prefs(["N1"], ["N2"], path=self.path)
        self.assertEqual((g["global_preferred_seats"], g["global_excluded_seats"]), (["N1"], ["N2"]))
        self.assertEqual(g["preferred_seats"], ["A8"])
        g2 = config.save_gui_config(
            {
                "accounts": g["accounts"],
                "active_username": "u2",
                "global_preferred_seats": ["N3"],
                "global_excluded_seats": ["N4"],
            },
            self.path,
        )
        self.assertEqual((g2["global_preferred_seats"], g2["global_excluded_seats"]), (["N3"], ["N4"]))
        self.assertEqual(config.load_gui_config(self.path)["global_preferred_seats"], ["N3"])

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
        with self.manager._lock:
            runtimes = list(self.manager._tasks.values())
        for runtime in runtimes:
            if runtime.thread is not None:
                runtime.thread.join(timeout=3.0)
        config.CONFIG_PATH = self._orig_cfg_path
        self._tmp.cleanup()

    def _use(self, fake: FakeClient) -> None:
        self.manager.login_shared_client = lambda username, password, force_relogin=False, failed_token=None: fake

    def _wait(self, timeout: float = 5.0) -> dict:
        with self.manager._lock:
            runtimes = list(self.manager._tasks.values())
        for runtime in runtimes:
            if runtime.thread is not None:
                runtime.thread.join(timeout=timeout)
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

    def test_book_mode_polls_areas_without_holding_seat(self) -> None:
        class PollingFake(FakeClient):
            def __init__(self) -> None:
                super().__init__(free_seats=[])
                self.free_calls = 0
                self.book_attempts = []

            def get_free_seats(self, *args, **kwargs):
                self.free_calls += 1
                if self.free_calls == 1:
                    return [{"id": "s1", "label": "N2001"}]
                return [{"id": "s2", "label": "N2002"}]

            def book_seat(self, seat_id, make_date, start_min, end_min, cap_token="capToken", timeout=None):
                self.book_attempts.append(seat_id)
                if seat_id == "s1":
                    return {"status": False, "message": "系统繁忙，请稍后再试"}
                self.book_calls.append((seat_id, make_date, start_min, end_min))
                return {"status": True, "message": "预约成功"}

        fake = PollingFake()
        self._use(fake)
        started = time.monotonic()
        self.manager.start_booking_task(
            {
                "date": tomorrow_str(), "start": "08:00", "end": "22:00",
                "areas": ["2f-open"], "dry_run": False,
                "total_duration": 5, "interval": 0.02,
            },
            is_snipe=False,
        )
        state = self._wait()
        elapsed = time.monotonic() - started
        self.assertEqual(state["tasks"]["book"]["status"], "success")
        self.assertEqual(fake.book_attempts, ["s1", "s2"])
        self.assertGreaterEqual(fake.free_calls, 2)
        self.assertLess(elapsed, 1.5)
        logs = "\n".join(l["msg"] for l in state["logs"])
        self.assertIn("轮询命中", logs)
        self.assertIn("立即重新轮询所选区域", logs)

    def test_preferred_seat_beats_selected_areas(self) -> None:
        open_area = resolve_areas(["2f-open"])[0]
        quiet_area = resolve_areas(["1f-quiet"])[0]
        config.save_gui_config(
            {
                "active_username": "u1",
                "campus": "nanhu",
                "default_areas": ["2f-open"],
                "accounts": [{
                    "username": "u1", "password": "p1", "label": "主号",
                    "enabled": True, "preferred_seats": ["自习间-5"], "excluded_seats": [],
                }],
            },
            self.cfg_path,
        )

        class AreaAwareFake(FakeClient):
            def __init__(self) -> None:
                super().__init__()
                self.layouts = {
                    quiet_area.room_id: [{"id": "q5", "label": "自习间-5"}],
                    open_area.room_id: [{"id": "o1", "label": "N2001"}],
                }
                self.free_by_room = {
                    quiet_area.room_id: list(self.layouts[quiet_area.room_id]),
                    open_area.room_id: list(self.layouts[open_area.room_id]),
                }

            def get_all_seats(self, room_id, timeout=None):
                return list(self.layouts.get(room_id, []))

            def get_free_seats(self, room_id, *args, **kwargs):
                return list(self.free_by_room.get(room_id, []))

        fake = AreaAwareFake()
        self._use(fake)
        base = {
            "date": tomorrow_str(), "start": "08:00", "end": "22:00",
            "areas": ["2f-open"], "dry_run": False, "total_duration": 5, "interval": 0.02,
        }
        # 优先座位在未勾选区域，也应先于所选区域尝试
        self.manager.start_booking_task(base)
        state = self._wait()
        self.assertEqual(state["tasks"]["book"]["status"], "success")
        self.assertEqual(fake.book_calls[0][0], "q5")
        logs = "\n".join(l["msg"] for l in state["logs"])
        self.assertIn("优先座位号跨区域优先（不受勾选区域限制）", logs)
        self.assertIn("南湖一楼静音自习间区域", logs)

        # 优先座位不可用时才回退到勾选的区域
        fake.book_calls.clear()
        fake.free_by_room[quiet_area.room_id] = []
        self.manager.start_booking_task(base)
        state = self._wait()
        self.assertEqual(state["tasks"]["book"]["status"], "success")
        self.assertEqual(fake.book_calls[0][0], "o1")

        # 蹲点同样先蹲优先座位所在区域（即使未勾选该区域）
        fake.book_calls.clear()
        fake.free_by_room[quiet_area.room_id] = list(fake.layouts[quiet_area.room_id])
        self.manager.start_booking_task(
            {**base, "watch_targets": [], "dry_run": True}, is_watch=True
        )
        state = self._wait()
        self.assertEqual(state["tasks"]["watch"]["status"], "success")
        logs = "\n".join(l["msg"] for l in state["logs"])
        self.assertIn("南湖一楼静音自习间区域 自习间-5", logs)

    def test_preferred_seat_order_across_areas(self) -> None:
        open_area = resolve_areas(["2f-open"])[0]
        quiet_area = resolve_areas(["1f-quiet"])[0]
        booth_area = resolve_areas(["2f-booth"])[0]
        config.save_gui_config(
            {
                "active_username": "u1",
                "campus": "nanhu",
                "default_areas": ["2f-open"],
                "accounts": [{
                    "username": "u1", "password": "p1", "label": "主号",
                    "enabled": True,
                    "preferred_seats": ["自习间-1", "K2063"],
                    "excluded_seats": [],
                }],
            },
            self.cfg_path,
        )

        class CrossAreaFake(FakeClient):
            def __init__(self) -> None:
                super().__init__()
                self.layouts = {
                    quiet_area.room_id: [
                        {"id": "q1", "label": "自习间-1"},
                        {"id": "q2", "label": "自习间-2"},
                    ],
                    booth_area.room_id: [{"id": "b1", "label": "K2063"}],
                    open_area.room_id: [{"id": "o1", "label": "N2001"}],
                }
                # 账号首选「自习间-1」被占；全局优先「自习间-2」空闲；
                # 账号次选「K2063」也空闲，应按账号优先顺序先选 K2063。
                self.free_by_room = {
                    quiet_area.room_id: [{"id": "q2", "label": "自习间-2"}],
                    booth_area.room_id: [{"id": "b1", "label": "K2063"}],
                    open_area.room_id: [{"id": "o1", "label": "N2001"}],
                }

            def get_all_seats(self, room_id, timeout=None):
                return list(self.layouts.get(room_id, []))

            def get_free_seats(self, room_id, *args, **kwargs):
                return list(self.free_by_room.get(room_id, []))

        fake = CrossAreaFake()
        self._use(fake)
        self.manager.start_booking_task(
            {
                "date": tomorrow_str(), "start": "08:00", "end": "22:00",
                "areas": ["2f-open"], "prefer": ["自习间-2"],
                "dry_run": False, "total_duration": 5, "interval": 0.02,
            }
        )
        state = self._wait()
        self.assertEqual(state["tasks"]["book"]["status"], "success")
        self.assertEqual(fake.book_calls[0][0], "b1")

    def test_consecutive_preferred_pair_order_across_areas(self) -> None:
        open_area = resolve_areas(["2f-open"])[0]
        quiet_area = resolve_areas(["1f-quiet"])[0]
        booth_area = resolve_areas(["2f-booth"])[0]
        config.save_gui_config(
            {
                "active_username": "u1",
                "campus": "nanhu",
                "default_areas": ["2f-open"],
                "accounts": [
                    {"username": "u1", "password": "p1", "label": "主号",
                     "enabled": True, "preferred_seats": ["Q2001", "K2063"], "excluded_seats": []},
                    {"username": "u2", "password": "p2", "label": "二号",
                     "enabled": True, "preferred_seats": [], "excluded_seats": []},
                ],
            },
            self.cfg_path,
        )

        class PairAreaFake(FakeClient):
            def __init__(self) -> None:
                super().__init__()
                self.layouts = {
                    quiet_area.room_id: [
                        {"id": "q1", "label": "Q2001"},
                        {"id": "q3", "label": "Q3001"},
                        {"id": "q4", "label": "Q3002"},
                    ],
                    booth_area.room_id: [
                        {"id": "k1", "label": "K2063"},
                        {"id": "k2", "label": "K2064"},
                    ],
                    open_area.room_id: [
                        {"id": "o1", "label": "N2001"},
                        {"id": "o2", "label": "N2002"},
                    ],
                }
                # 账号首选 Q2001 被占；全局优先 Q3001+Q3002 空闲；
                # 账号次选 K2063+K2064 也空闲，应先选账号自己的连号。
                self.free_by_room = {
                    quiet_area.room_id: [
                        {"id": "q3", "label": "Q3001"},
                        {"id": "q4", "label": "Q3002"},
                    ],
                    booth_area.room_id: list(self.layouts[booth_area.room_id]),
                    open_area.room_id: list(self.layouts[open_area.room_id]),
                }

            def get_all_seats(self, room_id, timeout=None):
                return list(self.layouts.get(room_id, []))

            def get_free_seats(self, room_id, *args, **kwargs):
                return list(self.free_by_room.get(room_id, []))

        fake1, fake2 = PairAreaFake(), PairAreaFake()
        fake1.user_info = {"username": "u1", "fullName": "主号"}
        fake2.user_info = {"username": "u2", "fullName": "二号"}
        by_user = {"u1": fake1, "u2": fake2}
        self.manager.login_shared_client = (
            lambda username, password, force_relogin=False, failed_token=None: by_user[username]
        )
        self.manager.start_booking_task(
            {
                "date": tomorrow_str(), "start": "08:00", "end": "22:00",
                "areas": ["2f-open"], "prefer": ["Q3001"],
                "accounts": ["u1", "u2"], "consecutive": True,
                "dry_run": False, "total_duration": 5, "interval": 0.02,
            }
        )
        state = self._wait()
        self.assertEqual(state["tasks"]["book"]["status"], "success")
        self.assertEqual([fake1.book_calls[0][0], fake2.book_calls[0][0]], ["k1", "k2"])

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
        self.assertEqual(self.manager.get_state()["tasks"]["watch"]["telemetry"]["total_duration"], 5000.0)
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
            runtime = self.manager._tasks["watch"]
            state = self.manager.stop_task()
            runtime.thread.join(timeout=2.0)
        self.assertGreaterEqual(fake.refresh_calls, 1)
        self.assertEqual(state["status"], "stopped")
        logs = "\n".join(l["msg"] for l in state["logs"])
        self.assertIn("定时会话保活成功", logs)

    def test_watch_session_expired_triggers_relogin(self) -> None:
        old_fake = FakeClient(free_seats=[])
        old_fake.refresh_error = PermissionError("登录会话已过期")
        new_fake = FakeClient(free_seats=[])
        login_calls = []

        def fake_login(username, password, force_relogin=False, failed_token=None):
            login_calls.append(force_relogin)
            return new_fake if force_relogin else old_fake

        self.manager.login_shared_client = fake_login
        with mock.patch("ccnu.gui.workers.SESSION_KEEPALIVE_INTERVAL", 0.02):
            self.manager.start_booking_task(
                {"date": tomorrow_str(), "start": "08:00", "end": "22:00", "areas": ["2f-open"],
                 "watch_targets": ["N2001"], "dry_run": True, "total_duration": 0, "interval": 0.02},
                is_watch=True,
            )
            deadline = time.monotonic() + 3.0
            while new_fake.refresh_calls == 0 and time.monotonic() < deadline:
                time.sleep(0.01)
            runtime = self.manager._tasks["watch"]
            state = self.manager.stop_task()
            runtime.thread.join(timeout=2.0)
        logs = "\n".join(l["msg"] for l in state["logs"])
        self.assertIn("定时检查发现登录会话已过期", logs)
        self.assertIn("会话已自动续期成功", logs)
        self.assertIn(True, login_calls)

    def test_watch_expired_relogin_failure_stops_task(self) -> None:
        old_fake = FakeClient(free_seats=[])
        old_fake.refresh_error = PermissionError("会话已失效")

        def fake_login(username, password, force_relogin=False, failed_token=None):
            return old_fake if not force_relogin else None

        self.manager.login_shared_client = fake_login
        with mock.patch("ccnu.gui.workers.SESSION_KEEPALIVE_INTERVAL", 0.01):
            self.manager.start_booking_task(
                {"date": tomorrow_str(), "start": "08:00", "end": "22:00", "areas": ["2f-open"],
                 "watch_targets": ["N2001"], "dry_run": True, "total_duration": 0, "interval": 0.02},
                is_watch=True,
            )
            self.manager._tasks["watch"].thread.join(timeout=3.0)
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
        runtime = self.manager._tasks["book"]
        state = self.manager.stop_task()
        self.assertEqual((state["status"], state["summary"]), ("stopped", "任务已手动停止"))
        runtime.thread.join(timeout=3.0)
        self.assertFalse(runtime.thread.is_alive())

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

    def test_consecutive_pair_label_rule(self) -> None:
        self.assertEqual(consecutive_pair_label("N2001"), "N2002")
        self.assertIsNone(consecutive_pair_label("N2002"))
        self.assertEqual(consecutive_pair_label("N2-001"), "N2-002")
        self.assertIsNone(consecutive_pair_label("A101B"))

    def _save_two_accounts_config(self) -> None:
        config.save_gui_config(
            {
                "active_username": "u1",
                "campus": "nanhu",
                "default_areas": ["2f-open"],
                "accounts": [
                    {"username": "u1", "password": "p1", "label": "主号",
                     "enabled": True, "preferred_seats": ["N2001"], "excluded_seats": []},
                    {"username": "u2", "password": "p2", "label": "二号",
                     "enabled": True, "preferred_seats": [], "excluded_seats": []},
                ],
            },
            self.cfg_path,
        )

    def test_consecutive_requires_exactly_two_accounts(self) -> None:
        self._save_two_accounts_config()
        base = {"date": tomorrow_str(), "start": "08:00", "end": "22:00",
                "areas": ["2f-open"], "consecutive": True, "dry_run": True,
                "total_duration": 5, "interval": 0.02}
        for accounts in (["u1"], ["u1", "u1"]):
            with self.assertRaises(ValueError) as ctx:
                self.manager.start_booking_task({**base, "accounts": accounts})
            self.assertIn("约连号", str(ctx.exception))

    def test_consecutive_booking_two_accounts(self) -> None:
        self._save_two_accounts_config()
        seats = [{"id": "s2", "label": "N2002"}, {"id": "s1", "label": "N2001"}, {"id": "s3", "label": "N2003"}]
        fake1 = FakeClient(free_seats=seats)
        fake1.user_info = {"username": "u1", "fullName": "主号"}
        fake1.token = "t1"
        fake2 = FakeClient(free_seats=seats)
        fake2.user_info = {"username": "u2", "fullName": "二号"}
        fake2.token = "t2"
        by_user = {"u1": fake1, "u2": fake2}
        self.manager.login_shared_client = (
            lambda username, password, force_relogin=False, failed_token=None: by_user[username]
        )
        base = {"date": tomorrow_str(), "start": "08:00", "end": "22:00",
                "areas": ["2f-open"], "accounts": ["u1", "u2"], "consecutive": True,
                "dry_run": True, "total_duration": 5, "interval": 0.02}

        self.manager.start_booking_task(base)
        state = self._wait()
        self.assertEqual(state["tasks"]["book"]["status"], "success")
        self.assertIn("N2001 + N2002", state["summary"])
        logs = "\n".join(l["msg"] for l in state["logs"])
        self.assertIn("约连号", logs)
        self.assertIn("演练成功", logs)
        self.assertEqual((fake1.book_calls, fake2.book_calls), ([], []))

        self.manager.start_booking_task({**base, "dry_run": False})
        state = self._wait()
        self.assertEqual(state["tasks"]["book"]["status"], "success")
        self.assertIn("连号", state["summary"])
        self.assertEqual(fake1.book_calls[0][0], "s1")
        self.assertEqual(fake2.book_calls[0][0], "s2")

    def test_multi_account_per_account_seat_prefs(self) -> None:
        config.save_gui_config(
            {
                "active_username": "u1",
                "campus": "nanhu",
                "default_areas": ["2f-open"],
                "accounts": [
                    {"username": "u1", "password": "p1", "label": "主号",
                     "enabled": True, "preferred_seats": ["N2001"], "excluded_seats": ["N2003"]},
                    {"username": "u2", "password": "p2", "label": "二号",
                     "enabled": True, "preferred_seats": ["N2003"], "excluded_seats": ["N2001"]},
                ],
            },
            self.cfg_path,
        )
        seats = [
            {"id": "s1", "label": "N2001"},
            {"id": "s2", "label": "N2002"},
            {"id": "s3", "label": "N2003"},
        ]
        fake1 = FakeClient(free_seats=seats)
        fake1.user_info = {"username": "u1", "fullName": "主号"}
        fake1.token = "t1"
        fake2 = FakeClient(free_seats=seats)
        fake2.user_info = {"username": "u2", "fullName": "二号"}
        fake2.token = "t2"
        by_user = {"u1": fake1, "u2": fake2}
        self.manager.login_shared_client = (
            lambda username, password, force_relogin=False, failed_token=None: by_user[username]
        )
        base = {
            "date": tomorrow_str(), "start": "08:00", "end": "22:00",
            "areas": ["2f-open"], "accounts": ["u1", "u2"],
            "dry_run": False, "total_duration": 5, "interval": 0.02,
        }
        self.manager.start_booking_task(base)
        state = self._wait()
        self.assertEqual(state["tasks"]["book"]["status"], "success")
        self.assertEqual(fake1.book_calls[0][0], "s1")
        self.assertEqual(fake2.book_calls[0][0], "s3")
        logs = "\n".join(l["msg"] for l in state["logs"])
        self.assertIn("[主号] 座位偏好: 优先 N2001 | 排除 N2003", logs)
        self.assertIn("[二号] 座位偏好: 优先 N2003 | 排除 N2001", logs)

        # 请求中携带的每个账号偏好优先于已保存配置
        fake1.book_calls.clear()
        fake2.book_calls.clear()
        self.manager.start_booking_task(
            {
                **base,
                "accounts": [
                    {"username": "u1", "preferred_seats": ["N2002"], "excluded_seats": ["N2001"]},
                    {"username": "u2", "preferred_seats": ["N2003"], "excluded_seats": ["N2001", "N2002"]},
                ],
            }
        )
        state = self._wait()
        self.assertEqual(state["tasks"]["book"]["status"], "success")
        self.assertEqual(fake1.book_calls[0][0], "s2")
        self.assertEqual(fake2.book_calls[0][0], "s3")

        # 账号自己的优先座位必须高于全局优先；账号未设置自己的优先时才回退全局
        fake1.book_calls.clear()
        fake2.book_calls.clear()
        self.manager.start_booking_task(
            {
                **base,
                "prefer": ["N2001"],
                "accounts": [
                    {"username": "u1", "preferred_seats": ["N2002"], "excluded_seats": []},
                    {"username": "u2", "preferred_seats": [], "excluded_seats": []},
                ],
            }
        )
        state = self._wait()
        self.assertEqual(state["tasks"]["book"]["status"], "success")
        self.assertEqual(fake1.book_calls[0][0], "s2")
        self.assertEqual(fake2.book_calls[0][0], "s1")
        logs = "\n".join(l["msg"] for l in state["logs"])
        self.assertIn("全局优先座位号（低于各账号自己的优先座位）: N2001", logs)
        self.assertIn("[主号] 座位偏好: 优先 N2002, N2001", logs)
        self.assertIn("[二号] 座位偏好: 优先 N2001", logs)

    def test_watch_uses_each_account_preferred_seat(self) -> None:
        self._save_two_accounts_config()
        seats = [
            {"id": "s1", "label": "N2001"},
            {"id": "s2", "label": "N2002"},
            {"id": "s3", "label": "N2003"},
        ]
        fake1 = FakeClient(free_seats=seats)
        fake1.user_info = {"username": "u1", "fullName": "主号"}
        fake1.token = "t1"
        fake2 = FakeClient(free_seats=seats)
        fake2.user_info = {"username": "u2", "fullName": "二号"}
        fake2.token = "t2"
        by_user = {"u1": fake1, "u2": fake2}
        self.manager.login_shared_client = (
            lambda username, password, force_relogin=False, failed_token=None: by_user[username]
        )
        self.manager.start_booking_task(
            {
                "date": tomorrow_str(), "start": "08:00", "end": "22:00",
                "areas": ["2f-open"],
                "prefer": ["N2001"],
                "accounts": [
                    {"username": "u1", "preferred_seats": ["N2002"], "excluded_seats": []},
                    {"username": "u2", "preferred_seats": ["N2003"], "excluded_seats": []},
                ],
                "dry_run": True, "total_duration": 5, "interval": 0.02,
            },
            is_watch=True,
        )
        state = self._wait()
        self.assertEqual(state["tasks"]["watch"]["status"], "success")
        logs = "\n".join(l["msg"] for l in state["logs"])
        self.assertIn("[主号] [演练成功] 检测到目标座位 南湖分馆二楼开敞座位区 N2002", logs)
        self.assertIn("[二号] [演练成功] 检测到目标座位 南湖分馆二楼开敞座位区 N2003", logs)

    def test_same_seat_rebook_ends_and_rebooks_same_seat(self) -> None:
        today = dt.date.today().isoformat()
        cur = {"id": "r1", "status": "CHECK_IN", "seatLabel": "N2001", "makeDateStr": today}
        fake = FakeClient(
            free_seats=[{"id": "s9", "label": "N2001"}],
            reservations=(cur, []),
        )
        self._use(fake)
        params = {
            "date": tomorrow_str(), "start": "08:00", "end": "22:00",
            "areas": ["2f-open"], "same_seat": True, "dry_run": False,
            "total_duration": 5, "interval": 0.02,
        }
        self.manager.start_booking_task(params, is_watch=True)
        state = self._wait()
        self.assertEqual(state["tasks"]["watch"]["status"], "success")
        self.assertIn("同座改约成功", state["summary"])
        self.assertEqual(fake.stop_calls, 1)
        self.assertEqual(fake.cancel_calls, [])
        self.assertEqual(fake.book_calls[0][0], "s9")
        self.assertEqual(fake.book_calls[0][1], tomorrow_str())
        logs = "\n".join(l["msg"] for l in state["logs"])
        self.assertIn("同座改约", logs)

        # 未开始的预约应走取消预约，再重约同一座位
        fake2 = FakeClient(
            free_seats=[{"id": "s8", "label": "N2001"}],
            reservations=({}, [{"id": "r2", "status": "RESERVE", "seatLabel": "N2001",
                                "makeDateStr": tomorrow_str()}]),
        )
        self._use(fake2)
        self.manager.start_booking_task(params, is_watch=True)
        state = self._wait()
        self.assertEqual(state["tasks"]["watch"]["status"], "success")
        self.assertEqual((fake2.stop_calls, fake2.cancel_calls), (0, ["r2"]))
        self.assertEqual(fake2.book_calls[0][0], "s8")

    def test_same_seat_dry_run_and_missing_reservation(self) -> None:
        fake = FakeClient(
            free_seats=[{"id": "s9", "label": "N2001"}],
            reservations=({"id": "r1", "status": "CHECK_IN", "seatLabel": "N2001",
                           "makeDateStr": tomorrow_str()}, []),
        )
        self._use(fake)
        base = {"date": tomorrow_str(), "start": "08:00", "end": "22:00",
                "areas": ["2f-open"], "same_seat": True, "dry_run": True,
                "total_duration": 5, "interval": 0.02}
        self.manager.start_booking_task(base, is_watch=True)
        state = self._wait()
        self.assertEqual(state["tasks"]["watch"]["status"], "success")
        self.assertIn("演练成功", state["summary"])
        self.assertEqual((fake.stop_calls, fake.cancel_calls, fake.book_calls), (0, [], []))

        fake2 = FakeClient(free_seats=[], reservations=(None, []))
        self._use(fake2)
        self.manager.start_booking_task({**base, "dry_run": False}, is_watch=True)
        state = self._wait()
        self.assertEqual(state["tasks"]["watch"]["status"], "failed")
        self.assertIn("未找到当前有效预约", state["summary"])

    def test_snipe_and_watch_run_concurrently(self) -> None:
        fake = FakeClient(free_seats=[])
        self._use(fake)
        self.manager.start_booking_task(
            {"date": tomorrow_str(), "start": "08:00", "end": "22:00", "areas": ["2f-open"],
             "at": "00:00:00", "total_duration": 0, "interval": 0.02},
            is_snipe=True,
        )
        self.manager.start_booking_task(
            {"date": tomorrow_str(), "start": "08:00", "end": "22:00", "areas": ["2f-open"],
             "watch_targets": ["N2001"], "dry_run": True, "total_duration": 0, "interval": 0.02},
            is_watch=True,
        )
        deadline = time.monotonic() + 2.0
        state = self.manager.get_state()
        modes = {l.get("mode") for l in state["logs"]}
        while not {"snipe", "watch"}.issubset(modes) and time.monotonic() < deadline:
            time.sleep(0.01)
            state = self.manager.get_state()
            modes = {l.get("mode") for l in state["logs"]}
        self.assertEqual(state["tasks"]["snipe"]["status"], "running")
        self.assertEqual(state["tasks"]["watch"]["status"], "running")
        self.assertTrue({"snipe", "watch"}.issubset(modes))

        # 只停止蹲点，定时抢座继续运行
        snipe_rt = self.manager._tasks["snipe"]
        watch_rt = self.manager._tasks["watch"]
        state = self.manager.stop_task("watch")
        self.assertEqual(state["tasks"]["watch"]["status"], "stopped")
        self.assertEqual(state["tasks"]["snipe"]["status"], "running")
        watch_rt.thread.join(timeout=3.0)
        self.assertFalse(watch_rt.thread.is_alive())
        state = self.manager.stop_task("snipe")
        self.assertEqual(state["tasks"]["snipe"]["status"], "stopped")
        snipe_rt.thread.join(timeout=3.0)
        self.assertFalse(snipe_rt.thread.is_alive())

    def test_shared_login_avoids_duplicate_relogin(self) -> None:
        created = []

        class FakeAuthClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.token = f"tok-{len(created) + 1}"
                created.append(self)

            def login_cas(self, username, password):
                self.user_info = {"username": username, "fullName": "测试"}
                return self.user_info

        with mock.patch("ccnu.gui.manager.CCNULibraryClient", FakeAuthClient):
            c1 = self.manager.login_shared_client("u1", "p1")
            c2 = self.manager.login_shared_client("u1", "p1")
            self.assertIs(c1, c2)
            c3 = self.manager.login_shared_client("u1", "p1", force_relogin=True, failed_token=c1.token)
            self.assertIsNot(c1, c3)
            c4 = self.manager.login_shared_client("u1", "p1", force_relogin=True, failed_token=c1.token)
            self.assertIs(c3, c4)
            self.assertEqual(len(created), 2)

    def test_logs_retained_recent_five_days(self) -> None:
        log_dir = Path(self._tmp.name) / "logs"
        log_dir.mkdir()
        today = dt.date.today()

        def write_day(day, msg):
            ts = dt.datetime.combine(day, dt.time(12, 0, 0)).isoformat(timespec="seconds")
            record = {"ts": ts, "time": "12:00:00", "level": "info", "mode": "watch", "msg": msg}
            (log_dir / f"{day.isoformat()}.log").write_text(
                json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8"
            )

        keep_days = [today - dt.timedelta(days=i) for i in range(5)]
        old_day = today - dt.timedelta(days=5)
        for i, day in enumerate(keep_days):
            write_day(day, f"keep-{i}")
        write_day(old_day, "too-old")

        manager = BookingTaskManager()
        self.assertFalse((log_dir / f"{old_day.isoformat()}.log").exists())
        self.assertTrue(all((log_dir / f"{d.isoformat()}.log").exists() for d in keep_days))
        msgs = [l["msg"] for l in manager.logs]
        self.assertIn("keep-0", msgs)
        self.assertNotIn("too-old", msgs)
        manager.add_log("新日志", "info", "snipe")
        self.assertEqual(manager.logs[-1]["mode"], "snipe")
        self.assertIn("新日志", (log_dir / f"{today.isoformat()}.log").read_text(encoding="utf-8"))


class ServerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = FakeClient()
        self.client.reservations = (
            {"id": "r1", "status": "CHECK_IN", "seatLabel": "N1001"},
            [{"id": "r2", "status": "RESERVE", "seatLabel": "N2001"}],
        )
        self.saved, self.stopped = [], []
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

            def stop_task(self, mode=None):
                manager.stopped.append(mode)
                return {"status": "stopped", "logs": [], "telemetry": {}, "tasks": {}}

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
        self.assertIn("snipeConsecutive", html)
        self.assertIn("bookConsecutive", html)
        self.assertIn(">约连号</span>", html)
        self.assertIn("watchSameSeat", html)
        self.assertIn(">同座改约</span>", html)
        self.assertIn("cancelEditAccountBtn", html)
        self.assertIn("全局优先座位号", html)
        self.assertIn("各账号自己的优先座位更优先", html)

        status, ctype, _ = self._req("/static/styles.css")
        self.assertEqual((status, "text/css" in ctype), (200, True))
        status, ctype, body = self._req("/static/app.js")
        js = body.decode()
        self.assertEqual((status, "javascript" in ctype, "endReservation" in js), (200, True, True))
        self.assertIn("editAccount(", js)
        self.assertIn("same_seat", js)
        self.assertIn("acct-pref-panel", js)
        self.assertIn("onAccountPrefsInput", js)
        self.assertIn("applyGlobalPrefsToInputs", js)
        self.assertIn("/api/global/prefs", js)
        self.assertIn("renderResvCard", js)
        self.assertIn("resv-action", js)
        self.assertIn("seatPickTargetSelect", html)
        self.assertIn("renderSeatPickTargetOptions", js)
        self.assertIn("accountPrefTagsHtml", js)
        self.assertIn("data-preset-start=\"10:30\"", html)
        self.assertIn("现在-22:00", html)
        self.assertNotIn("明天全天", html)
        self.assertIn("nextHalfHourLabel", js)
        self.assertIn("本部图书馆", html)
        self.assertIn("点击看座位号，优选和排除座位", html)
        self.assertNotIn("全部校区", html)
        self.assertNotIn("campusAll", js)
        status, _, body = self._req("/static/%2e%2e/config.json")
        self.assertEqual(status, 404)
        self.assertFalse(json.loads(body.decode())["ok"])

    def test_frontend_references_consistency(self) -> None:
        """前端引用的函数、DOM id 与事件处理器必须真实存在，防止删改后残留失效调用。"""
        web = Path(__file__).resolve().parent.parent / "web"
        html = (web / "index.html").read_text(encoding="utf-8")
        js = (web / "app.js").read_text(encoding="utf-8")

        ids_html = set(re.findall(r'(?<![\w-])id=["\']([^"\']+)["\']', html))
        ids_js = set(re.findall(r"getElementById\(['\"]([^'\"]+)['\"]\)", js))
        self.assertEqual(sorted(ids_js - ids_html), [])

        funcs = set(re.findall(r"(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\(", js))
        arrow_consts = set(re.findall(
            r"(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?"
            r"(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>",
            js,
        ))
        builtins = {
            "if", "for", "while", "switch", "catch", "function", "return", "typeof",
            "new", "await", "async", "var", "parseInt", "parseFloat", "String", "Number",
            "Array", "Object", "JSON", "Math", "Date", "Set", "Map", "Promise", "Error",
            "encodeURIComponent", "decodeURIComponent", "fetch", "setTimeout", "clearTimeout",
            "setInterval", "clearInterval", "confirm", "alert", "isNaN", "Boolean", "RegExp",
            "console", "requestAnimationFrame", "AudioContext", "document", "window",
            "stopPropagation",
        }
        defined = funcs | arrow_consts | builtins

        handlers = re.findall(
            r'on(?:click|change|input|submit)\s*=\s*"([^"]+)"', html + "\n" + js
        )
        missing_handlers = sorted({
            name
            for handler in handlers
            for name in re.findall(r"([A-Za-z_$][\w$]*)\s*\(", handler)
            if name not in defined
        })
        self.assertEqual(missing_handlers, [])

        called = set(re.findall(r"(?<![\w$.'\"])([A-Za-z_$][\w$]*)\s*\(", js))
        self.assertEqual(sorted(called - defined), [])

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
        self.assertEqual((status, self.stopped), (200, [None]))
        status, _, body = self._req("/api/task/stop", {"mode": "watch"})
        self.assertEqual((status, self.stopped), (200, [None, "watch"]))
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
