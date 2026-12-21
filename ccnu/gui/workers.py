"""抢座与蹲点换座工作线程（混入 BookingTaskManager）。"""

from __future__ import annotations

import datetime as dt
import re
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

import requests

from ..client import CCNULibraryClient
from ..core import (
    ACTIVE_RESERVATION_STATUSES,
    ALL_AREAS,
    AreaInfo,
    HARD_STOP_KEYWORDS,
    SEAT_TAKEN_KEYWORDS,
    end_current_reservation,
    filter_excluded_seats,
    find_reservation_for_date,
    format_minute,
    is_reservation_in_use,
    pick_seat,
)

SESSION_KEEPALIVE_INTERVAL = 30.0
SESSION_KEEPALIVE_LOG_INTERVAL = 300.0
BOOK_IDLE_LOG_INTERVAL = 10.0
WATCH_PROGRESS_LOG_INTERVAL = 30.0


def consecutive_pair_label(label: str) -> Optional[str]:
    """返回同一桌的相邻连号标签：奇数起始配对（如 N2001 -> N2002）。"""
    text = str(label or "").strip().upper()
    m = re.match(r"^(.*?)(\d+)$", text)
    if not m:
        return None
    prefix, digits = m.groups()
    num = int(digits)
    if num % 2 == 0:
        return None
    return f"{prefix}{num + 1:0{len(digits)}d}"


