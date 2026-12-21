"""配置文件读写与账户数据规范化（CLI 与 GUI 共用）。"""

from __future__ import annotations

import functools
import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

# 配置文件位于项目根目录（本模块在 ccnu/ 下）
CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.json"
_WRITE_LOCK = threading.RLock()


def _locked_write(fn):
    """串行化读-改-写操作，避免自动保存并发时互相覆盖配置。"""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _WRITE_LOCK:
            return fn(*args, **kwargs)
    return wrapper


def _resolve_path(path: Optional[Path]) -> Path:
    return Path(path) if path is not None else CONFIG_PATH


def get_log_dir() -> Path:
    """任务日志目录（与当前配置文件同级的 logs/，便于整体迁移）。"""
    return CONFIG_PATH.parent / "logs"


def clean_seat_codes(value: Any) -> List[str]:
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


def normalize_accounts(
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
                "preferred_seats": clean_seat_codes(item.get("preferred_seats")),
                "excluded_seats": clean_seat_codes(item.get("excluded_seats")),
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


def load_config(path: Optional[Path] = None) -> Dict[str, Any]:
    """读取原始配置 JSON；文件不存在返回空字典。"""
    cfg_path = _resolve_path(path)
    if not cfg_path.exists():
        return {}
    try:
        with cfg_path.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError as exc:
        raise ValueError(f"配置文件 {cfg_path.name} 不是合法的 JSON: {exc}") from exc
    return data if isinstance(data, dict) else {}


def write_config(cfg: Dict[str, Any], path: Optional[Path] = None) -> None:
    """原子写入配置文件，避免写入中断导致配置损坏，并防止多线程并发写冲突。"""
    cfg_path = _resolve_path(path)
    payload = json.dumps(cfg, ensure_ascii=False, indent=2)
    with _WRITE_LOCK:
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=cfg_path.name + ".", suffix=".tmp", dir=str(cfg_path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, cfg_path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise


def load_gui_config(path: Optional[Path] = None) -> Dict[str, Any]:
    """读取并规范化 GUI/CLI 共用配置（账户迁移、主账户镜像旧版顶层偏好）。"""
    cfg = load_config(path)
    username = str(cfg.get("username", "")).strip()
    password = str(cfg.get("password", ""))
    legacy_preferred = clean_seat_codes(cfg.get("preferred_seats"))
    legacy_excluded = clean_seat_codes(cfg.get("excluded_seats"))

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

    accounts = normalize_accounts(raw_accounts, username, password)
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
        "global_preferred_seats": clean_seat_codes(cfg.get("global_preferred_seats")),
        "global_excluded_seats": clean_seat_codes(cfg.get("global_excluded_seats")),
        "campus": cfg.get("campus", "nanhu"),
    }


@_locked_write
def save_gui_config(data: Dict[str, Any], path: Optional[Path] = None) -> Dict[str, Any]:
    """保存 GUI 提交的配置，返回规范化后的完整配置。"""
    cur = load_gui_config(path)
    campus = str(data.get("campus", cur.get("campus", "nanhu"))).strip().lower()
    if campus not in ("nanhu", "main", "all"):
        campus = "nanhu"

    if "accounts" in data:
        accounts = normalize_accounts(data.get("accounts"))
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
            primary_acc["preferred_seats"] = clean_seat_codes(data.get("preferred_seats"))
        if "accounts" not in data and "excluded_seats" in data:
            primary_acc["excluded_seats"] = clean_seat_codes(data.get("excluded_seats"))
        preferred_seats = list(primary_acc.get("preferred_seats", []))
        excluded_seats = list(primary_acc.get("excluded_seats", []))
    else:
        preferred_seats = clean_seat_codes(data.get("preferred_seats", cur["preferred_seats"]))
        excluded_seats = clean_seat_codes(data.get("excluded_seats", cur["excluded_seats"]))

    global_preferred = clean_seat_codes(
        data.get("global_preferred_seats", cur.get("global_preferred_seats", []))
    )
    global_excluded = clean_seat_codes(
        data.get("global_excluded_seats", cur.get("global_excluded_seats", []))
    )
    new_cfg = {
        "username": username,
        "password": password,
        "accounts": accounts,
        "default_areas": list(data.get("default_areas", cur["default_areas"])),
        "preferred_seats": preferred_seats,
        "excluded_seats": excluded_seats,
        "global_preferred_seats": global_preferred,
        "global_excluded_seats": global_excluded,
        "campus": campus,
    }
    write_config(new_cfg, path)
    return new_cfg


@_locked_write
def update_account_prefs(
    username: str,
    preferred_seats: Any,
    excluded_seats: Any,
    path: Optional[Path] = None,
) -> Dict[str, Any]:
    """保存指定账号的优选/排除座位号（自动保存用，不影响当前登录及其他字段）。"""
    cfg = load_gui_config(path)
    uname = str(username or cfg.get("username") or "").strip()
    if not uname:
        raise ValueError("缺少账号学号")
    accounts = [dict(a) for a in cfg.get("accounts", [])]
    target = next((a for a in accounts if a["username"] == uname), None)
    if target is None:
        raise ValueError(f"未找到已保存账号 {uname}")
    target["preferred_seats"] = clean_seat_codes(preferred_seats)
    target["excluded_seats"] = clean_seat_codes(excluded_seats)

    new_cfg = {
        "username": cfg.get("username", ""),
        "password": cfg.get("password", ""),
        "accounts": accounts,
        "default_areas": list(cfg.get("default_areas", [])),
        "preferred_seats": list(cfg.get("preferred_seats", [])),
        "excluded_seats": list(cfg.get("excluded_seats", [])),
        "global_preferred_seats": list(cfg.get("global_preferred_seats", [])),
        "global_excluded_seats": list(cfg.get("global_excluded_seats", [])),
        "campus": cfg.get("campus", "nanhu"),
    }
    if uname == new_cfg["username"]:
        new_cfg["preferred_seats"] = list(target["preferred_seats"])
        new_cfg["excluded_seats"] = list(target["excluded_seats"])
    write_config(new_cfg, path)
    return new_cfg


@_locked_write
def update_global_prefs(
    preferred_seats: Any,
    excluded_seats: Any,
    path: Optional[Path] = None,
) -> Dict[str, Any]:
    """保存全局优先/排除座位号（所有账号通用，优先级低于各账号自己的优先座位）。"""
    cfg = load_gui_config(path)
    new_cfg = dict(cfg)
    new_cfg["accounts"] = [dict(a) for a in cfg.get("accounts", [])]
    new_cfg["global_preferred_seats"] = clean_seat_codes(preferred_seats)
    new_cfg["global_excluded_seats"] = clean_seat_codes(excluded_seats)
    write_config(new_cfg, path)
    return new_cfg


@_locked_write
def activate_account(username: str, path: Optional[Path] = None) -> Dict[str, Any]:
    """将指定账户同步为配置中的主账户（镜像其偏好），返回该账户。"""
    cfg = load_gui_config(path)
    uname = str(username or "").strip()
    acc = next((a for a in cfg.get("accounts", []) if a.get("username") == uname), None)
    if not acc or not acc.get("password"):
        raise ValueError(f"未找到已保存账户 {uname} 或缺少密码")
    new_cfg = dict(cfg)
    new_cfg["username"] = acc["username"]
    new_cfg["password"] = acc["password"]
    new_cfg["preferred_seats"] = list(acc.get("preferred_seats", []))
    new_cfg["excluded_seats"] = list(acc.get("excluded_seats", []))
    write_config(new_cfg, path)
    return acc
