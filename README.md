# termi-smart-chat

终端里的端到端加密私聊、群聊，以及可配置的 AI Bot。消息经 MQTT Broker 转发，Broker 只能看到密文。设计说明见 [doc/termi-smart-chat-v20261121.md](doc/termi-smart-chat-v20261121.md)。

## 运行

需要 Python 3.14 和 [uv](https://docs.astral.sh/uv/)。

Windows、macOS 和 Linux 共用以下启动命令。`app.font_size` 只适用于经典 Windows 控制台。Linux 上用默认应用打开文件需要桌面环境和 `xdg-open`。

```powershell
uv sync
# 首次启动生成 config/config.yaml；按终端提示填写后再次运行
uv run termi-smart-chat
```

首次启动会注册本地用户，密码只用于解锁本机密钥文件，不会写入数据库。

在同一台机器上测试两个用户时，用 `--home` 指定另一个根目录。程序会在该目录生成缺失的 `config/config.yaml`；`ca_certs` 配置引用的证书文件需要自行提供。

启动时会自动补齐该根目录下的 `config/`、`data/`、`key/`、`file/`、`file/tmp/`，日志目录按 `app.log_dir` 创建。
`config/config.yaml` 不存在时，会使用 package 内的模板生成，默认值参照 `config/config.example.yaml`，只包含一个 MQTT 和一个 OpenAI Bot。
MQTT 用户名、密码默认 `null`；需要认证时同时填写。MQTT `host` 与 AI `api_key` 使用 `"<Must Input Your Own>"` 占位。
启动时若仍有占位符，终端会列出全部待填字段路径并退出，填写后重新启动；不使用 AI 可将 `ai.bots` 改为 `[]`。
已有配置不会被覆盖；文件为空或无效，以及已启用 Broker 引用的 CA 证书缺失时，仍会提示错误并退出。

首次启动自动初始化 `data/chat.db` 与 `data/journal.db`。运行时表定义和版本迁移由 package 内的
`repository/tables.py`、`repository/journal_tables.py` 和 `repository/migrations.py` 管理，
不依赖源码目录中的文件。[doc/tables.sql](doc/tables.sql) 是结构参考文档，不是启动执行脚本；
其中 `receive_journal` 属于独立的 `journal.db`，其余表属于 `chat.db`。已有数据库通过版本迁移升级，升级前自动备份。

```powershell
uv run termi-smart-chat --home ./tsc-bob
```

常用快捷键：`Ctrl+N` 新建私聊（导入邀请）、`Ctrl+G` 新建群、`Ctrl+E` 我的邀请二维码、`Ctrl+R` 待处理请求、`Ctrl+U` 发送文件、`F6` 信息栏、`Esc` 停止 AI 生成、`Ctrl+Q` 退出。输入框中 `Enter` 发送，`Shift+Enter` / `Ctrl+J` 换行。

## 聊天界面与运行日志

- 私聊、群聊使用紧凑的无边框消息块；连续消息合并显示发送者，AI 会话使用宽幅阅读布局。
- `F5` 打开会话栏，`F6` 打开联系人或会话详情。窄窗口使用覆盖层，避免挤压聊天正文。
- AI 私聊可在会话详情中选择“设置上下文”，调整后续请求携带的历史消息上限（0–100 条，当前消息单独发送）。输入 0 跳过历史，留空或重启恢复 `ai.context_messages` 的配置值。聊天记录仍可在历史对话中查看。
- 群聊中，Bot 拥有者可通过现有的 `@` 提及补全选中 Bot，再发送 `@{ai-bot-name} /new`（或 `/new-chat`、`/new-session` 别名，例如 `@My Bot /new-chat`）开启新对话。Bot 会在群内确认，只重置该 Bot 在当前群中的上下文，保留历史消息；重启后仍生效。群主身份本身不授予此权限。命令与已有回答按顺序处理。
- 在联系人详情、`Ctrl+N` 联系人菜单或用户菜单中选择“设置备注”。备注只保存在本机；搜索同时匹配原名与备注，清空备注恢复原名。
- 未读显示为 `(1)` 至 `(99+)`，联系人、群聊、Bot 统一计数。阅读历史、弹窗遮挡或终端报告失焦时不会自动清空；回到会话底部后清除。旧版已经清除的未读无法恢复。
- 邀请弹窗可切换二维码／邀请文本。二维码放不下时提供尺寸提示及“保存并打开”完整 PNG，邀请格式与旧版兼容。

左右栏宽度只通过 `config/config.yaml` 的 `app` 配置默认值，单位为字符列：

```yaml
app:
  sidebar_left_width: 30   # 20–60
  sidebar_right_width: 34  # 24–80
```

用户菜单中的“布局设置”可临时调整，或恢复本次启动值；程序不会回写配置文件。没有侧栏宽度命令行参数。

```powershell
uv run termi-smart-chat --log
uv run termi-smart-chat --home ./tsc-bob --log
```

`--log` 开启 UI 运行日志，登录后默认显示，`F7` 收起／展开。默认 INFO，可切换 DEBUG、筛选模块或文字、暂停、清空视图和查看详情。缓存最多 2,000 条；清空视图不删除原有文件日志。不开启 `--log` 时不创建 UI 日志缓存。

## 测试

```powershell
uv run pytest tests/unit tests/ai -m "not network"  # 与 CI 同范围
uv run pytest -m "not network"                     # 所有离线测试，含 TUI
uv run pytest                                      # 含公共 Broker broker.emqx.io:8883 的联调测试
```

GitHub Actions 在 Windows、macOS 和 Linux 上运行基础及 AI 测试。离线 AI 测试使用模拟响应和本地 OpenAI 兼容 SSE 服务。

## AI 联网搜索

在 `config/config.yaml` 中设置 `web_search.enabled: true`、`web_search.tavily.api_key`，并为需要搜索的 Bot
设置 `web_search: true`。模型通过自定义 Function Calling 自主搜索；私聊、已授权群聊均可使用，回答通过 Markdown 链接引用来源。

`web_search.timeout_seconds` 默认 20 秒，修改配置后重启生效。实际单次搜索时限取配置值、回答剩余时间、
搜索客户端上限的最小值；当前 Tavily SDK 上限为 120 秒。整次回答仍受 `ai.timeout_seconds` 限制。
默认最多 3 轮工具调用、5 次搜索；达到限制后模型依据已有结果收尾。

`type: openai_chat` 使用 Chat Completions，`type: openai_responses` 使用 Responses；
`compatibility` 可选 `generic/openai/deepseek/glm/qwen`。完整示例见 `config/config.example.yaml`。
模型 ID 和入口由用户配置，示例占位密钥必须替换。

聊天正文、协议上下文、工具调用和搜索详情分别保存；`ai_function_call`、`ai_web_search` 为独立表，
状态由应用定义，数据库不限制枚举。详情见 [搜索开发说明](doc/web-search.md) 和 [DDL](doc/tables.sql)。
搜索查询会发送至 Tavily；协议思考内容保存在现有本地明文数据库中，不显示在聊天正文，也不会随群消息发布。

## 已知限制

- 使用静态密钥，没有前向保密：一旦长期私钥泄露，历史流量都可以被解密。
- Broker 能看到元数据：用户 UUID、Topic、在线状态和通信时间。
- presence 没有签名，可能被伪造；它只用于界面显示和离线提示。
- 本地数据库是明文，安全性依赖操作系统账户和磁盘加密。
- 发给 AI 服务商的内容会离开端到端加密的范围。
- 公共测试 Broker 没有访问控制，只用于联调，不要传真实内容。
