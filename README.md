# 华中师范大学图书馆（南湖分馆）本地座位预约脚本

专门针对 **南湖分馆** 的本地 Python 预约工具，自带**图形化界面**与**一键启动**，支持自选日期与时间段、按优先级选择多个区域，以及每天 18:00 定时抢第二天座位。

## 一键启动（图形化界面，推荐）

### macOS
在访达（Finder）中打开项目目录，直接双击以下任意一个即可自动打开图形界面（`http://127.0.0.1:18520`）：

- **`南湖图书馆预约助手.app`**（推荐：无终端黑窗，可直接拖到程序坞 Dock 一键打开）
- **`一键启动_Mac.command`**（带终端日志窗口）

两个入口都会自动探测已装好依赖的 Python；若都没有会用 `pip --user` 自动安装 `requests` / `cryptography`。

### Windows
把整个 `ccnu-library-booking` 文件夹复制到 Windows 电脑（需已安装 Python 3 并勾选 "Add Python to PATH"），双击以下任意一个即可一键启动：

- **`一键启动_Windows.bat`**（带命令行窗口，首次使用推荐：自动装依赖并打开图形界面）
- **`一键启动_Windows无黑窗.vbs`**（后台静默启动，无黑窗，同样会自动装依赖；出错信息写入 `.gui_app.log`）

也可以在任意系统的终端中手动启动：
```bash
pip install -r requirements.txt
python3 gui_app.py   # Windows 可用 python gui_app.py
```

### 发给别的电脑（打包注意事项）

依赖会自动安装，但**目标电脑需已装 Python 3**；账号密码（`config.json`）不要随文件发送，对方在界面里自己填即可。

必须**整包发送**，以下文件要齐全，缺一不可：
- `gui_app.py`、`ccnu_seat.py`、`ui.html`、`requirements.txt`
- `一键启动_Mac.command`、`_launch_helper.sh`、`南湖图书馆预约助手.app`（macOS）
- `一键启动_Windows.bat`、`一键启动_Windows无黑窗.vbs`、`_win_bootstrap.bat`（Windows）

> ⚠️ **macOS 执行位问题**：`.command` 和 `.app/Contents/MacOS/launch` 需要可执行权限。用微信 / 邮件 / 部分 zip 工具发送会丢掉这个权限，导致双击报 `permission denied`。
> - 推荐用 **macOS 自带的"压缩"**（右键文件夹 → 压缩）或 `ditto -c -k --sequesterRsrc 源目录 目标.zip` 打包，可保留权限。
> - 若对方收到后仍提示无权限，让对方在终端执行：
>   ```bash
>   chmod +x 一键启动_Mac.command "南湖图书馆预约助手.app/Contents/MacOS/launch"
>   ```
> - `.app` 必须整个文件夹一起发，只发里面的 `launch` 文件无效。

界面按功能划分为三大独立区块，各带说明、参数与启动/停止按钮：

- 点击选择 **今天 / 明天（18:00 开放） / 自定义日期**，以及快捷时段与 30 分钟步长下拉框
- 点击南湖分馆 8 个区域卡片设置**抢座优先级（#1, #2...）**，实时查看各区空闲座位数与具体空位号
- **💾 优先 / 排除座位号按账号自动保存**：修改输入或从座位列表点选后自动保存到当前账号；切换账号会自动加载该账号自己的偏好
- **⏰ 定时准点抢座**：固定时刻（默认 18:00）开抢次日座位，提前 30 秒登录预热、实时倒计时、抗服务器卡顿高频重试
- **⚡ 立即预约 / 捡漏**：立刻扫描空位并预约，适合临时找座或蹲退座
- **🎯 蹲点换座（新增）**：持续监控目标座位，一旦空出即**自动结束当前座位并改约**到新座位（使用中走「结束使用」，未开始走「取消预约」）；可指定目标座位号，留空则按区域优先级蹲任意空位
- **演练模式**（不真提交）、查看当前生效预约并一键取消、保存多账号与偏好区域
- **🔔 抢座成功系统通知**：真实预约成功后弹出桌面通知（支持 macOS / Windows），切到其他软件窗口也能第一时间看到；演练模式不通知

> ⚠️ 蹲点换座会先结束你当前的座位（使用中结束使用，未开始则取消预约）再预约新座位。若目标座位被他人抢先，原座位可能无法恢复，请知悉。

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
  "accounts": [
    {
      "username": "你的学号",
      "password": "你的密码",
      "label": "主账号",
      "enabled": true,
      "preferred_seats": ["N2001"],
      "excluded_seats": ["N2003"]
    }
  ],
  "default_areas": ["2f-open", "2f-booth"],
  "preferred_seats": ["N2001"],
  "excluded_seats": ["N2003"]
}
```

> 优先 / 排除座位号保存在各账号自己的 `preferred_seats` / `excluded_seats` 中（界面修改自动保存）；顶层同名字段仅作主账户镜像，兼容旧版配置与命令行读取，旧的顶层配置会在首次保存时自动迁移到主账户。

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
- 单次预约最长 14.5 小时（开馆 `07:30` ~ 闭馆 `22:00`，官网实测该跨度可用），时间步长 30 分钟。
- 预约第二天座位时不能使用 `--start now`，需填写具体开始时间（如 `07:30`、`08:00`）。
- 若高峰期系统触发滑块验证码，脚本会主动停止并提示，请改在浏览器中手动完成验证。
