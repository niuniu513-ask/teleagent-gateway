# TeleAgent Gateway

本地 TeleAgent 上游反向代理网关：**一个入口同时兼容 OpenAI Chat Completions 与 Anthropic Messages API**，自带协议转换、工具调用、多账号加权轮询、自动重试/熔断、运行时凭据同步和可视化控制台。

> 默认监听 `127.0.0.1:8787`，仅本机可访问。

**GitHub 仓库**：<https://github.com/niuniu513-ask/teleagent-gateway>（公开；运行时凭据与日志不入库）

---

## 功能特性

| 模块 | 说明 |
| --- | --- |
| OpenAI 兼容 API | `POST /v1/chat/completions`、`GET /v1/models`，支持流式 SSE、`reasoning_content` 思考内容、函数/工具调用 |
| Anthropic 兼容 API | `POST /v1/messages`，支持流式 SSE、`system`、多模态图片、`tool_use` / `tool_result`、`tool_choice`、token 用量统计 |
| 模型别名映射 | `claude-*`、`gpt-*`、`o1`、`o3`、`o4`、`codex` 等自动映射到上游模型；未知模型回退默认模型 |
| 多账号池 | 账号加权轮询、按冷却时间与权重排序、连续失败熔断、403/429/5xx 自动换号重试 |
| 运行时同步 | Windows 下读取本机 TeleAgent 客户端 `super-agent-code` 进程中的解密登录态，自动同步 token / device id / install id，并随 token 刷新更新 |
| 上游协议签名 | 复现客户端网关签名头（device、install、timestamp、nonce、sign 等），保持上游鉴权通过 |
| 管理面板 | 内置离线单页控制台：总览、实时积分余额、在线试聊、账号测试/增删改/启停/重置、模型目录、实时日志 |
| 积分余额 | 总览卡片调用账户中心只读接口展示当前积分、套餐、并发上限与更新时间；5 秒缓存，手动刷新强制更新，失败保留上次成功值并标记 |
| 一键签到 · 做任务 | 总览「每日福利」读取积分福利社当前账号的任务状态，一键依次领取可自动完成的任务，完成后刷新任务状态与积分余额；需网页或 App 手动参与的活动仅展示，不代替点击 |
| Windows 桌面入口 | 双击 `TeleAgent Gateway.exe` 无黑窗启动，自动用默认浏览器打开控制台；系统托盘实时显示积分余额，支持打开控制台、手动刷新余额与优雅退出 |
| 持久化 | 账号与统计保存在 `data/accounts.json` / `data/state.json`，日志滚动写入 `data/gateway.log` |

---

## 快速开始

### 1. 环境要求

- Windows 10/11（运行时凭据自动同步依赖 Windows API；手动配置账号时网关核心逻辑跨平台）
- Python 3.12+（已在 3.14 验证）
- 本机已安装并登录 TeleAgent 桌面客户端，且其后台进程正在运行

```powershell
cd teleagent-gateway
python -m pip install -r requirements.txt
```

### 2. 启动

**桌面双击（推荐）**：双击项目根目录的 `TeleAgent Gateway.exe`。

- 不弹命令行黑窗，后台在本机启动网关，并自动用默认浏览器打开控制台。
- Windows 通知区域会出现蓝底白色 T 的托盘图标：单击图标或右键选「打开控制台」可再次打开页面；右键顶部显示实时积分余额，另有「刷新余额」「退出网关」。
- 重复双击不会重复启动服务，只会再次打开已有控制台；「退出网关」会停止本地 HTTP 服务并保存池状态。
- 想静默启动、不自动打开浏览器时，先设环境变量 `TELEAGENT_NO_BROWSER=1`。

也可以双击 `start.cmd` 在前台终端中启动，或用 PowerShell：

```powershell
cd teleagent-gateway
powershell -ExecutionPolicy Bypass -File .\start.ps1
```

启动后会打印三个地址：

```text
Admin panel : http://127.0.0.1:8787/
OpenAI base : http://127.0.0.1:8787/v1   (API key: sk-tele-...)
Anthropic   : http://127.0.0.1:8787     (ANTHROPIC_BASE_URL, same API key)
```

首次启动会在 `data/config.json` 自动生成随机 `gateway_api_key`。管理面板直接打开 `http://127.0.0.1:8787/`，无需登录令牌；旧配置中遗留的 `admin_token` 会在启动时自动移除。

