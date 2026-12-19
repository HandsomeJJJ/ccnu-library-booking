# 华中师范大学图书馆（南湖分馆）本地座位预约脚本

专门针对 **南湖分馆** 的本地 Python 预约工具，自带**图形化界面**与**一键启动**，支持自选日期与时间段、按优先级选择多个区域，以及每天 18:00 定时抢第二天座位。

## 一键启动（图形化界面，推荐）

### macOS
在访达（Finder）中打开项目目录，直接双击以下任意一个即可自动打开图形界面（`http://127.0.0.1:18520`）：

- **`南湖图书馆预约助手.app`**（推荐：无终端黑窗，可直接拖到程序坞 Dock 一键打开）
- **`一键启动.command`**（带终端日志窗口）

### Windows
把整个 `ccnu-library-booking` 文件夹复制到 Windows 电脑（需已安装 Python 3），双击以下任意一个即可一键启动：

- **`一键启动_Windows.bat`**（推荐首次使用：自动检测 Python 3，若缺少 `requests` / `cryptography` 会自动安装依赖并打开图形界面）
- **`一键启动_Windows无黑窗.vbs`**（装好依赖后使用：后台静默启动，无命令行黑窗，直接弹出浏览器界面）

也可以在任意系统的终端中手动启动：
```bash
pip install -r requirements.txt
python3 gui_app.py   # Windows 可用 python gui_app.py
```

界面按功能划分为三大独立区块，各带说明、参数与启动/停止按钮：

- 点击选择 **今天 / 明天（18:00 开放） / 自定义日期**，以及快捷时段与 30 分钟步长下拉框
- 点击南湖分馆 8 个区域卡片设置**抢座优先级（#1, #2...）**，实时查看各区空闲座位数与具体空位号
- **⏰ 定时准点抢座**：固定时刻（默认 18:00）开抢次日座位，提前 30 秒登录预热、实时倒计时、抗服务器卡顿高频重试
- **⚡ 立即预约 / 捡漏**：立刻扫描空位并预约，适合临时找座或蹲退座
- **🎯 蹲点换座（新增）**：持续监控目标座位，一旦空出即**自动取消现有预约并改约**到新座位；可指定目标座位号，留空则按区域优先级蹲任意空位
- **演练模式**（不真提交）、查看当前生效预约并一键取消、保存多账号与偏好区域

> ⚠️ 蹲点换座会先取消你现有的预约再预约新座位。若目标座位被他人抢先，原预约可能无法恢复，请知悉。

## 南湖分馆区域列表

| 编号 | 别名 | 楼层 | 区域名称 | 座位数 |
|---|---|---|---|---|
| 1 | `1f-open` | 南湖分馆一楼 | 南湖分馆一楼开敞座位区 | 156 |
| 2 | `1f-atrium` | 南湖分馆一楼 | 南湖分馆一楼中庭开敞座位区 | 172 |
| 3 | `1f-study` | 南湖分馆一楼 | 南湖一楼自习室 | 61 |
| 4 | `1f-quiet` | 南湖分馆一楼 | 南湖一楼静音自习间区域 | 10 |
| 5 | `2f-train` | 南湖分馆二楼 | 南湖二楼培训室 | 48 |
| 6 | `2f-booth` | 南湖分馆二楼 | 南湖分馆二楼卡座区 | 104 |
| 7 | `2f-round` | 南湖分馆二楼 | 南湖二楼圆桌区 | 52 |
| 8 | `2f-open` | 南湖分馆二楼 | 南湖分馆二楼开敞座位区 | 148 |

> `--areas` 参数支持填 **编号**（如 `8 6`）、**别名**（如 `2f-open 2f-booth`）或 **中文关键词**（如 `二楼开敞 卡座区`），按填写顺序作为优先级。

## 配置文件

脚本默认读取同目录下的 `config.json`（已加入 `.gitignore`，不会误提交）：

```json
{
  "username": "你的学号",
  "password": "你的密码",
  "default_areas": ["2f-open", "2f-booth"],
  "preferred_seats": []
}
```

也可以通过环境变量 `CCNU_USERNAME`、`CCNU_PASSWORD` 或命令行 `-u` / `-p` / `--token` 覆盖。

## 常用命令

### 1. 交互式菜单（最简单）
```bash
python3 ccnu_seat.py
```
按提示选择今天/明天/18点抢座、时间段和区域即可。

### 2. 查看南湖分馆各区域实时空位
```bash
# 查看今天（现在到 22:00）
python3 ccnu_seat.py areas --date today --start now --end 22:00

# 查看明天（08:00 到 22:00）
python3 ccnu_seat.py areas --date tomorrow --start 08:00 --end 22:00
```

### 3. 查看指定区域的空闲座位号
```bash
python3 ccnu_seat.py seats --date tomorrow --start 08:00 --end 22:00 --areas 2f-open 2f-booth
```

### 4. 立即预约座位
```bash
# 预约今天现在到 22:00，优先二楼开敞区，其次二楼卡座区
python3 ccnu_seat.py book --date today --start now --end 22:00 --areas 2f-open 2f-booth

# 先演练（--dry-run），只查座不真正提交
python3 ccnu_seat.py book --date tomorrow --start 08:00 --end 22:00 --areas 二楼开敞 卡座区 --dry-run

# 指定优先座位号（若被占则自动选同区其他空位）
python3 ccnu_seat.py book --date tomorrow --start 08:00 --end 22:00 --areas 2f-open --prefer N2001 N2002
```

### 5. 每天 18:00 定时抢第二天座位
```bash
# 提前启动，脚本会在 17:59:30 自动登录预热，18:00:00 准点开抢
python3 ccnu_seat.py snipe --date tomorrow --start 08:00 --end 22:00 --areas 2f-open 2f-booth --at 18:00:00
```

### 6. 查看当前预约 & 取消预约
```bash
python3 ccnu_seat.py status
python3 ccnu_seat.py cancel <预约ID>
```

## 注意事项
- 单次预约最长 14 小时（开馆 `07:30` ~ 闭馆 `22:00`），时间步长 30 分钟。
- 预约第二天座位时不能使用 `--start now`，需填写具体开始时间（如 `07:30`、`08:00`）。
- 若高峰期系统触发滑块验证码，脚本会主动停止并提示，请改在浏览器中手动完成验证。
