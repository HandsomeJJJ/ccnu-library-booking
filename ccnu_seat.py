#!/usr/bin/env python3
"""
华中师范大学图书馆（南湖分馆 / 主馆图书馆）本地座位预约脚本入口。

核心实现位于 `ccnu/` 包中：
- `ccnu.core`    常量、区域、时间工具、预约状态与选座流程
- `ccnu.client`  API 客户端 / CAS 登录 / HMAC 签名
- `ccnu.config`  配置读写与账户规范化
- `ccnu.cli`     命令行与交互式菜单
- `ccnu.gui`     本地 Web 图形界面（任务管理与 HTTP 服务）

依赖：Python 3.9+, requests, cryptography
"""

from __future__ import annotations

import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from ccnu.cli import main  # noqa: E402

if __name__ == "__main__":
    main()
