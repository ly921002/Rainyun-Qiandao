# Rainyun-Qiandao-V3 (Cap 人机验证版)

## 项目概述

雨云自动签到工具。雨云在 2026-12 前后重做了签到，旧的「ddddocr 识别腾讯拼图」方案已完全失效，
本项目已按新版流程重写：用真实 Chrome + DevTools 协议驱动页面，由页面自身完成 Cap 的
PoW 与行为指纹，脚本只负责用人类鼠标轨迹点掉验证按钮。

## 新版签到流程（改动说明）

| 环节 | 旧版（已失效） | 新版（本项目实现） |
| --- | --- | --- |
| 签到入口 | 赚取积分页的「领取奖励」链接 | `button.daily-check-in-task` 按钮，点击后弹出签到弹窗 |
| 奖励选择 | 无，直接领取固定积分 | 弹窗内二选一：**500 积分** 或 **抽奖券 ×1** |
| 提交接口 | `POST /user/reward/tasks` `{"task_name":"每日签到"}` | 同上，但必须带 `reward` 与 `cap_token` |
| 人机验证 | 腾讯 tcaptcha 拼图，ddddocr 识别 | Cap（cap.rainyun.cn，sitekey `d70bd4ba88`）：4 个 hashwx PoW + instrumentation 行为指纹 |
| 失败特征 | 验证码识别错误 | 缺 token 返回 `400 / code=10004 验证码校验失败`；自动化浏览器返回 `403 Blocked` |

Cap 的 instrumentation 会检测 `navigator.webdriver`、`cdc_` 变量、CDP 痕迹、鼠标轨迹等，
因此**不能用 chromedriver / Playwright 默认启动的浏览器**（会被判定为 `automated_browser` 直接拦下）。
本项目改为自行拉起普通 Chrome，再通过 CDP 操作，并用带缓动曲线的鼠标轨迹点击验证按钮。

## 功能特性

- 适配 2026-12 新版签到：签到弹窗 + 奖励二选一 + Cap 人机验证
- 登录环节的人机验证同样自动处理（登录接口现在也会返回 10004）
- 纯 CDP 驱动，不依赖 chromedriver / webdriver-manager，无自动化特征
- 支持多账号（每行一个，账号与密码数量需一致）
- 支持奖励类型选择（500 积分 / 抽奖券）
- 失败自动重试，随机等待避免风控
- 汇总通知（PushPlus / SMTP / Bark / 钉钉 / 飞书 / Telegram / Server 酱，未配置则自动跳过）
- 适配 GitHub Actions（xvfb 提供虚拟显示）

## 环境要求

- Python 3.9+
- Google Chrome 或 Chromium（需能正常启动；路径找不到时用 `CHROME_PATH` 指定）
- Linux 服务器 / CI 环境需要 `xvfb`（无图形界面时 Chrome 无法以有头模式启动）

## 安装

```bash
git clone https://github.com/ly921002/Rainyun-Qiandao.git
cd Rainyun-Qiandao
pip install -r requirements.txt
```

## 使用

### 单账号

```bash
# Windows PowerShell
$env:RAINYUN_USER="你的账号"
$env:RAINYUN_PASS="你的密码"
python rainyun.py
```

```bash
# Linux / macOS
export RAINYUN_USER="你的账号"
export RAINYUN_PASS="你的密码"
python rainyun.py
```

### 多账号

账号与密码用换行分隔，数量必须一致：

```bash
export RAINYUN_USER=$'user1\nuser2'
export RAINYUN_PASS=$'pass1\npass2'
python rainyun.py
```

### Linux 无图形界面

```bash
xvfb-run -a --server-args="-screen 0 1260x900x24" python rainyun.py
```

## 配置说明

