"""核心公共模块：常量、区域、时间工具、通知、预约状态与预约流程。

对应实现分别聚集在本文件的 6 个小节中，CLI / GUI / 测试共用。
"""

from __future__ import annotations

import datetime as dt
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

if TYPE_CHECKING:
    from .client import CCNULibraryClient

# ---------------------------------------------------------------------------
# 常量定义
# ---------------------------------------------------------------------------

BASE_API = "https://kjyy.ccnu.edu.cn/jsq"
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
# 单次预约时长上限 = 开馆 07:30 ~ 闭馆 22:00（官网实测该跨度可用）
MAX_DURATION_MINUTE = CLOSE_MINUTE - OPEN_MINUTE  # 870 分钟 = 14.5 小时

# 预约接口返回消息的分类关键词（CLI 与 GUI 共用，避免两处定义漂移）
# 明确不可通过重试解决的中止类错误
HARD_STOP_KEYWORDS: Tuple[str, ...] = ("已有预约", "黑名单", "违约", "验证码", "不在开放", "未到预约时间")
# 明确表示目标座位被他人抢走/不可用，应立即换座
SEAT_TAKEN_KEYWORDS: Tuple[str, ...] = ("已被预约", "已被占用", "已占用", "不可预约", "已被选", "不存在")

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
    "AWAY": "暂离",
    "LEAVE_EARLY": "暂离",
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
    "ENDED": "已结束",
    "STOP": "已结束",
    "STOPPED": "已结束",
    "OVER": "已结束",
    "TIMEOUT": "已超时",
    "EXPIRED": "已超时",
    "OVERDUE": "已超时",
    "NO_SIGN": "未签到/已违约",
    "VIOLATION": "已违约",
    "DEFAULT": "已违约",
    "BREACH": "已违约",
}

# 当前预约处于「使用中」时官网不给取消，只能结束使用
IN_USE_RESERVATION_STATUSES: Tuple[str, ...] = ("CHECK_IN", "LEAVE_EARLY", "AWAY")
# 仍占用名额的有效预约状态（可被取消/结束）
ACTIVE_RESERVATION_STATUSES: Tuple[str, ...] = ("RESERVE",) + IN_USE_RESERVATION_STATUSES
# 已终结的状态（无论 isSign 为何都不可再操作，也不属于使用中）
TERMINAL_RESERVATION_STATUSES: Tuple[str, ...] = (
    "STOP",
    "STOPPED",
    "FINISH",
    "FINISHED",
    "END",
    "ENDED",
    "COMPLETE",
    "COMPLETED",
    "CHECK_OUT",
    "CHECKOUT",
    "OVER",
    "CANCEL",
    "CANCELED",
    "CANCELLED",
    "TIMEOUT",
    "EXPIRED",
    "OVERDUE",
    "NO_SIGN",
    "VIOLATION",
    "DEFAULT",
    "BREACH",
)

# ---------------------------------------------------------------------------
# 区域定义与解析
# ---------------------------------------------------------------------------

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

# ---------------------------------------------------------------------------
# 时间工具与时段校验
# ---------------------------------------------------------------------------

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


def format_minute(minute: int) -> str:
    if minute < 0:
        return "现在(now)"
    return f"{minute // 60:02d}:{minute % 60:02d}"


def format_reservation_status(status: Any) -> str:
    raw = str(status or "").strip()
    if not raw:
        return "未知"
    return RESERVATION_STATUS_MAP.get(raw.upper(), "未知状态")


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
        raise ValueError(f"单次预约时长不能超过 {MAX_DURATION_MINUTE / 60:g} 小时")


def normalize_future_start(make_date: str, start_min: int) -> int:
    """未来日期不允许 start=now，统一回退为开馆时间。"""
    today_str = dt.date.today().strftime("%Y-%m-%d")
    if make_date > today_str and start_min == -1:
        return OPEN_MINUTE
    return start_min


def natural_sort_key(text: str) -> List[Any]:
    """按数字段拆分，供座位编号自然排序使用。"""
    return [int(tok) if tok.isdigit() else tok for tok in re.split(r"(\d+)", text)]

# ---------------------------------------------------------------------------
# 日志与桌面通知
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

# ---------------------------------------------------------------------------
# 预约状态与结束/取消
# ---------------------------------------------------------------------------

def is_reservation_in_use(cur: Any) -> bool:
    """判断当前预约是否处于使用中（需走「结束使用」而非「取消预约」）。"""
    if not isinstance(cur, dict):
        return False
    status = str(cur.get("status") or "").strip().upper()
    if status in IN_USE_RESERVATION_STATUSES:
        return True
    if status in TERMINAL_RESERVATION_STATUSES:
        return False
    if status == "RESERVE":
        return False
    return bool(cur.get("isSign"))


def reservation_date(item: Any) -> str:
    """提取预约记录对应的日期（YYYY-MM-DD），无法解析返回空串。"""
    if not isinstance(item, dict):
        return ""
    date_str = str(item.get("makeDateStr") or "").strip()
    if date_str:
        return date_str
    try:
        ms = int(item.get("makeDate"))
        return dt.datetime.fromtimestamp(ms / 1000.0).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError):
        return ""


def find_reservation_for_date(
    cur: Any, last: Any, make_date: str
) -> Optional[Dict[str, Any]]:
    """找出指定日期（make_date: YYYY-MM-DD）仍有效的预约。

    `currentUseMake` 只返回当前正在使用的那一条（例如今天在用的座位）；
    已付款/已预约但未开始的次日预约（RESERVE）只会出现在 `lastMake` 列表里。
    蹲点换座必须按目标日期匹配，避免误删其他日期的预约或漏删目标日期的预约。
    """
    target_date = str(make_date or "").strip()
    if not target_date:
        return None

    def _matches(item: Any) -> bool:
        if not isinstance(item, dict):
            return False
        status = str(item.get("status") or "").strip().upper()
        return status in ACTIVE_RESERVATION_STATUSES and reservation_date(item) == target_date

    if _matches(cur):
        return cur
    if isinstance(last, list):
        for item in last:
            if _matches(item):
                return item
    return None


def end_current_reservation(
    client: "CCNULibraryClient", cur: Dict[str, Any]
) -> Dict[str, Any]:
    """结束当前预约：使用中的走「结束使用」，未开始的走「取消预约」。"""
    if is_reservation_in_use(cur):
        return client.stop_reservation()
    return client.cancel_reservation(str(cur.get("id")))


def end_reservation_by_id(
    client: "CCNULibraryClient", reservation_id: str
) -> Dict[str, Any]:
    """按预约 ID 结束预约：能定位到且处于使用中时自动走「结束使用」，否则走取消。"""
    res_id = str(reservation_id or "").strip()
    if not res_id:
        raise ValueError("缺少预约 ID")
    cur, last = client.get_current_reservations()
    candidates: List[Any] = []
    if isinstance(cur, dict):
        candidates.append(cur)
    if isinstance(last, list):
        candidates.extend(last)
    for item in candidates:
        if isinstance(item, dict) and str(item.get("id")) == res_id:
            return end_current_reservation(client, item)
    return client.cancel_reservation(res_id)

# ---------------------------------------------------------------------------
# 选座与单次预约流程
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

    return False, "所选区域当前均无可用座位"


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
