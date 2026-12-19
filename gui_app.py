#!/usr/bin/env python3
"""
华中师范大学图书馆（南湖分馆）图形化预约助手（本地 Web GUI）

核心特性：
- 强化 18:00 定时抢座：提前 30 秒登录预热 + 抗服务器卡顿/超时高频重试
- 单座坚持 + 自动换备选座：锁定目标座位后持续刷新重试，默认超过 20 秒仍未成功则自动切换备选座位或顺延下一优先区域
- 实时遥测状态：前端实时展示倒计时、当前锁定座位、单座坚持进度条、总耗时与重试次数
"""

from __future__ import annotations

import datetime as dt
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
from typing import Any, Dict, List, Optional, Set, Tuple

import requests

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import ccnu_seat as core  # noqa: E402

CONFIG_PATH = BASE_DIR / "config.json"
UI_HTML_PATH = BASE_DIR / "ui.html"
DEFAULT_PORT = 18520

def _clean_seat_codes(value: Any) -> List[str]:
    """清洗座位号列表：去空白、去重（不区分大小写），保持顺序。"""
    if not isinstance(value, (list, tuple)):
        return []
    out: List[str] = []
    seen: Set[str] = set()
    for item in value:
        s = str(item).strip()
        if s and s.upper() not in seen:
            seen.add(s.upper())
            out.append(s)
    return out


