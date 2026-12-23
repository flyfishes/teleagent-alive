# TeleAgent 云电脑保活

自动保持 TeleAgent 云电脑在线状态，并按周期向云电脑下发指令、执行每日签到。

提供两个等价实现：

| 脚本 | 驱动 | 说明 |
|---|---|---|
| `teleagent_alive_pw.py` | Playwright（异步） | 推荐使用；直接驱动本机已安装的 Microsoft Edge，无需下载浏览器内核或驱动 |
| `teleagent_alive.py` | Selenium | 备用实现；缺少驱动时会按浏览器版本自动下载 `msedgedriver` |

## 功能

- **登录态复用**：首次登录成功后保存 `teleagent.cookie`，之后直接加载，避免重复登录
- **自动登录**：cookie 失效时用 `config.json` 中的账号密码登录，含拼图滑块验证码自动识别（OpenCV 缺口定位 + 闭环拖拽）
- **引导遮罩处理**：登录后懒加载的引导层（按钮文本 `开始体验`）在超时时间内等待并自动点击关闭
- **状态监控**：按 `status_interval` 周期读取 `aria-label` 含“云电脑状态”的元素；`运行中` 正常，`连接中` 连续两次或其它文本视为异常并刷新页面
- **定时任务**：`cron` 为任务列表，每项的 `id` 对应代码中的处理函数，各自按 `cron`（秒）周期执行；仅当云电脑状态为 `运行中` 时才执行，否则顺延重试
- **失败重试**：指令执行失败（或未读到成功标记）时刷新页面重试，最多 `cron_retry` 次
- **自动恢复**：浏览器被外部关闭或会话失效时，自动重新打开浏览器并登录

内置任务：

| id | 处理函数 | 行为 |
|---|---|---|
| `chat` | `run_chat_task` | 从 `input_text` 数组随机取一条，写入 `div[role='textbox']` 并回车；依据“退出码 0 / 查询正常完成 / 已完成本轮思考与执行”等文本判定成功 |
| `daily_signin` | `run_signin_task` | 新标签页打开签到页；卡片含“今日已领”则直接返回，否则点击领取控件 |

## 环境要求

- Windows（使用本机 Microsoft Edge）
- Python 3.8+

```powershell
pip config set global.index-url https://pypi.tuna.tsinghua.edu.cn/simple
set PYTHONUTF8=1
pip install -r requirements.txt
```

Playwright 版通过 `channel="msedge"` 使用本机 Edge，**不需要**执行 `playwright install`；Selenium 版若未提供 `driver_path`，会在首次运行时自动下载匹配版本的驱动。

## 快速开始

```powershell
# 1. 生成配置文件并填入账号密码
Copy-Item config.json.sample config.json

# 2. 运行（推荐 Playwright 异步版）
python teleagent_alive_pw.py

# 或运行 Selenium 版
python teleagent_alive.py
```

按 `Ctrl+C` 退出。

## 配置说明

`config.json` 已加入 `.gitignore`，请勿提交到仓库；新增配置项参考 `config.json.sample`，代码中缺省值见各脚本的 `DEFAULT_CONFIG`。

| 配置项 | 说明 |
|---|---|
| `homepage` | TeleAgent 首页地址 |
| `user` / `password` | 登录账号与密码（必填） |
| `cron` | 任务列表，每项含 `id`、`cron`（周期秒数）及任务专属字段 |
| `headless` | 是否无头模式运行 |
| `driver_path` | `msedgedriver` 路径；Selenium 版留空则自动下载，Playwright 版仅作存在性校验 |
| `wait_timeout` | 单次任务等待回复的最长秒数 |
| `status_interval` | 云电脑状态检查间隔（秒） |
| `cron_retry` | 单轮任务最多尝试次数 |
| `login_retry` | 登录提交（含滑块）最多尝试次数 |
| `login_timeout` | 登录后等待跳转的最长秒数 |
| `app_ready_timeout` | 首次打开页面等待应用就绪的秒数 |
| `page_wait` | 打开/刷新页面后的基础等待秒数 |
| `mask_timeout` / `mask_wait` | 等待引导遮罩按钮出现的秒数 / 点击后的等待秒数 |
| `status_running` / `status_connecting` | 状态文本判定关键字 |
| `exit_code_keyword` / `success_texts` / `fail_texts` / `done_texts` | 指令执行结果的判定文本 |
| `signin_score_text` / `signin_claimed_text` / `signin_claim_text` | 签到任务的定位与判定文本 |
| `restart_delay` | 浏览器异常退出后重启等待秒数 |

`chat` 任务的 `input_text` 为字符串数组，每轮随机取一条；`daily_signin` 任务的 `url` 为签到页地址。

## 运行日志示例

```
15:34:55 已加载 cookie（13 条）
15:34:55 打开首页：https://agent.teleai.com.cn/teleagent
15:35:10 检测到引导遮罩，已点击“开始体验”
15:35:12 进入监控，状态检查间隔 120 秒，任务数 2
15:35:52 本轮已执行完毕（未读取到退出码，按完成判定）
15:36:03 任务[daily_signin] 今日已领取，直接返回
```

## 注意事项

- **代理**：脚本走系统/Edge 的代理设置。若本机使用本地代理客户端（如 v2rayN、Clash），请确保其已启动，否则访问 GitHub 或站点可能超时。
- **滑块验证码**：识别依赖缺口与拼图块的相对位置。若首轮失败，脚本会点击刷新按钮重新识别，`login_retry` 次内通常可成功。
- **敏感信息**：`config.json` 含明文账号密码，`teleagent.cookie` 含会话凭据，两者均已被 `.gitignore` 排除，请勿手工提交。
- **签到“未领取”分支**：点击领取的流程已实现，但若账号当日已领取，会直接返回“今日已领取”。