**自行构建桌面 EXE**（需要 Python 3.12+；构建只在改启动器/图标时需要，日常使用直接运行已构建 EXE 即可）：

```powershell
python -m pip install -r requirements-desktop.txt
powershell -NoProfile -ExecutionPolicy Bypass -File desktop\build.ps1
```

脚本在项目目录生成单文件窗口程序 `TeleAgent Gateway.exe`，并内嵌当前 `web/` 控制台与托盘图标；账号、配置、日志始终留在外部 `data/`，重新构建不会覆盖它们。`desktop/launcher.py` 是窗口入口源码，离线测试见 `tests/test_desktop.py`。

### 3. 同步本机账号

- 若本机 TeleAgent 客户端正在运行，网关默认每 60 秒自动同步一次运行时凭据；也可在面板「账号池」点击 **从本机运行时同步**。
- 自动同步失败不影响已有账号；可在面板手动添加账号：**Token + Install ID**（Device ID、App Version、权重可选）。
- 手动账号更新时 Token 留空表示保持原值。

### 4. 接入客户端

**OpenAI 兼容客户端（Cherry Studio / ChatBox / Cursor / OpenAI SDK 等）**

```text
Base URL : http://127.0.0.1:8787/v1
API Key  : data/config.json 中的 gateway_api_key
Model    : chat-flash（或任意目录内模型 / gpt-* / claude-* 别名）
```

**Anthropic 兼容客户端（Claude Code 等）**

```powershell
$env:ANTHROPIC_BASE_URL = "http://127.0.0.1:8787"
$env:ANTHROPIC_AUTH_TOKEN = "<gateway_api_key>"
```

也支持 `x-api-key: <gateway_api_key>` + `anthropic-version: 2023-06-01`。

---

## DeepSeek Harness 接入

DeepSeek Harness（DSH）可以通过内置 `llm-pi-ai` 插件把本网关注册为独立的 OpenAI Chat Completions 提供商，与 DSH 原有模型并存，不需要覆盖默认模型。

### 1. 准备网关

先在仓库目录启动网关并确认服务健康：

```powershell
cd D:\teleagent-gateway
powershell -ExecutionPolicy Bypass -File .\start.ps1
Invoke-RestMethod http://127.0.0.1:8787/healthz
```

接入 DSH 只需使用 `data/config.json` 里自动生成的 `gateway_api_key`，不需要把上游账号 Token 交给 DSH。

### 2. 保存凭据引用

DSH Desktop 的本机主目录通常为 `D:\DeepSeek-Harness-Home`。编辑前先备份该目录下的 `.credentials.yaml` 和 `profiles\desktop\cordis.patch.yml`，它们包含本机机密且已被 DSH 排除在仓库之外。

在 `.credentials.yaml` 的 `refs:` 下加入网关 Key（不要把 Key 写进 `cordis.patch.yml` 或 Git）：

```yaml
refs:
  TELEAGENT_GATEWAY_KEY: "sk-tele-..."   # 替换为 data/config.json 的 gateway_api_key
```

### 3. 注册提供商

在当前 profile 的 `cordis.patch.yml` 中，把下面的 `teleagent-gateway` 条目合并到 `llm-pi-ai` 的 `config.providers` 映射里（与已有的 `wb-gateway` 等同级）：

```yaml
providers:
  teleagent-gateway:
    displayName: TeleAgent 网关
    api: openai-completions
    baseURL: http://127.0.0.1:8787/v1
    apiKeyEnv: TELEAGENT_GATEWAY_KEY
    defaultContextWindow: 1000000
    compat:
      thinkingFormat: deepseek
    models:
      - id: chat-flash
        name: TeleAgent 极速
        contextWindow: 1000000
      - id: chat-flagship
        name: TeleAgent 旗舰
        contextWindow: 1000000
      - id: chat-pro
        name: TeleAgent 智能
        contextWindow: 1000000
      - id: chat-lite
        name: TeleAgent 轻量
        contextWindow: 100000
      - id: chat-nano
        name: TeleAgent 轻速
        contextWindow: 100000
      - id: kimi-k3.1-pro-a
        name: Kimi K3.1 Pro
        contextWindow: 1000000
      - id: qwen4-max
        name: Qwen4-Max
        contextWindow: 1000000
      - id: tele-safety-answer
        name: Tele Safety Answer
        contextWindow: 100000
      - id: xing4.1-preview
        name: Xing4.1-Preview
        contextWindow: 1024000
```

