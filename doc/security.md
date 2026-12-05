# Security Architecture & Boundaries

[English](#security-architecture--boundaries) | [简体中文](#安全架构与边界说明)

This document summarizes the cryptographic design, local key protection, and threat-model boundaries of **termi-smart-chat**.

## Cryptographic Design

| Layer | Mechanism | Purpose |
|---|---|---|
| **Identity & Signatures** | `Ed25519` | Signs invites, control messages, and encrypted envelopes to prevent tampering and spoofing. |
| **Direct Session Key** | `X25519` static ECDH + `HKDF-SHA256` + 32-byte `PSK` | Derives a session-bound `AES-256-GCM` key; requires an out-of-band Pre-Shared Key before sending. |
| **Group Session Key** | Random 32-byte symmetric key + `HKDF-SHA256` + 32-byte `PSK` | Owner rotates the group key on membership changes and distributes it to members over E2EE direct channels. |
| **Payload Encryption** | `AES-256-GCM` | Authenticated encryption for text messages, file chunks, and group control payloads. |
| **PSK Verification** | Encrypted `Ping` / `Pong` + 8-char Check Code | Confirms both sides configured the identical 32-byte PSK (`SHA-256("tsc/psk-check/v1" \|\| psk)`), without revealing the key. |
| **Local Keystore** | `Argon2id` + `AES-256-GCM` (`key/<uuid>/keystore.enc`) | Encrypts local private keys, group keys, PSKs, and (when `app.enable_keystore: true`) configured AI API keys, Tavily keys, and MQTT Broker passwords at rest. Your login password never leaves the device and is never stored. |
| **Transport** | MQTT 5.0 over TLS >= 1.2 (preferring TLS 1.3; TCP or WebSockets, optional custom CA & mTLS client cert) | Zero-trust message relay with explicit TLS floor, optional client certificate authentication, persistent sessions, and local WAL (`data/journal.db`). |
| **Presence Signals** | `Ed25519` signed heartbeats/exits & pre-signed LWT with TTL (`exp`) and monotonic connection generation (`gen`) | Prevents brokers or third parties from forging online presence or replaying expired/stale heartbeats across connections. |
| **P2P File Data Plane** | `aioice` (ICE/STUN/optional TURN) + `aioquic` (QUIC TLS 1.3) | Direct encrypted binary streaming (`1–1024 MiB`) signaled over E2EE MQTT; pins ephemeral ECDSA P-256 certificate SHA-256 fingerprints and enforces mutual channel-bound HMAC (`HKDF-SHA256` from direct session key + nonces) with TLS 1.3 forward secrecy. |

## Security Boundaries & Known Limitations

Please review these trade-offs when deciding how to deploy and use **termi-smart-chat**:

1. **No Forward Secrecy (Static Keys)**: Direct chats use static X25519 identity keys combined with a session PSK rather than ephemeral ratcheting. If a long-term private key and PSK are compromised, previously captured ciphertext can be decrypted.
2. **Broker Metadata Visibility**: While MQTT Brokers cannot read message contents, they can observe network metadata—including user UUIDs, subscribed topics, message timing, payload sizes, and online presence events.
3. **Presence & LWT Boundary**: Heartbeats, explicit exits, and Last Will & Testament (LWT) packets are `Ed25519`-signed with expiration (`exp`) and monotonic connection generation (`gen`), preventing forged online status or stale replay. A malicious broker could still trigger a pre-signed LWT early for the active generation (brief false offline), which self-heals on the next signed heartbeat.
4. **Plaintext Local Databases**: Message history and receive WAL (`data/chat.db`, `data/journal.db`) as well as received files (`file/`) are stored unencrypted on disk. At-rest security for local history relies on OS account permissions and full-disk encryption (e.g., BitLocker, FileVault, LUKS).
5. **AI & Web Search Scope**: Messages sent to configured LLM APIs and search queries dispatched to Tavily necessarily leave the E2EE boundary and are subject to the respective provider's privacy policy. Protocol-level reasoning traces are saved locally and are never broadcast to group chats.
6. **Public Test Brokers**: Public MQTT brokers such as `broker.emqx.io:8883` have no access control and are intended solely for development and integration testing. Never transmit real or sensitive data over a public broker.
7. **P2P IP Address Visibility**: Establishing a direct P2P file transfer (`aioice` + `aioquic`) reveals local/reflexive IP addresses to the **trusted PSK-verified peer** (and STUN discovery queries public STUN servers without transmitting file data). Users who prefer not to expose IP addresses or contact public STUN servers can set `file_transfer.stun: []` (LAN-only) or `file_transfer.enabled: false` in `config/config.yaml`.

---

# 安全架构与边界说明

本文档概述 **termi-smart-chat** 的密码学设计、本机密钥保护机制及安全边界。

## 密码学设计

| 层级 | 机制 | 作用 |
|---|---|---|
| **身份与签名** | `Ed25519` | 对邀请链接、控制指令与加密信封进行数字签名，防篡改与防伪造。 |
| **点对点会话密钥** | `X25519` 静态 ECDH + `HKDF-SHA256` + 32 字节 `PSK` | 派生会话级 `AES-256-GCM` 密钥；端到端单聊必须先通过带外渠道配置相同的 PSK 后方可发送。 |
| **群聊会话密钥** | 32 字节随机群密钥 + `HKDF-SHA256` + 32 字节 `PSK` | 成员变动时由群主自动轮换群密钥，并通过点对点加密通道逐一分发。 |
| **载荷加密** | `AES-256-GCM` | 对文本消息、加密文件分片及群控制载荷提供认证加密。 |
| **PSK 握手核验** | 加密 `Ping` / `Pong` + 8 位校验码 | 通过 `SHA-256("tsc/psk-check/v1" \|\| psk)` 生成短校验码供双方带外口头核对，确认密钥一致且不泄露密钥本身。 |
| **本机密钥库** | `Argon2id` + `AES-256-GCM`（`key/<uuid>/keystore.enc`） | 加密保存本机私钥、群密钥、PSK，以及启用 `app.enable_keystore: true` 时的 AI API Key、Tavily Key 与 MQTT Broker 密码；登录密码仅用于内存解锁，永不落盘、不入库、不上传。 |
| **传输中继** | MQTT 5.0 over TLS >= 1.2（优先协商 TLS 1.3；TCP / WebSockets，支持自定义 CA 与 mTLS 客户端证书） | 零信任密文中继，显式限制最低 TLS 版本并支持私有 Broker 双向认证，结合持久会话与本地 WAL（`data/journal.db`）保障离线恢复。 |
| **Presence 在线状态** | `Ed25519` 签名心跳/退出与预签遗嘱消息（LWT），绑定有效期（`exp`）与跨重启单调连接代次（`gen`） | 防止不可信 Broker 或第三方伪造在线状态，并抵御过期心跳与旧连接包重放。 |
| **P2P 文件数据面** | `aioice`（ICE / STUN / 可选 TURN）+ `aioquic`（QUIC TLS 1.3） | 经 E2EE MQTT 信令协商的点对点加密二进制流（`1–1024 MiB`）；信令内绑定临时 ECDSA P-256 证书指纹并执行基于会话密钥+双随机数的双向 HMAC 认证，提供 TLS 1.3 前向保密。 |

## 安全边界与已知限制

在部署和使用 **termi-smart-chat** 时，请注意以下安全边界：

1. **静态密钥与前向保密**：当前采用静态 X25519 密钥叠加会话 PSK，未实现棘轮前向保密。若长期私钥与对应 PSK 同时泄露，历史截获流量存在被解密的风险。
2. **Broker 元数据可见性**：MQTT Broker 仅能看到密文载荷，无法读取聊天内容，但仍能观察到路由元数据（用户 UUID、Topic、在线状态、消息大小与通信时间）。
3. **Presence 与 LWT 边界**：心跳、主动退出及遗嘱消息（LWT）均采用 `Ed25519` 签名并绑定有效期（`exp`）与单调连接代次（`gen`），防止伪造在线与过期/跨代次重放。恶意 Broker 仍可能在客户端在线时提前触发当前代次的预签 LWT（短暂假离线），但无法伪造在线，下一次合法心跳即自愈。
4. **本地明文存储**：业务数据库（`data/chat.db`）、接收 WAL（`data/journal.db`）以及已接收文件（`file/`）在本地为明文存储，本机历史记录的安全性依赖操作系统账户隔离与全盘加密（如 BitLocker / FileVault / LUKS）。
5. **AI 与联网搜索范围**：发往自配大模型服务商的对话内容以及发往 Tavily 的搜索查询会离开端到端加密范围。模型的协议级思考内容仅保存在本机数据库，不会展示为正文，也不会发布至群聊。
6. **公共测试 Broker 风险**：公共测试 Broker（如 `broker.emqx.io:8883`）无访问控制，仅限开发与联调使用，切勿传输真实或敏感数据。
7. **P2P 直连 IP 可见性**：点对点直连文件传输（`aioice` + `aioquic`）会向**已完成 PSK 握手的受信任好友**暴露本机局域网/公网反射 IP（默认公共 STUN 仅用于探测公网地址，不中继文件字节；默认无任何 TURN 中继）。如不希望访问外部 STUN 或暴露 IP，可在 `config/config.yaml` 中设置 `file_transfer.stun: []`（仅局域网）或 `file_transfer.enabled: false`。
