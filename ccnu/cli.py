"""命令行入口：区域查询、选座、立即预约、定时抢座、状态与取消/结束预约。"""

from __future__ import annotations

import argparse
import datetime as dt
import getpass
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .client import CCNULibraryClient
from .config import CONFIG_PATH, load_config
from .core import (
    MAIN_AREAS,
    NANHU_AREAS,
    attempt_book_once,
    end_reservation_by_id,
    format_minute,
    format_reservation_status,
    log,
    normalize_future_start,
    notify_success,
    parse_at_time,
    parse_date,
    parse_time_to_minute,
    resolve_areas,
    sleep_precisely_until,
    validate_booking_time,
    wait_until,
)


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
    start_min = normalize_future_start(make_date, start_min)

    client = CCNULibraryClient()
    ensure_logged_in(client, *get_credentials(args, cfg))

    dates_info = client.get_building_floor_dates()
    bookable_dates = dates_info.get("dates") or []
    log(f"系统当前开放预约日期: {', '.join(bookable_dates)}")

    campus = getattr(args, "campus", "all") or "all"
    rooms: List[Dict[str, Any]] = []
    target_areas: List[Any] = []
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
    start_min = normalize_future_start(make_date, start_min)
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
    log("目标区域(按优先级): " + " -> ".join(a.name for a in areas))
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
    """定时抢座模式（默认每天 18:00:00 抢第二天座位）。"""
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
    res = end_reservation_by_id(client, args.reservation_id)
    if res.get("status"):
        log(f"结束/取消预约成功: {res.get('message') or res.get('data') or '成功'}")
    else:
        log(f"结束/取消预约失败: {res.get('message') or res}")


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
        description="华中师范大学图书馆（南湖分馆 / 主馆图书馆）本地座位预约脚本",
    )
    parser.add_argument("-c", "--config", default=str(CONFIG_PATH), help="配置文件路径 (默认 config.json)")
    parser.add_argument("-u", "--username", help="学号/账号（覆盖配置文件）")
    parser.add_argument("-p", "--password", help="密码（覆盖配置文件）")
    parser.add_argument("--token", help="直接传入浏览器 sessionStorage 中的 jsq_p-token")

    sub = parser.add_subparsers(dest="command")

    p_areas = sub.add_parser("areas", help="查看南湖分馆与主馆图书馆全部区域及空闲座位数")
    p_areas.add_argument("--campus", choices=["all", "nanhu", "main"], default="all", help="校区: all / nanhu / main")
    p_areas.add_argument("--date", default="today", help="日期: today / tomorrow / YYYY-MM-DD")
    p_areas.add_argument("--start", default="now", help="开始时间: now 或 HH:MM")
    p_areas.add_argument("--end", default="22:00", help="结束时间: HH:MM")

    p_seats = sub.add_parser("seats", help="查看指定区域的空闲座位号")
    p_seats.add_argument("--date", default="today", help="日期: today / tomorrow / YYYY-MM-DD")
    p_seats.add_argument("--start", default="now", help="开始时间: now 或 HH:MM")
    p_seats.add_argument("--end", default="22:00", help="结束时间: HH:MM")
    p_seats.add_argument("--areas", nargs="+", help="区域编号/别名/关键词（可多个）")

    p_book = sub.add_parser("book", help="立即预约座位")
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

    p_cancel = sub.add_parser("cancel", help="取消/结束指定 ID 的预约（使用中会自动走「结束使用」）")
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