完整的 9 模型片段见 [`integrations/deepseek-harness/provider.example.yml`](integrations/deepseek-harness/provider.example.yml)，详细步骤与排错见 [DSH 接入说明](integrations/deepseek-harness/README.md)。

DSH 支持配置热加载；若列表未刷新，重启 DeepSeek Harness。之后在模型选择器选择 **TeleAgent 网关 → chat-flash** 即可。网关会把 DeepSeek 风格的 `reasoning` 统一为 `reasoning_content`，DSH 通过 `compat.thinkingFormat: deepseek` 读取思考内容并继续支持工具调用。

> 不要把 `agent-default-model` 改成为本网关，除非确实想替换默认会话模型。

---

## API 示例

```powershell
$base = "http://127.0.0.1:8787"
$key  = (Get-Content .\data\config.json -Raw | ConvertFrom-Json).gateway_api_key
```

### OpenAI 非流式

```powershell
$body = @{
  model = "chat-flash"
  messages = @(@{ role = "user"; content = "用一句话介绍你自己" })
  max_tokens = 512
} | ConvertTo-Json -Depth 6
Invoke-RestMethod -Uri "$base/v1/chat/completions" -Method Post -Headers @{Authorization="Bearer $key"} -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes($body))
```

### OpenAI 流式（curl）

```bash
curl -N http://127.0.0.1:8787/v1/chat/completions \
  -H "Authorization: Bearer $TELEAGENT_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"chat-flash","stream":true,"messages":[{"role":"user","content":"写一首关于秋天的五言绝句"}]}'
```

响应为 `data: {...}` SSE；思考内容位于 `delta.reasoning_content`，正文位于 `delta.content`，末尾以 `data: [DONE]` 结束。

### Anthropic Messages

```bash
curl http://127.0.0.1:8787/v1/messages \
  -H "x-api-key: $TELEAGENT_API_KEY" \
  -H "anthropic-version: 2023-06-01" \
  -H "Content-Type: application/json" \
  -d '{"model":"claude-sonnet-4-5","max_tokens":512,"messages":[{"role":"user","content":"你好"}]}'
```

### 工具调用

OpenAI `tools` / `tool_choice` 与 Anthropic `tools` / `tool_choice`（`auto`、`any`、`tool`）均已适配，返回对应协议的 `tool_calls` / `tool_use`，并支持把 `tool_result` 回传后继续对话。

> 上游网关对强制工具选择（OpenAI `tool_choice:"required"`、指定函数名）处理不一致，会返回纯文本伪工具调用。本网关已自动把强制模式归一化为 `auto`；模型仍会按工具 schema 正常调用工具。

---

## 管理面板

访问 `http://127.0.0.1:8787/`：

- **运行总览**：实时积分余额（当前积分、套餐、并发上限、对应账号与更新时间）、累计请求/成功率/Token 用量/在线账号、接入地址与 API Key 一键复制、在线试聊（真实走网关请求）、当前配置。余额来自已启用账号对应 TeleAgent 账户中心的只读接口，不发起对话请求；自动刷新使用 5 秒缓存，点击「刷新数据」强制取最新值，获取失败时保留上次成功值并标注。
- **每日福利**：位于总览统计卡下方，显示当前账号可见任务的领取状态与进度。点击 **一键签到 · 做任务** 后，网关按福利中心下发的同源领取路径依次执行 `action_type=api` 且可领取的任务，只处理当前福利卡片中仍可领取的项；手动任务不会自动执行。每日签到这类任务由上游按当天幂等处理，已完成时按钮显示「今日福利已领」，不会重复加积分。领取后会强制刷新任务状态和余额；若领取响应不明确，则刷新状态确认，刷新失败时保留可确认的结果并显示提示。任务状态默认缓存 10 秒，可点「刷新」强制更新。
- **账号池**：查看账号状态、Token 脱敏摘要、有效期倒计时、请求数/成功率/延迟；支持 **测试**（真实请求上游 `chat-nano`）、**编辑**、**启用/停用**、**重置熔断**、**删除**、**从运行时同步**。
- **模型**：模型卡片（上下文窗口、最大输出），点击复制模型 ID；模型前缀映射展示。
- **运行日志**：按级别（INFO/WARN/ERROR/DEBUG）筛选最近 200 条事件，每 8 秒自动刷新。

