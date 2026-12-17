# DeepSeek Harness 接入

DSH 的 `llm-pi-ai` 插件支持任意 OpenAI Chat Completions 兼容端点，因此可以把已启动的 TeleAgent Gateway 注册成一个独立的模型提供商。接入不会改动 DSH 原来的默认模型。

## 1. 前置条件

- TeleAgent Gateway 正在运行，`http://127.0.0.1:8787/healthz` 返回 `ok: true`。
- 已有至少一个可用账号（首选 TeleAgent 桌面客户端在线时自动同步）。
- 已安装 DeepSeek Harness Desktop；桌面版配置通常位于 `D:\DeepSeek-Harness-Home`，实际路径以客户端为准。

## 2. 配置步骤

1. 关闭或备份 DSH 的 `profiles\desktop\cordis.patch.yml` 与主目录下的 `.credentials.yaml`。两者包含本机机密，不要复制进仓库或发给他人。
2. 从 `D:\teleagent-gateway\data\config.json` 读取 `gateway_api_key`。不要把明文 Key 写进 `cordis.patch.yml`。
3. 在 `.credentials.yaml` 的 `refs:` 下增加引用，值为上一步读到的网关 Key：

   ```yaml
   refs:
     TELEAGENT_GATEWAY_KEY: "sk-tele-..."
   ```

4. 在 `cordis.patch.yml` 的 `llm-pi-ai.config.providers` 下合并 `provider.example.yml` 里的 `teleagent-gateway` 条目。完整结构示意：

   ```yaml
   - id: llm-pi-ai
     name: "@deepseek-ai/dsh-llm-pi-ai"
     config:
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
   ```

   所有可用模型与上下文窗口见 [provider.example.yml](./provider.example.yml)。

5. 等待 DSH 热加载，或重启 DeepSeek Harness。在模型选择器里应出现 **TeleAgent 网关**，可选择 `chat-flash` 等模型。需要保留现有默认模型时，只需在会话里切换，不用修改 `agent-default-model`。

## 3. 验证

先在网关侧确认模型目录：

```powershell
$config = Get-Content D:\teleagent-gateway\data\config.json -Raw | ConvertFrom-Json
$headers = @{ Authorization = "Bearer $($config.gateway_api_key)" }
(Invoke-RestMethod http://127.0.0.1:8787/v1/models -Headers $headers).data |
  Select-Object id, context_length
```

然后在 DSH 新建会话，选择 `TeleAgent 网关 / chat-flash` 发一条消息。网关 `data\gateway.log` 应出现对应请求，`/healthz` 的 `success_requests` 会增长。流式响应里的思考内容通过 `delta.reasoning_content` 返回，DSH 侧由 `compat.thinkingFormat: deepseek` 适配。

## 4. 排错

- **DSH 列表没有新提供商**：检查 YAML 缩进是否和同级 `wb-gateway` 一致；确认修改的是当前 profile 的 `cordis.patch.yml`，然后重启 DSH。
- **401 / missing API key**：确认 `.credentials.yaml` 的 `TELEAGENT_GATEWAY_KEY` 与 `data/config.json` 的 `gateway_api_key` 一致，并重启 DSH 使凭据重新加载。
- **连接被拒绝**：先启动网关；仅监听回环地址时，DSH 与网关需要运行在同一台机器。
- **429 / cooling**：上游账号冷却或额度受限，在管理面板检查账号状态，等待恢复或补充账号。
- **工具调用退化成纯文本**：网关会把强制 `tool_choice` 归一化为 `auto`，可改用自动工具选择或检查模型工具 schema。

更多 DSH 接入原则见仓库根目录 [README.md](../../README.md#deepseek-harness-接入)。
