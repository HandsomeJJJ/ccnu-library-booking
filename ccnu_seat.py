#!/usr/bin/env python3
"""
华中师范大学图书馆（南湖分馆）本地座位预约脚本

功能：
- 仅针对南湖分馆（8个区域），支持按优先级选择多个区域（如二楼开敞区、二楼卡座区）
- 支持自由选择预约日期（今天 / 明天 / 指定日期）和时间段（如 08:00-22:00 或 now-22:00）
- 支持定时抢第二天座位（默认每天 18:00:00 准点开抢，提前自动登录预热）
- 支持查看空闲座位、查看当前预约、取消预约、交互式菜单模式

依赖：Python 3.9+, requests, cryptography
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import getpass
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

# ---------------------------------------------------------------------------
# 常量定义（南湖分馆专用）
# ---------------------------------------------------------------------------

BASE_API = "https://kjyy.ccnu.edu.cn/jsq"
PORTAL_URL = "https://kjyy.ccnu.edu.cn/"
CAS_LOGIN_URL = (
    "https://kjyy.ccnu.edu.cn/rem/static/sso/login"
    "?redirectUrl=https%3A%2F%2Fkjyy.ccnu.edu.cn%2Fjsq-v%2F"
)
SEAT_PROJECT_ID = "1981289670190006272"
GOTO_PROJECT_URL = f"https://kjyy.ccnu.edu.cn/rem/static/gotoProject/{SEAT_PROJECT_ID}"

AES_KEY = b"server_date_time"  # 16 bytes (AES-128-CBC)
AES_IV = b"client_date_time"   # 16 bytes

NANHU_BUILDING_ID = "1995324636303638528"
NANHU_BUILDING_NAME = "南湖分馆"
MAIN_BUILDING_ID = "1995324276570767360"
MAIN_BUILDING_NAME = "主馆图书馆"

OPEN_MINUTE = 450    # 07:30
CLOSE_MINUTE = 1320  # 22:00
STEP_MINUTE = 30
# 单次预约时长上限 = 开馆 07:30 ~ 闭馆 22:00（官网实测该跨度可用）
MAX_DURATION_MINUTE = CLOSE_MINUTE - OPEN_MINUTE  # 870 分钟 = 14.5 小时

# 预约接口返回消息的分类关键词（CLI 与 GUI 共用，避免两处定义漂移）
# 明确不可通过重试解决的中止类错误
HARD_STOP_KEYWORDS = ("已有预约", "黑名单", "违约", "验证码", "不在开放", "未到预约时间")
# 明确表示目标座位被他人抢走/不可用，应立即换座
SEAT_TAKEN_KEYWORDS = ("已被预约", "已被占用", "已占用", "不可预约", "已被选", "不存在")


@dataclass(frozen=True)
class AreaInfo:
    index: int
    alias: str
    floor: str
    floor_id: str
    name: str
    room_id: str
    seat_total: int
    campus: str = "nanhu"
    building_id: str = NANHU_BUILDING_ID


NANHU_AREAS: List[AreaInfo] = [
    AreaInfo(1, "1f-open",   "南湖分馆一楼", "1995330412514557952", "南湖分馆一楼开敞座位区",     "1995338268580167680", 156, "nanhu", NANHU_BUILDING_ID),
    AreaInfo(2, "1f-atrium", "南湖分馆一楼", "1995330412514557952", "南湖分馆一楼中庭开敞座位区", "1995338594917990400", 172, "nanhu", NANHU_BUILDING_ID),
    AreaInfo(3, "1f-study",  "南湖分馆一楼", "1995330412514557952", "南湖一楼自习室",             "2099328981735817216", 61,  "nanhu", NANHU_BUILDING_ID),
    AreaInfo(4, "1f-quiet",  "南湖分馆一楼", "1995330412514557952", "南湖一楼静音自习间区域",     "2100874446528823296", 10,  "nanhu", NANHU_BUILDING_ID),
    AreaInfo(5, "2f-train",  "南湖分馆二楼", "1995330565287886848", "南湖二楼培训室",             "2099340423893598208", 48,  "nanhu", NANHU_BUILDING_ID),
    AreaInfo(6, "2f-booth",  "南湖分馆二楼", "1995330565287886848", "南湖分馆二楼卡座区",         "1995339150692630528", 104, "nanhu", NANHU_BUILDING_ID),
    AreaInfo(7, "2f-round",  "南湖分馆二楼", "1995330565287886848", "南湖二楼圆桌区",             "2099337183667929088", 52,  "nanhu", NANHU_BUILDING_ID),
    AreaInfo(8, "2f-open",   "南湖分馆二楼", "1995330565287886848", "南湖分馆二楼开敞座位区",     "1995338850321743872", 148, "nanhu", NANHU_BUILDING_ID),
]

MAIN_AREAS: List[AreaInfo] = [
    AreaInfo(9,  "main-1f-study",    "主馆图书馆一楼", "1995325023815385088", "一楼综合学习室",             "1995332665354928128", 360, "main", MAIN_BUILDING_ID),
    AreaInfo(10, "main-2f-borrow1",  "主馆图书馆二楼", "1995329389095993344", "二楼借阅室（一）",           "1995332883496484864", 256, "main", MAIN_BUILDING_ID),
    AreaInfo(11, "main-2f-borrow2",  "主馆图书馆二楼", "1995329389095993344", "二楼借阅室（二）",           "1995333003986255872", 92,  "main", MAIN_BUILDING_ID),
    AreaInfo(12, "main-2f-corridor", "主馆图书馆二楼", "1995329389095993344", "二楼自习走廊",               "1995333152401702912", 14,  "main", MAIN_BUILDING_ID),
    AreaInfo(13, "main-3f-borrow3",  "主馆图书馆三楼", "1995329515277434880", "三楼借阅室（三）",           "1995333344618266624", 276, "main", MAIN_BUILDING_ID),
    AreaInfo(14, "main-3f-corridor", "主馆图书馆三楼", "1995329515277434880", "三楼自习走廊",               "2004019032295411712", 7,   "main", MAIN_BUILDING_ID),
    AreaInfo(15, "main-4f-future",   "主馆图书馆四楼", "1995329664909230080", "四楼未来学习中心（试运行）", "1995333787863924736", 221, "main", MAIN_BUILDING_ID),
    AreaInfo(16, "main-5f-borrow4",  "主馆图书馆五楼", "1995329762552627200", "五楼借阅室（四）",           "1995334401171832832", 248, "main", MAIN_BUILDING_ID),
    AreaInfo(17, "main-5f-borrow5",  "主馆图书馆五楼", "1995329762552627200", "五楼借阅室（五）",           "1995334528976470016", 73,  "main", MAIN_BUILDING_ID),
    AreaInfo(18, "main-5f-corridor", "主馆图书馆五楼", "1995329762552627200", "五楼自习走廊",               "2004016577205702656", 27,  "main", MAIN_BUILDING_ID),
    AreaInfo(19, "main-6f-read1",    "主馆图书馆六楼", "1995329939724222464", "六楼阅览室（一）",           "1995334920397307904", 102, "main", MAIN_BUILDING_ID),
    AreaInfo(20, "main-6f-foreign",  "主馆图书馆六楼", "1995329939724222464", "六楼外文借阅室",             "1995335580547203072", 144, "main", MAIN_BUILDING_ID),
    AreaInfo(21, "main-6f-corridor", "主馆图书馆六楼", "1995329939724222464", "六楼自习走廊",               "2004016827794395136", 15,  "main", MAIN_BUILDING_ID),
    AreaInfo(22, "main-7f-read2",    "主馆图书馆七楼", "1995330065884692480", "七楼阅览室（二）",           "1995336024782716928", 248, "main", MAIN_BUILDING_ID),
    AreaInfo(23, "main-7f-read3",    "主馆图书馆七楼", "1995330065884692480", "七楼阅览室（三）",           "1995336144576233472", 84,  "main", MAIN_BUILDING_ID),
    AreaInfo(24, "main-7f-corridor", "主馆图书馆七楼", "1995330065884692480", "七楼自习走廊",               "2004017054660104192", 14,  "main", MAIN_BUILDING_ID),
    AreaInfo(25, "main-9f-read",     "主馆图书馆九楼", "1995330269799170048", "九楼阅览室",                 "1995336495886942208", 280, "main", MAIN_BUILDING_ID),
]

ALL_AREAS: List[AreaInfo] = NANHU_AREAS + MAIN_AREAS

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "config.json"


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------

def log(msg: str) -> None:
    now = dt.datetime.now().strftime("%H:%M:%S.%f")[:-3]
    print(f"[{now}] {msg}", flush=True)


def notify_success(title: str, message: str) -> None:
    """发送系统桌面通知（抢座成功时用），纯系统命令实现，零第三方依赖。

    - macOS: osascript display notification
    - Windows: PowerShell 调用 Win10+ Toast（失败则回退到气球提示）
    任何失败都静默忽略，绝不影响抢座主流程。
    """
    def _run(cmd: List[str], timeout: float = 6.0) -> None:
        try:
            subprocess.run(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
            )
        except Exception:
            pass

    # 清理可能对脚本引擎造成语法问题的字符
    t = str(title or "图书馆预约").replace("\r", " ").replace("\n", " ")
    m = str(message or "").replace("\r", " ").replace("\n", " ")

    if sys.platform == "darwin":
        # AppleScript 字符串需转义反斜杠与双引号
        def _esc(s: str) -> str:
            return s.replace("\\", "\\\\").replace('"', '\\"')
        script = (
            f'display notification "{_esc(m)}" with title "{_esc(t)}" '
            f'sound name "Glass"'
        )
        _run(["osascript", "-e", script])
    elif sys.platform == "win32":
        # PowerShell 内联脚本：优先 Toast，失败回退气球提示
        def _ps_esc(s: str) -> str:
            return s.replace("'", "''")
        ps = f"""