管理接口不设登录令牌，面板直接访问；仅用于本机回环地址。OpenAI / Anthropic 模型接口仍须携带 `gateway_api_key`。

### 管理 API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/healthz` | 健康检查（无需鉴权） |
| GET | `/admin/api/overview` | 统计、配置、模型目录 |
| GET | `/admin/api/balance` | 当前账号的积分余额、套餐与并发上限；`?fresh=1` 跳过 5 秒缓存，响应 `Cache-Control: no-store` |
| GET | `/admin/api/tasks` | 当前（或 `account_id` 指定）账号的可见福利任务、状态摘要与归属账号；`?fresh=1` 强制刷新，默认缓存 10 秒 |
| POST | `/admin/api/tasks/run` | 执行一键签到/做任务：仅领取当前可自动完成的任务，返回最终任务状态与本次结果（`requested` / `claimed` / `failed` / `results`）；可传可选 JSON `{"account_id":"..."}`，并发调用返回 409 |
| GET | `/admin/api/logs?limit=200` | 最近日志（1–600） |
| GET | `/admin/api/accounts` | 账号列表（脱敏）与汇总 |
| POST | `/admin/api/accounts` | 新增/按 Install ID 更新账号 |
| GET / PUT / PATCH / DELETE | `/admin/api/accounts/<id>` | 查询 / 更新 / 删除账号 |
| POST | `/admin/api/accounts/<id>/reset` | 重置熔断与失败计数 |
| POST | `/admin/api/accounts/<id>/test` | 测试账号连通性 |
| POST | `/admin/api/sync-runtime` | 立即从 TeleAgent 运行时同步凭据 |
| POST | `/admin/api/auto-sync/stop` | 停止本进程自动同步线程 |

---

## 配置说明（`data/config.json`）

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `host` / `port` | `127.0.0.1` / `8787` | 监听地址与端口 |
| `gateway_api_key` | 首次随机生成 | 客户端访问网关的 API Key（OpenAI / Anthropic 共用） |
| `upstream_base` | `https://agent.teleai.com.cn/superCowork/sapi/api/v1` | TeleAgent 上游 API 基址 |
| `upstream_route` | `ops-gateway` | 上游路由头 `X-Route-Target` |
| `app_version` | `3.2.0` | 签名使用的客户端版本 |
| `default_model` | `chat-flash` | OpenAI 侧未知模型回退目标 |
| `anthropic_model` | `chat-flash` | Anthropic 侧未知模型回退目标 |
| `model_map` | `claude/gpt/o1/o3/o4/codex → chat-flash` | 模型名前缀映射，可自行修改目标为任意目录内模型 |
| `max_attempts` | `3` | 单次请求最大尝试账号数 |
| `rate_limit_cooldown_seconds` | `30` | 429 冷却时间 |
| `failure_cooldown_seconds` | `5` | 网络/5xx 失败冷却时间 |
| `connect_timeout` / `read_timeout` | `15` / `300` | 上游连接与读取超时（秒） |
| `auto_sync_runtime` | `true` | 是否后台自动同步运行时凭据 |
| `auto_sync_interval_seconds` | `60` | 自动同步间隔（最小 15 秒） |
| `test_model` | `chat-nano` | 面板账号测试使用的模型 |

修改配置后需重启网关。设置环境变量 `TELEAGENT_DISABLE_AUTO_SYNC=1` 可临时关闭后台自动同步。

### 环境变量

| 变量 | 作用 |
| --- | --- |
| `TELEAGENT_DATA_DIR` | 覆盖默认的 `data/` 数据目录 |
| `TELEAGENT_DISABLE_AUTO_SYNC=1` | 禁用后台自动同步线程 |

---

## 模型目录

面板/`/v1/models` 返回的上游目录：

