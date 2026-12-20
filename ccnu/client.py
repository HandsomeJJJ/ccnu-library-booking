"""华师图书馆预约系统 API 客户端（CAS 登录、HMAC 签名、查座/预约/取消）。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import threading
import time
import urllib.parse
import uuid
from typing import Any, Dict, List, Optional, Tuple

import requests
from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .core import (
    AES_IV,
    AES_KEY,
    BASE_API,
    CAS_LOGIN_URL,
    GOTO_PROJECT_URL,
    MAIN_BUILDING_ID,
    NANHU_BUILDING_ID,
    natural_sort_key,
)


SESSION_EXPIRED_CODES = {"20003", "401"}
SESSION_EXPIRED_KEYWORDS = (
    "登录已过期",
    "登录过期",
    "登录失效",
    "登录已失效",
    "会话过期",
    "会话已过期",
    "会话失效",
    "会话已失效",
    "token过期",
    "token 过期",
    "token已过期",
    "token访问过期",
    "token失效",
    "token 失效",
    "token无效",
    "token 无效",
    "未登录",
    "请重新登录",
    "重新登录",
    "认证过期",
    "认证失效",
)


def is_session_expired_response(data: Any) -> bool:
    """判断 API 响应是否表示登录会话已失效（兼容不同错误码与文案）。"""
    if not isinstance(data, dict):
        return False
    if str(data.get("code", "")).strip() in SESSION_EXPIRED_CODES:
        return True
    msg = f"{data.get('message') or ''} {data.get('msg') or ''}".lower()
    if any(k in msg for k in SESSION_EXPIRED_KEYWORDS):
        return True
    return any(k in msg for k in ("token", "会话", "登录")) and any(
        k in msg for k in ("过期", "失效", "无效", "超时")
    )


def decrypt_hmac_key(b64_ciphertext: str) -> str:
    """使用 AES-128-CBC / PKCS7 解密 getSysSet/PC 返回的 hmacKey。"""
    raw = base64.b64decode(b64_ciphertext)
    cipher = Cipher(algorithms.AES(AES_KEY), modes.CBC(AES_IV))
    decryptor = cipher.decryptor()
    padded = decryptor.update(raw) + decryptor.finalize()
    unpadder = sym_padding.PKCS7(128).unpadder()
    plain = unpadder.update(padded) + unpadder.finalize()
    return plain.decode("utf-8")


class CCNULibraryClient:
    def __init__(self, timeout: float = 5.0) -> None:
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
                "Origin": "https://kjyy.ccnu.edu.cn",
                "Referer": "https://kjyy.ccnu.edu.cn/jsq-v/",
            }
        )
        self.timeout = timeout
        self._lock = threading.RLock()
        self.token: Optional[str] = None
        self.user_info: Dict[str, Any] = {}
        self.sys_set: Dict[str, Any] = {}
        self.hmac_enabled: bool = False
        self.hmac_secret: Optional[str] = None

    # ---- 系统配置与 HMAC 签名 ----

    def fetch_sys_set(self) -> Dict[str, Any]:
        url = f"{BASE_API}/static/public/cg/getSysSet/PC"
        with self._lock:
            resp = self.session.post(
                url,
                json={},
                headers={"Content-Type": "application/json;charset=UTF-8", "loginType": "PC"},
                timeout=self.timeout,
            )
        resp.raise_for_status()
        payload = resp.json()
        if not payload.get("status"):
            raise RuntimeError(f"获取系统配置失败: {payload}")
        data = payload.get("data") or {}
        self.sys_set = data
        self.hmac_enabled = str(data.get("hmac", "0")) == "1"
        if self.hmac_enabled and data.get("hmacKey"):
            self.hmac_secret = decrypt_hmac_key(data["hmacKey"])
        return data

    def _build_api_headers(self, method: str = "POST") -> Dict[str, str]:
        if not self.token:
            raise RuntimeError("尚未登录，缺少 API token")
        headers = {
            "Content-Type": "application/json;charset=UTF-8",
            "token": self.token,
            "loginType": "PC",
        }
        if self.hmac_enabled and self.hmac_secret:
            req_id = str(uuid.uuid4())
            req_date = str(int(time.time() * 1000))
            msg = f"seat::{req_id}::{req_date}::{method.upper()}"
            sig = hmac.new(
                self.hmac_secret.encode("utf-8"),
                msg.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            headers["X-request-id"] = req_id
            headers["X-request-date"] = req_date
            headers["X-hmac-request-key"] = sig
        return headers

    def api_post(
        self,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        url = f"{BASE_API}{path}"
        with self._lock:
            resp = self.session.post(
                url,
                json={} if body is None else body,
                headers=self._build_api_headers("POST"),
                timeout=self.timeout if timeout is None else timeout,
            )
        if resp.status_code in (401, 403) or self._is_login_redirect(resp):
            raise PermissionError(f"登录会话已过期 (HTTP {resp.status_code})，请重新登录")
        resp.raise_for_status()
        content_type = resp.headers.get("Content-Type", "").lower()
        if "html" in content_type:
            raise PermissionError("登录会话已过期（返回登录页），请重新登录")
        data = resp.json()
        if is_session_expired_response(data):
            detail = data.get("message") or data.get("msg") or data.get("code") or ""
            raise PermissionError(f"登录会话已过期: {detail}，请重新登录")
        return data

    @staticmethod
    def _is_login_redirect(resp: requests.Response) -> bool:
        urls = [getattr(resp, "url", "") or ""]
        for hist in getattr(resp, "history", None) or []:
            urls.append(getattr(hist, "url", "") or "")
            urls.append(hist.headers.get("Location", "") if hasattr(hist, "headers") else "")
        return any("cas/login" in u.lower() or "/login" in u.lower() for u in urls if isinstance(u, str))

    # ---- 登录 ----

    def login_with_token(self, token: str) -> Dict[str, Any]:
        self.fetch_sys_set()
        self.token = token.strip()
        info = self.get_user_info()
        self.user_info = info
        return info

    def login_cas(self, username: str, password: str) -> Dict[str, Any]:
        """通过华师统一身份认证 (CAS) 登录并换取座位预约系统 API token。"""
        self.fetch_sys_set()

        # 1. 获取 CAS 登录页面及隐藏字段
        r1 = self.session.get(CAS_LOGIN_URL, timeout=self.timeout)
        r1.raise_for_status()
        html = r1.text

        # 若会话已登录，CAS 可能直接重定向回了带 token 的页面
        url_token = self._extract_token_from_url(r1.url)
        if not url_token:
            action_match = re.search(r'<form[^>]+id="fm1"[^>]+action="([^"]+)"', html)
            if not action_match:
                action_match = re.search(r'<form[^>]+action="([^"]*cas/login[^"]*)"', html)
            if not action_match:
                raise RuntimeError("无法在 CAS 页面中找到登录表单，请检查网络或校园网连接")
            form_action = urllib.parse.urljoin(r1.url, action_match.group(1))

            hidden_fields: Dict[str, str] = {}
            for m in re.finditer(r"<input\b[^>]*>", html, flags=re.IGNORECASE):
                tag = m.group(0)
                if not re.search(r'type=["\']hidden["\']', tag, flags=re.IGNORECASE):
                    continue
                name_m = re.search(r'name=["\']([^"\']+)["\']', tag)
                val_m = re.search(r'value=["\']([^"\']*)["\']', tag)
                if name_m:
                    hidden_fields[name_m.group(1)] = val_m.group(1) if val_m else ""

            form_data = dict(hidden_fields)
            form_data.update(
                {
                    "username": username,
                    "password": password,
                    "_eventId": hidden_fields.get("_eventId", "submit"),
                    "submit": "登录",
                }
            )

            # 2. 提交 CAS 登录表单并跟随重定向
            r2 = self.session.post(
                form_action,
                data=form_data,
                allow_redirects=True,
                timeout=self.timeout,
            )
            r2.raise_for_status()

            url_token = self._extract_token_from_url(r2.url)
            if not url_token:
                for hist in r2.history:
                    loc = hist.headers.get("Location", "")
                    url_token = self._extract_token_from_url(loc)
                    if url_token:
                        break

            if not url_token:
                err_m = re.search(
                    r'<div[^>]+(?:id=["\']msg["\']|class=["\'][^"\']*errors[^"\']*["\'])[^>]*>(.*?)</div>',
                    r2.text,
                    flags=re.IGNORECASE | re.DOTALL,
                )
                cas_err = re.sub(r"<[^>]+>", " ", err_m.group(1)).strip() if err_m else ""
                cas_err = re.sub(r"\s+", " ", cas_err)
                if "用户名或密码有误" in r2.text or "用户名或密码" in cas_err:
                    detail = cas_err or "用户名或密码有误"
                    raise ValueError(f"CAS 登录失败（{username}）：{detail}（为防锁号已停止重试）")
                if "验证码" in r2.text:
                    raise RuntimeError("CAS 登录触发了验证码，请先在浏览器中登录并使用 --token 参数")
                if cas_err:
                    raise RuntimeError(f"CAS 登录失败（{username}）：{cas_err}")
                # 若落地到项目列表页 (/rem/static/projectIndex)，主动跳转到座位预约项目获取临时 JWT
                if "kjyy.ccnu.edu.cn/rem/" in r2.url:
                    rp = self.session.get(
                        GOTO_PROJECT_URL,
                        allow_redirects=False,
                        timeout=self.timeout,
                    )
                    loc = rp.headers.get("Location", "")
                    url_token = self._extract_token_from_url(loc) or self._extract_token_from_url(rp.url)

            if not url_token:
                raise RuntimeError(f"CAS 登录未返回预约系统 token，最终跳转地址: {r2.url}")

        # 3. 用 URL 中的临时 CAS JWT 换取正式 API token
        exchange_url = f"{BASE_API}/static/public/auth/cas/{url_token}"
        r3 = self.session.post(
            exchange_url,
            json={"token": url_token, "loginType": "PC"},
            headers={"Content-Type": "application/json;charset=UTF-8", "loginType": "PC"},
            timeout=self.timeout,
        )
        r3.raise_for_status()
        payload = r3.json()
        if not payload.get("status"):
            raise RuntimeError(f"换取预约系统 token 失败: {payload}")
        data = payload.get("data") or {}
        self.token = data.get("token")
        self.user_info = data.get("userInfoRes") or {}
        if not self.token:
            raise RuntimeError(f"登录响应中缺少 token: {payload}")
        return self.user_info

    @staticmethod
    def _extract_token_from_url(url: str) -> Optional[str]:
        if not url:
            return None
        parsed = urllib.parse.urlparse(url)
        for part in (parsed.query, parsed.fragment):
            if not part:
                continue
            q_str = part.split("?", 1)[1] if "?" in part else part
            qs = urllib.parse.parse_qs(q_str)
            tokens = qs.get("token")
            if tokens and tokens[0]:
                return tokens[0]
        return None

    # ---- 查询接口 ----

    def get_user_info(self) -> Dict[str, Any]:
        res = self.api_post("/static/frontApi/user/getUserInfo", {})
        if not res.get("status"):
            raise RuntimeError(f"获取用户信息失败: {res}")
        return res.get("data") or {}

    def refresh_session(self) -> Dict[str, Any]:
        """定时保活：轻量拉取用户信息刷新会话，同时尽早发现登录过期。"""
        info = self.get_user_info()
        self.user_info = info
        return info

    def get_building_floor_dates(self) -> Dict[str, Any]:
        res = self.api_post("/static/frontApi/res/buildingFloorDate", {})
        if not res.get("status"):
            raise RuntimeError(f"获取楼栋和可预约日期失败: {res}")
        return res.get("data") or {}

    def get_rooms(
        self,
        building_id: str,
        make_date: str,
        begin_minute: int = -1,
        end_minute: int = 0,
        floor_id: int = 0,
    ) -> List[Dict[str, Any]]:
        body = {
            "beginMinute": begin_minute,
            "currentPage": 1,
            "endMinute": end_minute,
            "floorId": floor_id,
            "minMinute": 0,
            "pageSize": 50,
            "power": False,
            "roomType": False,
            "sortField": "",
            "sortType": "",
            "windows": False,
        }
        res = self.api_post(
            f"/static/frontApi/res/findRoomDuration/{building_id}/{make_date}",
            body,
        )
        if not res.get("status"):
            raise RuntimeError(f"查询区域失败: {res}")
        data = res.get("data") or {}
        return data.get("pageList") or []

    def get_nanhu_rooms(
        self,
        make_date: str,
        begin_minute: int = -1,
        end_minute: int = 0,
        floor_id: int = 0,
    ) -> List[Dict[str, Any]]:
        return self.get_rooms(NANHU_BUILDING_ID, make_date, begin_minute, end_minute, floor_id)

    def get_main_rooms(
        self,
        make_date: str,
        begin_minute: int = -1,
        end_minute: int = 0,
        floor_id: int = 0,
    ) -> List[Dict[str, Any]]:
        return self.get_rooms(MAIN_BUILDING_ID, make_date, begin_minute, end_minute, floor_id)

    def get_free_seats(
        self,
        room_id: str,
        make_date: str,
        begin_minute: int,
        end_minute: int,
        timeout: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """返回指定区域在指定日期与时间段内的所有空闲座位列表。"""
        body = {
            "beginMinute": begin_minute,
            "endMinute": end_minute,
            "minMinute": 0,
        }
        res = self.api_post(
            f"/static/frontApi/res/freeSeatIdsDuration/{room_id}/{make_date}",
            body,
            timeout=timeout,
        )
        if not res.get("status"):
            raise RuntimeError(f"查询空闲座位失败: {res}")
        seats_map = res.get("data") or {}
        free_seats = [
            seat for seat in seats_map.values()
            if isinstance(seat, dict) and seat.get("status") == "FREE"
        ]
        # 按座位编号自然排序，方便阅读与稳定选择
        free_seats.sort(key=lambda s: natural_sort_key(str(s.get("label", ""))))
        return free_seats

    def get_all_seats(
        self, room_id: str, timeout: Optional[float] = None
    ) -> List[Dict[str, Any]]:
        """返回指定区域的全部座位（含已占用），含 id 与 label。

        数据来自官网座位布局接口 querySeatLayout；响应 data 是「JSON + _updVersion_N」拼接串。
        """
        res = self.api_post(
            f"/static/frontApi/res/querySeatLayout/{room_id}/0", {}, timeout=timeout
        )
        if not res.get("status"):
            raise RuntimeError(f"查询座位列表失败: {res}")
        raw = res.get("data")
        layout: Any = {}
        if isinstance(raw, str) and raw.strip():
            try:
                layout, _ = json.JSONDecoder().raw_decode(raw.lstrip())
            except ValueError:
                layout = {}
        elif isinstance(raw, dict):
            layout = raw
        seats: List[Dict[str, Any]] = []
        for obj in layout.get("objects") or []:
            if not isinstance(obj, dict):
                continue
            seat = obj.get("seat")
            if not isinstance(seat, dict):
                continue
            sid = str(seat.get("id") or "").strip()
            if not sid:
                continue
            seats.append({"id": sid, "label": str(seat.get("label") or sid).strip()})
        seats.sort(key=lambda s: natural_sort_key(s["label"]))
        return seats

    def check_captcha_required(self, timeout: Optional[float] = None) -> bool:
        """检查当前预约是否要求滑块验证码（不尝试绕过验证码）。"""
        mack_captcha = str(self.sys_set.get("mackCaptcha", "0"))
        if mack_captcha == "0":
            return False
        if mack_captcha == "2":
            return True
        res = self.api_post("/static/cap/cg/checkHigh", {}, timeout=timeout)
        return bool(res.get("data"))

    def book_seat(
        self,
        seat_id: str,
        make_date: str,
        start_minute: int,
        end_minute: int,
        cap_token: str = "capToken",
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """提交预约请求。"""
        path = (
            f"/static/frontApi/make/freeBook/{seat_id}/{make_date}/"
            f"{start_minute}/{end_minute}?capToken={urllib.parse.quote(cap_token)}"
        )
        return self.api_post(path, {}, timeout=timeout)

    def get_current_reservations(self) -> Tuple[Any, List[Dict[str, Any]]]:
        cur = self.api_post("/static/frontApi/user/currentUseMake", {})
        last = self.api_post("/static/frontApi/user/lastMake", {})
        return cur.get("data"), (last.get("data") or [])

    def cancel_reservation(self, reservation_id: str) -> Dict[str, Any]:
        """取消预约（仅适用于未开始的预约 RESERVE，已签到使用中会被官网拒绝）。"""
        return self.api_post(f"/static/frontApi/make/cancel/{reservation_id}", {})

    def stop_reservation(self) -> Dict[str, Any]:
        """结束当前座位使用（已签到/使用中 CHECK_IN，对应官网「结束使用」）。"""
        return self.api_post("/static/frontApi/make/stop", {})
