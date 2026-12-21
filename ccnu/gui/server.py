"""本地 Web GUI 的 HTTP 服务：静态资源与 JSON API 路由。"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional

from ..client import CCNULibraryClient
from ..core import (
    ALL_AREAS,
    MAIN_BUILDING_NAME,
    NANHU_BUILDING_NAME,
    RESERVATION_STATUS_MAP,
    end_reservation_by_id,
    is_reservation_in_use,
    normalize_future_start,
    parse_date,
    parse_time_to_minute,
)
from .manager import BookingTaskManager

BASE_DIR = Path(__file__).resolve().parents[2]
WEB_DIR = BASE_DIR / "web"
UI_HTML_PATH = WEB_DIR / "index.html"
DEFAULT_PORT = 18520

_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


def _area_summary(area: Any) -> Dict[str, Any]:
    return {
        "index": area.index,
        "alias": area.alias,
        "floor": area.floor,
        "name": area.name,
        "room_id": area.room_id,
        "campus": area.campus,
        "campus_name": NANHU_BUILDING_NAME if area.campus == "nanhu" else MAIN_BUILDING_NAME,
    }


class GuiHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: Any, manager: BookingTaskManager) -> None:
        self.manager = manager
        super().__init__(server_address, GuiRequestHandler)


class GuiRequestHandler(BaseHTTPRequestHandler):
    server: GuiHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, payload: Dict[str, Any], status: int = HTTPStatus.OK) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _send_file(self, file_path: Path) -> None:
        if not file_path.is_file():
            self._send_json({"ok": False, "error": "Not Found"}, HTTPStatus.NOT_FOUND)
            return
        raw = file_path.read_bytes()
        ctype = _CONTENT_TYPES.get(file_path.suffix.lower(), "application/octet-stream")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _resolve_static(self, rel_path: str) -> Optional[Path]:
        """解析 /static/ 下的相对路径，拒绝目录穿越。"""
        try:
            web_root = WEB_DIR.resolve()
            candidate = (web_root / rel_path).resolve()
            candidate.relative_to(web_root)
        except (ValueError, OSError):
            return None
        return candidate

    def _read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        body = self.rfile.read(length)
        return json.loads(body.decode("utf-8"))

    @property
    def manager(self) -> BookingTaskManager:
        return self.server.manager

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        try:
            if path in ("/", "/index.html"):
                self._send_file(UI_HTML_PATH)
                return

            if path.startswith("/static/"):
                rel = urllib.parse.unquote(path[len("/static/"):])
                target = self._resolve_static(rel)
                if target is None:
                    self._send_json({"ok": False, "error": "Not Found"}, HTTPStatus.NOT_FOUND)
                    return
                self._send_file(target)
                return

            if path == "/api/config":
                cfg = self.manager.load_config()
                self._send_json(
                    {
                        "ok": True,
                        "config": cfg,
                        "areas": [_area_summary(a) for a in ALL_AREAS],
                        "reservation_status_map": RESERVATION_STATUS_MAP,
                        "active_username": self.manager.active_username() or cfg.get("username", ""),
                    }
                )
                return

            if path == "/api/areas":
                date_str = parse_date(qs.get("date", ["today"])[0])
                start_raw = qs.get("start", ["now"])[0]
                end_raw = qs.get("end", ["22:00"])[0]
                start_min = parse_time_to_minute(start_raw, allow_now=True)
                end_min = parse_time_to_minute(end_raw, allow_now=False) if end_raw else 0
                start_min = normalize_future_start(date_str, start_min)

                def _fetch(client: CCNULibraryClient):
                    dates_info = client.get_building_floor_dates()
                    nanhu_rooms = client.get_nanhu_rooms(date_str, begin_minute=start_min, end_minute=end_min)
                    main_rooms = client.get_main_rooms(date_str, begin_minute=start_min, end_minute=end_min)
                    return dates_info.get("dates") or [], nanhu_rooms + main_rooms, client.user_info

                bookable_dates, rooms, user_info = self.manager.with_client(_fetch)
                by_id = {str(r.get("id")): r for r in rooms}
                result_areas = []
                for a in ALL_AREAS:
                    r = by_id.get(a.room_id, {})
                    item = _area_summary(a)
                    item["seat_total"] = r.get("seatTotal", a.seat_total)
                    item["seat_free"] = r.get("seatFree", 0)
                    result_areas.append(item)
                self._send_json(
                    {
                        "ok": True,
                        "date": date_str,
                        "bookable_dates": bookable_dates,
                        "areas": result_areas,
                        "user": {
                            "username": user_info.get("username", ""),
                            "fullName": user_info.get("fullName", ""),
                        },
                    }
                )
                return

            if path == "/api/seats":
                room_id = qs.get("room_id", [""])[0]
                date_str = parse_date(qs.get("date", ["today"])[0])
                start_min = parse_time_to_minute(qs.get("start", ["now"])[0], allow_now=True)
                end_min = parse_time_to_minute(qs.get("end", ["22:00"])[0], allow_now=False)
                start_min = normalize_future_start(date_str, start_min)

                def _fetch(client: CCNULibraryClient):
                    free_seats = client.get_free_seats(room_id, date_str, start_min, end_min)
                    try:
                        all_seats = client.get_all_seats(room_id)
                    except Exception:
                        all_seats = [
                            {"id": str(s.get("id")), "label": str(s.get("label", s.get("id")))}
                            for s in free_seats
                        ]
                    return all_seats, free_seats

                all_seats, free_seats = self.manager.with_client(_fetch)
                free_ids = {str(s.get("id")) for s in free_seats}
                # 以全量座位为准，标记每个座位当前是否空闲
                seats = [
                    {"id": str(s["id"]), "label": str(s["label"]), "free": str(s["id"]) in free_ids}
                    for s in all_seats
                ]
                self._send_json(
                    {
                        "ok": True,
                        "total": len(seats),
                        "free_count": sum(1 for s in seats if s["free"]),
                        "seats": seats,
                    }
                )
                return

            if path == "/api/status":
                cur, last = self.manager.with_client(lambda c: c.get_current_reservations())
                self._send_json(
                    {
                        "ok": True,
                        "current": cur,
                        "history": last,
                        "current_in_use": is_reservation_in_use(cur),
                    }
                )
                return

            if path == "/api/task/state":
                self._send_json({"ok": True, "state": self.manager.get_state()})
                return

            self._send_json({"ok": False, "error": "Not Found"}, HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        try:
            body = self._read_json()

            if path == "/api/config":
                saved = self.manager.save_config(body)
                self._send_json({"ok": True, "config": saved})
                return

            if path == "/api/account/switch":
                user_info = self.manager.switch_active_account(body.get("username", ""))
                self._send_json({"ok": True, "user": user_info, "active_username": user_info["username"]})
                return

            if path == "/api/account/prefs":
                saved = self.manager.update_account_prefs(
                    body.get("username", ""),
                    body.get("preferred_seats", []),
                    body.get("excluded_seats", []),
                )
                self._send_json({"ok": True, "config": saved})
                return

            if path == "/api/global/prefs":
                saved = self.manager.update_global_prefs(
                    body.get("preferred_seats", []),
                    body.get("excluded_seats", []),
                )
                self._send_json({"ok": True, "config": saved})
                return

            if path == "/api/task/book":
                state = self.manager.start_booking_task(body, is_snipe=False)
                self._send_json({"ok": True, "state": state})
                return

            if path == "/api/task/snipe":
                state = self.manager.start_booking_task(body, is_snipe=True)
                self._send_json({"ok": True, "state": state})
                return

            if path == "/api/task/watch":
                state = self.manager.start_booking_task(body, is_watch=True)
                self._send_json({"ok": True, "state": state})
                return

            if path == "/api/task/stop":
                state = self.manager.stop_task(body.get("mode") or None)
                self._send_json({"ok": True, "state": state})
                return

            if path == "/api/cancel":
                res_id = str(body.get("id", "")).strip()
                if not res_id:
                    raise ValueError("缺少预约 ID")
                res = self.manager.with_client(lambda c: c.cancel_reservation(res_id))
                if not res.get("status"):
                    raise RuntimeError(str(res.get("message") or res))
                self._send_json({"ok": True, "message": res.get("message") or "取消成功"})
                return

            if path == "/api/reservation/end":
                res_id = str(body.get("id", "")).strip()
                if not res_id:
                    raise ValueError("缺少预约 ID")
                res = self.manager.with_client(lambda c: end_reservation_by_id(c, res_id))
                if not res.get("status"):
                    raise RuntimeError(str(res.get("message") or res))
                self._send_json({"ok": True, "message": res.get("message") or "操作成功"})
                return

            if path == "/api/shutdown":
                self.manager.stop_task()
                self._send_json({"ok": True, "message": "服务即将关闭"})
                threading.Thread(target=_delayed_shutdown, args=(self.server,), daemon=True).start()
                return

            self._send_json({"ok": False, "error": "Not Found"}, HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)


def _delayed_shutdown(server: ThreadingHTTPServer) -> None:
    time.sleep(0.2)
    server.shutdown()


def create_server(
    manager: BookingTaskManager,
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT,
) -> GuiHTTPServer:
    return GuiHTTPServer((host, port), manager)


def is_port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def main() -> None:
    port = int(os.environ.get("CCNU_GUI_PORT", str(DEFAULT_PORT)))
    no_browser = "--no-browser" in sys.argv
    url = f"http://127.0.0.1:{port}"

    if is_port_in_use(port):
        print(f"图书馆预约助手已在运行: {url}")
        if not no_browser:
            webbrowser.open(url)
        return

    manager = BookingTaskManager()
    server = create_server(manager, port=port)
    print(f"华师图书馆预约助手已启动: {url}")
    print("按 Ctrl+C 或在网页右上角点击「退出服务」即可关闭。")

    if not no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        manager.stop_task()
        server.server_close()
        print("服务已关闭。")