| 模型 ID | 名称 | 上下文 | 最大输出 |
| --- | --- | --- | --- |
| `chat-flash` | 极速 | 1,000,000 | 65,536 |
| `chat-flagship` | 旗舰 | 1,000,000 | 65,536 |
| `chat-pro` | 智能 | 1,000,000 | 65,536 |
| `chat-lite` | 轻量 | 100,000 | 16,384 |
| `chat-nano` | 轻速 | 100,000 | 16,384 |
| `kimi-k3.1-pro-a` | Kimi K3.1 Pro | 1,000,000 | 65,536 |
| `qwen4-max` | Qwen4-Max | 1,000,000 | 65,536 |
| `tele-safety-answer` | Tele Safety Answer | 100,000 | 16,384 |
| `xing4.1-preview` | Xing4.1-Preview | 1,024,000 | 128,000 |

> 已实测 `chat-flash`、`chat-nano`、`chat-pro` 的对话与工具调用；其余模型的实际可用性取决于上游与账号权限。

上游请求/响应中若 `reasoning` 字段以 DeepSeek 风格返回，网关会自动规范为 OpenAI 标准的 `reasoning_content`（含流式）。

---

## 目录结构

```text
teleagent-gateway/
├─ gateway/
│  ├─ app.py             # Flask 应用：路由、鉴权、重试分发、账号与管理 API
│  ├─ adapters.py        # OpenAI/Anthropic 请求响应翻译、SSE 流式转换
│  ├─ accounts.py        # 账号池：校验、持久化、加权选择、熔断冷却、统计
│  ├─ balance.py         # 账户中心只读余额：签名请求、字段规范化、短缓存
│  ├─ tasks.py           # 积分福利社任务发现、状态归一化、受限路径领取与结果确认
│  ├─ signer.py          # 上游签名头生成（superagent-auth-v1：时间戳/nonce/路径/请求体 SHA-256 + 两级 HMAC-SHA256）
│  ├─ upstream.py        # 上游 HTTP 客户端（Session、流式、错误包装、服务根路径请求）
│  └─ runtime_import.py  # Windows 运行时凭据读取与同步到账号池
├─ web/index.html        # 单文件管理控制台（无外部依赖，可离线使用）
├─ tests/smoke_test.py   # 冒烟测试（服务、鉴权、账号、模型、聊天、流式、Anthropic）
├─ tests/test_balance.py # 余额离线单测（字段规范化、精度、缓存、错误映射、管理 API）
├─ tests/test_tasks.py   # 福利任务离线单测（状态解析、路径约束、领取、幂等、失败/刷新确认）
├─ integrations/
│  └─ deepseek-harness/  # DSH 提供商示例与接入说明
├─ data/                 # 运行时数据（config/accounts/state/log）
├─ requirements.txt
├─ start.cmd / start.ps1
├─ .editorconfig / .gitignore / LICENSE
└─ README.md
```

---

## 测试

```powershell
# 只检查服务与鉴权（不消耗上游 token）
python tests/smoke_test.py --skip-chat

# 余额与福利任务离线单测（mock 上游，不访问网络、不领取积分）
python -m unittest discover -s tests -p "test_*.py" -v

# 完整测试：会真实发起 4 次小请求（OpenAI 非流式/流式 + Anthropic）
python tests/smoke_test.py
```

---

## 常见问题

- **提示找不到 TeleAgent 运行时凭据 / 同步失败**：确认 TeleAgent 桌面客户端已登录且后台 `super-agent-code` 进程在运行；可在面板手动添加 Token + Install ID。
- **账号状态变成 cooling**：上游返回 429 或 5xx 触发冷却，等待倒计时自动恢复，或点击「重置状态」。
- **Token 过期**：运行时同步会自动获取新 token；手动账号需在面板编辑并填入新 Token。
- **上游返回 401/403**：检查本机 TeleAgent 登录是否有效，必要时重启客户端触发 token 刷新后重新同步。
- **工具调用变成普通文本**：确认使用的是本网关地址；网关会把强制 `tool_choice` 转为 `auto` 以规避上游异常行为。

## 数据安全

`data/config.json` 含网关 API Key，`data/accounts.json` 含上游账号的完整 Token。请勿将这些文件提交公开仓库或发送给他人；网关默认只监听回环地址，管理面板无登录令牌，请保持此设置。

仓库的 `.gitignore` 已排除 `data/`、`.env`、日志、本地备份与缓存。DSH 的 `.credentials.yaml` 和 `cordis.patch.yml` 位于 DSH 用户目录，不属于本项目，同样需要按本机机密保管。若上游账号 Token 或网关 Key 曾进入日志、截图或聊天记录，应在管理面板重置/轮换，并重新配置 DSH 凭据引用。
