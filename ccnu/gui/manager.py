"""抢座/蹲点任务管理器：共享登录态、多任务并发、遥测状态与近5天日志。"""

from __future__ import annotations

import datetime as dt
import json
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from ..client import CCNULibraryClient
from ..config import (
    activate_account,
    clean_seat_codes,
    get_log_dir,
    load_gui_config,
    save_gui_config,
    update_account_prefs as config_update_account_prefs,
    update_global_prefs as config_update_global_prefs,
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

MODES = ("book", "snipe", "watch")
MODE_LABELS = {"book": "立即预约", "snipe": "定时抢座", "watch": "蹲点换座"}
LOG_RETENTION_DAYS = 5
MAX_LOGS_IN_MEMORY = 600


def _zero_telemetry() -> Dict[str, Any]:
    return {
        "current_area": "",
        "current_seat": "",
        "seat_elapsed": 0.0,
        "seat_timeout": 2.0,
        "total_elapsed": 0.0,
        "total_duration": 0.0,
        "attempt_count": 0,
        "scan_count": 0,
        "switched_count": 0,
    }


class TaskRuntime(WatchWorkerMixin, BookingWorkerMixin):
    """单个预约/抢座/蹲点任务的独立运行状态（可与其它模式同时运行）。"""

    def __init__(
        self,
        manager: "BookingTaskManager",
        mode: str,
        dry_run: bool,
        seat_timeout: float,
        total_duration: float,
        consecutive: bool = False,
        same_seat: bool = False,
    ) -> None:
        self.manager = manager
        self.mode = mode
        self.dry_run = dry_run
        self.consecutive = consecutive
        self.same_seat = same_seat
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self.thread: Optional[threading.Thread] = None

        self.status: str = "idle"
        self.summary: str = ""
        self.target_ts: Optional[float] = None
        self.run_start_mono: Optional[float] = None
        self.final_total_elapsed: float = 0.0
        self.seat_start_mono: Optional[float] = None
        self.seat_timeout: float = seat_timeout
        self.total_duration: float = total_duration
        self.current_area: str = ""
        self.current_seat: str = ""
        self.attempt_count: int = 0
        self.scan_count: int = 0
        self.switched_count: int = 0
        self.finished_at: float = 0.0
        self._keepalive_log_mono: float = 0.0

    def add_log(self, msg: str, level: str = "info") -> None:
        self.manager.add_log(msg, level, self.mode)

    def is_active(self) -> bool:
        thread = self.thread
        return self.status in ("waiting", "running") and thread is not None and thread.is_alive()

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
            return {
                "status": self.status,
                "mode": self.mode,
                "summary": self.summary,
                "target_ts": self.target_ts,
                "server_ts": time.time(),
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
            }

    def stop(self) -> None:
        with self._lock:
            self._stop_event.set()
            if self.status in ("waiting", "running"):
                if self.run_start_mono is not None:
                    self.final_total_elapsed = max(0.0, time.monotonic() - self.run_start_mono)
                self.status = "stopped"
                self.target_ts = None
                self.seat_start_mono = None
                self.summary = "任务已手动停止"
                self.finished_at = time.monotonic()
                self.add_log("用户手动停止了当前任务", "warn")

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
            self.finished_at = time.monotonic()
        already_logged = self.manager.last_log_msg() == msg
        if not already_logged:
            self.add_log(msg, level)
        if status == "success" and not self.dry_run:
            notify_success("图书馆预约成功", msg)

    def run_worker(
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
                self.add_log("全局优先座位号（低于各账号自己的优先座位）: " + ", ".join(preferred))
            if excluded:
                self.add_log("全局排除座位号(永不选): " + ", ".join(excluded))
            for acc in selected_accounts:
                tag = acc.get("label") or acc["username"]
                ap = acc.get("preferred_seats") or []
                ae = acc.get("excluded_seats") or []
                if ap or ae:
                    parts = []
                    if ap:
                        parts.append("优先 " + ", ".join(ap))
                    if ae:
                        parts.append("排除 " + ", ".join(ae))
                    self.add_log(f"[{tag}] 座位偏好: " + " | ".join(parts))
            if self.consecutive:
                self.add_log("[连号模式] 已勾选「约连号」：两个账号各约一张同区域相邻连号（如 N2001 + N2002）")
            dur_label = "持续扫描（直至成功或手动停止）" if total_duration <= 0 else f"{total_duration:.0f}s"
            if self.mode == "watch":
                if self.same_seat:
                    self.add_log(
                        "[同座改约] 已勾选「同座改约」：先结束当前有效预约，再按新设置时间 "
                        f"{make_date} {format_minute(start_min)}-{format_minute(end_min)} "
                        "重约同一座位（不扫描其他座位）"
                    )
                else:
                    target_desc = (
                        "、".join(watch_targets)
                        if watch_targets
                        else "各账号优先座位（无则所选区域任意空位）"
                    )
                    self.add_log(
                        f"[蹲点模式] 目标座位: {target_desc} | 一旦出现即结束当前座位并改约 | "
                        f"扫描间隔 {interval}s | 请求超时 {req_timeout}s | 总时长 {dur_label}"
                    )
            elif self.mode == "book":
                self.add_log(
                    f"捡漏策略: 持续轮询所选区域，有空位立即提交（不占用单座等待） | "
                    f"总时长 {dur_label} | 轮询间隔 {interval}s | 请求超时 {req_timeout}s"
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

            if self.consecutive:
                if self._stop_event.is_set():
                    return
                # 连号：先合并两个账号自己的优先座位，再追加全局优先；排除取并集
                pair_preferred: List[str] = []
                pair_excluded: List[str] = []
                for acc in selected_accounts:
                    for code in acc.get("own_preferred_seats", acc.get("preferred_seats", [])):
                        if code not in pair_preferred:
                            pair_preferred.append(code)
                    for code in acc.get("own_excluded_seats", acc.get("excluded_seats", [])):
                        if code not in pair_excluded:
                            pair_excluded.append(code)
                for code in preferred:
                    if code not in pair_preferred:
                        pair_preferred.append(code)
                for code in excluded:
                    if code not in pair_excluded:
                        pair_excluded.append(code)
                ok, msg = self._run_consecutive_accounts(
                    selected_accounts,
                    areas,
                    make_date,
                    start_min,
                    end_min,
                    pair_preferred,
                    pair_excluded,
                    seat_timeout,
                    total_duration,
                    interval,
                    req_timeout,
                    dry_run,
                    target_dt,
                )
                if self._stop_event.is_set():
                    return
                self._finish("success" if ok else "failed", msg, "success" if ok else "warn")
                return

            # 2. 为每个勾选账户启动独立线程并发登录预热与抢座（共享 claimed_seat_ids 避免同批撞座）
            claimed_seat_ids: Set[str] = set()
            results: Dict[str, Tuple[bool, str]] = {}
            results_lock = threading.Lock()
            workers: List[threading.Thread] = []

            def _account_entry(acc: Dict[str, Any]) -> None:
                uname = acc["username"]
                acc_preferred = acc.get("preferred_seats", preferred)
                acc_excluded = acc.get("excluded_seats", excluded)
                if self.mode == "watch":
                    acc_targets = watch_targets if watch_targets else acc_preferred
                    ok, msg = self._run_watch_single_account(
                        account=acc,
                        areas=areas,
                        make_date=make_date,
                        start_min=start_min,
                        end_min=end_min,
                        watch_targets=acc_targets,
                        excluded=acc_excluded,
                        total_duration=total_duration,
                        interval=interval,
                        req_timeout=req_timeout,
                        dry_run=dry_run,
                        claimed_seat_ids=claimed_seat_ids,
                        same_seat=self.same_seat,
                    )
                else:
                    ok, msg = self._run_single_account(
                        account=acc,
                        areas=areas,
                        make_date=make_date,
                        start_min=start_min,
                        end_min=end_min,
                        preferred=acc_preferred,
                        excluded=acc_excluded,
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


class BookingTaskManager:
    """管理共享登录会话、多任务生命周期、遥测状态与近 5 天持久日志。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._login_lock = threading.RLock()
        self._client: Optional[CCNULibraryClient] = None
        self._client_username: Optional[str] = None
        self._clients: Dict[str, CCNULibraryClient] = {}
        self._tasks: Dict[str, TaskRuntime] = {}

        self._log_date = dt.date.today()
        self.logs: List[Dict[str, str]] = self._load_recent_logs()

    # ---- 日志（持久化，仅保留近 5 天） ----

    @staticmethod
    def _log_dir() -> Path:
        return get_log_dir()

    def _prune_old_logs(self, today: dt.date) -> None:
        log_dir = self._log_dir()
        if not log_dir.exists():
            return
        cutoff = today - dt.timedelta(days=LOG_RETENTION_DAYS - 1)
        for path in log_dir.glob("????-??-??.log"):
            try:
                file_date = dt.date.fromisoformat(path.stem)
            except ValueError:
                continue
            if file_date < cutoff:
                try:
                    path.unlink()
                except OSError:
                    pass

    def _load_recent_logs(self) -> List[Dict[str, str]]:
        log_dir = self._log_dir()
        today = dt.date.today()
        self._prune_old_logs(today)
        if not log_dir.exists():
            return []
        kept: deque = deque(maxlen=MAX_LOGS_IN_MEMORY)
        for path in sorted(log_dir.glob("????-??-??.log")):
            try:
                file_date = dt.date.fromisoformat(path.stem)
            except ValueError:
                continue
            if file_date < today - dt.timedelta(days=LOG_RETENTION_DAYS - 1):
                continue
            try:
                with path.open("r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            raw = json.loads(line)
                            ts = dt.datetime.fromisoformat(str(raw.get("ts", "")))
                            kept.append(
                                {
                                    "time": ts.strftime("%m-%d %H:%M:%S"),
                                    "level": str(raw.get("level") or "info"),
                                    "mode": str(raw.get("mode") or ""),
                                    "msg": str(raw.get("msg") or ""),
                                }
                            )
                        except (ValueError, TypeError):
                            continue
            except OSError:
                continue
        return list(kept)

    def add_log(self, msg: str, level: str = "info", mode: str = "") -> None:
        now = dt.datetime.now()
        today = now.date()
        entry = {
            "time": now.strftime("%m-%d %H:%M:%S"),
            "level": level,
            "mode": mode,
            "msg": msg,
        }
        with self._lock:
            if today != self._log_date:
                self._log_date = today
                self._prune_old_logs(today)
            self.logs.append(entry)
            if len(self.logs) > MAX_LOGS_IN_MEMORY:
                self.logs = self.logs[-MAX_LOGS_IN_MEMORY:]
            try:
                log_dir = self._log_dir()
                log_dir.mkdir(parents=True, exist_ok=True)
                path = log_dir / f"{today.isoformat()}.log"
                record = {"ts": now.isoformat(timespec="seconds"), **entry}
                with path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")
            except OSError:
                pass

    def last_log_msg(self) -> str:
        with self._lock:
            return str(self.logs[-1].get("msg")) if self.logs else ""

    # ---- 配置与共享登录会话 ----

    def load_config(self) -> Dict[str, Any]:
        return load_gui_config()

    def save_config(self, data: Dict[str, Any]) -> Dict[str, Any]:
        prev = load_gui_config()
        new_cfg = save_gui_config(data)
        prev_pw = {a["username"]: a.get("password", "") for a in prev.get("accounts", [])}
        new_pw = {a["username"]: a.get("password", "") for a in new_cfg.get("accounts", [])}
        with self._lock:
            invalid = {u for u, p in new_pw.items() if prev_pw.get(u) != p}
            invalid |= {u for u in prev_pw if u not in new_pw}
            for username in invalid:
                self._clients.pop(username, None)
                if self._client_username == username:
                    self._client = None
                    self._client_username = None
            if new_cfg["username"] != prev.get("username") or new_cfg["password"] != prev.get("password"):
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

    def update_global_prefs(
        self,
        preferred_seats: Any,
        excluded_seats: Any,
    ) -> Dict[str, Any]:
        """保存全局优先/排除座位号（各账号自己的优先座位始终排在其前面）。"""
        return config_update_global_prefs(preferred_seats, excluded_seats)

    def login_shared_client(
        self,
        username: str,
        password: str,
        force_relogin: bool = False,
        failed_token: Optional[str] = None,
    ) -> CCNULibraryClient:
        """返回该账号共享的登录会话；多个并发任务共用同一 token，避免互相顶下线。"""
        with self._login_lock:
            with self._lock:
                cached = self._clients.get(username)
                if cached is None and self._client is not None and self._client_username == username:
                    cached = self._client
                    self._clients[username] = cached
                if cached is not None and getattr(cached, "token", None):
                    if not force_relogin:
                        return cached
                    if failed_token and cached.token != failed_token:
                        return cached
            client = CCNULibraryClient()
            client.login_cas(username, password)
            with self._lock:
                self._clients[username] = client
                if self._client is None or self._client_username == username:
                    self._client = client
                    self._client_username = username
            return client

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
            failed_tokens = {
                u: c.token for u, c in self._clients.items() if c is not None and c.token
            }

        last_exc: Optional[Exception] = None
        for username, password in candidates:
            try:
                client = self.login_shared_client(
                    username,
                    password,
                    force_relogin=force_relogin,
                    failed_token=failed_tokens.get(username),
                )
                with self._lock:
                    self._clients[username] = client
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

        client = self.login_shared_client(acc["username"], acc["password"])
        info = client.user_info or {}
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

    # ---- 状态与多任务控制 ----

    def get_state(self) -> Dict[str, Any]:
        with self._lock:
            runtimes = {mode: self._tasks.get(mode) for mode in MODES}
            logs = list(self.logs)
            user = None
            if self._client and self._client.user_info:
                user = {
                    "username": self._client.user_info.get("username", ""),
                    "fullName": self._client.user_info.get("fullName", ""),
                }

        task_states: Dict[str, Dict[str, Any]] = {}
        for mode in MODES:
            runtime = runtimes[mode]
            if runtime is not None:
                task_states[mode] = runtime.get_state()
            else:
                task_states[mode] = {
                    "status": "idle",
                    "mode": mode,
                    "summary": "",
                    "target_ts": None,
                    "server_ts": time.time(),
                    "telemetry": _zero_telemetry(),
                }

        active = [s for s in task_states.values() if s["status"] in ("waiting", "running")]
        if active:
            running = [s for s in active if s["status"] == "running"]
            chosen = running[0] if running else active[0]
            summary = " | ".join(str(s.get("summary") or "") for s in active if s.get("summary"))
            target_candidates = [s["target_ts"] for s in active if s.get("target_ts")]
            status = "running" if running else "waiting"
            mode = chosen.get("mode", "")
            target_ts = min(target_candidates) if target_candidates else None
            telemetry = chosen.get("telemetry", _zero_telemetry())
        else:
            finished = [rt for rt in runtimes.values() if rt is not None and rt.status != "idle"]
            if finished:
                latest = max(finished, key=lambda rt: rt.finished_at)
                st = task_states[latest.mode]
                status = st["status"]
                mode = st["mode"]
                summary = st["summary"]
                target_ts = None
                telemetry = st["telemetry"]
            else:
                status, mode, summary, target_ts, telemetry = (
                    "idle", "", "", None, _zero_telemetry()
                )

        return {
            "status": status,
            "mode": mode,
            "summary": summary,
            "target_ts": target_ts,
            "server_ts": time.time(),
            "user": user,
            "telemetry": telemetry,
            "tasks": task_states,
            "logs": logs,
        }

    def stop_task(self, mode: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            if mode:
                runtime = self._tasks.get(mode)
                targets = [runtime] if runtime is not None else []
            else:
                targets = list(self._tasks.values())
        for runtime in targets:
            if runtime is not None and runtime.is_active():
                runtime.stop()
        return self.get_state()

    def start_booking_task(
        self, params: Dict[str, Any], is_snipe: bool = False, is_watch: bool = False
    ) -> Dict[str, Any]:
        mode = "watch" if is_watch else ("snipe" if is_snipe else "book")
        mode_label = MODE_LABELS[mode]
        with self._lock:
            existing = self._tasks.get(mode)
            if existing is not None and existing.is_active():
                raise RuntimeError(f"当前已有正在运行的{mode_label}任务，请先点击对应「停止」按钮")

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
            # 全局优先/排除座位号：对所有账号生效，但优先级低于各账号自己的优先座位
            if params.get("prefer") is not None:
                preferred = clean_seat_codes(params.get("prefer"))
            else:
                preferred = clean_seat_codes(cfg.get("global_preferred_seats"))
            watch_targets = clean_seat_codes(params.get("watch_targets"))
            if params.get("exclude") is not None:
                excluded = clean_seat_codes(params.get("exclude"))
            else:
                excluded = clean_seat_codes(cfg.get("global_excluded_seats"))
            dry_run = bool(params.get("dry_run", False))
            consecutive = bool(params.get("consecutive", False)) and not is_watch
            same_seat = bool(params.get("same_seat", False)) and is_watch

            # 解析本次要抢座的账户列表
            saved_by_user = {a["username"]: a for a in cfg.get("accounts", [])}
            req_accounts = params.get("accounts")
            selected_accounts: List[Dict[str, Any]] = []

            def _merge_codes(first: List[str], second: List[str]) -> List[str]:
                out = list(first)
                for code in second:
                    if code not in out:
                        out.append(code)
                return out

            def _resolve_account_own_prefs(item: Any, saved_acc: Dict[str, Any]) -> Tuple[List[str], List[str]]:
                if isinstance(item, dict):
                    if "preferred_seats" in item:
                        own_pref = clean_seat_codes(item.get("preferred_seats"))
                    else:
                        own_pref = clean_seat_codes(saved_acc.get("preferred_seats", []))
                    if "excluded_seats" in item:
                        own_excl = clean_seat_codes(item.get("excluded_seats"))
                    else:
                        own_excl = clean_seat_codes(saved_acc.get("excluded_seats", []))
                else:
                    own_pref = clean_seat_codes(saved_acc.get("preferred_seats", []))
                    own_excl = clean_seat_codes(saved_acc.get("excluded_seats", []))
                return own_pref, own_excl

            def _apply_account_prefs(entry: Dict[str, Any], item: Any, saved_acc: Dict[str, Any]) -> None:
                own_pref, own_excl = _resolve_account_own_prefs(item, saved_acc)
                entry["own_preferred_seats"] = own_pref
                entry["own_excluded_seats"] = own_excl
                # 关键优先级：账号自己的优先座位在前，全局优先座位仅作兜底；排除座位取并集
                entry["preferred_seats"] = _merge_codes(own_pref, preferred)
                entry["excluded_seats"] = _merge_codes(own_excl, excluded)

            if req_accounts is not None:
                for item in req_accounts:
                    if isinstance(item, dict):
                        uname = str(item.get("username", "")).strip()
                        pwd = str(item.get("password", "")) or (saved_by_user.get(uname, {}).get("password", ""))
                        lbl = str(item.get("label", "")).strip() or (saved_by_user.get(uname, {}).get("label", uname))
                        if uname and pwd:
                            entry = {"username": uname, "password": pwd, "label": lbl}
                            _apply_account_prefs(entry, item, saved_by_user.get(uname, {}))
                            selected_accounts.append(entry)
                    else:
                        uname = str(item).strip()
                        if uname in saved_by_user and saved_by_user[uname].get("password"):
                            entry = dict(saved_by_user[uname])
                            _apply_account_prefs(entry, item, saved_by_user[uname])
                            selected_accounts.append(entry)
                if not selected_accounts:
                    raise ValueError("请至少勾选 1 个已配置学号和密码的账户")
            else:
                selected_accounts = [
                    dict(a) for a in cfg.get("accounts", [])
                    if a.get("enabled", True) and a.get("password")
                ]
                if not selected_accounts and cfg.get("username") and cfg.get("password"):
                    selected_accounts = [{
                        "username": cfg["username"],
                        "password": cfg["password"],
                        "label": cfg["username"],
                    }]
                if not selected_accounts:
                    raise ValueError("请先在左侧「账号与默认偏好设置」中添加并勾选至少 1 个账户")
                for entry in selected_accounts:
                    _apply_account_prefs(entry, entry, entry)

            if consecutive:
                distinct_users = {a["username"] for a in selected_accounts}
                if len(selected_accounts) != 2 or len(distinct_users) != 2:
                    raise ValueError("勾选「约连号」时必须恰好勾选 2 个不同账号（每人约一张相邻连号）")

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

            runtime = TaskRuntime(
                self, mode, dry_run, seat_timeout, total_duration, consecutive, same_seat
            )
            runtime.status = "waiting" if (target_dt and target_dt > dt.datetime.now()) else "running"
            runtime.target_ts = target_dt.timestamp() if target_dt else None
            acct_desc = "、".join(a.get("label") or a["username"] for a in selected_accounts)
            runtime.summary = (
                f"[{mode_label}][{len(selected_accounts)}人: {acct_desc}] {make_date} "
                f"{format_minute(start_min)}-{format_minute(end_min)} | "
                + " -> ".join(a.name for a in areas)
            )
            if is_watch and same_seat:
                runtime.summary += " | 同座改约"
            elif is_watch and watch_targets:
                runtime.summary += f" | 蹲目标: {', '.join(watch_targets)}"
            elif is_watch and any(a.get("preferred_seats") for a in selected_accounts):
                runtime.summary += " | 各账号优先座位"
            if consecutive:
                runtime.summary += " | 约连号"

            runtime.thread = threading.Thread(
                target=runtime.run_worker,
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
                name=f"task-{mode}",
            )
            self._tasks[mode] = runtime
            runtime.thread.start()

        return self.get_state()
