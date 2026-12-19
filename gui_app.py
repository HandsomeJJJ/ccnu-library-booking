#!/usr/bin/env python3
"""
华中师范大学图书馆图形化预约助手（本地 Web GUI）入口。

核心实现位于 `ccnu/gui/` 包中：
- `ccnu.gui.manager`  任务管理、配置、遥测状态
- `ccnu.gui.workers`  抢座与蹲点换座工作线程
- `ccnu.gui.server`   HTTP 服务与 API 路由
前端静态资源位于 `web/` 目录（index.html + styles.css + app.js）。
"""

from __future__ import annotations

import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from ccnu.gui.server import main  # noqa: E402

if __name__ == "__main__":
    main()
