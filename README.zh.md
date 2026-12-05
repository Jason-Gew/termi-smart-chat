# termi-smart-chat

[![构建状态](https://github.com/Jason-Gew/termi-smart-chat/actions/workflows/python-app.yml/badge.svg?branch=main)](https://github.com/Jason-Gew/termi-smart-chat/actions/workflows/python-app.yml)
![Python](https://img.shields.io/badge/python-%3E%3D3.14-3776AB?logo=python&logoColor=white)
[![许可证](https://img.shields.io/badge/license-Apache--2.0-green)](LICENSE)
![平台](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)

[English](README.md) | 简体中文

> 面向终端的端到端加密聊天工具，内置多模型 AI 协作与实时联网搜索。

![termi-smart-chat 界面预览（ansi-dark）](doc/images/theme-ansi-dark-zh.png)

**termi-smart-chat** 是一款面向开发者与注重隐私团队的终端聊天工作台。它将基于 MQTT 5.0 的 **零信任端到端加密（E2EE）通信** 与 **多 LLM 协作交流**、**AI 自主联网搜索** 融为一体，全部在轻量流畅的现代终端界面（TUI）中完成。

### 适用场景

- **端到端加密私聊与团队群聊**：依托自建或受控 MQTT 5.0 Broker 转发密文，中继服务器全程无法读取任何消息内容。
- **多 LLM 协作工作台**：既可与 OpenAI、DeepSeek、GLM、Qwen 或本地 OpenAI 兼容模型 1 对 1 对话，也可在 **本地纯 AI 群**（免配 Broker）或 **加密团队群** 中通过 `@Bot` 让多个模型同台讨论、交叉评审。
- **沉浸式终端体验**：流式 Markdown 渲染与代码块一键复制、带来源引用的 AI 联网搜索、加密文件与剪贴板图片收发，以及中英文界面实时切换。

> [!NOTE]
> **桌面 GUI 版本预告**：作者后续也将推出基于 **PySide6** 的原生桌面 GUI 版本，敬请期待！

## 目录

- [安全架构](#安全架构)
- [核心功能](#核心功能)
- [主题展示](#主题展示)
- [安装与依赖](#安装与依赖)
- [快速上手](#快速上手)
- [单元测试](#单元测试)
- [支持与反馈](#支持与反馈)
- [许可证](#许可证)

## 安全架构

- **端到端加密**：消息载荷采用 `X25519 ECDH + HKDF-SHA256 + AES-256-GCM` 加密，并通过 `Ed25519` 签名防篡改。
- **强制会话 PSK**：所有端到端单聊与加密群聊均需通过带外渠道配置相同的 32 字节预共享密钥（PSK），经加密 `Ping` / `Pong` 握手与 8 位校验码确认后方可通信。
- **本机密钥保护**：私钥、群密钥与 PSK 以 `Argon2id + AES-256-GCM` 加密保存于 `key/<uuid>/keystore.enc`，登录密码永不落盘、不上传。
- **零信任中继**：MQTT Broker 仅转发密文信封，支持 TLS、WebSockets、自签名 CA 及多 Broker 隔离连接。

完整密码学细节与安全边界说明请参阅 [安全架构与边界说明（doc/security.md）](doc/security.md#安全架构与边界说明)。

## 核心功能

### 点对点单聊
- **安全配对**：支持导出带签名的邀请文本（`tsc://invite/...`）与二维码图片（`Ctrl+E` / `Ctrl+N`），提供身份指纹核验。
- **高效日常沟通**：支持引用回复并点击跳转原消息、本机联系人备注、统一未读计数 `(1)`–`(99+)`、在线状态（在线 / 不活跃 / 离线）及离线发送预警。
- **加密文件与图片传输**：支持基于 `aioice` + `aioquic`（QUIC/TLS 1.3）的点对点去中心化加密直传（`Ctrl+U`，单文件上限可配 `1–1024 MiB`，默认无中继服务器，`≤24 KiB` 单包内联免切分，`>50 MiB` 卡片手动确认，`≤10 MiB` 失败自动降级 MQTT）及剪贴板图片快捷粘贴发送（`Alt+V` / `Ctrl+Shift+V`）。

### 群聊（加密群聊 & 本地纯 AI 群）
- **端到端加密群聊**：最多支持 30 名成员（人类 + AI Bot），群主管理成员并在成员变动时自动 **轮换群密钥**；支持群公告、`@提及` 自动补全、会话置顶及分会话提醒模式（全部提醒 / 仅 `@我` / 完全静音）。
- **免 Broker 本地纯 AI 群**：无需搭建 MQTT Broker 或设置 PSK 即可直接创建本地多模型讨论群；需要拉入真实同事时，可一键绑定 Broker 升级为端到端加密群聊。

### AI Bots 与多模型协作
- **多厂商模型接入**：原生支持 OpenAI `Chat Completions` 与 `Responses API`，内置 **OpenAI、DeepSeek、GLM、Qwen** 适配及通用 OpenAI 兼容协议（如 Ollama、LM Studio、vLLM）。
- **AI 单聊工作区**：SSE 流式输出、代码块一键复制、多会话历史管理（重命名 / 删除）、单会话 **推理强度** 动态切换与 **上下文消息数** 调节（`0–100` 条）。
- **群内多模型协作**：成员可将自己的 Bot 接入群聊，由群主精细授权（是否允许读取群历史、允许哪些成员 `@`）；群内可同时 `@` 多个不同模型协同分析，Bot 拥有者可发送 `@{bot-name} /new` 随时重置该 Bot 的群上下文。

### AI 联网搜索
- **模型自主搜索**：基于 **Tavily** 通过标准 Function Calling 由模型自主决策检索，同时支持 AI 单聊与已授权群聊。
- **透明状态与来源引用**：独立状态栏实时展示「思考中 → 正在搜索 → 生成回答」，支持配置超时及单次回答轮数/次数预算（`max_tool_rounds`、`max_search_calls`），回答以 Markdown 链接引用来源并在打开外链前二次确认。

### 终端体验
- **自适应三栏布局**：会话栏、聊天区、信息栏自动适配窄窗口，支持 `F5` / `F6` 快速折叠以及 `--log`（`F7`）内置实时运行日志面板。
- **零门槛引导与个性化**：首次启动提供交互式 TUI 配置向导（`--setup`），登录后支持应用内修改配置、顶部实时切换 `[EN | ZH]` 以及 12 款内置主题与 `config/themes/` 自定义 YAML 主题。

## 主题展示

可在界面右上角下拉框随时切换主题，或在 `config/themes/*.yaml` 中编写自定义配色。以下展示 4 款精选内置主题（**2 深色 + 2 亮色**）及对应核心功能场景：

| **`ansi-dark`**（深色）— 点对点 E2EE 单聊 | **`tokyo-night`**（深色）— 多模型加密群聊 |
| :---: | :---: |
| ![ansi-dark 主题](doc/images/theme-ansi-dark-zh.png) | ![tokyo-night 主题](doc/images/theme-tokyo-night-zh.png) |
| 默认经典终端深色配色，展示 PSK 已确认的加密单聊、文件传输卡片与引用回复。 | 蓝紫夜色深色主题，展示人类成员与多个 AI Bot 在加密群聊中通过 `@Bot` 协同评审。 |

| **`terminal-light`**（亮色）— AI 单聊、联网搜索与代码块 | **`atom-one-light`**（亮色）— Markdown 表格与 AI 分析 |
| :---: | :---: |
| ![terminal-light 主题](doc/images/theme-terminal-light-zh.png) | ![atom-one-light 主题](doc/images/theme-atom-oone-light-zh.png) |
| 内置清爽亮色主题，展示 AI 联网搜索来源引用、可一键复制的代码块及推理强度栏。 | 清爽明亮浅色主题（真实终端实拍），展示结构化 Markdown 表格与联网交叉核对分析。 |

## 安装与依赖

### 环境要求

- **Python `>= 3.14`**
- **[uv](https://docs.astral.sh/uv/)**（推荐）或 `pip`
- **操作系统**：Windows、macOS 或 Linux *（Linux 上用默认应用打开文件需要桌面环境与 `xdg-open`）*

### 核心依赖

| 依赖包 | 职责 |
|---|---|
| `textual` | 跨平台终端 UI 框架与主题引擎 |
| `paho-mqtt` | MQTT 5.0 通信客户端（TLS、WebSockets、持久会话） |
| `cryptography` | `X25519`、`Ed25519`、`HKDF-SHA256`、`AES-256-GCM`、`Argon2id` |
| `openai` | `Chat Completions` 与 `Responses API` 流式调用客户端 |
| `tavily-python` | AI Function Calling 自主联网搜索引擎 |
| `sqlalchemy` | 本地 SQLite 业务库（`chat.db`）与接收 WAL（`journal.db`） |
| `pydantic` / `pydantic-settings` / `pyyaml` | 强类型配置与领域模型校验 |
| `qrcode` / `zxing-cpp` / `pillow` | 邀请二维码生成与图片解码 |

### 源码安装

```bash
# 直接通过 Git HTTPS 地址安装
uv tool install git+https://github.com/Jason-Gew/termi-smart-chat.git
# 或：python -m pip install git+https://github.com/Jason-Gew/termi-smart-chat.git

# 或通过 HTTPS 克隆到本地（便于开发与运行单元测试）
git clone https://github.com/Jason-Gew/termi-smart-chat.git
cd termi-smart-chat
uv sync
```

## 快速上手

### 1. 首次启动与交互式配置

运行下方命令启动程序。首次启动会自动进入 **TUI 配置向导**，可一键选择 **纯 AI 模式（免 Broker）** 或 **AI + MQTT 加密聊天**，自动生成 `config/config.yaml`：

```bash
uv run termi-smart-chat
```

1. **选择使用模式**（首次启动自动进入交互式 **TUI 配置向导**）：
   - **纯 AI 模式**：仅填写大模型 API Key，无需配置 MQTT Broker。
   - **AI + MQTT 模式**：填写 MQTT Broker（及可选 AI Bot），启用端到端加密聊天。
2. **保存配置**：向导自动校验并写入 `config/config.yaml`。
3. **创建或解锁本地账号**：设置本机用户名与密码（仅用于解锁本机加密密钥库，永不落盘、不上传）。
4. **开始使用**：立即与 AI Bots 对话，或通过签名邀请与 32 字节 PSK 建立端到端加密聊天。

常用命令行参数：

```bash
uv run termi-smart-chat --setup            # 重新打开交互式配置向导
uv run termi-smart-chat --log              # 开启应用内实时运行日志面板（F7 展开/收起）
uv run termi-smart-chat --home ./tsc-bob   # 指定独立数据目录，便于本机双开联调
```

> [!WARNING]
> **测试用公共 MQTT Broker**：如需快速体验加密聊天，可选用 [EMQX 公共 MQTT 5 Broker](https://www.emqx.com/en/mqtt/public-mqtt5-broker) 或 [FreeMQTT](https://freemqtt.com) 进行测试。公共 Broker 无访问控制，**仅限测试使用，请注意安全性**（切勿传输真实或敏感信息；日常使用请部署私有 TLS Broker）。

> 完整配置示例（多 Broker、自定义 CA、多模型配置）见 [config/config.example.yaml](config/config.example.yaml)。`config/config.yaml` 包含 Broker 密码与 API Key，切勿提交到仓库。

### 2. 端到端加密配对与 PSK 握手流程

双方建立点对点加密聊天只需完成「交换签名邀请 → 带外共享 32 字节 PSK → 握手确认」：

```mermaid
sequenceDiagram
    participant Alice
    participant Broker as MQTT Broker（仅见密文）
    participant Bob
    Alice->>Bob: 1. 通过 Ctrl+E 导出签名邀请 / 二维码（带外发送）
    Bob->>Broker: 2. 通过 Ctrl+N 导入邀请 -> 发送好友请求
    Broker->>Alice: 转发加密好友请求
    Alice->>Broker: 3. 通过 Ctrl+R 批准好友请求
    Alice-->>Bob: 4. 通过可信渠道交换 32 字节 PSK（带外）
    Alice->>Broker: 5. 保存 PSK -> 发送加密 Ping
    Broker->>Bob: 转发加密 Ping
    Bob->>Broker: 6. 保存相同 PSK -> 回复加密 Pong
    Note over Alice,Bob: 核对 8 位 PSK 校验码一致 -> 加密通道就绪
```

### 3. 开启 AI 联网搜索

在 `config/config.yaml` 中填写 [Tavily](https://app.tavily.com/home) API Key，并同时打开全局开关 `web_search.enabled: true` 与目标 Bot 的 `web_search: true`，重启生效：

```yaml
ai:
  bots:
    - name: DeepSeek V4 Pro
      type: openai_chat
      compatibility: deepseek
      web_search: true
      base_url: https://api.deepseek.com
      model: deepseek-v4-pro
      api_key: "<your-deepseek-api-key>"

web_search:
  enabled: true
  provider: tavily
  timeout_seconds: 20
  max_tool_rounds: 5
  max_search_calls: 5
  tavily:
    api_key: "<your-tavily-api-key>"
```


### 4. 常用快捷键

| 快捷键 | 功能 |
|---|---|
| `Enter` / `Shift+Enter` | 发送消息 / 输入换行 |
| `Ctrl+N` / `Ctrl+Shift+N` | 新建私聊（导入邀请）/ 新建 AI 对话 |
| `Ctrl+G` | 新建群聊（加密群或本地纯 AI 群） |
| `Ctrl+K` | 全局搜索联系人、群聊、备注与 AI Bot |
| `Ctrl+E` / `Ctrl+R` | 导出我的邀请与二维码 / 查看待处理请求 |
| `Ctrl+U` | 发送加密文件（点对点单聊） |
| `Alt+V` / `Ctrl+Shift+V` | 粘贴并发送剪贴板图片（点对点单聊） |
| `F5` / `F6` / `F7` | 展开或收起会话栏 / 信息栏 / 运行日志（`--log`） |
| `Esc` / `Ctrl+Q` | 停止 AI 生成 / 退出程序 |

## 单元测试

```bash
# 基础与 AI 离线测试（与 CI 一致）
uv run pytest tests/unit tests/ai -m "not network"

# 全部离线测试（含 TUI 交互测试）
uv run pytest -m "not network"
```

## 支持与反馈

非常感谢大家对 **termi-smart-chat** 的支持与使用！

如果你在安装、配置或使用过程中遇到任何问题，或有新的功能建议与模型适配需求，欢迎随时在这里提问与交流：

- **提问、缺陷反馈与功能建议**：[GitHub Issues](https://github.com/Jason-Gew/termi-smart-chat/issues)
- **进阶参考文档**：
  - [安全架构与边界说明](doc/security.md#安全架构与边界说明)


欢迎提交 Pull Request 与 Star 支持。

## 许可证

[Apache License 2.0](LICENSE) © 2026 jason.gew