class BookingWorkerMixin:
    """供 BookingTaskManager 混入的抢座工作方法（依赖宿主的状态字段与锁）。"""

    def _login_account_with_retry(
        self,
        username: str,
        password: str,
        tag: str,
        force_relogin: bool = False,
        failed_token: Optional[str] = None,
    ) -> Optional[CCNULibraryClient]:
        for attempt in range(1, 5):
            if self._stop_event.is_set():
                return None
            try:
                # 同一账号的多个任务/页面共用一份登录会话，避免互相顶掉 token
                return self.manager.login_shared_client(
                    username,
                    password,
                    force_relogin=force_relogin,
                    failed_token=failed_token,
                )
            except ValueError as exc:
                self.add_log(f"[{tag}] 登录失败: {exc}", "error")
                return None
            except Exception as exc:
                self.add_log(f"[{tag}] 登录第 {attempt}/4 次失败（可能网络繁忙）: {exc}", "warn")
                self._stop_event.wait(1.0)
        self.add_log(f"[{tag}] 多次尝试登录失败，请检查校园网连接或账号密码", "error")
        return None

    def _keep_session_fresh(
        self,
        client: CCNULibraryClient,
        username: str,
        password: str,
        tag: str,
        last_check_mono: float,
    ) -> Tuple[Optional[CCNULibraryClient], float]:
        """定时刷新登录信息，防止长时间任务中会话过期；发现过期立即自动重登。"""
        now = time.monotonic()
        if now - last_check_mono < SESSION_KEEPALIVE_INTERVAL:
            return client, last_check_mono
        try:
            client.refresh_session()
            if now - getattr(self, "_keepalive_log_mono", 0.0) >= SESSION_KEEPALIVE_LOG_INTERVAL:
                self._keepalive_log_mono = now
                self.add_log(f"[{tag}] 定时会话保活成功（登录状态正常）", "info")
            return client, now
        except PermissionError:
            self.add_log(f"[{tag}] 定时检查发现登录会话已过期，正在自动重新登录...", "warn")
            new_client = self._login_account_with_retry(
                username, password, tag, force_relogin=True, failed_token=client.token
            )
            if new_client is None:
                return None, now
            self.add_log(f"[{tag}] 会话已自动续期成功", "success")
            return new_client, time.monotonic()
        except Exception as exc:
            self.add_log(f"[{tag}] 定时会话检查失败（稍后重试）: {exc}", "warn")
            return client, now

    def _run_single_account(
        self,
        account: Dict[str, Any],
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
        claimed_seat_ids: Set[str],
    ) -> Tuple[bool, str]:
        username = account["username"]
        password = account["password"]
        tag = account.get("label") or username

        # 1. 登录预热
        preferred_areas: List[AreaInfo] = []
        if target_dt and dt.datetime.now() < target_dt:
            self.add_log(f"[{tag}] 开始提前登录预热（建立 HTTPS 长连接）...")
            client = self._login_account_with_retry(username, password, tag)
            if client is None or self._stop_event.is_set():
                return False, f"[{tag}] 登录失败"
            self.add_log(
                f"[{tag}] 登录预热成功: {client.user_info.get('fullName', '')} ({username})",
                "success",
            )
            # 以 monotonic 对齐开抢时刻，避免系统时钟抖动影响精度
            fire_mono = time.monotonic() + max(0.0, (target_dt - dt.datetime.now()).total_seconds())
            # 开抢前完成优先座位号所在区域的布局预读（不占用 18:00:00 开抢时刻）
            client, preferred_areas = self._prewarm_preferred_areas(
                client, username, password, tag, areas, preferred, req_timeout
            )
            if client is None or self._stop_event.is_set():
                return False, f"[{tag}] 登录失败"
            last_session_check = time.monotonic()
            while not self._stop_event.is_set():
                client, last_session_check = self._keep_session_fresh(
                    client, username, password, tag, last_session_check
                )
                if client is None:
                    return False, f"[{tag}] 会话过期且重新登录失败"
                rem = fire_mono - time.monotonic()
                if rem <= 0:
                    break
                if rem > 0.05:
                    self._stop_event.wait(max(0.005, rem - 0.02))
                else:
                    time.sleep(0.002)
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
            client, preferred_areas = self._prewarm_preferred_areas(
                client, username, password, tag, areas, preferred, req_timeout
            )
            if client is None or self._stop_event.is_set():
                return False, f"[{tag}] 重新登录失败"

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
        last_session_check = time.monotonic()

        while not self._stop_event.is_set() and time.monotonic() < run_deadline:
            client, last_session_check = self._keep_session_fresh(
                client, username, password, tag, last_session_check
            )
            if client is None:
                return False, f"[{tag}] 会话过期且重新登录失败"
            if not captcha_checked:
                try:
                    if client.check_captcha_required(timeout=req_timeout):
                        msg = f"[{tag}] 系统当前要求滑块验证码（高峰期风控），请在浏览器中手动完成验证。"
                        self.add_log(msg, "warn")
                        return False, msg
                    captcha_checked = True
                except PermissionError:
                    self.add_log(f"[{tag}] 会话过期 (20003)，正在自动重新登录...", "warn")
                    new_client = self._login_account_with_retry(username, password, tag, force_relogin=True, failed_token=client.token)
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
                    client, areas, make_date, start_min, end_min, preferred, excluded,
                    blocked_ids, req_timeout, preferred_areas,
                )
            except PermissionError:
                self.add_log(f"[{tag}] 扫描空位时会话过期 (20003)，正在自动重新登录...", "warn")
                new_client = self._login_account_with_retry(username, password, tag, force_relogin=True, failed_token=client.token)
                if new_client is None:
                    return False, f"[{tag}] 重新登录失败"
                client = new_client
                continue

            if pick is None:
                now_m = time.monotonic()
                if tried_seat_ids:
                    self.add_log(f"[{tag}] 本轮候选座位均已尝试，清空冷却列表重新全量刷新空位...", "warn")
                    tried_seat_ids.clear()
                elif now_m - last_empty_log_mono >= BOOK_IDLE_LOG_INTERVAL:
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

            is_polling_book = self.mode == "book"
            seat_deadline = min(run_deadline, seat_start + seat_timeout)
            if is_polling_book:
                self.add_log(
                    f"[{tag}] 轮询命中: [{area.name}] 座位 {seat_label}（立即提交，不占用单座等待）",
                    "info",
                )
            else:
                self.add_log(
                    f"[{tag}] 锁定目标: [{area.name}] 座位 {seat_label}（最多坚持 {seat_timeout:.1f}s，超时自动换备选座）",
                    "info",
                )

            if dry_run:
                msg = (
                    f"[{tag}] [演练成功] 已锁定 {area.name} 座位 {seat_label} "
                    f"({make_date} {format_minute(start_min)}-{format_minute(end_min)})"
                )
                self.add_log(msg, "success")
                return True, msg

            if is_polling_book:
                # 立即预约/捡漏：每次只提交一次，失败立即重新轮询所选区域，不锁定单座硬等
                booked_ok = False
                mark_tried = True
                try:
                    with self._lock:
                        self.attempt_count += 1
                        total_tries = self.attempt_count
                    try:
                        res = client.book_seat(
                            seat_id, make_date, start_min, end_min, timeout=req_timeout
                        )
                    except PermissionError:
                        self.add_log(f"[{tag}] 会话过期 (20003)，正在自动重新登录...", "warn")
                        new_client = self._login_account_with_retry(
                            username, password, tag, force_relogin=True, failed_token=client.token
                        )
                        if new_client is None:
                            return False, f"[{tag}] 重新登录失败"
                        client = new_client
                        mark_tried = False
                        continue
                    except (requests.Timeout, requests.ConnectionError):
                        with self._lock:
                            self.switched_count += 1
                            sw = self.switched_count
                        self.add_log(
                            f"  [{tag}][{seat_label}] 预约请求超时/网络繁忙 → 立即重新轮询所选区域"
                            f"（第 {sw} 次换座）",
                            "warn",
                        )
                        if not self._stop_event.is_set():
                            self._stop_event.wait(interval)
                        continue
                    except Exception as exc:
                        with self._lock:
                            self.switched_count += 1
                            sw = self.switched_count
                        self.add_log(
                            f"  [{tag}][{seat_label}] 预约接口异常: {exc} → 立即重新轮询所选区域"
                            f"（第 {sw} 次换座）",
                            "warn",
                        )
                        if not self._stop_event.is_set():
                            self._stop_event.wait(interval)
                        continue

                    if res.get("status"):
                        booked_ok = True
                        msg = (
                            f"[{tag}] 预约成功！{area.name} 座位 {seat_label} "
                            f"({make_date} {format_minute(start_min)}-{format_minute(end_min)})"
                            f" [共尝试 {total_tries} 次]"
                        )
                        self.add_log(msg, "success")
                        return True, msg

                    err_msg = str(res.get("message") or res)
                    if any(k in err_msg for k in HARD_STOP_KEYWORDS):
                        msg = f"[{tag}] 预约中止: {err_msg}"
                        self.add_log(msg, "warn")
                        return False, msg

                    with self._lock:
                        self.switched_count += 1
                        sw = self.switched_count
                    taken = any(k in err_msg for k in SEAT_TAKEN_KEYWORDS)
                    self.add_log(
                        f"  [{tag}][{seat_label}] {'已被抢占' if taken else '预约未成功'}: "
                        f"{err_msg} → 立即重新轮询所选区域（第 {sw} 次换座）",
                        "warn",
                    )
                    if not self._stop_event.is_set():
                        self._stop_event.wait(interval)
                    continue
                finally:
                    if not booked_ok:
                        with self._lock:
                            claimed_seat_ids.discard(seat_id)
                        if mark_tried:
                            tried_seat_ids.add(seat_id)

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
                                f"({make_date} {format_minute(start_min)}-{format_minute(end_min)})"
                                f" [共尝试 {total_tries} 次]"
                            )
                            self.add_log(msg, "success")
                            return True, msg

                        err_msg = str(res.get("message") or res)
                        if any(k in err_msg for k in HARD_STOP_KEYWORDS):
                            msg = f"[{tag}] 预约中止: {err_msg}"
                            self.add_log(msg, "warn")
                            return False, msg
                        if any(k in err_msg for k in SEAT_TAKEN_KEYWORDS):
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
                        new_client = self._login_account_with_retry(username, password, tag, force_relogin=True, failed_token=client.token)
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

    def _resolve_preferred_areas(
        self,
        client: CCNULibraryClient,
        areas: List[AreaInfo],
        preferred: List[str],
        req_timeout: float,
        tag: str,
    ) -> List[AreaInfo]:
        """预读各区域座位布局，找出包含优先座位号的区域（按优先座位号顺序排序）。"""
        pref_up = [str(p).strip().upper() for p in preferred if str(p).strip()]
        if not pref_up:
            return []
        matched: List[Tuple[int, AreaInfo]] = []
        for area in areas:
            if self._stop_event.is_set():
                break
            try:
                seats = client.get_all_seats(area.room_id, timeout=req_timeout)
            except PermissionError:
                raise
            except Exception as exc:
                self.add_log(f"[{tag}] 预读 [{area.name}] 座位布局失败（回退按区域顺序）: {exc}", "warn")
                continue
            labels = {str(s.get("label", "")).strip().upper() for s in seats}
            order = next((i for i, p in enumerate(pref_up) if p in labels), None)
            if order is not None:
                matched.append((order, area))
        matched.sort(key=lambda x: x[0])
        return [a for _, a in matched]

    @staticmethod
    def _preferred_search_scope(areas: List[AreaInfo]) -> List[AreaInfo]:
        """优先座位号的可搜索区域：所选区域优先，再补充同校区其余区域和全馆其余区域。

        这样优先座位号即使位于未勾选的区域，也会排在所有勾选区域之前被尝试。
        """
        scope: List[AreaInfo] = []
        seen = set()
        for area in areas:
            if area.room_id not in seen:
                scope.append(area)
                seen.add(area.room_id)
        campuses = []
        for area in areas:
            if area.campus not in campuses:
                campuses.append(area.campus)
        for campus in campuses:
            for area in ALL_AREAS:
                if area.campus == campus and area.room_id not in seen:
                    scope.append(area)
                    seen.add(area.room_id)
        for area in ALL_AREAS:
            if area.room_id not in seen:
                scope.append(area)
                seen.add(area.room_id)
        return scope

    def _prewarm_preferred_areas(
        self,
        client: CCNULibraryClient,
        username: str,
        password: str,
        tag: str,
        areas: List[AreaInfo],
        preferred: List[str],
        req_timeout: float,
    ) -> Tuple[Optional[CCNULibraryClient], List[AreaInfo]]:
        """开抢前预读优先座位号所在区域，供优先座位优先于所选区域使用（不占用开抢时刻）。"""
        if not preferred:
            return client, []
        scope = self._preferred_search_scope(areas)
        for _ in range(2):
            try:
                matched = self._resolve_preferred_areas(client, scope, preferred, req_timeout, tag)
                if matched:
                    self.add_log(
                        f"[{tag}] 优先座位号跨区域优先（不受勾选区域限制）: "
                        + " → ".join(a.name for a in matched),
                        "info",
                    )
                else:
                    self.add_log(
                        f"[{tag}] 未在任一区域定位到优先座位号，将按所选区域优先级选座",
                        "warn",
                    )
                return client, matched
            except PermissionError:
                client = self._login_account_with_retry(username, password, tag, force_relogin=True, failed_token=client.token)
                if client is None:
                    return None, []
            except Exception as exc:
                self.add_log(f"[{tag}] 预读优先座位号所在区域失败（回退按区域顺序）: {exc}", "warn")
                break
        return client, []

    def _find_next_seat(
        self,
        client: CCNULibraryClient,
        areas: List[AreaInfo],
        make_date: str,
        start_min: int,
        end_min: int,
        preferred: List[str],
        excluded: List[str],
        tried_seat_ids: Set[str],
        req_timeout: float,
        preferred_areas: Optional[List[AreaInfo]] = None,
    ) -> Optional[Tuple[AreaInfo, Dict[str, Any]]]:
        pref_up = [str(p).strip().upper() for p in preferred if str(p).strip()]

        def _fetch_candidates(area: AreaInfo) -> Optional[List[Dict[str, Any]]]:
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
                return None
            free_seats = filter_excluded_seats(free_seats, excluded)
            return [s for s in free_seats if str(s.get("id")) not in tried_seat_ids]

        # 第一优先：严格按优先列表顺序逐个座位号跨区域查找
        # （账号自己的优先座位在前，全局优先在后；不会被区域遍历顺序打乱）
        if pref_up and preferred_areas:
            candidates_by_room: Dict[str, Optional[Dict[str, Dict[str, Any]]]] = {}

            def _area_label_map(area: AreaInfo) -> Dict[str, Dict[str, Any]]:
                if area.room_id not in candidates_by_room:
                    candidates = _fetch_candidates(area)
                    candidates_by_room[area.room_id] = (
                        {
                            str(s.get("label", "")).strip().upper(): s
                            for s in candidates
                        }
                        if candidates
                        else None
                    )
                return candidates_by_room[area.room_id] or {}

            for pref in pref_up:
                for area in preferred_areas:
                    hit = _area_label_map(area).get(pref)
                    if hit is not None:
                        return area, hit

        # 兜底：按区域优先级依次找空位（优先座位号在该区域内部仍优先）
        for area in areas:
            candidates = _fetch_candidates(area)
            if not candidates:
                continue
            picked = pick_seat(candidates, preferred, excluded)
            if picked:
                return area, picked
        return None

    def _find_next_pair(
        self,
        client: CCNULibraryClient,
        areas: List[AreaInfo],
        make_date: str,
        start_min: int,
        end_min: int,
        preferred: List[str],
        excluded: List[str],
        tried_pairs: Set[str],
        req_timeout: float,
        preferred_areas: Optional[List[AreaInfo]] = None,
    ) -> Optional[Tuple[AreaInfo, Dict[str, Any], Dict[str, Any], str]]:
        """查找同一区域中相邻的一对连号空位（如 N2001 + N2002）。"""
        pref_up = [str(p).strip().upper() for p in preferred if str(p).strip()]

        def _fetch_pairs(area: AreaInfo):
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
                return None
            free_seats = filter_excluded_seats(free_seats, excluded)
            by_label: Dict[str, Dict[str, Any]] = {}
            for seat in free_seats:
                lbl = str(seat.get("label", "")).strip().upper()
                if lbl:
                    by_label[lbl] = seat
            pairs = []
            for lbl, seat in by_label.items():
                partner = consecutive_pair_label(lbl)
                if not partner:
                    continue
                other = by_label.get(partner)
                if other is None or str(other.get("id")) == str(seat.get("id")):
                    continue
                key = f"{lbl}+{partner}"
                if key in tried_pairs:
                    continue
                pref_rank = len(pref_up) + 1
                for idx, pref in enumerate(pref_up):
                    if pref in (lbl, partner):
                        pref_rank = idx
                        break
                num = int(lbl[len(lbl.rstrip("0123456789")):])
                pairs.append((pref_rank, num, lbl, seat, other, key))
            pairs.sort(key=lambda item: (item[0], item[1], item[2]))
            return pairs or None

        if pref_up and preferred_areas:
            best: Optional[
                Tuple[Tuple[int, int, int, str], AreaInfo, Dict[str, Any], Dict[str, Any], str]
            ] = None
            for area_idx, area in enumerate(preferred_areas):
                pairs = _fetch_pairs(area)
                if not pairs:
                    continue
                for pref_rank, num, lbl, s1, s2, key in pairs:
                    if pref_rank >= len(pref_up):
                        continue
                    # 全局比较优先座位号顺序，避免先遍历到的区域里的全局优先压过其他区域的账号优先
                    rank_key = (pref_rank, area_idx, num, lbl)
                    if best is None or rank_key < best[0]:
                        best = (rank_key, area, s1, s2, key)
            if best is not None:
                return best[1], best[2], best[3], best[4]
        for area in areas:
            pairs = _fetch_pairs(area)
            if pairs:
                _, _, _, s1, s2, key = pairs[0]
                return area, s1, s2, key
        return None

    def _run_consecutive_accounts(
        self,
        accounts: List[Dict[str, Any]],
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
    ) -> Tuple[bool, str]:
        """连号模式：两个账号协作预约同区域相邻连号（如 N2001 + N2002）。"""
        metas = [
            (a["username"], a["password"], a.get("label") or a["username"])
            for a in accounts
        ]
        tags = [m[2] for m in metas]
        clients: List[Optional[CCNULibraryClient]] = [None, None]

        if target_dt and dt.datetime.now() < target_dt:
            self.add_log(f"[连号] 2 个账号开始提前登录预热: {tags[0]} / {tags[1]} ...")
        else:
            self.add_log(f"[连号] 正在校验 2 个账号登录状态: {tags[0]} / {tags[1]} ...")

        for idx, (username, password, tag) in enumerate(metas):
            client = self._login_account_with_retry(username, password, tag)
            if client is None or self._stop_event.is_set():
                return False, f"[{tag}] 登录失败"
            clients[idx] = client
            self.add_log(f"[{tag}] 已登录: {client.user_info.get('fullName', '')} ({username})")

        preferred_areas: List[AreaInfo] = []
        if preferred:
            client0, preferred_areas = self._prewarm_preferred_areas(
                clients[0], metas[0][0], metas[0][1], tags[0], areas, preferred, req_timeout
            )
            if client0 is None or self._stop_event.is_set():
                return False, f"[{tags[0]}] 登录失败"
            clients[0] = client0

        # 两个账号都检查一次滑块风控，避免开抢后才发现某个账号需要验证码
        for idx, (username, password, tag) in enumerate(metas):
            client = clients[idx]
            need_captcha = False
            try:
                need_captcha = client.check_captcha_required(timeout=req_timeout)
            except PermissionError:
                new_client = self._login_account_with_retry(
                    username, password, tag, force_relogin=True, failed_token=client.token
                )
                if new_client is None:
                    return False, f"[{tag}] 重新登录失败"
                clients[idx] = new_client
                try:
                    need_captcha = new_client.check_captcha_required(timeout=req_timeout)
                except Exception as exc:
                    self.add_log(f"[{tag}] 检查风控状态超时/繁忙（继续尝试查座）: {exc}", "warn")
            except Exception as exc:
                self.add_log(f"[{tag}] 检查风控状态超时/繁忙（继续尝试查座）: {exc}", "warn")
            if need_captcha:
                msg = (
                    f"[{tag}] 系统当前要求滑块验证码（高峰期风控），请在浏览器中手动完成验证。"
                    "约连号需要两个账号都无验证码。"
                )
                self.add_log(msg, "warn")
                return False, msg

        last_checks = [time.monotonic(), time.monotonic()]
        if target_dt and dt.datetime.now() < target_dt:
            fire_mono = time.monotonic() + max(0.0, (target_dt - dt.datetime.now()).total_seconds())
            while not self._stop_event.is_set():
                for idx, (username, password, tag) in enumerate(metas):
                    client, last_checks[idx] = self._keep_session_fresh(
                        clients[idx], username, password, tag, last_checks[idx]
                    )
                    if client is None:
                        return False, f"[{tag}] 会话过期且重新登录失败"
                    clients[idx] = client
                rem = fire_mono - time.monotonic()
                if rem <= 0:
                    break
                if rem > 0.05:
                    self._stop_event.wait(max(0.005, rem - 0.02))
                else:
                    time.sleep(0.002)
            if self._stop_event.is_set():
                return False, "[连号] 已停止"
            self.add_log("[连号] 到达开抢时刻，两个账号同时抢连号开始！", "info")

        with self._lock:
            self.status = "running"
            self.target_ts = None
            if self.run_start_mono is None:
                self.run_start_mono = time.monotonic()

        run_deadline = float("inf") if total_duration <= 0 else (time.monotonic() + total_duration)
        tried_pairs: Set[str] = set()
        last_empty_log_mono = 0.0
        last_checks = [time.monotonic(), time.monotonic()]

        while not self._stop_event.is_set() and time.monotonic() < run_deadline:
            for idx, (username, password, tag) in enumerate(metas):
                client, last_checks[idx] = self._keep_session_fresh(
                    clients[idx], username, password, tag, last_checks[idx]
                )
                if client is None:
                    return False, f"[{tag}] 会话过期且重新登录失败"
                clients[idx] = client

            with self._lock:
                self.scan_count += 1
                cur_scans = self.scan_count

            try:
                pick = self._find_next_pair(
                    clients[0],
                    areas,
                    make_date,
                    start_min,
                    end_min,
                    preferred,
                    excluded,
                    tried_pairs,
                    req_timeout,
                    preferred_areas,
                )
            except PermissionError:
                tag = tags[0]
                self.add_log(f"[{tag}] 扫描连号空位时会话过期 (20003)，正在自动重新登录...", "warn")
                new_client = self._login_account_with_retry(
                    metas[0][0], metas[0][1], tag, force_relogin=True, failed_token=clients[0].token
                )
                if new_client is None:
                    return False, f"[{tag}] 重新登录失败"
                clients[0] = new_client
                continue

            if pick is None:
                now_m = time.monotonic()
                if tried_pairs:
                    self.add_log("[连号] 本轮连号候选均已尝试，清空冷却重新全量扫描...", "warn")
                    tried_pairs.clear()
                elif now_m - last_empty_log_mono >= BOOK_IDLE_LOG_INTERVAL:
                    self.add_log(
                        f"[连号] 已扫描 {cur_scans} 轮，当前暂无可用的相邻连号空位，持续刷新中...",
                        "info",
                    )
                    last_empty_log_mono = now_m
                self._stop_event.wait(interval)
                continue

            area, seat1, seat2, pair_key = pick
            labels = [
                str(seat1.get("label", seat1.get("id"))),
                str(seat2.get("label", seat2.get("id"))),
            ]
            seat_ids = [str(seat1.get("id")), str(seat2.get("id"))]
            seat_start = time.monotonic()
            with self._lock:
                self.current_area = area.name
                self.current_seat = f"{labels[0]}+{labels[1]}"
                self.seat_start_mono = seat_start
            self.add_log(
                f"[连号] 锁定相邻连号: [{area.name}] {labels[0]} + {labels[1]}"
                f"（{tags[0]}→{labels[0]}, {tags[1]}→{labels[1]}，"
                f"最多坚持 {seat_timeout:.1f}s）",
                "info",
            )

            if dry_run:
                msg = (
                    f"[连号][演练成功] {area.name} {labels[0]} + {labels[1]}"
                    f"（{tags[0]}、{tags[1]}，{make_date} {format_minute(start_min)}-{format_minute(end_min)}）"
                )
                self.add_log(msg, "success")
                return True, msg

            seat_deadline = min(run_deadline, seat_start + seat_timeout)
            booked = [False, False]
            seat_taken = False
            hard_stop_msg: Optional[str] = None
            seat_try = 0

            while (
                not self._stop_event.is_set()
                and time.monotonic() < seat_deadline
                and not all(booked)
            ):
                rem_seat = seat_deadline - time.monotonic()
                if rem_seat <= 0:
                    break
                eff_timeout = max(0.3, min(req_timeout, rem_seat))
                seat_try += 1
                pending = [i for i in (0, 1) if not booked[i]]
                results: List[Optional[Dict[str, Any]]] = [None, None]
                errors: List[Optional[Exception]] = [None, None]

                def _submit(idx: int) -> None:
                    try:
                        with self._lock:
                            self.attempt_count += 1
                        results[idx] = clients[idx].book_seat(
                            seat_ids[idx], make_date, start_min, end_min, timeout=eff_timeout
                        )
                    except Exception as exc:
                        errors[idx] = exc

                threads = [
                    threading.Thread(target=_submit, args=(i,), daemon=True) for i in pending
                ]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()

                for idx in pending:
                    tag = tags[idx]
                    label = labels[idx]
                    exc = errors[idx]
                    if exc is not None:
                        if isinstance(exc, PermissionError):
                            self.add_log(f"[{tag}] 连号预约时会话过期 (20003)，正在自动重新登录...", "warn")
                            new_client = self._login_account_with_retry(
                                metas[idx][0],
                                metas[idx][1],
                                tag,
                                force_relogin=True,
                                failed_token=clients[idx].token,
                            )
                            if new_client is None:
                                return False, f"[{tag}] 重新登录失败"
                            clients[idx] = new_client
                        elif isinstance(exc, (requests.Timeout, requests.ConnectionError)):
                            if seat_try <= 2 or seat_try % 4 == 0:
                                self.add_log(f"  [{tag}][{label}] 网络繁忙/请求超时，继续重试...", "warn")
                        else:
                            if seat_try <= 2 or seat_try % 4 == 0:
                                self.add_log(f"  [{tag}][{label}] 接口异常: {exc}", "warn")
                        continue

                    res = results[idx] or {}
                    if res.get("status"):
                        booked[idx] = True
                        self.add_log(
                            f"[{tag}] 连号预约成功！{area.name} 座位 {label} "
                            f"（{make_date} {format_minute(start_min)}-{format_minute(end_min)}）",
                            "success",
                        )
                        continue
                    err_msg = str(res.get("message") or res)
                    if any(k in err_msg for k in HARD_STOP_KEYWORDS):
                        hard_stop_msg = hard_stop_msg or f"[{tag}] 预约中止: {err_msg}"
                        self.add_log(hard_stop_msg, "warn")
                    elif any(k in err_msg for k in SEAT_TAKEN_KEYWORDS):
                        seat_taken = True
                        self.add_log(
                            f"  [{tag}][{label}] {err_msg}，连号已被抢占，切换下一组连号...",
                            "warn",
                        )
                    elif seat_try <= 3 or seat_try % 5 == 0:
                        elapsed_s = time.monotonic() - seat_start
                        self.add_log(
                            f"  [{tag}][{label}] 第 {seat_try} 次 ({elapsed_s:.1f}s/{seat_timeout:.1f}s) "
                            f"服务器返回: {err_msg} → 继续刷新重试",
                            "warn",
                        )

                if all(booked) or seat_taken or hard_stop_msg:
                    break
                rem_wait = seat_deadline - time.monotonic()
                if rem_wait <= 0:
                    break
                self._stop_event.wait(min(interval, rem_wait))

            if all(booked):
                msg = (
                    f"[连号] 预约成功！{area.name} {labels[0]} + {labels[1]}"
                    f"（{tags[0]}、{tags[1]}，{make_date} {format_minute(start_min)}-{format_minute(end_min)}）"
                )
                self.add_log(msg, "success")
                return True, msg
            if any(booked):
                done_i = 0 if booked[0] else 1
                fail_i = 1 - done_i
                msg = (
                    f"[连号] 部分成功：{tags[done_i]} 已约到 {labels[done_i]}，"
                    f"{tags[fail_i]} 未约到 {labels[fail_i]}"
                )
                if hard_stop_msg:
                    msg += f"（{hard_stop_msg}）"
                self.add_log(msg, "warn")
                return True, msg
            if hard_stop_msg:
                return False, hard_stop_msg
            if self._stop_event.is_set():
                return False, "[连号] 已停止"

            tried_pairs.add(pair_key)
            with self._lock:
                self.switched_count += 1
            if not seat_taken and time.monotonic() < run_deadline:
                self.add_log(
                    f"[连号] {labels[0]}+{labels[1]} 已坚持 {seat_timeout:.1f}s 仍未全部成功，切换下一组连号...",
                    "warn",
                )

        msg = f"[连号] 已达到总抢座时长 ({total_duration:.0f}s)，暂未约到可用连号。"
        self.add_log(msg, "warn")
        return False, msg