$title = '{_ps_esc(t)}'
$msg = '{_ps_esc(m)}'
try {{
  [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
  $tmpl = [Windows.UI.Notifications.ToastTemplateDefinition]::ToastText02
  $xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent($tmpl)
  $texts = $xml.GetElementsByTagName('text')
  $texts[0].AppendChild($xml.CreateTextNode($title)) | Out-Null
  $texts[1].AppendChild($xml.CreateTextNode($msg)) | Out-Null
  $toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
  [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('CCNU-Library-Booking').Show($toast)
}} catch {{
  try {{
    Add-Type -AssemblyName System.Windows.Forms
    $ni = New-Object System.Windows.Forms.NotifyIcon
    $ni.Icon = [System.Drawing.SystemIcons]::Information
    $ni.BalloonTipTitle = $title
    $ni.BalloonTipText = $msg
    $ni.Visible = $true
    $ni.ShowBalloonTip(10000)
    Start-Sleep -Seconds 12
    $ni.Dispose()
  }} catch {{ }}
}}
"""
        _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], timeout=20.0)


def decrypt_hmac_key(b64_ciphertext: str) -> str:
    """使用 AES-128-CBC / PKCS7 解密 getSysSet/PC 返回的 hmacKey。"""
    raw = base64.b64decode(b64_ciphertext)
    cipher = Cipher(algorithms.AES(AES_KEY), modes.CBC(AES_IV))
    decryptor = cipher.decryptor()
    padded = decryptor.update(raw) + decryptor.finalize()
    unpadder = sym_padding.PKCS7(128).unpadder()
    plain = unpadder.update(padded) + unpadder.finalize()
    return plain.decode("utf-8")


def parse_date(date_str: str) -> str:
    """解析 today / tomorrow / YYYY-MM-DD。"""
    s = date_str.strip().lower()
    today = dt.date.today()
    if s in ("today", "今天", "0"):
        return today.strftime("%Y-%m-%d")
    if s in ("tomorrow", "明天", "1"):
        return (today + dt.timedelta(days=1)).strftime("%Y-%m-%d")
    try:
        parsed = dt.datetime.strptime(s, "%Y-%m-%d").date()
        return parsed.strftime("%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"无法解析日期 '{date_str}'，请使用 today / tomorrow / YYYY-MM-DD") from exc


def parse_time_to_minute(time_str: str, allow_now: bool = True) -> int:
    """将 'HH:MM'、整数分钟或 'now' 转为分钟数（'now' 返回 -1）。"""
    s = str(time_str).strip().lower()
    if allow_now and s in ("now", "现在", "-1"):
        return -1
    if s.isdigit():
        return int(s)
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    if not m:
        raise ValueError(f"无法解析时间 '{time_str}'，请使用 HH:MM（如 08:00、22:00）或 now")
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"时间超出范围: '{time_str}'")
    return hh * 60 + mm


def parse_at_time(time_str: str, now: Optional[dt.datetime] = None) -> dt.datetime:
    """解析开抢时刻 HH:MM / HH:MM:SS，返回当天对应 datetime。

    带完整校验：非数字、字段数错误、时分秒越界都会给出明确中文提示。
    """
    s = str(time_str or "").strip()
    parts = s.split(":")
    if len(parts) not in (2, 3):
        raise ValueError(f"开抢时间格式应为 HH:MM 或 HH:MM:SS（如 18:00:00），收到 '{s}'")
    try:
        nums = [int(p.strip()) for p in parts]
    except ValueError as exc:
        raise ValueError(f"开抢时间含非数字字段: '{s}'") from exc
    hh, mm = nums[0], nums[1]
    ss = nums[2] if len(nums) == 3 else 0
    if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
        raise ValueError(f"开抢时间超出范围: '{s}'（时 0-23，分/秒 0-59）")
    base = now or dt.datetime.now()
    return base.replace(hour=hh, minute=mm, second=ss, microsecond=0)


RESERVATION_STATUS_MAP: Dict[str, str] = {
    "RESERVE": "已预约",
    "MAKE": "已预约",
    "CHECK_IN": "使用中",
    "CHECKIN": "使用中",
    "SIGN_IN": "使用中",
    "SIGNIN": "使用中",
    "IN_USE": "使用中",
    "USING": "使用中",
    "USE": "使用中",
    "LEAVE": "暂离",
    "TEMP_LEAVE": "暂离",
    "CANCEL": "已取消",
    "CANCELED": "已取消",
    "CANCELLED": "已取消",
    "FINISH": "已结束",
    "FINISHED": "已结束",
    "COMPLETE": "已结束",
    "COMPLETED": "已结束",
    "CHECK_OUT": "已结束",
    "CHECKOUT": "已结束",
    "END": "已结束",
    "OVER": "已结束",
    "TIMEOUT": "已超时",
    "EXPIRED": "已超时",
    "OVERDUE": "已超时",
    "NO_SIGN": "未签到/已违约",
    "VIOLATION": "已违约",
    "DEFAULT": "已违约",
    "BREACH": "已违约",
}


def format_reservation_status(status: Any) -> str:
    raw = str(status or "").strip()
    if not raw:
        return "未知"
    return RESERVATION_STATUS_MAP.get(raw.upper(), raw)


def format_minute(minute: int) -> str:
    if minute < 0:
        return "现在(now)"
    return f"{minute // 60:02d}:{minute % 60:02d}"


def resolve_areas(area_specs: List[str], campus: Optional[str] = None) -> List[AreaInfo]:
    """按编号、别名、中文关键词或 roomId 匹配图书馆区域（支持南湖分馆与主馆图书馆），保持优先级顺序。"""
    if not area_specs:
        if campus == "main":
            return list(MAIN_AREAS)
        if campus == "nanhu":
            return list(NANHU_AREAS)
        return list(ALL_AREAS)

    resolved: List[AreaInfo] = []
    seen_ids = set()

    for raw in area_specs:
        token = raw.strip()
        if not token:
            continue
        matched: List[AreaInfo] = []
        # 1. 精确匹配编号、别名、room_id、全名
        for area in ALL_AREAS:
            if (
                token == str(area.index)
                or token.lower() == area.alias.lower()
                or token == area.room_id
                or token == area.name
            ):
                matched = [area]
                break
        # 2. 模糊匹配中文名称（例如 "二楼开敞"、"卡座"、"九楼"）
        if not matched:
            for area in ALL_AREAS:
                if token in area.name or token in f"{area.floor}{area.name}":
                    matched.append(area)
        if not matched:
            available = ", ".join(f"{a.index}:{a.alias}({a.name})" for a in ALL_AREAS)
            raise ValueError(f"未找到匹配的图书馆区域 '{token}'。可选区域：{available}")
        for area in matched:
            if area.room_id not in seen_ids:
                seen_ids.add(area.room_id)
                resolved.append(area)
    return resolved


def load_config(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------------------
# API 客户端
# ---------------------------------------------------------------------------

class CCNULibraryClient:
    def __init__(self, timeout: float = 10.0) -> None:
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
        self.token: Optional[str] = None
        self.user_info: Dict[str, Any] = {}
        self.sys_set: Dict[str, Any] = {}
        self.hmac_enabled: bool = False
        self.hmac_secret: Optional[str] = None

    # ---- 系统配置与 HMAC 签名 ----

    def fetch_sys_set(self) -> Dict[str, Any]:
        url = f"{BASE_API}/static/public/cg/getSysSet/PC"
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
        resp = self.session.post(
            url,
            json={} if body is None else body,
            headers=self._build_api_headers("POST"),
            timeout=self.timeout if timeout is None else timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        if str(data.get("code")) == "20003":
            raise PermissionError("登录会话已过期 (code=20003)，请重新登录")
        return data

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
        free_seats.sort(key=lambda s: _natural_sort_key(str(s.get("label", ""))))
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
        seats.sort(key=lambda s: _natural_sort_key(s["label"]))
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


# 当前预约处于「使用中」时官网不给取消，只能结束使用
IN_USE_RESERVATION_STATUSES = ("CHECK_IN", "LEAVE_EARLY", "AWAY")


def is_reservation_in_use(cur: Any) -> bool:
    """判断当前预约是否处于使用中（需走「结束使用」而非「取消预约」）。"""
    if not isinstance(cur, dict):
        return False
    status = str(cur.get("status") or "").strip().upper()
    if status in IN_USE_RESERVATION_STATUSES:
        return True
    if status == "RESERVE":
        return False
    return bool(cur.get("isSign"))


def end_current_reservation(
    client: "CCNULibraryClient", cur: Dict[str, Any]
) -> Dict[str, Any]:
    """结束当前预约：使用中的走「结束使用」，未开始的走「取消预约」。"""
    if is_reservation_in_use(cur):
        return client.stop_reservation()
    return client.cancel_reservation(str(cur.get("id")))


def _natural_sort_key(text: str) -> List[Any]:
    return [int(tok) if tok.isdigit() else tok for tok in re.split(r"(\d+)", text)]


# ---------------------------------------------------------------------------
# 核心业务逻辑
# ---------------------------------------------------------------------------

def filter_excluded_seats(
    free_seats: List[Dict[str, Any]],
    excluded_labels: Optional[List[str]],
) -> List[Dict[str, Any]]:
    if not free_seats or not excluded_labels:
        return list(free_seats)
    excluded_set = {lbl.strip().upper() for lbl in excluded_labels if str(lbl).strip()}
    if not excluded_set:
        return list(free_seats)
    return [
        s for s in free_seats
        if str(s.get("label", "")).strip().upper() not in excluded_set
    ]


def pick_seat(
    free_seats: List[Dict[str, Any]],
    preferred_labels: List[str],
    excluded_labels: Optional[List[str]] = None,
) -> Optional[Dict[str, Any]]:
    available = filter_excluded_seats(free_seats, excluded_labels)
    if not available:
        return None
    if preferred_labels:
        by_label = {str(s.get("label", "")).strip().upper(): s for s in available}
        for pref in preferred_labels:
            hit = by_label.get(pref.strip().upper())
            if hit:
                return hit
    return available[0]


def validate_booking_time(make_date: str, start_min: int, end_min: int) -> None:
    today_str = dt.date.today().strftime("%Y-%m-%d")
    if make_date > today_str and start_min == -1:
        raise ValueError("预约第二天（或未来日期）时不能使用 start=now，请指定具体开始时间，例如 07:30 或 08:00")
    if start_min != -1 and start_min < OPEN_MINUTE:
        raise ValueError(f"开始时间 {format_minute(start_min)} 早于开馆时间 {format_minute(OPEN_MINUTE)}")
    if end_min > CLOSE_MINUTE:
        raise ValueError(f"结束时间 {format_minute(end_min)} 晚于闭馆时间 {format_minute(CLOSE_MINUTE)}")
    if start_min != -1 and end_min <= start_min:
        raise ValueError(f"结束时间 {format_minute(end_min)} 必须晚于开始时间 {format_minute(start_min)}")
    if start_min != -1 and (end_min - start_min) > MAX_DURATION_MINUTE:
        raise ValueError(f"单次预约时长不能超过 {MAX_DURATION_MINUTE // 60} 小时")


def attempt_book_once(
    client: CCNULibraryClient,
    areas: List[AreaInfo],
    make_date: str,
    start_min: int,
    end_min: int,
    preferred_seats: List[str],
    dry_run: bool = False,
    excluded_seats: Optional[List[str]] = None,
) -> Tuple[bool, str]:
    """按区域优先级扫描空闲座位并尝试预约。返回 (是否成功或应停止, 消息)。"""
    # 预约前检查是否触发滑块验证码
    if client.check_captcha_required():
        return (
            True,
            "当前系统要求滑块验证码（高峰期风控），本脚本不会绕过验证码，请在浏览器中手动完成验证与预约。",
        )

    for area in areas:
        try:
            raw_free_seats = client.get_free_seats(area.room_id, make_date, start_min, end_min)
        except Exception as exc:
            log(f"  查询区域 [{area.name}] 失败: {exc}")
            continue

        if not raw_free_seats:
            log(f"  [{area.name}] 暂无符合时间段的空闲座位")
            continue

        free_seats = filter_excluded_seats(raw_free_seats, excluded_seats)
        if not free_seats:
            log(f"  [{area.name}] 当前空闲座位均在排除列表中，跳过")
            continue

        target = pick_seat(free_seats, preferred_seats, excluded_seats)
        if not target:
            continue

        seat_id = str(target["id"])
        seat_label = str(target.get("label", seat_id))
        log(
            f"  [{area.name}] 找到 {len(free_seats)} 个空位，选中座位 {seat_label} "
            f"({make_date} {format_minute(start_min)} - {format_minute(end_min)})"
        )

        if dry_run:
            return True, f"[演练模式 DRY-RUN] 将预约 [{area.name}] 座位 {seat_label} (seatId={seat_id})"

        # 依次尝试首选座位，若被别人抢走则自动尝试同区域下一个空位（最多试 3 个）
        candidates = [target] + [s for s in free_seats if s["id"] != target["id"]][:2]
        for cand in candidates:
            c_id = str(cand["id"])
            c_label = str(cand.get("label", c_id))
            res = client.book_seat(c_id, make_date, start_min, end_min)
            if res.get("status"):
                return (
                    True,
                    f"预约成功！区域: {area.name} | 座位: {c_label} | "
                    f"时间: {make_date} {format_minute(start_min)}-{format_minute(end_min)}",
                )
            msg = str(res.get("message") or res)
            log(f"  座位 {c_label} 预约未成功: {msg}")
            if any(k in msg for k in HARD_STOP_KEYWORDS):
                if "未到预约时间" in msg:
                    return False, msg
                return True, f"预约中止: {msg}"

    return False, "所选南湖区域当前均无可用座位"


def wait_until(target_dt: dt.datetime, prelogin_seconds: int = 30) -> bool:
    """等待到目标时间前 prelogin_seconds 秒，然后精准等待到目标时间。"""
    now = dt.datetime.now()
    if now >= target_dt:
        return False

    pre_dt = target_dt - dt.timedelta(seconds=prelogin_seconds)
    if now < pre_dt:
        wait_sec = (pre_dt - now).total_seconds()
        log(
            f"距离开抢时间 {target_dt.strftime('%Y-%m-%d %H:%M:%S')} 还有 "
            f"{int(wait_sec // 3600)}小时{int((wait_sec % 3600) // 60)}分{int(wait_sec % 60)}秒，"
            f"将于 {pre_dt.strftime('%H:%M:%S')} 自动登录预热..."
        )
        while True:
            rem = (pre_dt - dt.datetime.now()).total_seconds()
            if rem <= 0:
                break
            time.sleep(min(rem, 10.0))
    return True


def sleep_precisely_until(target_dt: dt.datetime) -> None:
    while True:
        rem = (target_dt - dt.datetime.now()).total_seconds()
        if rem <= 0:
            return
        if rem > 1.0:
            time.sleep(rem - 0.5)
        elif rem > 0.05:
            time.sleep(0.02)
        else:
            time.sleep(0.005)


# ---------------------------------------------------------------------------
# 登录辅助
# ---------------------------------------------------------------------------

def get_credentials(args: argparse.Namespace, cfg: Dict[str, Any]) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    token = getattr(args, "token", None) or os.environ.get("CCNU_TOKEN") or cfg.get("token")
    username = getattr(args, "username", None) or os.environ.get("CCNU_USERNAME") or cfg.get("username")
    password = getattr(args, "password", None) or os.environ.get("CCNU_PASSWORD") or cfg.get("password")
    return username, password, token


def ensure_logged_in(
    client: CCNULibraryClient,
    username: Optional[str],
    password: Optional[str],
    token: Optional[str],
) -> None:
    if token:
        log("使用已有 token 登录...")
        info = client.login_with_token(token)
        log(f"登录成功: {info.get('fullName', '')} ({info.get('username', '')})")
        return

    if not username:
        username = input("请输入学号/账号: ").strip()
    if not password:
        password = getpass.getpass("请输入统一身份认证密码: ")

    log(f"正在通过华师统一身份认证登录账号 {username} ...")
    info = client.login_cas(username, password)
    log(f"登录成功: {info.get('fullName', '')} ({info.get('username', '')})")


# ---------------------------------------------------------------------------
# 子命令处理
# ---------------------------------------------------------------------------

def cmd_areas(args: argparse.Namespace, cfg: Dict[str, Any]) -> None:
    make_date = parse_date(args.date)
    start_min = parse_time_to_minute(args.start, allow_now=True)
    end_min = parse_time_to_minute(args.end, allow_now=False) if args.end else 0
    if make_date > dt.date.today().strftime("%Y-%m-%d") and start_min == -1:
        start_min = OPEN_MINUTE

    client = CCNULibraryClient()
    ensure_logged_in(client, *get_credentials(args, cfg))

    dates_info = client.get_building_floor_dates()
    bookable_dates = dates_info.get("dates") or []
    log(f"系统当前开放预约日期: {', '.join(bookable_dates)}")

    campus = getattr(args, "campus", "all") or "all"
    rooms: List[Dict[str, Any]] = []
    target_areas: List[AreaInfo] = []
    if campus in ("all", "nanhu"):
        rooms.extend(client.get_nanhu_rooms(make_date, begin_minute=start_min, end_minute=end_min))
        target_areas.extend(NANHU_AREAS)
    if campus in ("all", "main"):
        rooms.extend(client.get_main_rooms(make_date, begin_minute=start_min, end_minute=end_min))
        target_areas.extend(MAIN_AREAS)
    by_id = {str(r.get("id")): r for r in rooms}

    print(f"\n=== 图书馆区域列表 ({make_date} {format_minute(start_min)} - {format_minute(end_min) if end_min else '闭馆'}) ===")
    print(f"{'编号':<4} {'别名':<17} {'楼层':<12} {'区域名称':<22} {'空闲/总数':<10}")
    print("-" * 76)
    for area in target_areas:
        r = by_id.get(area.room_id, {})
        free_cnt = r.get("seatFree", "-")
        total_cnt = r.get("seatTotal", area.seat_total)
        print(f"{area.index:<4} {area.alias:<17} {area.floor:<12} {area.name:<22} {free_cnt}/{total_cnt}")
    print()


def cmd_seats(args: argparse.Namespace, cfg: Dict[str, Any]) -> None:
    make_date = parse_date(args.date)
    start_min = parse_time_to_minute(args.start, allow_now=True)
    end_min = parse_time_to_minute(args.end, allow_now=False)
    if make_date > dt.date.today().strftime("%Y-%m-%d") and start_min == -1:
        start_min = OPEN_MINUTE
    validate_booking_time(make_date, start_min, end_min)

    areas = resolve_areas(args.areas or cfg.get("default_areas") or [])
    client = CCNULibraryClient()
    ensure_logged_in(client, *get_credentials(args, cfg))

    for area in areas:
        free_seats = client.get_free_seats(area.room_id, make_date, start_min, end_min)
        labels = [str(s.get("label", s.get("id"))) for s in free_seats]
        preview = ", ".join(labels[:30])
        if len(labels) > 30:
            preview += f" ... (共 {len(labels)} 个)"
        print(f"\n[{area.index}] {area.name} ({area.alias}) — 空闲 {len(labels)} 个:")
        print(f"    {preview or '无空位'}")
    print()


def cmd_book(args: argparse.Namespace, cfg: Dict[str, Any]) -> None:
    make_date = parse_date(args.date)
    start_min = parse_time_to_minute(args.start, allow_now=True)
    end_min = parse_time_to_minute(args.end, allow_now=False)
    validate_booking_time(make_date, start_min, end_min)

    area_specs = args.areas or cfg.get("default_areas") or ["2f-open", "2f-booth"]
    areas = resolve_areas(area_specs)
    preferred_seats = args.prefer or cfg.get("preferred_seats") or []
    excluded_seats = args.exclude or cfg.get("excluded_seats") or []

    client = CCNULibraryClient()
    ensure_logged_in(client, *get_credentials(args, cfg))

    log(f"目标日期: {make_date} | 时间段: {format_minute(start_min)} - {format_minute(end_min)}")
    log("目标南湖区域(按优先级): " + " -> ".join(a.name for a in areas))
    if excluded_seats:
        log("排除座位号(永不选): " + ", ".join(excluded_seats))

    retries = max(1, args.retries)
    for i in range(1, retries + 1):
        if retries > 1:
            log(f"第 {i}/{retries} 次尝试...")
        done, msg = attempt_book_once(
            client,
            areas,
            make_date,
            start_min,
            end_min,
            preferred_seats,
            dry_run=args.dry_run,
            excluded_seats=excluded_seats,
        )
        log(msg)
        if done:
            if not args.dry_run:
                notify_success("图书馆预约成功", msg)
            return
        if i < retries:
            time.sleep(args.interval)


def cmd_snipe(args: argparse.Namespace, cfg: Dict[str, Any]) -> None:
    """定时抢座模式（默认每天 18:00:00 抢第二天南湖分馆座位）。"""
    make_date = parse_date(args.date)
    start_min = parse_time_to_minute(args.start, allow_now=True)
    end_min = parse_time_to_minute(args.end, allow_now=False)
    validate_booking_time(make_date, start_min, end_min)

    area_specs = args.areas or cfg.get("default_areas") or ["2f-open", "2f-booth"]
    areas = resolve_areas(area_specs)
    preferred_seats = args.prefer or cfg.get("preferred_seats") or []
    excluded_seats = args.exclude or cfg.get("excluded_seats") or []

    # 解析开抢时刻（统一校验）
    target_dt = parse_at_time(args.at)

    log("================ 定时抢座任务已创建 ================")
    log(f"预约日期: {make_date} | 时间段: {format_minute(start_min)} - {format_minute(end_min)}")
    log("目标区域(按优先级): " + " -> ".join(a.name for a in areas))
    if preferred_seats:
        log("优先座位号: " + ", ".join(preferred_seats))
    if excluded_seats:
        log("排除座位号(永不选): " + ", ".join(excluded_seats))
    log(f"开抢时刻: {target_dt.strftime('%Y-%m-%d %H:%M:%S')} (重试 {args.retries} 次，间隔 {args.interval}s)")
    if args.dry_run:
        log("当前为演练模式 (--dry-run)，不会真正提交预约")
    log("====================================================")

    username, password, token = get_credentials(args, cfg)
    if not token and (not username or not password):
        if not username:
            username = input("请输入学号/账号: ").strip()
        if not password:
            password = getpass.getpass("请输入统一身份认证密码: ")

    # 等待到开抢前 30 秒再登录预热，避免长时间等待导致 token 过期
    waited = wait_until(target_dt, prelogin_seconds=30)

    client = CCNULibraryClient()
    ensure_logged_in(client, username, password, token)

    if waited and dt.datetime.now() < target_dt:
        log(f"登录预热完成，精准等待至 {target_dt.strftime('%H:%M:%S')} ...")
        sleep_precisely_until(target_dt)

    log("到达开抢时间，开始抢座！")
    for i in range(1, args.retries + 1):
        log(f"第 {i}/{args.retries} 次抢座尝试...")
        try:
            done, msg = attempt_book_once(
                client,
                areas,
                make_date,
                start_min,
                end_min,
                preferred_seats,
                dry_run=args.dry_run,
                excluded_seats=excluded_seats,
            )
            log(msg)
            if done:
                if not args.dry_run:
                    notify_success("图书馆预约成功", msg)
                return
        except PermissionError:
            log("会话过期，尝试重新登录...")
            ensure_logged_in(client, username, password, None)
        except Exception as exc:
            log(f"本次尝试发生异常: {exc}")

        if i < args.retries:
            time.sleep(args.interval)

    log("已达到最大重试次数，未抢到座位。")


def cmd_status(args: argparse.Namespace, cfg: Dict[str, Any]) -> None:
    client = CCNULibraryClient()
    ensure_logged_in(client, *get_credentials(args, cfg))
    cur, last = client.get_current_reservations()

    print("\n=== 当前生效预约 ===")
    if cur:
        print(json.dumps(cur, ensure_ascii=False, indent=2))
    else:
        print("暂无当前使用中的预约")

    print("\n=== 近期/今日预约记录 ===")
    if not last:
        print("暂无记录")
    else:
        for item in last:
            print(
                f"- ID: {item.get('id')} | {item.get('makeDateStr')} "
                f"{item.get('makeBeginStr')}-{item.get('makeEndStr')} | "
                f"{item.get('location') or item.get('roomName', '')} "
                f"座位 {item.get('seatLabel', '')} | 状态: {format_reservation_status(item.get('status'))}"
            )
    print()


def cmd_cancel(args: argparse.Namespace, cfg: Dict[str, Any]) -> None:
    client = CCNULibraryClient()
    ensure_logged_in(client, *get_credentials(args, cfg))
    res = client.cancel_reservation(args.reservation_id)
    if res.get("status"):
        log(f"取消预约成功: {res.get('message') or res.get('data')}")
    else:
        log(f"取消预约失败: {res.get('message') or res}")


# ---------------------------------------------------------------------------
# 交互式菜单模式
# ---------------------------------------------------------------------------

def run_interactive(cfg: Dict[str, Any]) -> None:
    print("\n==========================================")
    print("  华中师范大学图书馆 · 座位预约助手")
    print("==========================================")
    print("1. 立即预约今天座位")
    print("2. 立即预约明天座位（18:00 后可用）")
    print("3. 定时 18:00 抢明天座位（自动预热登录）")
    print("4. 查看南湖分馆 / 主馆图书馆各区域实时空位")
    print("5. 查看当前预约记录")
    choice = input("\n请选择功能 [1-5]: ").strip()

    if choice == "5":
        ns = argparse.Namespace(username=None, password=None, token=None)
        cmd_status(ns, cfg)
        return

    if choice == "4":
        date_in = input("查看哪一天？(today / tomorrow / YYYY-MM-DD，默认 today): ").strip() or "today"
        start_in = input("开始时间 (默认 today=now / tomorrow=07:30): ").strip()
        if not start_in:
            start_in = "07:30" if parse_date(date_in) > dt.date.today().strftime("%Y-%m-%d") else "now"
        end_in = input("结束时间 (默认 22:00): ").strip() or "22:00"
        ns = argparse.Namespace(
            date=date_in, start=start_in, end=end_in, campus="all", username=None, password=None, token=None
        )
        cmd_areas(ns, cfg)
        return

    if choice not in ("1", "2", "3"):
        print("无效选项，已退出。")
        return

    print("\n南湖分馆可选区域：")
    for a in NANHU_AREAS:
        print(f"  {a.index}. [{a.alias:<16}] {a.name} ({a.seat_total}座)")
    print("\n主馆图书馆（本部）可选区域：")
    for a in MAIN_AREAS:
        print(f"  {a.index}. [{a.alias:<16}] {a.name} ({a.seat_total}座)")

    default_areas = cfg.get("default_areas") or ["2f-open", "2f-booth"]
    area_in = input(
        f"\n请输入想要的区域编号或别名（按优先级用逗号分隔，例如 8,6；默认 {','.join(default_areas)}）: "
    ).strip()
    areas = [x.strip() for x in area_in.split(",") if x.strip()] if area_in else default_areas

    if choice == "1":
        date_str = "today"
        start_in = input("开始时间 (如 now 或 14:00，默认 now): ").strip() or "now"
        end_in = input("结束时间 (如 22:00，默认 22:00): ").strip() or "22:00"
    else:
        date_str = "tomorrow"
        start_in = input("开始时间 (如 07:30 或 08:00，默认 08:00): ").strip() or "08:00"
        end_in = input("结束时间 (如 22:00，默认 22:00): ").strip() or "22:00"

    pref_in = input("优先座位号（可选，逗号分隔，如 N2159；留空则自动选空位）: ").strip()
    prefer = [x.strip() for x in pref_in.split(",") if x.strip()] if pref_in else []

    excl_in = input("排除座位号（可选，逗号分隔，如 N2003；任何情况都不选）: ").strip()
    exclude = [x.strip() for x in excl_in.split(",") if x.strip()] if excl_in else []

    dry_in = input("是否先演练而不真正提交预约？(y/N): ").strip().lower()
    dry_run = dry_in == "y"

    if choice == "3":
        at_in = input("开抢时间 (默认 18:00:00): ").strip() or "18:00:00"
        ns = argparse.Namespace(
            date=date_str,
            start=start_in,
            end=end_in,
            areas=areas,
            prefer=prefer,
            exclude=exclude,
            at=at_in,
            retries=15,
            interval=0.5,
            dry_run=dry_run,
            username=None,
            password=None,
            token=None,
        )
        cmd_snipe(ns, cfg)
    else:
        ns = argparse.Namespace(
            date=date_str,
            start=start_in,
            end=end_in,
            areas=areas,
            prefer=prefer,
            exclude=exclude,
            retries=3,
            interval=1.0,
            dry_run=dry_run,
            username=None,
            password=None,
            token=None,
        )
        cmd_book(ns, cfg)


# ---------------------------------------------------------------------------
# CLI 入口
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="华中师范大学图书馆（南湖分馆）本地座位预约脚本",
    )
    parser.add_argument("-c", "--config", default=str(DEFAULT_CONFIG_PATH), help="配置文件路径 (默认 config.json)")
    parser.add_argument("-u", "--username", help="学号/账号（覆盖配置文件）")
    parser.add_argument("-p", "--password", help="密码（覆盖配置文件）")
    parser.add_argument("--token", help="直接传入浏览器 sessionStorage 中的 jsq_p-token")

    sub = parser.add_subparsers(dest="command")

    p_areas = sub.add_parser("areas", help="查看南湖分馆与主馆图书馆全部区域及空闲座位数")
    p_areas.add_argument("--campus", choices=["all", "nanhu", "main"], default="all", help="校区: all / nanhu / main")
    p_areas.add_argument("--date", default="today", help="日期: today / tomorrow / YYYY-MM-DD")
    p_areas.add_argument("--start", default="now", help="开始时间: now 或 HH:MM")
    p_areas.add_argument("--end", default="22:00", help="结束时间: HH:MM")

    p_seats = sub.add_parser("seats", help="查看指定南湖区域的空闲座位号")
    p_seats.add_argument("--date", default="today", help="日期: today / tomorrow / YYYY-MM-DD")
    p_seats.add_argument("--start", default="now", help="开始时间: now 或 HH:MM")
    p_seats.add_argument("--end", default="22:00", help="结束时间: HH:MM")
    p_seats.add_argument("--areas", nargs="+", help="区域编号/别名/关键词（可多个）")

    p_book = sub.add_parser("book", help="立即预约南湖分馆座位")
    p_book.add_argument("--date", default="today", help="日期: today / tomorrow / YYYY-MM-DD")
    p_book.add_argument("--start", default="now", help="开始时间: now 或 HH:MM")
    p_book.add_argument("--end", default="22:00", help="结束时间: HH:MM")
    p_book.add_argument("--areas", nargs="+", help="区域优先级列表，如 2f-open 2f-booth 或 二楼开敞 卡座区")
    p_book.add_argument("--prefer", nargs="+", help="优先座位号，如 N2159 N2160")
    p_book.add_argument("--exclude", nargs="+", help="排除座位号（任何情况都不选），如 N2003 N2004")
    p_book.add_argument("--retries", type=int, default=3, help="无空位时的重试次数 (默认 3)")
    p_book.add_argument("--interval", type=float, default=1.0, help="重试间隔秒数 (默认 1.0)")
    p_book.add_argument("--dry-run", action="store_true", help="仅演练查座，不实际提交预约")

    p_snipe = sub.add_parser("snipe", help="定时抢座（默认 18:00:00 抢第二天座位）")
    p_snipe.add_argument("--date", default="tomorrow", help="预约日期 (默认 tomorrow)")
    p_snipe.add_argument("--start", default="08:00", help="开始时间 (默认 08:00)")
    p_snipe.add_argument("--end", default="22:00", help="结束时间 (默认 22:00)")
    p_snipe.add_argument("--areas", nargs="+", help="区域优先级列表，如 2f-open 2f-booth")
    p_snipe.add_argument("--prefer", nargs="+", help="优先座位号，如 N2159")
    p_snipe.add_argument("--exclude", nargs="+", help="排除座位号（任何情况都不选），如 N2003 N2004")
    p_snipe.add_argument("--at", default="18:00:00", help="开抢时刻 HH:MM:SS (默认 18:00:00)")
    p_snipe.add_argument("--retries", type=int, default=20, help="开抢后最大重试次数 (默认 20)")
    p_snipe.add_argument("--interval", type=float, default=0.5, help="重试间隔秒数 (默认 0.5)")
    p_snipe.add_argument("--dry-run", action="store_true", help="仅演练查座，不实际提交预约")

    sub.add_parser("status", help="查看当前生效与今日预约记录")

    p_cancel = sub.add_parser("cancel", help="取消指定 ID 的预约")
    p_cancel.add_argument("reservation_id", help="预约记录 ID（可通过 status 查看）")

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    cfg = load_config(Path(args.config))

    try:
        if not args.command:
            run_interactive(cfg)
        elif args.command == "areas":
            cmd_areas(args, cfg)
        elif args.command == "seats":
            cmd_seats(args, cfg)
        elif args.command == "book":
            cmd_book(args, cfg)
        elif args.command == "snipe":
            cmd_snipe(args, cfg)
        elif args.command == "status":
            cmd_status(args, cfg)
        elif args.command == "cancel":
            cmd_cancel(args, cfg)
    except KeyboardInterrupt:
        print("\n已手动中断。")
        sys.exit(130)
    except Exception as exc:
        log(f"错误: {exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()
