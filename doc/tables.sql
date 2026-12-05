-- termi-smart-chat SQLite schema v20261121
--
-- 时间统一保存为 UTC ISO-8601 文本：YYYY-MM-DDTHH:MM:SS.mmmZ
--   SQLite 没有日期类型，时间列声明为 TEXT，可直接按字符串排序。
--   默认值 strftime('%Y-%m-%dT%H:%M:%fZ', 'now') 与应用写入的格式一致。
-- 主键由 Snowflake.next_id() 显式赋值，不使用 AUTOINCREMENT。
-- 枚举值由 Python StrEnum 校验，DDL 中只声明为 TEXT。
-- 不保存任何密码、私钥、群密钥、PSK 或 API Key。

PRAGMA foreign_keys = ON;


-- 本机账号、联系人、群里认识的用户、AI Bot
CREATE TABLE app_user (
    id              INTEGER PRIMARY KEY,                    -- Snowflake
    uuid            TEXT    NOT NULL UNIQUE,                -- 对外标识；Bot 为 uuid5(host_uuid/bot_name)
    type            TEXT    NOT NULL,                       -- local / contact / peer / bot
    name            TEXT    NOT NULL,                       -- 用户名；Bot 为 Model Name
    remark          TEXT,                                   -- 本地备注
    broker          TEXT,                                   -- config.yaml brokers[].name；local、bot 为空
    inbox_topic     TEXT,                                   -- 对方收件 Topic；local、bot 为空
    x25519_public   BLOB,                                   -- 32 字节密钥协商公钥；bot 为空
    ed25519_public  BLOB,                                   -- 32 字节签名公钥；bot 为空
    fingerprint     TEXT,                                   -- SHA-256(ed25519 ‖ x25519) 前 16 字节，分组 hex
    verified        INTEGER NOT NULL DEFAULT 0
                    CHECK (verified IN (0, 1)),             -- 1 = 已带外核对指纹
    host_user_id    INTEGER REFERENCES app_user(id),        -- Bot 托管者；非 Bot 为空
    last_seen_at    TEXT,                                   -- 最后一次收到心跳的时间，UTC；在线状态由它计算，不入库
    language        TEXT,                                   -- 界面语言，仅 local 行使用
    theme           TEXT,                                   -- 界面主题名，仅 local 行使用
    password_hint   TEXT,                                   -- 密码提示，可选；仅 local 行使用，不是密码
    created_at      TEXT    NOT NULL
                    DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),  -- 创建时间，UTC
    updated_at      TEXT    NOT NULL
                    DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))   -- 更新时间，UTC
);

CREATE UNIQUE INDEX uq_app_user_local
    ON app_user(type) WHERE type = 'local';