| 变量 | 说明 | 默认 |
| --- | --- | --- |
| `RAINYUN_USER` | 账号，多账号换行分隔 | 必填 |
| `RAINYUN_PASS` | 密码，数量需与账号一致 | 必填 |
| `REWARD` | `point`=500 积分，`ticket`=抽奖券 | `point` |
| `HEADLESS` | 无头模式。**Cap 在无头模式下基本无法通过**，仅作兜底 | `false` |
| `DEBUG` | 保留浏览器窗口并输出截图 | `false` |
| `MAX_RETRIES` | 单账号失败重试次数 | `2` |
| `CAP_CLICK_RETRIES` | 人机验证按钮最多重点次数 | `4` |
| `CHECKIN_TIMEOUT` | 单次人机验证等待秒数 | `120` |
| `CHECKIN_ACCOUNT_INDEX` | 只跑第 N 个账号（1 起，0 为全部） | `0` |
| `NOTIFY_ENABLED` | 是否推送通知 | `true` |
| `NOTIFY_ONLY_FAILURE` | 全部成功时不推送 | `false` |
| `CHROME_PATH` | 指定 Chrome/Chromium 可执行文件 | 自动探测 |

推送渠道变量（`PUSH_PLUS_TOKEN`、`SMTP_*`、`BARK_PUSH`、`DD_BOT_*`、`FSKEY`、`TG_BOT_*`、`PUSH_KEY` 等）
与 `notify.py` 保持一致，全部未配置时脚本会提示并跳过通知。

## GitHub Actions

1. Fork 仓库
2. `Settings` → `Secrets and variables` → `Actions` 添加：
   - `RAINYUN_USER`：账号（多账号换行分隔）
   - `RAINYUN_PASS`：密码（数量需匹配）
   - 可选：推送渠道对应的 Secret
3. 工作流每天 UTC 02:00（北京时间 10:00）运行，也可在 Actions 页面手动触发并选择奖励类型

工作流用 `xvfb-run` 提供虚拟显示，让 Chrome 以有头模式运行，这是通过人机验证的前提。

## 常见问题

### 1. 报 `Instrumentation blocked (automated_browser)` / 验证一直失败

说明浏览器被识别为自动化工具。检查：

- 是否用了 `HEADLESS=true`：无头模式几乎必然失败，请改用 xvfb
- `CHROME_PATH` 是否指向真实的 Chrome/Chromium（不要指向 chromedriver）
- 是否在远程桌面/无 GPU 的容器里运行：Cap 会读取 WebGL 渲染器，软件渲染可能被判异常

### 2. 报 `验证码校验失败 (code=10004)`

签到接口没有拿到有效 `cap_token`。脚本会自动重点验证按钮，若持续失败可调大 `CAP_CLICK_RETRIES`
和 `CHECKIN_TIMEOUT`；也可以先 `DEBUG=true` 观察验证弹窗的实际状态。

### 3. 报 `今天的签到奖励已经领取过了 (code=30107)`

当天已签到，属正常情况，脚本会记为成功（标记「今日已签到」）。

### 4. 登录报「用户名或密码错误」

雨云登录接口现在也会返回 10004 触发人机验证，脚本会自动处理；若仍失败请先在浏览器里
手动登录一次，确认账号密码无误且账号未被风控。

### 5. 找不到 Chrome

安装 Google Chrome，或通过 `CHROME_PATH` 指定路径。Linux 上也可安装 `chromium`。

## 目录结构

```
rainyun.py            # 主程序：登录、签到、通知
cdp_client.py         # 极简 CDP 客户端（启动 Chrome、操作页面、人类鼠标轨迹）
notify.py             # 推送渠道封装
requirements.txt      # 依赖（websocket-client、requests）
.github/workflows/    # GitHub Actions 工作流
```

## 免责声明

- 本项目仅用于学习与个人自动化实践
- 请遵守雨云用户协议；因使用本工具产生的任何后果由使用者自行承担

## 鸣谢

- [SerendipityR-2022](https://github.com/SerendipityR-2022) - 项目初始版本
- [Cap](https://trycap.dev) - 人机验证方案
- [websocket-client](https://github.com/websocket-client/websocket-client) - CDP 通信