class WatchWorkerMixin:
    """供 BookingTaskManager 混入的蹲点换座工作方法。

    依赖 BookingWorkerMixin 提供的 `_login_account_with_retry`。
    """

    def _find_watch_target(
        self,
        client: CCNULibraryClient,
        areas: List[AreaInfo],
        make_date: str,
        start_min: int,
        end_min: int,
        watch_targets: List[str],
        excluded: List[str],
        blocked_ids: Set[str],
        req_timeout: float,
    ) -> Optional[Tuple[AreaInfo, Dict[str, Any]]]:
        """蹲点扫描：寻找目标座位。

        - 若指定 watch_targets（座位号），严格按座位号顺序跨区域命中：
          账号自己的优先座位排在全局优先之前，区域顺序仅作同座号去重兜底；
        - 未指定时，按区域优先级返回第一个空闲座位。
        """
        target_order: List[str] = []
        for t in watch_targets:
            code = str(t).strip().upper()
            if code and code not in target_order:
                target_order.append(code)

        area_cache: Dict[str, Optional[Dict[str, Any]]] = {}

        def _load_area(area: AreaInfo) -> Optional[Dict[str, Any]]:
            if area.room_id in area_cache:
                return area_cache[area.room_id]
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
                area_cache[area.room_id] = None
                return None
            free_seats = filter_excluded_seats(free_seats, excluded)
            usable = [s for s in free_seats if str(s.get("id")) not in blocked_ids]
            data = {
                "usable": usable,
                "by_label": {
                    str(s.get("label", "")).strip().upper(): s for s in usable
                },
            }
            area_cache[area.room_id] = data
            return data

        if target_order:
            for label in target_order:
                for area in areas:
                    if self._stop_event.is_set():
                        return None
                    data = _load_area(area)
                    if data is None:
                        continue
                    hit = data["by_label"].get(label)
                    if hit is not None:
                        return area, hit
            return None

        for area in areas:
            if self._stop_event.is_set():
                return None
            data = _load_area(area)
            if data is not None and data["usable"]:
                return area, data["usable"][0]
        return None

    @staticmethod
    def _pick_reservation_for_same_seat(
        cur_raw: Any, last_res: Any, make_date: str
    ) -> Optional[Dict[str, Any]]:
        """优先匹配目标日期预约；若没有，则回退到当前正在使用/最近的有效预约。"""
        found = find_reservation_for_date(cur_raw, last_res, make_date)
        if found is not None:
            return found

        def _active(item: Any) -> bool:
            if not isinstance(item, dict) or not item.get("id"):
                return False
            status = str(item.get("status") or "").strip().upper()
            return status in ACTIVE_RESERVATION_STATUSES

        if _active(cur_raw):
            return cur_raw
        if isinstance(last_res, list):
            for item in last_res:
                if _active(item):
                    return item
        return None

    def _rebook_same_seat_account(
        self,
        client: CCNULibraryClient,
        username: str,
        password: str,
        tag: str,
        areas: List[AreaInfo],
        make_date: str,
        start_min: int,
        end_min: int,
        dry_run: bool,
        req_timeout: float,
        interval: float,
    ) -> Tuple[bool, str]:
        """同座改约：先结束当前有效预约，再按新设置的时间重约同一座位。"""
        last_check = time.monotonic()
        for _ in range(2):
            client, last_check = self._keep_session_fresh(
                client, username, password, tag, last_check
            )
            if client is None:
                return False, f"[{tag}] 会话过期且重新登录失败"
            try:
                if client.check_captcha_required(timeout=req_timeout):
                    msg = f"[{tag}] 系统要求滑块验证码（高峰期风控），请在浏览器中手动完成验证。"
                    self.add_log(msg, "warn")
                    return False, msg
                break
            except PermissionError:
                new_client = self._login_account_with_retry(
                    username, password, tag, force_relogin=True, failed_token=client.token
                )
                if new_client is None:
                    return False, f"[{tag}] 重新登录失败"
                client = new_client
            except Exception as exc:
                self.add_log(f"[{tag}] 检查风控状态超时/繁忙（继续处理）: {exc}", "warn")
                break

        try:
            cur_raw, last_res = client.get_current_reservations()
        except PermissionError:
            new_client = self._login_account_with_retry(
                username, password, tag, force_relogin=True, failed_token=client.token
            )
            if new_client is None:
                return False, f"[{tag}] 重新登录失败"
            client = new_client
            try:
                cur_raw, last_res = client.get_current_reservations()
            except Exception as exc:
                return False, f"[{tag}] 查询当前预约失败: {exc}"
        except Exception as exc:
            return False, f"[{tag}] 查询当前预约失败: {exc}"

        cur = self._pick_reservation_for_same_seat(cur_raw, last_res, make_date)
        if cur is None:
            return False, f"[{tag}] 未找到当前有效预约，无法同座改约。"
        seat_label = str(cur.get("seatLabel") or "").strip()
        if not seat_label:
            return False, f"[{tag}] 当前预约缺少座位号，无法同座改约。"
        in_use = is_reservation_in_use(cur)
        end_action = "结束当前座位使用" if in_use else "取消现有预约"
        time_desc = f"{make_date} {format_minute(start_min)}-{format_minute(end_min)}"
        self.add_log(
            f"[{tag}] 同座改约：{end_action} {seat_label}，并按新时间 {time_desc} 重约同一座位。",
            "info",
        )
        if dry_run:
            msg = f"[{tag}] [演练成功] 将{end_action} {seat_label}，并按 {time_desc} 重新预约同一座位。"
            self.add_log(msg, "success")
            return True, msg

        # 1) 结束当前占用（使用中走「结束使用」，未开始走「取消预约」）
        for attempt in range(3):
            try:
                end_res = end_current_reservation(client, cur)
                if not end_res.get("status"):
                    err_msg = str(end_res.get("message") or end_res)
                    return False, f"[{tag}] {end_action}失败: {err_msg}，未重约。"
                break
            except PermissionError:
                self.add_log(f"[{tag}] {end_action}时会话过期 (20003)，正在自动重新登录...", "warn")
                new_client = self._login_account_with_retry(
                    username, password, tag, force_relogin=True, failed_token=client.token
                )
                if new_client is None:
                    return False, f"[{tag}] 重新登录失败"
                client = new_client
                try:
                    cur_raw, last_res = client.get_current_reservations()
                    cur2 = self._pick_reservation_for_same_seat(cur_raw, last_res, make_date)
                except Exception as exc:
                    return False, f"[{tag}] 重新查询预约失败: {exc}"
                if cur2 is None:
                    break
                cur = cur2
                if attempt == 2:
                    return False, f"[{tag}] {end_action}时多次会话过期，已停止。"
            except Exception as exc:
                return False, f"[{tag}] {end_action}异常: {exc}，未重约。"

        done_word = "当前座位使用已结束" if in_use else "现有预约已取消"
        self.add_log(f"[{tag}] {done_word}（{seat_label}），正在按新时间重约同一座位...", "success")

        # 2) 在新时段查找同一座位（优先所选区域，找不到再查全部区域）
        target_label_up = seat_label.upper()
        search_areas: List[AreaInfo] = list(areas)
        seen_rooms = {a.room_id for a in search_areas}
        for area in ALL_AREAS:
            if area.room_id not in seen_rooms:
                search_areas.append(area)
                seen_rooms.add(area.room_id)

        seat: Optional[Dict[str, Any]] = None
        located_area: Optional[AreaInfo] = None
        for area in search_areas:
            if self._stop_event.is_set():
                return False, f"[{tag}] 同座改约已停止"
            try:
                free_seats = client.get_free_seats(
                    area.room_id, make_date, start_min, end_min, timeout=req_timeout
                )
            except PermissionError:
                new_client = self._login_account_with_retry(
                    username, password, tag, force_relogin=True, failed_token=client.token
                )
                if new_client is None:
                    return False, f"[{tag}] 重新登录失败"
                client = new_client
                continue
            except Exception as exc:
                self.add_log(f"[{tag}] 查询 [{area.name}] 空位失败: {exc}", "warn")
                continue
            for candidate in free_seats:
                if str(candidate.get("label", "")).strip().upper() == target_label_up:
                    seat = candidate
                    located_area = area
                    break
            if seat is not None:
                break

        if seat is None or located_area is None:
            msg = (
                f"[{tag}] 原座位 {seat_label} 已结束，但新时段 {time_desc} 未找到该座位空位"
                "（可能被占用或该时段不可预约）。"
            )
            self.add_log(msg, "warn")
            return False, msg

        seat_id = str(seat["id"])
        with self._lock:
            self.current_area = located_area.name
            self.current_seat = f"{tag}:{seat_label}"
            self.seat_start_mono = time.monotonic()

        # 3) 立即预约同一座位（保留短暂重试窗口）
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
                if any(k in book_err for k in SEAT_TAKEN_KEYWORDS):
                    self.add_log(f"[{tag}] 同一座位 {seat_label} 新时段被他人抢先: {book_err}", "warn")
                    break
                if "已有预约" in book_err:
                    if seat_try <= 3:
                        self.add_log(f"[{tag}] 服务端仍提示已有预约（可能缓存），重试中...", "info")
                        self._stop_event.wait(min(interval, 0.3))
                        continue
                    break
                if any(k in book_err for k in HARD_STOP_KEYWORDS):
                    self.add_log(f"[{tag}] 预约中止: {book_err}", "warn")
                    break
            except PermissionError:
                new_client = self._login_account_with_retry(
                    username, password, tag, force_relogin=True, failed_token=client.token
                )
                if new_client is None:
                    book_err = "会话过期且重新登录失败"
                    break
                client = new_client
                continue
            except Exception as exc:
                book_err = str(exc)
            self._stop_event.wait(min(interval, 0.3))

        if booked:
            with self._lock:
                self.switched_count += 1
            msg = (
                f"[{tag}] ✅ 同座改约成功！{located_area.name} 座位 {seat_label}"
                f"（{time_desc}）[第 {seat_try} 次提交]"
            )
            self.add_log(msg, "success")
            return True, msg
        msg = (
            f"[{tag}] 同座改约失败：原座位 {seat_label} 已结束，"
            f"重约新时段失败（{book_err or '未知原因'}）。"
        )
        self.add_log(msg, "warn")
        return False, msg

    def _run_watch_single_account(
        self,
        account: Dict[str, Any],
        areas: List[AreaInfo],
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
        same_seat: bool = False,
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

        if same_seat:
            return self._rebook_same_seat_account(
                client, username, password, tag, areas, make_date,
                start_min, end_min, dry_run, req_timeout, interval,
            )

        # 蹲点目标（账号优先/全局优先/手动目标座位）优先于所选区域：
        # 先定位目标座位所在区域，即使该区域没有勾选也直接蹲它
        watch_areas = list(areas)
        if watch_targets:
            client, target_areas = self._prewarm_preferred_areas(
                client, username, password, tag, areas, watch_targets, req_timeout
            )
            if client is None:
                return False, f"[{tag}] 登录失败"
            if target_areas:
                watch_areas = target_areas

        run_deadline = float("inf") if total_duration <= 0 else (time.monotonic() + total_duration)
        tried_target_ids: Set[str] = set()
        last_empty_log_mono = 0.0
        captcha_checked = False
        last_session_check = time.monotonic()

        while not self._stop_event.is_set() and time.monotonic() < run_deadline:
            client, last_session_check = self._keep_session_fresh(
                client, username, password, tag, last_session_check
            )
            if client is None:
                return False, f"[{tag}] 会话过期且重新登录失败"
            if not captcha_checked:
                try:
                    if client.check_captcha_required(timeout=req_timeout):
                        msg = f"[{tag}] 系统要求滑块验证码（高峰期风控），请在浏览器中手动完成验证。"
                        self.add_log(msg, "warn")
                        return False, msg
                    captcha_checked = True
                except PermissionError:
                    new_client = self._login_account_with_retry(username, password, tag, force_relogin=True, failed_token=client.token)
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

            # 查询当前生效预约与历史预约，按任务目标日期匹配
            # （次日未开始的 RESERVE 只在 lastMake 里，不能直接取 currentUseMake）
            try:
                cur_raw, last_res = client.get_current_reservations()
                cur = find_reservation_for_date(cur_raw, last_res, make_date)
            except PermissionError:
                self.add_log(f"[{tag}] 查询预约时会话过期 (20003)，正在自动重新登录...", "warn")
                new_client = self._login_account_with_retry(username, password, tag, force_relogin=True, failed_token=client.token)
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
                    client, watch_areas, make_date, start_min, end_min,
                    watch_targets, excluded, blocked, req_timeout,
                )
            except PermissionError:
                self.add_log(f"[{tag}] 扫描座位时会话过期 (20003)，正在自动重新登录...", "warn")
                new_client = self._login_account_with_retry(username, password, tag, force_relogin=True, failed_token=client.token)
                if new_client is None:
                    return False, f"[{tag}] 重新登录失败"
                client = new_client
                continue

            if pick is None:
                if tried_target_ids:
                    tried_target_ids.clear()
                elif time.monotonic() - last_empty_log_mono >= WATCH_PROGRESS_LOG_INTERVAL:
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

            in_use = bool(cur_id and is_reservation_in_use(cur))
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
                    cancel_res = end_current_reservation(client, cur)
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
                    # 会话过期时先重新登录并回到外层重新查询预约状态，避免状态不同步时盲目提交
                    self.add_log(f"[{tag}] {end_action}时会话过期 (20003)，正在自动重新登录...", "warn")
                    new_client = self._login_account_with_retry(username, password, tag, force_relogin=True, failed_token=client.token)
                    with self._lock:
                        claimed_seat_ids.discard(seat_id)
                    if new_client is None:
                        return False, f"[{tag}] 重新登录失败"
                    client = new_client
                    continue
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
                    if any(k in book_err for k in SEAT_TAKEN_KEYWORDS):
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
                    if any(k in book_err for k in HARD_STOP_KEYWORDS):
                        self.add_log(f"[{tag}] 预约中止: {book_err}", "warn")
                        break
                except PermissionError:
                    new_client = self._login_account_with_retry(username, password, tag, force_relogin=True, failed_token=client.token)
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
                    f"({make_date} {format_minute(start_min)}-{format_minute(end_min)}) "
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