-- 私聊、群聊、AI 私聊
CREATE TABLE session (
    id                   INTEGER PRIMARY KEY,               -- Snowflake
    uuid                 TEXT    NOT NULL UNIQUE,           -- 私聊：uuid5(排序后的双方 uuid)；群、AI：uuid4
    type                 TEXT    NOT NULL,                  -- direct / group / ai
    status               TEXT    NOT NULL,                  -- active / left / dissolved
    name                 TEXT,                              -- 群名；私聊、AI 为空（显示对方名称）
    remark               TEXT,                              -- 本地群备注，不同步到群成员
    description          TEXT,                              -- 群简介
    broker               TEXT,                              -- 绑定的 brokers[].name；ai 为空
    topic                TEXT,                              -- 群 Topic 根 {prefix}/g/{uuid}；私聊、ai 为空
    owner_user_id        INTEGER NOT NULL
                         REFERENCES app_user(id),           -- 群主；私聊、ai 为本机用户
    peer_user_id         INTEGER
                         REFERENCES app_user(id),           -- 私聊对方或 AI Bot；群为空
    key_version          INTEGER NOT NULL DEFAULT 0,        -- 当前群密钥版本，密钥本身在 keystore
    state_version        INTEGER NOT NULL DEFAULT 0,        -- 群主签发的群状态版本
    psk_enabled          INTEGER NOT NULL DEFAULT 0
                         CHECK (psk_enabled IN (0, 1)),     -- 是否启用 PSK，PSK 本身在 keystore
    announcement         TEXT,                              -- 当前群公告
    announcement_at      TEXT,                              -- 公告发布时间，UTC
    last_read_message_id INTEGER,                           -- 本机已读位置
    pinned               INTEGER NOT NULL DEFAULT 0
                         CHECK (pinned IN (0, 1)),          -- 是否置顶会话
    notify_mode          TEXT    NOT NULL DEFAULT 'all',    -- all / mentions / mute
    created_at           TEXT    NOT NULL
                         DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at           TEXT    NOT NULL
                         DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE UNIQUE INDEX uq_session_peer
    ON session(type, peer_user_id) WHERE peer_user_id IS NOT NULL AND type != 'ai';


-- 群成员（私聊、AI 会话不使用本表）
-- 本机托管 Bot 在各群内的新对话边界，不影响群消息记录。
CREATE TABLE group_bot_context (
    session_id       INTEGER NOT NULL REFERENCES session(id) ON DELETE CASCADE,
    bot_id           INTEGER NOT NULL REFERENCES app_user(id),
    after_message_id INTEGER NOT NULL,
    PRIMARY KEY (session_id, bot_id)
);

CREATE TABLE session_member (
    id              INTEGER PRIMARY KEY,                    -- Snowflake
    session_id      INTEGER NOT NULL
                    REFERENCES session(id) ON DELETE CASCADE,
    user_id         INTEGER NOT NULL
                    REFERENCES app_user(id),
    role            TEXT    NOT NULL,                       -- owner / member / bot
    status          TEXT    NOT NULL,                       -- 正式成员为 active；pending 请求保存在文件 WAL，不入本表
    alias           TEXT,                                   -- 仅 bot 行，群内唯一别名（如 deepseek-flash~bob#1024）
    bot_permission  TEXT,                                   -- 仅 bot 行，JSON：
                                                            --   {"read_history": false, "allowed_members": ["<uuid>"]}
    created_at      TEXT    NOT NULL
                    DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at      TEXT    NOT NULL
                    DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (session_id, user_id)
);


-- 消息
CREATE TABLE session_message (
    id              INTEGER PRIMARY KEY,                    -- Snowflake，同时作为本机时间线顺序
    uuid            TEXT    NOT NULL UNIQUE,                -- uuid7，跨客户端去重
    session_id      INTEGER NOT NULL
                    REFERENCES session(id) ON DELETE CASCADE,
    sender_user_id  INTEGER NOT NULL
                    REFERENCES app_user(id),                -- Bot 回复记为 Bot 用户
    type            TEXT    NOT NULL,                       -- text / file / image / system
    content         TEXT    NOT NULL,                       -- Markdown 正文；文件消息为文件名
    reply_to_uuid   TEXT,                                   -- 不加外键，被回复消息可能尚未到达
    mentions        TEXT,                                   -- JSON 数组，被 @ 的用户/Bot UUID
    status          TEXT    NOT NULL,                       -- sending / sent / received / failed / streaming / incomplete
    sent_at         TEXT    NOT NULL,                       -- 发送方 UTC 时间，来自信封 sent_at
    received_at     TEXT,                                   -- 本机接收 UTC 时间；本机发出的消息为空
    created_at      TEXT    NOT NULL
                    DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at      TEXT    NOT NULL
                    DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX idx_session_message_timeline
    ON session_message(session_id, id);


-- 文件元信息与传输进度
CREATE TABLE file_transfer (
    id              INTEGER PRIMARY KEY,                    -- Snowflake
    uuid            TEXT    NOT NULL UNIQUE,                -- 协议中的 file_uuid
    message_id      INTEGER NOT NULL UNIQUE
                    REFERENCES session_message(id) ON DELETE CASCADE,
    direction       TEXT    NOT NULL,                       -- send / receive
    file_name       TEXT    NOT NULL,                       -- 原始文件名，仅用于显示
    mime_type       TEXT,
    size_bytes      INTEGER NOT NULL
                    CHECK (size_bytes BETWEEN 0 AND 1073741824), -- 硬上限 1024 MiB
    sha256          TEXT    NOT NULL,                       -- 十六进制
    chunk_size      INTEGER NOT NULL CHECK (chunk_size > 0),
    chunk_count     INTEGER NOT NULL CHECK (chunk_count >= 0),
    done_chunks     INTEGER NOT NULL DEFAULT 0,             -- 已确认发送 / 已接收的块数
    received_bits   BLOB    NOT NULL DEFAULT X'',           -- 点对点已落盘或已确认的片号位图
    local_path      TEXT    NOT NULL,                       -- 发送：原文件路径；接收：file/<uuid>/<安全文件名>
    status          TEXT    NOT NULL,                       -- pending_accept / sending / receiving / stalled / done / failed / cancelled
    transport       TEXT    NOT NULL DEFAULT 'mqtt',        -- mqtt / mqtt_inline / p2p_quic / p2p_turn
    created_at      TEXT    NOT NULL
                    DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at      TEXT    NOT NULL
                    DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    CHECK (done_chunks BETWEEN 0 AND chunk_count)
);


-- AI 独立存储（chat.db）；状态由应用管理，无枚举约束。
-- SQLite AI 搜索表 DDL；与 SQLAlchemy 元数据一致。父表 session/session_message 必须已存在。

-- 普通应用启动自动建表。独立部署须启用外键。

PRAGMA foreign_keys = ON;

-- AI 回答调用链：关联会话、回复和可回放输入；fingerprint 区分模型及协议配置。

CREATE TABLE ai_invocation (
    -- 内部 Snowflake 主键
	id INTEGER NOT NULL,
	session_id INTEGER NOT NULL,
	reply_message_id INTEGER NOT NULL,
	bot_name TEXT NOT NULL,
	fingerprint TEXT NOT NULL,
	input_ids TEXT NOT NULL,
    -- waiting / running / succeeded / failed / cancelled / timeout；skip 记 cancelled
	status TEXT DEFAULT 'waiting' NOT NULL,
    -- UTC 创建时间
	created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
    -- UTC 更新时间，由应用更新
	updated_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(session_id) REFERENCES session (id) ON DELETE CASCADE,
	FOREIGN KEY(reply_message_id) REFERENCES session_message (id) ON DELETE CASCADE
);

CREATE INDEX idx_ai_invocation_history ON ai_invocation (session_id, bot_name, id);

-- 按 sequence 保存完整协议输出；工具结果使用 tool_result_id 引用，回放时从独立工具表读取。

CREATE TABLE ai_protocol_message (
    -- 内部 Snowflake 主键
	id INTEGER NOT NULL,
    -- 所属 AI 回答调用链
	ai_invocation_id INTEGER NOT NULL,
	sequence INTEGER NOT NULL,
	payload TEXT NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (ai_invocation_id, sequence),
	FOREIGN KEY(ai_invocation_id) REFERENCES ai_invocation (id) ON DELETE CASCADE
);

-- 通用 Function Calling 记录；状态由应用约定，数据库无 status 枚举约束。

CREATE TABLE ai_function_call (
    -- 内部 Snowflake 主键
	id INTEGER NOT NULL,
    -- 所属 AI 回答调用链
	ai_invocation_id INTEGER NOT NULL,
    -- 模型请求轮次，从 1 开始
	round_index INTEGER NOT NULL,
    -- 本轮工具顺序，从 0 开始
	call_index INTEGER NOT NULL,
    -- Chat tool_calls[].id 或 Responses call_id；不是 Responses item.id
	tool_call_id TEXT NOT NULL,
    -- Responses function_call item.id，其他协议可为空
	protocol_item_id TEXT,
	tool_name TEXT NOT NULL,
    -- 拼接后的原始参数文本，非法 JSON 也保留
	arguments_raw TEXT NOT NULL,
    -- 通过工具参数校验的 JSON 对象；失败时为空
	arguments_json TEXT,
    -- 实际回传模型的结果字符串，包括截断及结构化错误结果
	result_content TEXT,
    -- waiting / running / succeeded / failed / cancelled / timeout；skip 记 cancelled
	status TEXT DEFAULT 'waiting' NOT NULL,
    -- 稳定错误码，例如 budget_exceeded、invalid_arguments、search_timeout
	error_code TEXT,
    -- 预留的脱敏错误说明；禁止密钥和认证头
	error_message TEXT,
	started_at TEXT,
	finished_at TEXT,
    -- 单调时钟计算的耗时，单位毫秒
	duration_ms INTEGER,
    -- UTC 创建时间
	created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
    -- UTC 更新时间，由应用更新
	updated_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (ai_invocation_id, round_index, tool_call_id),
	UNIQUE (ai_invocation_id, round_index, call_index),
	FOREIGN KEY(ai_invocation_id) REFERENCES ai_invocation (id) ON DELETE CASCADE
);

CREATE INDEX idx_ai_function_call_unfinished ON ai_function_call (status, created_at) WHERE status IN ('waiting', 'running');

-- 独立搜索详情；function_call_id 外键关联工具调用，结果与工具状态在同一事务提交。

CREATE TABLE ai_web_search (
    -- 内部 Snowflake 主键
	id INTEGER NOT NULL,
	function_call_id INTEGER NOT NULL,
	provider TEXT NOT NULL,
	"query" TEXT NOT NULL,
    -- 实际搜索参数，包含有效 timeout_seconds
	parameters TEXT NOT NULL,
	results TEXT,
    -- waiting / running / succeeded / failed / cancelled / timeout；skip 记 cancelled
	status TEXT NOT NULL,
    -- 稳定错误码，例如 budget_exceeded、invalid_arguments、search_timeout
	error_code TEXT,
    -- UTC 创建时间
	created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
    -- UTC 更新时间，由应用更新
	updated_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (function_call_id),
	FOREIGN KEY(function_call_id) REFERENCES ai_function_call (id) ON DELETE CASCADE
);

-- AI 上下文主动压缩摘要与 OpenAI Responses 原生压缩产物；随会话外键级联清理。

CREATE TABLE ai_context_summary (
	id INTEGER NOT NULL,
	session_id INTEGER NOT NULL,
	bot_name TEXT NOT NULL,
	fingerprint TEXT NOT NULL,
	strategy TEXT DEFAULT 'summary' NOT NULL,
	covered_until_message_id INTEGER NOT NULL,
	summary_text TEXT DEFAULT '' NOT NULL,
	protocol_payload TEXT,
	source_message_count INTEGER DEFAULT 0 NOT NULL,
	tokens_before INTEGER DEFAULT 0 NOT NULL,
	tokens_after INTEGER DEFAULT 0 NOT NULL,
	created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
	updated_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(session_id) REFERENCES session (id) ON DELETE CASCADE
);

CREATE INDEX idx_ai_context_summary_lookup ON ai_context_summary (session_id, bot_name, id);


-- 接收日志（journal.db，独立数据库）；仅此节在 journal.db 初始化。
CREATE TABLE receive_journal (
	id TEXT NOT NULL,
	user_uuid TEXT NOT NULL,
	broker TEXT NOT NULL,
	endpoint TEXT NOT NULL,
	topic TEXT NOT NULL,
	qos INTEGER NOT NULL,
	retain INTEGER NOT NULL,
	received_at TEXT NOT NULL,
	payload BLOB NOT NULL,
	payload_sha256 TEXT NOT NULL,
	state_type TEXT NOT NULL,
	state_json TEXT NOT NULL,
	state_at TEXT NOT NULL,
	PRIMARY KEY (id)
);
CREATE INDEX idx_receive_journal_open ON receive_journal (user_uuid, state_type, received_at);
