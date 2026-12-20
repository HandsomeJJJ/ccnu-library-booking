"""抢座/蹲点任务管理器：登录态缓存、任务生命周期、遥测状态与配置操作。"""

from __future__ import annotations

import datetime as dt
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from ..client import CCNULibraryClient
from ..config import (
    activate_account,
    clean_seat_codes,
    load_gui_config,
    save_gui_config,
    update_account_prefs as config_update_account_prefs,
)
from ..core import (
    AreaInfo,
    format_minute,
    notify_success,
    parse_at_time,
    parse_date,
    parse_time_to_minute,
    resolve_areas,
    validate_booking_time,
)
from .workers import BookingWorkerMixin, WatchWorkerMixin


class BookingTaskManager(WatchWorkerMixin, BookingWorkerMixin):
    """管理登录态、后台抢座/预约/蹲点任务、实时遥测与日志。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._client: Optional[CCNULibraryClient] = None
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

    # ---- 配置与账户 ----

    def load_config(self) -> Dict[str, Any]:
        return load_gui_config()

    def save_config(self, data: Dict[str, Any]) -> Dict[str, Any]:
        prev = load_gui_config()
        new_cfg = save_gui_config(data)
        with self._lock:
            if new_cfg["username"] != self._client_username or new_cfg["password"] != prev["password"]:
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
        return config_update_account_prefs(username, preferred_seats, excluded_seats)

    def get_client(self, force_relogin: bool = False) -> CCNULibraryClient:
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
                client = CCNULibraryClient()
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

        client = CCNULibraryClient()
        info = client.login_cas(acc["username"], acc["password"])
        with self._lock:
            self._client = client
            self._client_username = acc["username"]

        # 同步将主账号切换为该账户，刷新后仍保持当前视角；顶层偏好镜像该账户
        activate_account(acc["username"])

        return {
            "username": info.get("username") or acc["username"],
            "fullName": info.get("fullName") or acc.get("label") or acc["username"],
            "label": acc.get("label") or acc["username"],
            "preferred_seats": list(acc.get("preferred_seats", [])),
            "excluded_seats": list(acc.get("excluded_seats", [])),
        }

    def active_username(self) -> str:
        with self._lock:
            return self._client_username or ""

    def with_client(self, fn):
        client = self.get_client(force_relogin=False)
        try:
            return fn(client)
        except PermissionError:
            client = self.get_client(force_relogin=True)
            return fn(client)

    # ---- 状态与任务控制 ----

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

            make_date = parse_date(str(params.get("date", "tomorrow" if is_snipe else "today")))
            start_min = parse_time_to_minute(
                str(params.get("start", "08:00" if is_snipe else "now")), allow_now=True
            )
            end_min = parse_time_to_minute(str(params.get("end", "22:00")), allow_now=False)
            validate_booking_time(make_date, start_min, end_min)

            cfg = self.load_config()
            area_specs = params.get("areas") or cfg.get("default_areas") or ["2f-open", "2f-booth"]
            areas = resolve_areas(area_specs)
            active_acc = next(
                (a for a in cfg.get("accounts", []) if a["username"] == cfg.get("username")),
                None,
            )
            if params.get("prefer") is not None:
                preferred = clean_seat_codes(params.get("prefer"))
            elif active_acc is not None:
                preferred = list(active_acc.get("preferred_seats", []))
            else:
                preferred = clean_seat_codes(cfg.get("preferred_seats"))
            # 蹲点目标座位：优先使用专门的 watch_targets，否则回退到 prefer
            watch_targets = clean_seat_codes(params.get("watch_targets"))
            if not watch_targets:
                watch_targets = list(preferred)
            raw_exclude = params.get("exclude")
            if raw_exclude is None:
                if active_acc is not None:
                    raw_exclude = active_acc.get("excluded_seats", [])
                else:
                    raw_exclude = cfg.get("excluded_seats", [])
            excluded = clean_seat_codes(raw_exclude)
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
            max_total = 86400.0 if is_watch else (3600.0 if not is_snipe else 900.0)
            total_duration = 0.0 if dur_val <= 0 else max(5.0, min(max_total, dur_val))
            max_interval = 30.0 if is_watch else 5.0
            default_interval = 3.0 if is_watch else 0.05
            interval = max(0.02, min(max_interval, float(params.get("interval", default_interval))))
            req_timeout = max(0.5, min(10.0, float(params.get("req_timeout", 2.0))))

            target_dt: Optional[dt.datetime] = None
            if is_snipe:
                target_dt = parse_at_time(params.get("at", "18:00:00"))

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
                f"{format_minute(start_min)}-{format_minute(end_min)} | "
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
        areas: List[AreaInfo],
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
                f"目标日期: {make_date} | 时段: {format_minute(start_min)}-{format_minute(end_min)}"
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
            notify_success("图书馆预约成功", msg)