class BookingTaskManager:
    """管理登录态、后台抢座/预约任务、实时遥测与日志。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._client: Optional[core.CCNULibraryClient] = None
        self._client_username: Optional[str] = None
        self._task_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

        self.status: str = "idle"  # idle | waiting | running | success | failed | stopped
        self.mode: str = ""
        self.dry_run: bool = False
        self.summary: str = ""
        self.target_ts: Optional[float] = None
        self.logs: List[Dict[str, str]] = []

        # 实时抢座遥测字段
        self._reset_telemetry()

    def _reset_telemetry(self) -> None:
        self.current_area: str = ""
        self.current_seat: str = ""
        self.seat_start_mono: Optional[float] = None
        self.seat_timeout: float = 2.0
        self.run_start_mono: Optional[float] = None
        self.final_total_elapsed: float = 0.0
        self.total_duration: float = 120.0
        self.attempt_count: int = 0
        self.scan_count: int = 0
        self.switched_count: int = 0

    def add_log(self, msg: str, level: str = "info") -> None:
        ts = dt.datetime.now().strftime("%H:%M:%S")
        with self._lock:
            self.logs.append({"time": ts, "level": level, "msg": msg})
            if len(self.logs) > 400:
                self.logs = self.logs[-400:]

    def clear_logs(self) -> None:
        with self._lock:
            self.logs = []

    @staticmethod
    def _normalize_accounts(
        raw_accounts: Any,
        fallback_user: str = "",
        fallback_pass: str = "",
    ) -> List[Dict[str, Any]]:
        result: List[Dict[str, Any]] = []
        seen: Set[str] = set()
        if isinstance(raw_accounts, list):
            for item in raw_accounts:
                if not isinstance(item, dict):
                    continue
                uname = str(item.get("username", "")).strip()
                pwd = str(item.get("password", ""))
                if not uname or uname in seen:
                    continue
                seen.add(uname)
                label = str(item.get("label", "")).strip() or uname
                result.append({
                    "username": uname,
                    "password": pwd,
                    "label": label,
                    "enabled": bool(item.get("enabled", True)),
                    "preferred_seats": _clean_seat_codes(item.get("preferred_seats")),
                    "excluded_seats": _clean_seat_codes(item.get("excluded_seats")),
                })
        if not result and fallback_user and fallback_pass:
            result.append({
                "username": fallback_user,
                "password": fallback_pass,
                "label": fallback_user,
                "enabled": True,
                "preferred_seats": [],
                "excluded_seats": [],
            })
        return result

    def load_config(self) -> Dict[str, Any]:
        cfg = core.load_config(CONFIG_PATH)
        username = str(cfg.get("username", "")).strip()
        password = str(cfg.get("password", ""))
        legacy_preferred = _clean_seat_codes(cfg.get("preferred_seats"))
        legacy_excluded = _clean_seat_codes(cfg.get("excluded_seats"))

        raw_accounts = cfg.get("accounts")
        if not isinstance(raw_accounts, list):
            raw_accounts = []
            if username and password:
                raw_accounts = [{
                    "username": username, "password": password,
                    "label": username, "enabled": True,
                }]
        raw_accounts = [dict(a) if isinstance(a, dict) else a for a in raw_accounts]
        # 旧版配置只有顶层 preferred_seats/excluded_seats：迁移到主账户
        primary_user = username
        if not primary_user:
            primary_user = next(
                (
                    str(a.get("username", "")).strip()
                    for a in raw_accounts
                    if isinstance(a, dict) and str(a.get("username", "")).strip()
                ),
                "",
            )
        for a in raw_accounts:
            if not isinstance(a, dict) or str(a.get("username", "")).strip() != primary_user:
                continue
            a.setdefault("preferred_seats", legacy_preferred)
            a.setdefault("excluded_seats", legacy_excluded)

        accounts = self._normalize_accounts(raw_accounts, username, password)
        if not username and accounts:
            username = accounts[0]["username"]
            password = accounts[0]["password"]

        # 顶层字段作为主账户偏好的镜像，兼容旧版 CLI 读取
        primary = next((a for a in accounts if a["username"] == username), None)
        if primary is None and accounts:
            primary = accounts[0]
        preferred_seats = (
            list(primary.get("preferred_seats", [])) if primary else legacy_preferred
        )
        excluded_seats = (
            list(primary.get("excluded_seats", [])) if primary else legacy_excluded
        )
        return {
            "username": username,
            "password": password,
            "accounts": accounts,
            "default_areas": cfg.get("default_areas", ["2f-open", "2f-booth"]),
            "preferred_seats": preferred_seats,
            "excluded_seats": excluded_seats,
            "campus": cfg.get("campus", "nanhu"),
        }

    def save_config(self, data: Dict[str, Any]) -> Dict[str, Any]:
        cur = self.load_config()
        campus = str(data.get("campus", cur.get("campus", "nanhu"))).strip().lower()
        if campus not in ("nanhu", "main", "all"):
            campus = "nanhu"

        if "accounts" in data:
            accounts = self._normalize_accounts(data.get("accounts"))
            active_name = str(data.get("active_username") or data.get("username") or "").strip()
            primary = next((a for a in accounts if active_name and a["username"] == active_name), None)
            if primary is None:
                primary = next((a for a in accounts if a.get("enabled", True)), None) or (accounts[0] if accounts else None)
            username = primary["username"] if primary else str(data.get("username", cur["username"])).strip()
            password = primary["password"] if primary else str(data.get("password", cur["password"]))
        else:
            username = str(data.get("username", cur["username"])).strip()
            password = str(data.get("password", cur["password"]))
            accounts = [dict(a) for a in cur["accounts"]]
            if username and password:
                matched = False
                for a in accounts:
                    if a["username"] == username:
                        a["password"] = password
                        matched = True
                        break
                if not matched:
                    accounts.insert(0, {
                        "username": username, "password": password, "label": username,
                        "enabled": True, "preferred_seats": [], "excluded_seats": [],
                    })

        # 顶层字段镜像当前主账户偏好；未传 accounts 时允许直接更新主账户偏好（兼容旧调用）
        primary_acc = next((a for a in accounts if a["username"] == username), None)
        if primary_acc is None and accounts:
            primary_acc = accounts[0]
        if primary_acc is not None:
            if "accounts" not in data and "preferred_seats" in data:
                primary_acc["preferred_seats"] = _clean_seat_codes(data.get("preferred_seats"))
            if "accounts" not in data and "excluded_seats" in data:
                primary_acc["excluded_seats"] = _clean_seat_codes(data.get("excluded_seats"))
            preferred_seats = list(primary_acc.get("preferred_seats", []))
            excluded_seats = list(primary_acc.get("excluded_seats", []))
        else:
            preferred_seats = _clean_seat_codes(data.get("preferred_seats", cur["preferred_seats"]))
            excluded_seats = _clean_seat_codes(data.get("excluded_seats", cur["excluded_seats"]))

        new_cfg = {
            "username": username,
            "password": password,
            "accounts": accounts,
            "default_areas": list(data.get("default_areas", cur["default_areas"])),
            "preferred_seats": preferred_seats,
            "excluded_seats": excluded_seats,
            "campus": campus,
        }
        with CONFIG_PATH.open("w", encoding="utf-8") as f:
            json.dump(new_cfg, f, ensure_ascii=False, indent=2)
        with self._lock:
            if new_cfg["username"] != self._client_username or new_cfg["password"] != cur["password"]:
                self._client = None
                self._client_username = None
        return new_cfg

    def update_account_prefs(
        self,
        username: str,
        preferred_seats: Any,
        excluded_seats: Any,
    ) -> Dict[str, Any]:
        """保存指定账号的优选/排除座位号（自动保存用，不影响当前登录及其他字段）。"""
        cfg = self.load_config()
        uname = str(username or cfg.get("username") or "").strip()
        if not uname:
            raise ValueError("缺少账号学号")
        accounts = [dict(a) for a in cfg.get("accounts", [])]
        target = next((a for a in accounts if a["username"] == uname), None)
        if target is None:
            raise ValueError(f"未找到已保存账号 {uname}")
        target["preferred_seats"] = _clean_seat_codes(preferred_seats)
        target["excluded_seats"] = _clean_seat_codes(excluded_seats)

        new_cfg = {
            "username": cfg.get("username", ""),
            "password": cfg.get("password", ""),
            "accounts": accounts,
            "default_areas": list(cfg.get("default_areas", [])),
            "preferred_seats": list(cfg.get("preferred_seats", [])),
            "excluded_seats": list(cfg.get("excluded_seats", [])),
            "campus": cfg.get("campus", "nanhu"),
        }
        if uname == new_cfg["username"]:
            new_cfg["preferred_seats"] = list(target["preferred_seats"])
            new_cfg["excluded_seats"] = list(target["excluded_seats"])
        with CONFIG_PATH.open("w", encoding="utf-8") as f:
            json.dump(new_cfg, f, ensure_ascii=False, indent=2)
        return new_cfg

    def get_client(self, force_relogin: bool = False) -> core.CCNULibraryClient:
        cfg = self.load_config()
        candidates: List[Tuple[str, str]] = []
        seen_users: Set[str] = set()
        # 优先使用当前指定的主账号（cfg["username"]），再依次尝试其他已启用和已保存账户
        if cfg.get("username") and cfg.get("password"):
            seen_users.add(cfg["username"])
            candidates.append((cfg["username"], cfg["password"]))
        for acc in cfg.get("accounts", []):
            u, p = acc.get("username", ""), acc.get("password", "")
            if u and p and acc.get("enabled", True) and u not in seen_users:
                seen_users.add(u)
                candidates.append((u, p))
        for acc in cfg.get("accounts", []):
            u, p = acc.get("username", ""), acc.get("password", "")
            if u and p and u not in seen_users:
                seen_users.add(u)
                candidates.append((u, p))

        if not candidates:
            raise ValueError("请先在左侧「多账户管理与默认偏好设置」中添加学号和密码并保存")

        with self._lock:
            if (
                not force_relogin
                and self._client is not None
                and self._client.token
                and self._client_username in seen_users
            ):
                return self._client

        last_exc: Optional[Exception] = None
        for username, password in candidates:
            try:
                client = core.CCNULibraryClient()
                client.login_cas(username, password)
                with self._lock:
                    self._client = client
                    self._client_username = username
                return client
            except Exception as exc:
                last_exc = exc
        raise last_exc if last_exc else ValueError("无法登录任何已保存账户")

    def switch_active_account(self, username: str) -> Dict[str, Any]:
        target_user = str(username or "").strip()
        if not target_user:
            raise ValueError("缺少要切换的学号")
        cfg = self.load_config()
        acc = next((a for a in cfg.get("accounts", []) if a.get("username") == target_user), None)
        if not acc or not acc.get("password"):
            raise ValueError(f"未找到已保存账户 {target_user} 或缺少密码")

        client = core.CCNULibraryClient()
        info = client.login_cas(acc["username"], acc["password"])
        with self._lock:
            self._client = client
            self._client_username = acc["username"]

        # 同步将主账号切换为该账户，刷新后仍保持当前视角；顶层偏好镜像该账户
        new_cfg = dict(cfg)
        new_cfg["username"] = acc["username"]
        new_cfg["password"] = acc["password"]
        new_cfg["preferred_seats"] = list(acc.get("preferred_seats", []))
        new_cfg["excluded_seats"] = list(acc.get("excluded_seats", []))
        with CONFIG_PATH.open("w", encoding="utf-8") as f:
            json.dump(new_cfg, f, ensure_ascii=False, indent=2)

        return {
            "username": info.get("username") or acc["username"],
            "fullName": info.get("fullName") or acc.get("label") or acc["username"],
            "label": acc.get("label") or acc["username"],
            "preferred_seats": list(acc.get("preferred_seats", [])),
            "excluded_seats": list(acc.get("excluded_seats", [])),
        }

    def with_client(self, fn):
        client = self.get_client(force_relogin=False)
        try:
            return fn(client)
        except PermissionError:
            client = self.get_client(force_relogin=True)
            return fn(client)

    def get_state(self) -> Dict[str, Any]:
        with self._lock:
            now_mono = time.monotonic()
            seat_elapsed = (
                max(0.0, now_mono - self.seat_start_mono)
                if (self.status == "running" and self.seat_start_mono is not None)
                else 0.0
            )
            total_elapsed = (
                max(0.0, now_mono - self.run_start_mono)
                if (self.status == "running" and self.run_start_mono is not None)
                else self.final_total_elapsed
            )
            user = None
            if self._client and self._client.user_info:
                user = {
                    "username": self._client.user_info.get("username", ""),
                    "fullName": self._client.user_info.get("fullName", ""),
                }
            return {
                "status": self.status,
                "mode": self.mode,
                "summary": self.summary,
                "target_ts": self.target_ts,
                "server_ts": time.time(),
                "user": user,
                "telemetry": {
                    "current_area": self.current_area,
                    "current_seat": self.current_seat,
                    "seat_elapsed": round(seat_elapsed, 1),
                    "seat_timeout": self.seat_timeout,
                    "total_elapsed": round(total_elapsed, 1),
                    "total_duration": self.total_duration,
                    "attempt_count": self.attempt_count,
                    "scan_count": self.scan_count,
                    "switched_count": self.switched_count,
                },
                "logs": list(self.logs),
            }

    def stop_task(self) -> Dict[str, Any]:
        with self._lock:
            self._stop_event.set()
            if self.status in ("waiting", "running"):
                if self.run_start_mono is not None:
                    self.final_total_elapsed = max(0.0, time.monotonic() - self.run_start_mono)
                self.status = "stopped"
                self.target_ts = None
                self.seat_start_mono = None
                self.summary = "任务已手动停止"
                self.add_log("用户手动停止了当前任务", "warn")
        return self.get_state()

    def start_booking_task(
        self, params: Dict[str, Any], is_snipe: bool = False, is_watch: bool = False
    ) -> Dict[str, Any]:
        with self._lock:
            if self._task_thread and self._task_thread.is_alive():
                raise RuntimeError("当前已有正在运行的预约/抢座任务，请先点击「停止任务」")

            make_date = core.parse_date(str(params.get("date", "tomorrow" if is_snipe else "today")))
            start_min = core.parse_time_to_minute(
                str(params.get("start", "08:00" if is_snipe else "now")), allow_now=True
            )
            end_min = core.parse_time_to_minute(str(params.get("end", "22:00")), allow_now=False)
            core.validate_booking_time(make_date, start_min, end_min)

            cfg = self.load_config()
            area_specs = params.get("areas") or cfg.get("default_areas") or ["2f-open", "2f-booth"]
            areas = core.resolve_areas(area_specs)
            active_acc = next(
                (a for a in cfg.get("accounts", []) if a["username"] == cfg.get("username")),
                None,
            )
            if params.get("prefer") is not None:
                preferred = _clean_seat_codes(params.get("prefer"))
            elif active_acc is not None:
                preferred = list(active_acc.get("preferred_seats", []))
            else:
                preferred = _clean_seat_codes(cfg.get("preferred_seats"))
            # 蹲点目标座位：优先使用专门的 watch_targets，否则回退到 prefer
            watch_targets = _clean_seat_codes(params.get("watch_targets"))
            if not watch_targets:
                watch_targets = list(preferred)
            raw_exclude = params.get("exclude")
            if raw_exclude is None:
                if active_acc is not None:
                    raw_exclude = active_acc.get("excluded_seats", [])
                else:
                    raw_exclude = cfg.get("excluded_seats", [])
            excluded = _clean_seat_codes(raw_exclude)
            dry_run = bool(params.get("dry_run", False))

            # 解析本次要抢座的账户列表
            saved_by_user = {a["username"]: a for a in cfg.get("accounts", [])}
            req_accounts = params.get("accounts")
            selected_accounts: List[Dict[str, Any]] = []
            if req_accounts is not None:
                for item in req_accounts:
                    if isinstance(item, dict):
                        uname = str(item.get("username", "")).strip()
                        pwd = str(item.get("password", "")) or (saved_by_user.get(uname, {}).get("password", ""))
                        lbl = str(item.get("label", "")).strip() or (saved_by_user.get(uname, {}).get("label", uname))
                        if uname and pwd:
                            selected_accounts.append({"username": uname, "password": pwd, "label": lbl})
                    else:
                        uname = str(item).strip()
                        if uname in saved_by_user and saved_by_user[uname].get("password"):
                            selected_accounts.append(saved_by_user[uname])
                if not selected_accounts:
                    raise ValueError("请至少勾选 1 个已配置学号和密码的账户")
            else:
                selected_accounts = [a for a in cfg.get("accounts", []) if a.get("enabled", True) and a.get("password")]
                if not selected_accounts and cfg.get("username") and cfg.get("password"):
                    selected_accounts = [{"username": cfg["username"], "password": cfg["password"], "label": cfg["username"]}]
                if not selected_accounts:
                    raise ValueError("请先在左侧「账号与默认偏好设置」中添加并勾选至少 1 个账户")

            # 抗卡顿抢座参数（total_duration=0 表示一直持续扫描，直至约到或手动停止）
            seat_timeout = max(0.5, min(10.0, float(params.get("seat_timeout", 2.0))))
            raw_dur = params.get("total_duration", 120.0 if is_snipe else 0.0)
            dur_val = 0.0 if (raw_dur is None or str(raw_dur).strip() == "") else float(raw_dur)
            total_duration = 0.0 if dur_val <= 0 else max(5.0, min(900.0, dur_val))
            interval = max(0.02, min(5.0, float(params.get("interval", 0.05))))
            req_timeout = max(0.5, min(10.0, float(params.get("req_timeout", 2.0))))

            target_dt: Optional[dt.datetime] = None
            if is_snipe:
                target_dt = core.parse_at_time(params.get("at", "18:00:00"))

            self._stop_event.clear()
            self.clear_logs()
            self._reset_telemetry()
            self.seat_timeout = seat_timeout
            self.total_duration = total_duration
            self.mode = "watch" if is_watch else ("snipe" if is_snipe else "book")
            self.dry_run = dry_run
            self.status = "waiting" if (target_dt and target_dt > dt.datetime.now()) else "running"
            self.target_ts = target_dt.timestamp() if target_dt else None
            acct_desc = "、".join(a.get("label") or a["username"] for a in selected_accounts)
            mode_label = {"watch": "蹲点换座", "snipe": "定时抢座", "book": "立即预约"}[self.mode]
            self.summary = (
                f"[{mode_label}][{len(selected_accounts)}人: {acct_desc}] {make_date} "
                f"{core.format_minute(start_min)}-{core.format_minute(end_min)} | "
                + " -> ".join(a.name for a in areas)
            )
            if is_watch and watch_targets:
                self.summary += f" | 蹲目标: {', '.join(watch_targets)}"

            self._task_thread = threading.Thread(
                target=self._run_worker,
                args=(
                    selected_accounts,
                    areas,
                    make_date,
                    start_min,
                    end_min,
                    preferred,
                    excluded,
                    seat_timeout,
                    total_duration,
                    interval,
                    req_timeout,
                    dry_run,
                    target_dt,
                    watch_targets,
                ),
                daemon=True,
            )
            self._task_thread.start()

        return self.get_state()

    def _run_worker(
        self,
        selected_accounts: List[Dict[str, Any]],
        areas: List[core.AreaInfo],
        make_date: str,
        start_min: int,
        end_min: int,
        preferred: List[str],
        excluded: List[str],
        seat_timeout: float,
        total_duration: float,
        interval: float,
        req_timeout: float,
        dry_run: bool,
        target_dt: Optional[dt.datetime],
        watch_targets: List[str],
    ) -> None:
        try:
            acct_names = "、".join(
                f"{a.get('label') or a['username']}({a['username']})" for a in selected_accounts
            )
            self.add_log(
                f"任务启动 | 参战账户({len(selected_accounts)}人): {acct_names}"
                + (" | [演练模式]" if dry_run else "")
            )
            self.add_log(
                f"目标日期: {make_date} | 时段: {core.format_minute(start_min)}-{core.format_minute(end_min)}"
            )
            self.add_log("区域优先级: " + " → ".join(a.name for a in areas))
            if preferred:
                self.add_log("优先座位号: " + ", ".join(preferred))
            if excluded:
                self.add_log("排除座位号(永不选): " + ", ".join(excluded))
            dur_label = "持续扫描（直至成功或手动停止）" if total_duration <= 0 else f"{total_duration:.0f}s"
            if self.mode == "watch":
                target_desc = "、".join(watch_targets) if watch_targets else "所选区域任意空位"
                self.add_log(
                    f"[蹲点模式] 目标座位: {target_desc} | 一旦出现即结束当前座位并改约 | "
                    f"扫描间隔 {interval}s | 请求超时 {req_timeout}s | 总时长 {dur_label}"
                )
            else:
                self.add_log(
                    f"抗卡顿策略: 单座坚持 {seat_timeout:.1f}s 后自动换备选座 | "
                    f"总时长 {dur_label} | 刷新间隔 {interval}s | 请求超时 {req_timeout}s"
                )

            # 1. 若有定时开抢时刻，先统一等待至开抢前 30 秒，再并发登录预热
            if target_dt and dt.datetime.now() < target_dt:
                pre_dt = target_dt - dt.timedelta(seconds=30)
                if dt.datetime.now() < pre_dt:
                    self.add_log(
                        f"定时等待中，将于 {pre_dt.strftime('%H:%M:%S')} 自动并发登录预热，"
                        f"{target_dt.strftime('%H:%M:%S')} 准点开抢..."
                    )
                    while not self._stop_event.is_set():
                        rem = (pre_dt - dt.datetime.now()).total_seconds()
                        if rem <= 0:
                            break
                        self._stop_event.wait(min(rem, 0.5))

                if self._stop_event.is_set():
                    return

            with self._lock:
                if not target_dt or dt.datetime.now() >= target_dt:
                    self.status = "running"
                    self.target_ts = None
                    self.run_start_mono = time.monotonic()

            # 2. 为每个勾选账户启动独立线程并发登录预热与抢座（共享 claimed_seat_ids 避免同批撞座）
            claimed_seat_ids: Set[str] = set()
            results: Dict[str, Tuple[bool, str]] = {}
            results_lock = threading.Lock()
            workers: List[threading.Thread] = []

            def _account_entry(acc: Dict[str, Any]) -> None:
                uname = acc["username"]
                if self.mode == "watch":
                    ok, msg = self._run_watch_single_account(
                        account=acc,
                        areas=areas,
                        make_date=make_date,
                        start_min=start_min,
                        end_min=end_min,
                        watch_targets=watch_targets,
                        excluded=excluded,
                        total_duration=total_duration,
                        interval=interval,
                        req_timeout=req_timeout,
                        dry_run=dry_run,
                        claimed_seat_ids=claimed_seat_ids,
                    )
                else:
                    ok, msg = self._run_single_account(
                        account=acc,
                        areas=areas,
                        make_date=make_date,
                        start_min=start_min,
                        end_min=end_min,
                        preferred=preferred,
                        excluded=excluded,
                        seat_timeout=seat_timeout,
                        total_duration=total_duration,
                        interval=interval,
                        req_timeout=req_timeout,
                        dry_run=dry_run,
                        target_dt=target_dt,
                        claimed_seat_ids=claimed_seat_ids,
                    )
                with results_lock:
                    results[uname] = (ok, msg)

            for acc in selected_accounts:
                t = threading.Thread(target=_account_entry, args=(acc,), daemon=True)
                workers.append(t)
                t.start()

            for t in workers:
                t.join()

            if self._stop_event.is_set():
                return

            if len(selected_accounts) == 1:
                uname = selected_accounts[0]["username"]
                ok, msg = results.get(uname, (False, "任务未返回结果"))
                self._finish("success" if ok else "failed", msg, "success" if ok else "warn")
                return

            ok_list = [a for a in selected_accounts if results.get(a["username"], (False, ""))[0]]
            fail_list = [a for a in selected_accounts if not results.get(a["username"], (False, ""))[0]]
            summary_parts = [f"多账户完成：{len(ok_list)}/{len(selected_accounts)} 人预约成功"]
            if fail_list:
                fail_names = "、".join(a.get("label") or a["username"] for a in fail_list)
                summary_parts.append(f"未成功: {fail_names}")
            final_msg = " | ".join(summary_parts)
            self._finish(
                "success" if ok_list else "failed",
                final_msg,
                "success" if len(ok_list) == len(selected_accounts) else "warn",
            )
        except Exception as exc:
            if not self._stop_event.is_set():
                self._finish("failed", f"执行出错: {exc}", "error")

    def _login_account_with_retry(
        self,
        username: str,
        password: str,
        tag: str,
        force_relogin: bool = False,
    ) -> Optional[core.CCNULibraryClient]:
        for attempt in range(1, 5):
            if self._stop_event.is_set():
                return None
            try:
                if not force_relogin and attempt == 1:
                    with self._lock:
                        if (
                            self._client is not None
                            and self._client.token
                            and self._client_username == username
                        ):
                            return self._client
                client = core.CCNULibraryClient()
                client.login_cas(username, password)
                return client
            except ValueError as exc:
                self.add_log(f"[{tag}] 登录失败: {exc}", "error")
                return None
            except Exception as exc:
                self.add_log(f"[{tag}] 登录第 {attempt}/4 次失败（可能网络繁忙）: {exc}", "warn")
                self._stop_event.wait(1.0)
        self.add_log(f"[{tag}] 多次尝试登录失败，请检查校园网连接或账号密码", "error")
        return None

    def _run_single_account(
        self,
        account: Dict[str, Any],
        areas: List[core.AreaInfo],
        make_date: str,
        start_min: int,
        end_min: int,
        preferred: List[str],
        excluded: List[str],
        seat_timeout: float,
        total_duration: float,
        interval: float,
        req_timeout: float,
        dry_run: bool,
        target_dt: Optional[dt.datetime],
        claimed_seat_ids: Set[str],
    ) -> Tuple[bool, str]:
        username = account["username"]
        password = account["password"]
        tag = account.get("label") or username

        # 1. 登录预热
        if target_dt and dt.datetime.now() < target_dt:
            self.add_log(f"[{tag}] 开始提前登录预热（建立 HTTPS 长连接）...")
            client = self._login_account_with_retry(username, password, tag)
            if client is None or self._stop_event.is_set():
                return False, f"[{tag}] 登录失败"
            self.add_log(
                f"[{tag}] 登录预热成功: {client.user_info.get('fullName', '')} ({username})",
                "success",
            )
            while not self._stop_event.is_set():
                rem = (target_dt - dt.datetime.now()).total_seconds()
                if rem <= 0:
                    break
                if rem > 0.5:
                    self._stop_event.wait(min(rem - 0.2, 0.2))
                else:
                    time.sleep(0.01)
            if self._stop_event.is_set():
                return False, f"[{tag}] 已停止"
            self.add_log(f"[{tag}] 到达开抢时刻，全速抢座开始！", "info")
        else:
            if target_dt is not None:
                self.add_log(f"[{tag}] 开抢时刻 {target_dt.strftime('%H:%M:%S')} 已过，立即开始抢座！", "info")
            self.add_log(f"[{tag}] 正在校验登录状态...")
            client = self._login_account_with_retry(username, password, tag)
            if client is None or self._stop_event.is_set():
                return False, f"[{tag}] 登录失败"
            self.add_log(f"[{tag}] 已登录: {client.user_info.get('fullName', '')} ({username})")

        with self._lock:
            self.status = "running"
            self.target_ts = None
            if self.run_start_mono is None:
                self.run_start_mono = time.monotonic()

        # 2. 抢座主循环
        run_deadline = float("inf") if total_duration <= 0 else (time.monotonic() + total_duration)
        tried_seat_ids: Set[str] = set()
        captcha_checked = False
        last_empty_log_mono = 0.0

        while not self._stop_event.is_set() and time.monotonic() < run_deadline:
            if not captcha_checked:
                try:
                    if client.check_captcha_required(timeout=req_timeout):
                        msg = f"[{tag}] 系统当前要求滑块验证码（高峰期风控），请在浏览器中手动完成验证。"
                        self.add_log(msg, "warn")
                        return False, msg
                    captcha_checked = True
                except PermissionError:
                    self.add_log(f"[{tag}] 会话过期 (20003)，正在自动重新登录...", "warn")
                    new_client = self._login_account_with_retry(username, password, tag, force_relogin=True)
                    if new_client is None:
                        return False, f"[{tag}] 重新登录失败"
                    client = new_client
                    continue
                except Exception as exc:
                    self.add_log(f"[{tag}] 检查风控状态超时/繁忙（继续尝试查座）: {exc}", "warn")

            with self._lock:
                self.scan_count += 1
                cur_scans = self.scan_count
                blocked_ids = set(tried_seat_ids) | set(claimed_seat_ids)

            try:
                pick = self._find_next_seat(
                    client, areas, make_date, start_min, end_min, preferred, excluded, blocked_ids, req_timeout
                )
            except PermissionError:
                self.add_log(f"[{tag}] 扫描空位时会话过期 (20003)，正在自动重新登录...", "warn")
                new_client = self._login_account_with_retry(username, password, tag, force_relogin=True)
                if new_client is None:
                    return False, f"[{tag}] 重新登录失败"
                client = new_client
                continue

            if pick is None:
                now_m = time.monotonic()
                if tried_seat_ids:
                    self.add_log(f"[{tag}] 本轮候选座位均已尝试，清空冷却列表重新全量刷新空位...", "warn")
                    tried_seat_ids.clear()
                elif now_m - last_empty_log_mono >= 3.0:
                    self.add_log(f"[{tag}] 已扫描 {cur_scans} 轮，当前暂无空位或服务器繁忙，持续刷新中...", "info")
                    last_empty_log_mono = now_m
                self._stop_event.wait(interval)
                continue

            area, seat = pick
            seat_id = str(seat["id"])
            seat_label = str(seat.get("label", seat_id))

            # 原子占位，避免同一批次其他账户同时抢同一个座位
            with self._lock:
                if seat_id in claimed_seat_ids:
                    tried_seat_ids.add(seat_id)
                    continue
                claimed_seat_ids.add(seat_id)
                self.current_area = area.name
                self.current_seat = f"{tag}:{seat_label}"
                seat_start = time.monotonic()
                self.seat_start_mono = seat_start

            seat_deadline = min(run_deadline, seat_start + seat_timeout)
            self.add_log(
                f"[{tag}] 锁定目标: [{area.name}] 座位 {seat_label}（最多坚持 {seat_timeout:.1f}s，超时自动换备选座）",
                "info",
            )

            if dry_run:
                msg = (
                    f"[{tag}] [演练成功] 已锁定 {area.name} 座位 {seat_label} "
                    f"({make_date} {core.format_minute(start_min)}-{core.format_minute(end_min)})"
                )
                self.add_log(msg, "success")
                return True, msg

            seat_try = 0
            seat_taken_early = False
            booked_ok = False
            try:
                while not self._stop_event.is_set() and time.monotonic() < seat_deadline:
                    rem_seat = seat_deadline - time.monotonic()
                    if rem_seat <= 0:
                        break
                    eff_timeout = max(0.3, min(req_timeout, rem_seat))
                    seat_try += 1
                    with self._lock:
                        self.attempt_count += 1
                        total_tries = self.attempt_count

                    try:
                        res = client.book_seat(
                            seat_id, make_date, start_min, end_min, timeout=eff_timeout
                        )
                        if res.get("status"):
                            booked_ok = True
                            msg = (
                                f"[{tag}] 预约成功！{area.name} 座位 {seat_label} "
                                f"({make_date} {core.format_minute(start_min)}-{core.format_minute(end_min)})"
                                f" [共尝试 {total_tries} 次]"
                            )
                            self.add_log(msg, "success")
                            return True, msg

                        err_msg = str(res.get("message") or res)
                        if any(k in err_msg for k in core.HARD_STOP_KEYWORDS):
                            msg = f"[{tag}] 预约中止: {err_msg}"
                            self.add_log(msg, "warn")
                            return False, msg
                        if any(k in err_msg for k in core.SEAT_TAKEN_KEYWORDS):
                            seat_taken_early = True
                            self.add_log(
                                f"  [{tag}][{seat_label}] {err_msg}，立即切换下一备选座位...",
                                "warn",
                            )
                            break

                        elapsed_s = time.monotonic() - seat_start
                        if seat_try <= 3 or seat_try % 5 == 0:
                            self.add_log(
                                f"  [{tag}][{seat_label}] 第 {seat_try} 次 ({elapsed_s:.1f}s/{seat_timeout:.1f}s) "
                                f"服务器返回: {err_msg} → 继续刷新重试",
                                "warn",
                            )

                    except PermissionError:
                        self.add_log(f"[{tag}] 会话过期 (20003)，正在自动重新登录...", "warn")
                        new_client = self._login_account_with_retry(username, password, tag, force_relogin=True)
                        if new_client is None:
                            return False, f"[{tag}] 重新登录失败"
                        client = new_client
                        continue
                    except (requests.Timeout, requests.ConnectionError):
                        elapsed_s = time.monotonic() - seat_start
                        if seat_try <= 2 or seat_try % 4 == 0:
                            self.add_log(
                                f"  [{tag}][{seat_label}] 网络繁忙/请求超时 ({elapsed_s:.1f}s/{seat_timeout:.1f}s)，继续重试...",
                                "warn",
                            )
                    except Exception as exc:
                        elapsed_s = time.monotonic() - seat_start
                        if seat_try <= 2 or seat_try % 4 == 0:
                            self.add_log(
                                f"  [{tag}][{seat_label}] 接口异常 ({elapsed_s:.1f}s/{seat_timeout:.1f}s): {exc}",
                                "warn",
                            )

                    rem_wait = seat_deadline - time.monotonic()
                    if rem_wait <= 0:
                        break
                    self._stop_event.wait(min(interval, rem_wait))
            finally:
                if not booked_ok:
                    with self._lock:
                        claimed_seat_ids.discard(seat_id)

            if self._stop_event.is_set():
                return False, f"[{tag}] 已停止"

            tried_seat_ids.add(seat_id)
            with self._lock:
                self.switched_count += 1
                sw = self.switched_count
            if not seat_taken_early and time.monotonic() < run_deadline:
                self.add_log(
                    f"[{tag}] 座位 {seat_label} 已坚持 {seat_timeout:.1f}s 仍未成功，正在第 {sw} 次自动切换备选座位...",
                    "warn",
                )

        msg = f"[{tag}] 已达到总抢座时长 ({total_duration:.0f}s)，暂未抢到座位。"
        self.add_log(msg, "warn")
        return False, msg

    def _find_watch_target(
        self,
        client: core.CCNULibraryClient,
        areas: List[core.AreaInfo],
        make_date: str,
        start_min: int,
        end_min: int,
        watch_targets: List[str],
        excluded: List[str],
        blocked_ids: Set[str],
        req_timeout: float,
    ) -> Optional[Tuple[core.AreaInfo, Dict[str, Any]]]:
        """蹲点扫描：按区域优先级寻找目标座位。

        - 若指定 watch_targets（座位号），只命中这些座位；
        - 未指定时，命中各区域任一空闲座位（按优先级，等同蹲任意更好的位置）。
        """
        target_set = {str(t).strip().upper() for t in watch_targets if str(t).strip()}
        for area in areas:
            if self._stop_event.is_set():
                return None
            try:
                free_seats = client.get_free_seats(
                    area.room_id, make_date, start_min, end_min, timeout=req_timeout
                )
            except PermissionError:
                raise
            except Exception as exc:
                self.add_log(f"  蹲点刷新 [{area.name}] 空位超时/繁忙: {exc}", "warn")
                continue

            free_seats = core.filter_excluded_seats(free_seats, excluded)
            if target_set:
                by_label = {
                    str(s.get("label", "")).strip().upper(): s
                    for s in free_seats
                    if str(s.get("id")) not in blocked_ids
                }
                for label in target_set:
                    hit = by_label.get(label)
                    if hit is not None:
                        return area, hit
            else:
                candidates = [s for s in free_seats if str(s.get("id")) not in blocked_ids]
                if candidates:
                    return area, candidates[0]
        return None

    def _run_watch_single_account(
        self,
        account: Dict[str, Any],
        areas: List[core.AreaInfo],
        make_date: str,
        start_min: int,
        end_min: int,
        watch_targets: List[str],
        excluded: List[str],
        total_duration: float,
        interval: float,
        req_timeout: float,
        dry_run: bool,
        claimed_seat_ids: Set[str],
    ) -> Tuple[bool, str]:
        """蹲点换座：持续扫描目标座位，一旦出现即结束当前座位（使用中结束使用，未开始取消预约）并改约。"""
        username = account["username"]
        password = account["password"]
        tag = account.get("label") or username

        self.add_log(f"[{tag}] 蹲点任务启动，正在校验登录状态...")
        client = self._login_account_with_retry(username, password, tag)
        if client is None or self._stop_event.is_set():
            return False, f"[{tag}] 登录失败"
        self.add_log(f"[{tag}] 已登录: {client.user_info.get('fullName', '')} ({username})")

        with self._lock:
            self.status = "running"
            self.target_ts = None
            if self.run_start_mono is None:
                self.run_start_mono = time.monotonic()

        run_deadline = float("inf") if total_duration <= 0 else (time.monotonic() + total_duration)
        tried_target_ids: Set[str] = set()
        last_empty_log_mono = 0.0
        captcha_checked = False

        while not self._stop_event.is_set() and time.monotonic() < run_deadline:
            if not captcha_checked:
                try:
                    if client.check_captcha_required(timeout=req_timeout):
                        msg = f"[{tag}] 系统要求滑块验证码（高峰期风控），请在浏览器中手动完成验证。"
                        self.add_log(msg, "warn")
                        return False, msg
                    captcha_checked = True
                except PermissionError:
                    new_client = self._login_account_with_retry(username, password, tag, force_relogin=True)
                    if new_client is None:
                        return False, f"[{tag}] 重新登录失败"
                    client = new_client
                    continue
                except Exception as exc:
                    self.add_log(f"[{tag}] 检查风控状态超时/繁忙（继续蹲点）: {exc}", "warn")

            with self._lock:
                self.scan_count += 1
                cur_scans = self.scan_count
                blocked = set(tried_target_ids) | set(claimed_seat_ids)

            # 查询当前生效预约（若会话过期则重登）
            try:
                cur, _ = client.get_current_reservations()
            except PermissionError:
                self.add_log(f"[{tag}] 查询预约时会话过期 (20003)，正在自动重新登录...", "warn")
                new_client = self._login_account_with_retry(username, password, tag, force_relogin=True)
                if new_client is None:
                    return False, f"[{tag}] 重新登录失败"
                client = new_client
                continue
            except Exception as exc:
                self.add_log(f"[{tag}] 查询当前预约失败（继续蹲点）: {exc}", "warn")
                self._stop_event.wait(interval)
                continue

            cur_id = str(cur.get("id")) if isinstance(cur, dict) and cur.get("id") else None
            cur_label = str(cur.get("seatLabel", "")) if isinstance(cur, dict) else ""
            cur_label_up = cur_label.strip().upper()

            try:
                pick = self._find_watch_target(
                    client, areas, make_date, start_min, end_min,
                    watch_targets, excluded, blocked, req_timeout,
                )
            except PermissionError:
                self.add_log(f"[{tag}] 扫描座位时会话过期 (20003)，正在自动重新登录...", "warn")
                new_client = self._login_account_with_retry(username, password, tag, force_relogin=True)
                if new_client is None:
                    return False, f"[{tag}] 重新登录失败"
                client = new_client
                continue

            if pick is None:
                if tried_target_ids:
                    tried_target_ids.clear()
                elif time.monotonic() - last_empty_log_mono >= 5.0:
                    self.add_log(
                        f"[{tag}] 已蹲点 {cur_scans} 轮，目标座位暂未空出，持续监控中...", "info"
                    )
                    last_empty_log_mono = time.monotonic()
                self._stop_event.wait(interval)
                continue

            area, seat = pick
            seat_id = str(seat["id"])
            seat_label = str(seat.get("label", seat_id))
            target_desc = " / ".join(watch_targets) if watch_targets else "区域空位"

            # 目标座位已是当前预约 → 无需更换，直接视为成功
            if cur_label_up and seat_label.strip().upper() == cur_label_up:
                msg = f"[{tag}] 目标座位 {seat_label} 已是当前预约，无需更换。"
                self.add_log(msg, "success")
                return True, msg

            in_use = bool(cur_id and core.is_reservation_in_use(cur))
            end_action = "结束当前座位使用" if in_use else "取消现有预约"

            if dry_run:
                msg = (
                    f"[{tag}] [演练成功] 检测到目标座位 {area.name} {seat_label}，"
                    f"将{end_action}（{cur_label or '无'}）并改约。"
                )
                self.add_log(msg, "success")
                return True, msg

            with self._lock:
                if seat_id in claimed_seat_ids:
                    tried_target_ids.add(seat_id)
                    continue
                claimed_seat_ids.add(seat_id)
                self.current_area = area.name
                self.current_seat = f"{tag}:{seat_label}"
                self.seat_start_mono = time.monotonic()
                self.attempt_count += 1

            self.add_log(
                f"[{tag}] 🎯 目标出现！[{area.name}] 座位 {seat_label}（蹲点目标: {target_desc}）"
                + (f"，将先{end_action} {cur_label}" if cur_id else "，当前无预约可直接预约"),
                "info",
            )

            # 1) 先结束当前占用（已签到使用中走「结束使用」，未开始走「取消预约」）
            if cur_id:
                try:
                    cancel_res = core.end_current_reservation(client, cur)
                    if not cancel_res.get("status"):
                        err_msg = str(cancel_res.get("message") or cancel_res)
                        self.add_log(
                            f"[{tag}] {end_action}失败: {err_msg}，暂不改约，继续蹲点。", "warn"
                        )
                        with self._lock:
                            claimed_seat_ids.discard(seat_id)
                        tried_target_ids.add(seat_id)
                        self._stop_event.wait(interval)
                        continue
                    done_word = "当前座位使用已结束" if in_use else "现有预约已取消"
                    self.add_log(
                        f"[{tag}] {done_word}（{cur_label or cur_id}），立即预约新座位...", "success"
                    )
                except PermissionError:
                    new_client = self._login_account_with_retry(username, password, tag, force_relogin=True)
                    if new_client is None:
                        with self._lock:
                            claimed_seat_ids.discard(seat_id)
                        return False, f"[{tag}] 重新登录失败"
                    client = new_client
                except Exception as exc:
                    self.add_log(f"[{tag}] {end_action}异常: {exc}，继续蹲点。", "warn")
                    with self._lock:
                        claimed_seat_ids.discard(seat_id)
                    tried_target_ids.add(seat_id)
                    self._stop_event.wait(interval)
                    continue

            # 2) 预约新座位（短窗口内快速重试，覆盖结束后座位释放的抢占窗口）
            book_deadline = time.monotonic() + max(2.0, min(req_timeout * 3, 6.0))
            booked = False
            book_err = ""
            seat_try = 0
            while not self._stop_event.is_set() and time.monotonic() < book_deadline:
                seat_try += 1
                with self._lock:
                    self.attempt_count += 1
                try:
                    res = client.book_seat(
                        seat_id, make_date, start_min, end_min,
                        timeout=max(0.3, min(req_timeout, 2.0)),
                    )
                    if res.get("status"):
                        booked = True
                        break
                    book_err = str(res.get("message") or res)
                    if any(k in book_err for k in core.SEAT_TAKEN_KEYWORDS):
                        self.add_log(f"[{tag}] 目标座位 {seat_label} 被他人抢先: {book_err}", "warn")
                        break
                    # “已有预约”在刚结束/取消后的短窗口内可能是服务端缓存，短暂重试而不是直接中止
                    if "已有预约" in book_err:
                        if seat_try <= 3:
                            self.add_log(f"[{tag}] 服务端仍提示已有预约（可能缓存），重试中...", "info")
                            self._stop_event.wait(min(interval, 0.3))
                            continue
                        self.add_log(f"[{tag}] 预约中止: {book_err}", "warn")
                        break
                    if any(k in book_err for k in core.HARD_STOP_KEYWORDS):
                        self.add_log(f"[{tag}] 预约中止: {book_err}", "warn")
                        break
                except PermissionError:
                    new_client = self._login_account_with_retry(username, password, tag, force_relogin=True)
                    if new_client is None:
                        break
                    client = new_client
                    continue
                except Exception as exc:
                    book_err = str(exc)
                self._stop_event.wait(min(interval, 0.3))

            if booked:
                with self._lock:
                    self.switched_count += 1
                    sw = self.switched_count
                msg = (
                    f"[{tag}] ✅ 蹲点换座成功！{area.name} 座位 {seat_label} "
                    f"({make_date} {core.format_minute(start_min)}-{core.format_minute(end_min)}) "
                    f"[第 {sw} 次换座，共 {seat_try} 次提交]"
                )
                self.add_log(msg, "success")
                return True, msg

            # 预约新座位失败：原座位已结束/取消无法自动恢复，继续蹲点寻找下一个目标
            with self._lock:
                claimed_seat_ids.discard(seat_id)
            tried_target_ids.add(seat_id)
            self.add_log(
                f"[{tag}] 新座位预约失败（{book_err or '未知原因'}），继续蹲点寻找下一个目标...",
                "warn",
            )
            self._stop_event.wait(interval)

        msg = f"[{tag}] 蹲点已结束（达到时长上限或手动停止），未换到目标座位。"
        self.add_log(msg, "warn")
        return False, msg

    def _find_next_seat(
        self,
        client: core.CCNULibraryClient,
        areas: List[core.AreaInfo],
        make_date: str,
        start_min: int,
        end_min: int,
        preferred: List[str],
        excluded: List[str],
        tried_seat_ids: Set[str],
        req_timeout: float,
    ) -> Optional[Tuple[core.AreaInfo, Dict[str, Any]]]:
        for area in areas:
            if self._stop_event.is_set():
                return None
            try:
                free_seats = client.get_free_seats(
                    area.room_id, make_date, start_min, end_min, timeout=req_timeout
                )
            except PermissionError:
                raise
            except Exception as exc:
                self.add_log(f"  刷新 [{area.name}] 空位超时/繁忙: {exc}", "warn")
                continue

            free_seats = core.filter_excluded_seats(free_seats, excluded)
            candidates = [s for s in free_seats if str(s.get("id")) not in tried_seat_ids]
            if not candidates:
                continue

            picked = core.pick_seat(candidates, preferred, excluded)
            if picked:
                return area, picked
        return None

    def _finish(self, status: str, msg: str, level: str) -> None:
        with self._lock:
            if self._stop_event.is_set() and self.status == "stopped":
                return
            if self.run_start_mono is not None:
                self.final_total_elapsed = max(0.0, time.monotonic() - self.run_start_mono)
            self.status = status
            self.summary = msg
            self.target_ts = None
            self.seat_start_mono = None
            # 抢座/蹲点 worker 成功时已记录过同一条消息，避免重复刷屏
            already_logged = bool(self.logs and self.logs[-1].get("msg") == msg)
        if not already_logged:
            self.add_log(msg, level)
        # 真实预约成功（非演练）时发系统通知，切到其他软件窗口也能看到
        if status == "success" and not self.dry_run:
            core.notify_success("图书馆预约成功", msg)


manager = BookingTaskManager()
server_ref: Optional[ThreadingHTTPServer] = None


class GuiRequestHandler(BaseHTTPRequestHandler):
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

    def _read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        body = self.rfile.read(length)
        return json.loads(body.decode("utf-8"))

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        try:
            if path in ("/", "/index.html"):
                html = UI_HTML_PATH.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(html)
                return

            if path == "/api/config":
                cfg = manager.load_config()
                areas = [
                    {
                        "index": a.index,
                        "alias": a.alias,
                        "floor": a.floor,
                        "name": a.name,
                        "room_id": a.room_id,
                        "seat_total": a.seat_total,
                        "campus": a.campus,
                        "campus_name": core.NANHU_BUILDING_NAME if a.campus == "nanhu" else core.MAIN_BUILDING_NAME,
                    }
                    for a in core.ALL_AREAS
                ]
                self._send_json(
                    {
                        "ok": True,
                        "config": cfg,
                        "areas": areas,
                        "reservation_status_map": core.RESERVATION_STATUS_MAP,
                        "active_username": manager._client_username or cfg.get("username", ""),
                    }
                )
                return

            if path == "/api/areas":
                date_str = core.parse_date(qs.get("date", ["today"])[0])
                start_raw = qs.get("start", ["now"])[0]
                end_raw = qs.get("end", ["22:00"])[0]
                start_min = core.parse_time_to_minute(start_raw, allow_now=True)
                end_min = core.parse_time_to_minute(end_raw, allow_now=False) if end_raw else 0
                if date_str > dt.date.today().strftime("%Y-%m-%d") and start_min == -1:
                    start_min = core.OPEN_MINUTE

                def _fetch(client: core.CCNULibraryClient):
                    dates_info = client.get_building_floor_dates()
                    nanhu_rooms = client.get_nanhu_rooms(date_str, begin_minute=start_min, end_minute=end_min)
                    main_rooms = client.get_main_rooms(date_str, begin_minute=start_min, end_minute=end_min)
                    return dates_info.get("dates") or [], nanhu_rooms + main_rooms, client.user_info

                bookable_dates, rooms, user_info = manager.with_client(_fetch)
                by_id = {str(r.get("id")): r for r in rooms}
                result_areas = []
                for a in core.ALL_AREAS:
                    r = by_id.get(a.room_id, {})
                    result_areas.append(
                        {
                            "index": a.index,
                            "alias": a.alias,
                            "floor": a.floor,
                            "name": a.name,
                            "room_id": a.room_id,
                            "campus": a.campus,
                            "campus_name": core.NANHU_BUILDING_NAME if a.campus == "nanhu" else core.MAIN_BUILDING_NAME,
                            "seat_total": r.get("seatTotal", a.seat_total),
                            "seat_free": r.get("seatFree", 0),
                        }
                    )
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
                date_str = core.parse_date(qs.get("date", ["today"])[0])
                start_min = core.parse_time_to_minute(qs.get("start", ["now"])[0], allow_now=True)
                end_min = core.parse_time_to_minute(qs.get("end", ["22:00"])[0], allow_now=False)
                if date_str > dt.date.today().strftime("%Y-%m-%d") and start_min == -1:
                    start_min = core.OPEN_MINUTE

                def _fetch(client: core.CCNULibraryClient):
                    free_seats = client.get_free_seats(room_id, date_str, start_min, end_min)
                    try:
                        all_seats = client.get_all_seats(room_id)
                    except Exception:
                        all_seats = [
                            {"id": str(s.get("id")), "label": str(s.get("label", s.get("id")))}
                            for s in free_seats
                        ]
                    return all_seats, free_seats

                all_seats, free_seats = manager.with_client(_fetch)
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
                cur, last = manager.with_client(lambda c: c.get_current_reservations())
                self._send_json({"ok": True, "current": cur, "history": last})
                return

            if path == "/api/task/state":
                self._send_json({"ok": True, "state": manager.get_state()})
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
                saved = manager.save_config(body)
                self._send_json({"ok": True, "config": saved})
                return

            if path == "/api/account/switch":
                user_info = manager.switch_active_account(body.get("username", ""))
                self._send_json({"ok": True, "user": user_info, "active_username": user_info["username"]})
                return

            if path == "/api/account/prefs":
                saved = manager.update_account_prefs(
                    body.get("username", ""),
                    body.get("preferred_seats", []),
                    body.get("excluded_seats", []),
                )
                self._send_json({"ok": True, "config": saved})
                return

            if path == "/api/task/book":
                state = manager.start_booking_task(body, is_snipe=False)
                self._send_json({"ok": True, "state": state})
                return

            if path == "/api/task/snipe":
                state = manager.start_booking_task(body, is_snipe=True)
                self._send_json({"ok": True, "state": state})
                return

            if path == "/api/task/watch":
                state = manager.start_booking_task(body, is_watch=True)
                self._send_json({"ok": True, "state": state})
                return

            if path == "/api/task/stop":
                state = manager.stop_task()
                self._send_json({"ok": True, "state": state})
                return

            if path == "/api/cancel":
                res_id = str(body.get("id", "")).strip()
                if not res_id:
                    raise ValueError("缺少预约 ID")
                res = manager.with_client(lambda c: c.cancel_reservation(res_id))
                if not res.get("status"):
                    raise RuntimeError(str(res.get("message") or res))
                self._send_json({"ok": True, "message": res.get("message") or "取消成功"})
                return

            if path == "/api/shutdown":
                manager.stop_task()
                self._send_json({"ok": True, "message": "服务即将关闭"})
                threading.Thread(target=_shutdown_server, daemon=True).start()
                return

            self._send_json({"ok": False, "error": "Not Found"}, HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)


def _shutdown_server() -> None:
    time.sleep(0.3)
    if server_ref is not None:
        server_ref.shutdown()


def is_port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def main() -> None:
    global server_ref
    port = int(os.environ.get("CCNU_GUI_PORT", str(DEFAULT_PORT)))
    no_browser = "--no-browser" in sys.argv
    url = f"http://127.0.0.1:{port}"

    if is_port_in_use(port):
        print(f"南湖图书馆预约助手已在运行: {url}")
        if not no_browser:
            webbrowser.open(url)
        return

    server_ref = ThreadingHTTPServer(("127.0.0.1", port), GuiRequestHandler)
    print(f"华师南湖图书馆预约助手已启动: {url}")
    print("按 Ctrl+C 或在网页右上角点击「退出服务」即可关闭。")

    if not no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()

    try:
        server_ref.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        manager.stop_task()
        server_ref.server_close()
        print("服务已关闭。")


if __name__ == "__main__":
    main()
