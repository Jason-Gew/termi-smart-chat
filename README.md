# termi-smart-chat

[![Build](https://github.com/Jason-Gew/termi-smart-chat/actions/workflows/python-app.yml/badge.svg?branch=main)](https://github.com/Jason-Gew/termi-smart-chat/actions/workflows/python-app.yml)
![Python](https://img.shields.io/badge/python-%3E%3D3.14-3776AB?logo=python&logoColor=white)
[![License](https://img.shields.io/badge/license-Apache--2.0-green)](LICENSE)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)

English | [简体中文](README.zh.md)

> End-to-end encrypted terminal chat with multi-LLM collaboration and web search.

![termi-smart-chat preview (ansi-dark)](doc/images/theme-ansi-dark-en.png)

**termi-smart-chat** is a keyboard-first terminal chat workspace built for developers and privacy-conscious teams. It combines **zero-trust End-to-End Encrypted (E2EE) messaging** over MQTT 5.0 with **multi-LLM collaboration** and **autonomous Web Search**—all inside a modern, responsive TUI.

### Why termi-smart-chat?

- **End-to-End Encrypted 1-on-1 & Group Chat**: Communicate privately across your own MQTT 5.0 broker(s) where relays only ever see opaque ciphertext.
- **Multi-LLM Collaboration Workspace**: Chat privately with OpenAI, DeepSeek, GLM, Qwen, or local OpenAI-compatible models—or bring multiple AI Bots together into a **Local AI Group** (no broker needed) or an **E2EE Team Group** via `@Bot` mentions.
- **Stay in the Terminal**: Streaming Markdown with one-click code copy, live Web Search with citations, encrypted file & clipboard image sharing, and bilingual (`EN` / `ZH`) UI switching.

> [!NOTE]
> **Desktop GUI Coming Soon**: A native desktop GUI version built with **PySide6** is also planned by the author. Stay tuned!

## Table of Contents

- [Security](#security)
- [Features](#features)
- [Theme Showcase](#theme-showcase)
- [Install](#install)
- [Usage](#usage)
- [Testing](#testing)
- [Support & Contributing](#support--contributing)
- [License](#license)

## Security

- **End-to-End Encryption**: Payloads are encrypted with `X25519 ECDH + HKDF-SHA256 + AES-256-GCM` and signed with `Ed25519`.
- **Mandatory Session PSK**: Every E2EE direct and group chat requires a 32-byte Pre-Shared Key exchanged out-of-band, verified via an encrypted `Ping`/`Pong` handshake and an 8-character check code.
- **Local Key Protection**: Private keys, group keys, and PSKs are encrypted at rest in `key/<uuid>/keystore.enc` using `Argon2id + AES-256-GCM`. Your login password never leaves the device.
- **Zero-Trust Relay**: MQTT Brokers forward ciphertext only and support TLS, WebSockets, custom CA certificates, and multi-broker isolation.

For the complete cryptographic design and threat-model boundaries, see [Security Architecture & Boundaries](doc/security.md).

## Features

### 1-on-1 Direct Chat
- **Zero-Trust Pairing**: Share signed invite strings (`tsc://invite/...`) or QR code PNGs (`Ctrl+E` / `Ctrl+N`) with identity fingerprint verification.
- **Rich Everyday Messaging**: Quote-reply with jump-to-original, local contact remarks, unread counters `(1)`–`(99+)`, presence status (`online` / `inactive` / `offline`), and offline send warnings.
- **Encrypted File & Image Sharing**: Direct P2P QUIC/TLS 1.3 file streaming (`aioice` + `aioquic`, `Ctrl+U`, configurable `1–1024 MiB`, manual Accept/Reject confirmation for `>50 MiB`, single-packet inline for `≤24 KiB`, automatic MQTT fallback for `≤10 MiB`, zero default relay servers) plus direct clipboard image paste (`Alt+V` / `Ctrl+Shift+V`).

### Group Chat (E2EE & Local AI Groups)
- **E2EE Team Groups**: Up to 30 members (humans + AI Bots), owner-managed membership with automatic **group key rotation**, group announcements, `@mention` completion, session pinning, and per-chat alert modes (`All` / `@Mentions only` / `Mute`).
- **Broker-Free Local AI Groups**: Spin up a local multi-LLM group immediately without configuring an MQTT Broker or PSK—and bind a Broker later with one click to upgrade into a full E2EE group when inviting teammates.

### AI Bots & Multi-LLM Collaboration
- **Multi-Provider Support**: Works with OpenAI `Chat Completions` and `Responses API`, with native compatibility presets for **OpenAI, DeepSeek, GLM, Qwen**, and generic OpenAI-compatible servers (e.g., Ollama, LM Studio, vLLM).
- **Private AI Sessions**: Streaming SSE output, Markdown code blocks with one-click copy, multi-conversation history (rename/delete), per-session **Reasoning Effort** selector, and adjustable **Context Window** (`0–100` messages).
- **Group AI Orchestration**: Host your own AI Bots inside team groups with granular permissions (`read_history`, `allowed_members`). Mention multiple models via `@Bot` to compare perspectives, or reset a Bot's group context anytime via `@{bot-name} /new`.

### AI Web Search
- **Autonomous Function Calling**: Powered by **Tavily**, available in both 1-on-1 AI chats and authorized group chats.
- **Transparent Execution & Citations**: Live status stages (`Thinking → Searching → Answering`), configurable timeout and round/call budgets (`max_tool_rounds`, `max_search_calls`), and clickable Markdown source citations with safe external URL confirmation.

### Terminal Experience
- **Adaptive 3-Pane TUI**: Sessions, Chat, and Info panels adapt smoothly to narrow terminals; toggle panels via `F5` / `F6` and view live runtime logs with `--log` (`F7`).
- **Interactive Setup & Live Preferences**: First-run TUI setup wizard (`--setup`), in-app Config Settings dialog, live `EN / ZH` switching, and 12 built-in themes plus custom YAML themes in `config/themes/`.

## Theme Showcase

Switch themes anytime from the top-right selector, or define custom themes under `config/themes/*.yaml`. Below are 4 curated built-in themes (**2 dark + 2 light**) showcasing core workflows:

| **`ansi-dark`** (Dark) — 1-on-1 E2EE Direct Chat | **`tokyo-night`** (Dark) — Multi-LLM E2EE Group |
| :---: | :---: |
| ![ansi-dark theme](doc/images/theme-ansi-dark-en.png) | ![tokyo-night theme](doc/images/theme-tokyo-night-en.png) |
| Default classic terminal palette. Shows PSK-confirmed E2EE chat, encrypted file transfer, and quote replies. | Deep blue-violet palette. Shows humans and multiple AI Bots collaborating in an E2EE group via `@Bot`. |

| **`terminal-light`** (Light) — AI Chat, Web Search & Code | **`atom-one-light`** (Light) — Markdown Tables & AI Analysis |
| :---: | :---: |
| ![terminal-light theme](doc/images/theme-terminal-light-en.png) | ![atom-one-light theme](doc/images/theme-atom-oone-light-en.png) |
| Built-in crisp light palette. Shows AI Web Search citations, copyable code fences, and reasoning controls. | Clean daylight palette (real terminal capture). Shows structured Markdown tables and AI research summaries. |

## Install

### Prerequisites

- **Python `>= 3.14`**
- **[uv](https://docs.astral.sh/uv/)** (recommended) or `pip`
- **OS**: Windows, macOS, or Linux *(on Linux, opening downloaded files requires a desktop environment with `xdg-open`)*

### Core Dependencies

| Package | Role |
|---|---|
| `textual` | Cross-platform Terminal UI framework & theme engine |
| `paho-mqtt` | MQTT 5.0 client (TLS, WebSockets, persistent sessions) |
| `cryptography` | `X25519`, `Ed25519`, `HKDF-SHA256`, `AES-256-GCM`, `Argon2id` |
| `openai` | Streaming `Chat Completions` & `Responses API` client |
| `tavily-python` | Autonomous Web Search backend for AI Function Calling |
| `sqlalchemy` | Local SQLite storage (`chat.db`) & receive WAL (`journal.db`) |
| `pydantic` / `pydantic-settings` / `pyyaml` | Strict typed config & domain model validation |
| `qrcode` / `zxing-cpp` / `pillow` | Invite QR code generation & image decoding |

### Install from Source

```bash
# Install directly via Git HTTPS
uv tool install git+https://github.com/Jason-Gew/termi-smart-chat.git
# or: python -m pip install git+https://github.com/Jason-Gew/termi-smart-chat.git

# Or clone locally via HTTPS (for development & running tests)
git clone https://github.com/Jason-Gew/termi-smart-chat.git
cd termi-smart-chat
uv sync
```

## Usage

### 1. Quick Start & First-Run Setup

Launch the application—on the first run, the interactive **TUI Setup Wizard** creates `config/config.yaml` and guides you through choosing **Pure AI Mode** (no MQTT Broker needed) or **AI + MQTT Encrypted Chat**:

```bash
uv run termi-smart-chat
```

1. **Choose a mode** in the interactive **TUI Setup Wizard**:
   - **Pure AI Mode**: Enter an LLM API key only (no MQTT Broker required).
   - **AI + MQTT Mode**: Configure your MQTT Broker (and optional AI Bot) for E2EE chat.
2. **Save configuration**: Settings are validated and saved to `config/config.yaml` automatically.
3. **Create or unlock your local account**: Enter a local username and password (used only to unlock your local encrypted keystore; never stored or uploaded).
4. **Start chatting**: Talk with AI Bots right away, or pair contacts via signed invites and a 32-byte PSK.

Useful CLI flags:

```bash
uv run termi-smart-chat --setup            # Re-open the interactive setup wizard
uv run termi-smart-chat --log              # Enable in-app runtime log panel (toggle via F7)
uv run termi-smart-chat --home ./tsc-bob   # Run an isolated second local instance for testing
```

> [!WARNING]
> **Public MQTT Brokers for Testing**: To quickly try E2EE chat without self-hosting, you can use public test brokers such as [EMQX Public MQTT 5 Broker](https://www.emqx.com/en/mqtt/public-mqtt5-broker) or [FreeMQTT](https://freemqtt.com). Public brokers have no access control—use them **for testing only** and pay attention to security (never transmit real or sensitive data; deploy a private TLS broker for daily use).

> Full configuration options (multi-broker, custom CA, multiple LLM providers) are documented in [config/config.example.yaml](config/config.example.yaml). `config/config.yaml` stores credentials locally and is ignored by Git—never commit it.

### 2. E2EE Contact Pairing & PSK Handshake

To start an encrypted 1-on-1 chat, exchange a signed invite and confirm a 32-byte PSK out-of-band:

```mermaid
sequenceDiagram
    participant Alice
    participant Broker as MQTT Broker (Ciphertext Only)
    participant Bob
    Alice->>Bob: 1. Share signed Invite / QR via Ctrl+E (out-of-band)
    Bob->>Broker: 2. Import Invite via Ctrl+N -> Send Contact Request
    Broker->>Alice: Forward encrypted request
    Alice->>Broker: 3. Approve request via Ctrl+R
    Alice-->>Bob: 4. Exchange 32-byte PSK (out-of-band)
    Alice->>Broker: 5. Save PSK -> Encrypted Ping
    Broker->>Bob: Forward Ping
    Bob->>Broker: 6. Save matching PSK -> Encrypted Pong
    Note over Alice,Bob: Verify 8-char check code -> E2EE Ready
```

### 3. Enable AI Web Search

Add your [Tavily](https://app.tavily.com/home) API key and enable `web_search` globally and on any target Bot in `config/config.yaml`, then restart:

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


### 4. Keyboard Shortcuts

| Shortcut | Action |
|---|---|
| `Enter` / `Shift+Enter` | Send message / Insert newline |
| `Ctrl+N` / `Ctrl+Shift+N` | New direct chat (import invite) / New AI conversation |
| `Ctrl+G` | Create group (E2EE group or Local AI group) |
| `Ctrl+K` | Search contacts, groups, remarks, and AI Bots |
| `Ctrl+E` / `Ctrl+R` | Export my invite & QR / View pending requests |
| `Ctrl+U` | Upload & send encrypted file (direct chat) |
| `Alt+V` / `Ctrl+Shift+V` | Paste & send clipboard image (direct chat) |
| `F5` / `F6` / `F7` | Toggle Sessions / Info / Runtime Logs (`--log`) |
| `Esc` / `Ctrl+Q` | Stop AI generation / Quit |

## Testing

```bash
# Unit & offline AI tests (matches CI)
uv run pytest tests/unit tests/ai -m "not network"

# All offline tests (including TUI)
uv run pytest -m "not network"
```

## Support & Contributing

Thank you for using and supporting **termi-smart-chat**!

If you run into any issues, have questions about setup, or want to suggest new features and LLM integrations, please open a discussion or report it here:

- **Questions, Bugs & Feature Requests**: [GitHub Issues](https://github.com/Jason-Gew/termi-smart-chat/issues)
- **Additional Documentation**:
  - [Security Architecture & Boundaries](doc/security.md)


Pull requests and feedback are always welcome.

## License

[Apache License 2.0](LICENSE) © 2026 jason.gew
