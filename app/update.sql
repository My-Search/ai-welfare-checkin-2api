-- ============================================================================
-- 数据库结构变更账本（app/update.sql）
--
-- 启动时由 app/db/core.py 的 init_db() 解析本文件：每个 `-- VERSION:x.y.z` 开启
-- 一个版本块，按版本号升序应用；已应用的块记录在 db_schema_version 表，
-- 自动跳过。每块在一个事务里执行，失败整体回滚且不记版本，下次启动重试。
--
-- 追加新迁移的规则（改表结构只动这个文件，不动 app/db/ 下的建表逻辑）：
--   * 新增表/索引：写 CREATE TABLE IF NOT EXISTS / CREATE INDEX IF NOT EXISTS。
--   * 已有表加列：写 ALTER TABLE ... ADD COLUMN；执行器只容忍
--     duplicate column / already exists 两类错误（重放旧库时命中已存在结构
--     属于预期），其余错误会中断启动。
--   * 改约束/删列等 SQLite 不直接支持的变更：在块内用「改名 → 重建 → 搬
--     数据 → 删旧表」写法（参考 v1.0.1 的 groups_），必须对已应用过的库
--     重放安全（新库会从 v1.0.0 开始整本回放）。
--   * 版本块之间若有依赖（先加列、后建索引），靠版本号排序保证顺序，与
--     在文件中的先后位置无关，但请保持追加有序。
--   * 一次性数据回填直接写 UPDATE/INSERT OR IGNORE，版本门控保证只跑一次。
--   * 基线块 v1.0.0 必须保持全部 IF NOT EXISTS：任何存量旧库（缺表缺列）
--     都会整本回放账本，基线块负责补建缺失的表和非 user 类索引；依赖
--     v1.0.1 补列才能建的 user 类索引只出现在 v1.0.1。
--   * 本文件保持 UTF-8 编码；语句用分号分隔，语句内部不要出现分号。
-- ============================================================================

-- ========================================
-- VERSION:v1.0.0
-- 基线：现势全量结构（自旧版 SCHEMA 平移），全部 IF NOT EXISTS，对存量库重放安全
-- ========================================

CREATE TABLE IF NOT EXISTS users (
    id          TEXT PRIMARY KEY,
    username    TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    is_admin    INTEGER NOT NULL DEFAULT 0,
    created_at  REAL NOT NULL,
    checkin_schedule TEXT,              -- 每用户签到 cron；NULL 用环境变量默认
    checkin_schedule_offset TEXT,       -- 每用户随机偏移（分钟）
    last_auto_checkin_date TEXT         -- 当日自动签到已执行标记（每用户）
);

CREATE TABLE IF NOT EXISTS sessions (
    token       TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    created_at  REAL NOT NULL,
    expires_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS groups_ (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,          -- 归属用户（隔离维度）
    parent_id   TEXT,
    name        TEXT NOT NULL,
    platform    TEXT NOT NULL DEFAULT 'group',  -- group | workbuddy | trae
    sort_order  INTEGER NOT NULL DEFAULT 0,
    created_at  REAL NOT NULL,
    UNIQUE(user_id, parent_id, name)
);

CREATE TABLE IF NOT EXISTS accounts (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,          -- 归属用户（隔离维度）
    platform    TEXT NOT NULL,              -- workbuddy | trae | qoder
    group_id    TEXT,                       -- 所属分组（树节点），NULL 表示根
    name        TEXT NOT NULL,              -- 用户自定义命名/标记
    uid         TEXT,                       -- 平台用户标识（展示用）
    credentials TEXT NOT NULL,              -- JSON: accessToken/refreshToken/expiresAt/...（qoder: deviceToken/refreshToken）
    created_at  REAL NOT NULL,
    last_checkin_at REAL,
    last_status TEXT,
    last_credits TEXT,
    enabled     INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS checkin_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     TEXT NOT NULL,          -- 归属用户（隔离维度）
    account_id  TEXT,
    account_name TEXT,
    platform    TEXT,
    status      TEXT,
    credits     TEXT,
    ok          INTEGER,
    detail      TEXT,
    created_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS oauth_flows (
    state       TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,          -- 发起授权的用户（隔离维度）
    platform    TEXT NOT NULL,
    flow_id     TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',  -- pending | done | failed | expired
    result      TEXT,
    device_id   TEXT,
    machine_id  TEXT,
    created_at  REAL NOT NULL,
    expires_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS api_keys (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,          -- Key 归属用户：反代只用该用户的账号
    name        TEXT NOT NULL,
    key         TEXT UNIQUE NOT NULL,
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  REAL NOT NULL,
    last_used_at REAL,
    request_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS proxy_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     TEXT NOT NULL,          -- 归属用户（隔离维度）
    api_key_id  TEXT,
    key_name    TEXT,
    account_id  TEXT,
    platform    TEXT,
    model       TEXT,
    status      TEXT,
    stream      INTEGER NOT NULL DEFAULT 0,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    error       TEXT,
    created_at  REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_accounts_group ON accounts(group_id);
CREATE INDEX IF NOT EXISTS idx_groups_parent ON groups_(parent_id);
CREATE INDEX IF NOT EXISTS idx_logs_created ON checkin_logs(created_at);
CREATE INDEX IF NOT EXISTS idx_logs_account ON checkin_logs(account_id);
CREATE INDEX IF NOT EXISTS idx_proxy_logs_created ON proxy_logs(created_at);
-- 归属索引（idx_*_user）依赖 v1.0.1 补列后才能建，放在 v1.0.1，勿移到这里

-- ========================================
-- VERSION:v1.0.1
-- 旧库一次性升级（自旧版 _migrate_user_isolation 平移）：补 user_id/额度列、
-- 重建 groups_ 唯一约束为 (user_id, parent_id, name)、存量行归创建最早的
-- 管理员、旧全局 meta 签到设置搬给该管理员。
-- ========================================

-- 1) 补列（重放/新库时命中已存在列，由执行器按 duplicate column 容忍）
ALTER TABLE accounts ADD COLUMN quota_json TEXT;
ALTER TABLE accounts ADD COLUMN quota_updated_at REAL;
ALTER TABLE accounts ADD COLUMN proxy_enabled INTEGER NOT NULL DEFAULT 1;
ALTER TABLE accounts ADD COLUMN user_id TEXT;
ALTER TABLE checkin_logs ADD COLUMN user_id TEXT;
ALTER TABLE api_keys ADD COLUMN user_id TEXT;
ALTER TABLE proxy_logs ADD COLUMN user_id TEXT;
ALTER TABLE oauth_flows ADD COLUMN user_id TEXT;
ALTER TABLE users ADD COLUMN checkin_schedule TEXT;
ALTER TABLE users ADD COLUMN checkin_schedule_offset TEXT;
ALTER TABLE users ADD COLUMN last_auto_checkin_date TEXT;
ALTER TABLE groups_ ADD COLUMN user_id TEXT;

-- 2) groups_ 唯一约束重建（SQLite 改不了约束；对已是新结构的库重放安全，
--    只是原样重建一遍）
ALTER TABLE groups_ RENAME TO groups_legacy;
CREATE TABLE groups_ (
    id          TEXT PRIMARY KEY,
    user_id     TEXT,
    parent_id   TEXT,
    name        TEXT NOT NULL,
    platform    TEXT NOT NULL DEFAULT 'group',
    sort_order  INTEGER NOT NULL DEFAULT 0,
    created_at  REAL NOT NULL,
    UNIQUE(user_id, parent_id, name)
);
INSERT INTO groups_(id, user_id, parent_id, name, platform, sort_order, created_at)
    SELECT id, user_id, parent_id, name, platform, sort_order, created_at
    FROM groups_legacy;
DROP TABLE groups_legacy;

-- 3) 归属索引（放在补列之后，旧库执行时才不会因缺列报错）
CREATE INDEX IF NOT EXISTS idx_accounts_user ON accounts(user_id);
CREATE INDEX IF NOT EXISTS idx_groups_user ON groups_(user_id);
CREATE INDEX IF NOT EXISTS idx_groups_parent ON groups_(parent_id);
CREATE INDEX IF NOT EXISTS idx_logs_user ON checkin_logs(user_id);
CREATE INDEX IF NOT EXISTS idx_api_keys_user ON api_keys(user_id);
CREATE INDEX IF NOT EXISTS idx_proxy_logs_user ON proxy_logs(user_id);

-- 4) 存量数据归创建最早的管理员（无管理员时保持 NULL，fail-closed）
UPDATE accounts SET user_id = (SELECT id FROM users WHERE is_admin=1 ORDER BY created_at LIMIT 1)
    WHERE user_id IS NULL OR user_id='';
UPDATE groups_ SET user_id = (SELECT id FROM users WHERE is_admin=1 ORDER BY created_at LIMIT 1)
    WHERE user_id IS NULL OR user_id='';
UPDATE checkin_logs SET user_id = (SELECT id FROM users WHERE is_admin=1 ORDER BY created_at LIMIT 1)
    WHERE user_id IS NULL OR user_id='';
UPDATE api_keys SET user_id = (SELECT id FROM users WHERE is_admin=1 ORDER BY created_at LIMIT 1)
    WHERE user_id IS NULL OR user_id='';
UPDATE proxy_logs SET user_id = (SELECT id FROM users WHERE is_admin=1 ORDER BY created_at LIMIT 1)
    WHERE user_id IS NULL OR user_id='';
UPDATE oauth_flows SET user_id = (SELECT id FROM users WHERE is_admin=1 ORDER BY created_at LIMIT 1)
    WHERE user_id IS NULL OR user_id='';

-- 5) 旧全局签到设置（meta）一次性搬给该管理员：不搬时间会静默变回默认值，
--    不搬「当天已跑」标记则升级当天会对已签过的账号补跑一次
UPDATE users SET
    checkin_schedule = (SELECT value FROM meta WHERE key='checkin_schedule'),
    checkin_schedule_offset = (SELECT value FROM meta WHERE key='checkin_schedule_offset')
WHERE id = (SELECT id FROM users WHERE is_admin=1 ORDER BY created_at LIMIT 1)
    AND (checkin_schedule IS NULL OR checkin_schedule='');
UPDATE users SET
    last_auto_checkin_date = (SELECT value FROM meta WHERE key='last_auto_checkin_date')
WHERE id = (SELECT id FROM users WHERE is_admin=1 ORDER BY created_at LIMIT 1)
    AND (last_auto_checkin_date IS NULL OR last_auto_checkin_date='');

-- ========================================
-- VERSION:v1.0.2
-- 日志保留期：users 加 log_retention_days（NULL=未设置，回退环境变量默认，
-- 0=永不清理）；proxy_logs 加 account_name 落账号名（历史行读时用账号表现名补齐）。
-- ========================================

ALTER TABLE users ADD COLUMN log_retention_days INTEGER;
ALTER TABLE proxy_logs ADD COLUMN account_name TEXT;

-- ========================================
-- VERSION:v1.0.3
-- 一日多时段签到：默认签到时间由单点 05 9 改为 0 7,14,18（每天 3 次，各自随机偏移）。
-- 1) users 加 auto_checkin_done_slots：当天已完成时段标记（JSON，只含当天，
--    跨天自然失效）；原来的 last_auto_checkin_date 保留为「当天最后一次执行」。
-- 2) 沿用旧默认值的用户改到新默认：只改**显式存着旧默认** '05 9 * * *' 的行
--    （v1.0.1 曾把旧全局 meta 的值搬进来，多数用户即由此拿到旧默认）。
--    schedule 为 NULL/空的行**不动**：它们继续跟随环境变量 CHECKIN_SCHEDULE，
--    改了环境变量却写死进库会覆盖管理员的自定义默认值。
-- 3) 当天已执行过的用户标记「当天全部时段完成」：否则升级当天（早已过 7:00）
--    会立刻补跑一次，把当天已签的账号再打一遍（有风控风险，且旧行为也不会补跑）。
--    未执行过的用户不标，保持原有的「停机恢复后补跑」语义。
-- ========================================

ALTER TABLE users ADD COLUMN auto_checkin_done_slots TEXT;

UPDATE users SET checkin_schedule = '0 7,14,18 * * *'
WHERE checkin_schedule = '05 9 * * *';

UPDATE users SET auto_checkin_done_slots =
    '{"date":"' || date('now','localtime') || '","slots":[],"all":true}'
WHERE last_auto_checkin_date = date('now','localtime');

-- ========================================
-- VERSION:v1.0.4
-- 签到结果落真实布尔标志：accounts 加 last_ok。
-- 之前前端轮询 /api/accounts/{id}/status 只能用 last_status 文案关键字
-- 猜成败，ZCode 成功文案「领取 N 个活动套餐：…」不含任何关键字，被误判
-- 为「签到未成功」。现在 checkin_service 把真实 ok 写进 last_ok，接口
-- 直接读库。存量行按该账号最近一条签到日志的 ok 回填（无日志留 NULL，
-- 前端回退文案关键字判定）。
-- ========================================

ALTER TABLE accounts ADD COLUMN last_ok INTEGER;

UPDATE accounts SET last_ok = (
    SELECT l.ok FROM checkin_logs l
    WHERE l.account_id = accounts.id AND l.ok IS NOT NULL
    ORDER BY l.created_at DESC, l.id DESC LIMIT 1
);

-- ========================================
-- VERSION:v1.0.5
-- 聚合路由（入口模型）：把多个「平台/模型」配置聚合到一个对外模型名下，
-- 按顺序回退，可选会话粘性（同一会话固定成员，失败后组内回退）。
-- 1) entry_models：入口模型本体（对外模型名 / 策略 / 粘性开关 / 启停），
--    UNIQUE(user_id, name) 保证同一用户下对外模型名唯一。
-- 2) entry_model_members：成员（平台 + 上游模型），按 sort_order 尝试，
--    weight 供粘性哈希与轮询加权；UNIQUE(entry_id, platform, model) 防重复加入。
-- 3) proxy_logs 补 route_source / member_model：调用日志能看出本次是粘性命中、
--    粘性回退还是直连，以及实际打到的上游模型（入口模型名之外的真实去向）。
-- ========================================

CREATE TABLE IF NOT EXISTS entry_models (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    name        TEXT NOT NULL,
    description TEXT,
    strategy    TEXT NOT NULL DEFAULT 'failover',
    sticky      INTEGER NOT NULL DEFAULT 0,
    enabled     INTEGER NOT NULL DEFAULT 1,
    sort_order  INTEGER NOT NULL DEFAULT 0,
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL,
    UNIQUE(user_id, name)
);

CREATE TABLE IF NOT EXISTS entry_model_members (
    id          TEXT PRIMARY KEY,
    entry_id    TEXT NOT NULL,
    user_id     TEXT NOT NULL,
    platform    TEXT NOT NULL,
    model       TEXT NOT NULL,
    weight      INTEGER NOT NULL DEFAULT 1,
    sort_order  INTEGER NOT NULL DEFAULT 0,
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  REAL NOT NULL,
    UNIQUE(entry_id, platform, model)
);

CREATE INDEX IF NOT EXISTS idx_entry_models_user ON entry_models(user_id);
CREATE INDEX IF NOT EXISTS idx_entry_members_entry ON entry_model_members(entry_id);
CREATE INDEX IF NOT EXISTS idx_entry_members_user ON entry_model_members(user_id);

ALTER TABLE proxy_logs ADD COLUMN route_source TEXT;
ALTER TABLE proxy_logs ADD COLUMN member_model TEXT;

-- VERSION:v1.0.6
-- 聚合路由：入口模型支持「思考强度覆盖」。配置后可统一使用指定强度，
-- 忽略客户端在请求里传的 reasoning_effort（上游各平台对强度档位的支持
-- 不同，集中在一处设定比让每个客户端各传各的更可控）。
--   reasoning_effort: 目标强度（none/minimal/low/medium/high/xhigh/max），空=不配置
--   effort_mode: off=不覆盖（默认）；force=强制覆盖，忽略请求值；
--                fill=仅当请求未指定强度时补上（保留客户端的显式选择）
ALTER TABLE entry_models ADD COLUMN reasoning_effort TEXT;
ALTER TABLE entry_models ADD COLUMN effort_mode TEXT NOT NULL DEFAULT 'off';

-- ========================================
-- VERSION:v1.0.7
-- 账号级「优先使用该账号」：accounts 加 use_first（0=普通，1=优先）。
-- 语义是**账号级**、按平台独立生效：某平台内有账号勾选时，反代选号只在
-- 「勾选且可用」的账号里挑；勾选账号全部不可用（停用 / 不反代 / 冷却中 /
-- 凭证失效 / 额度确凿为 0）才回落到未勾选账号，恢复可用后自动切回。
-- 一个平台下没有任何账号勾选时，行为与历史完全一致（纯向后兼容）。
-- 多个勾选账号之间沿用既有评分（额度占比 / 闲置时间 / 成功率）。
-- ========================================

ALTER TABLE accounts ADD COLUMN use_first INTEGER NOT NULL DEFAULT 0;

-- ========================================
-- VERSION:v1.0.8
-- OAuth 流程上下文：OfficeAce 的 PKCE verifier / DPoP 私钥、AutoClaw 的
-- vendor / device_id / navigate_uri 都要在「发起 → 回调/轮询」之间保留。
-- 旧表只有 state/device_id，塞 JSON 会与既有语义冲突，故单独加一列（TEXT，
-- 存 JSON 字符串；NULL = 该流程不需要上下文）。
-- ========================================

ALTER TABLE oauth_flows ADD COLUMN context TEXT;

-- ========================================
-- VERSION:v1.0.9
-- 聚合路由：引入可选的「路由方式」并补齐成员级性能统计。
-- 1) entry_models.routing_mode：ordered=按顺序（默认，保持历史行为）；
--    sticky=会话粘性（加权一致性哈希）；latency=最小首字节；
--    speed=最大输出速度。旧数据的 sticky=1 回填为 sticky，升级后行为不变。
-- 2) entry_member_stats：按「入口模型成员」累计路由决策所需的必要数据：
--    attempts/success/failure（可靠性与命中率）、ttfb_ms（首字/响应耗时
--    EWMA）、speed_tps（输出速度 EWMA，token/s）、last_* 与最近错误。
--    只统计入口模型成员；直连请求不经过这张表。成员/入口删除时级联清理。
-- ========================================

ALTER TABLE entry_models ADD COLUMN routing_mode TEXT NOT NULL DEFAULT 'ordered';

UPDATE entry_models SET routing_mode = 'sticky' WHERE sticky = 1;

CREATE TABLE IF NOT EXISTS entry_member_stats (
    user_id       TEXT NOT NULL,
    entry_id      TEXT NOT NULL,
    member_id     TEXT NOT NULL,
    attempts      INTEGER NOT NULL DEFAULT 0,
    success       INTEGER NOT NULL DEFAULT 0,
    failure       INTEGER NOT NULL DEFAULT 0,
    ttfb_ms       REAL,
    ttfb_samples  INTEGER NOT NULL DEFAULT 0,
    speed_tps     REAL,
    speed_samples INTEGER NOT NULL DEFAULT 0,
    last_ttfb_ms  REAL,
    last_speed_tps REAL,
    last_error    TEXT,
    last_at       REAL,
    updated_at    REAL NOT NULL,
    PRIMARY KEY (entry_id, member_id)
);

CREATE INDEX IF NOT EXISTS idx_entry_stats_user ON entry_member_stats(user_id);

-- ========================================
-- VERSION:v1.0.10
-- 聚合路由收敛为「顺序 / 粘性」：下线最小首字节 / 最大输出速度两种性能方式。
-- 顺序模式保持「按配置顺序从上到下、失败换下一个」的纯故障转移语义；粘性仍是
-- 加权一致性哈希（权重只在粘性模式生效）。旧数据的 latency / speed 统一回落为
-- ordered，避免升级后停在已下线的模式上。成员统计表保留，但只用于管理页展示，
-- 不再参与路由决策。
-- ========================================

UPDATE entry_models SET routing_mode = 'ordered'
WHERE routing_mode NOT IN ('ordered', 'sticky');

-- ========================================
-- VERSION:v1.1.0
-- 自定义提供商：用户自定义 OpenAI 兼容上游（名称 + baseUrl + 路由前缀 slug），
-- 每个 API Key 是一个账号（accounts.platform = "custom:<providerId>"）。
-- static_models 为选填的静态模型表（JSON 数组），模型清单动态拉取失败时的兜底。
-- ========================================

CREATE TABLE IF NOT EXISTS custom_providers (
    id            TEXT PRIMARY KEY,
    user_id       TEXT NOT NULL,
    name          TEXT NOT NULL,
    base_url      TEXT NOT NULL,
    slug          TEXT NOT NULL,
    static_models TEXT NOT NULL DEFAULT '[]',
    enabled       INTEGER NOT NULL DEFAULT 1,
    created_at    REAL NOT NULL,
    UNIQUE(user_id, slug)
);

CREATE INDEX IF NOT EXISTS idx_custom_providers_user ON custom_providers(user_id);

-- ========================================
-- VERSION:v1.2.0
-- 模型用量统计：按「用户 + 平台 + 账号 + 模型 + 本地日期」聚合反代调用的
-- token 用量（bump_usage_daily 在每次反代日志落库后同步累加）。数据默认
-- 保留 7 天（purge_expired_usage 随日志清理同线程执行），避免存储无限增长。
-- 本地日期用 date(created_at,'localtime') 口径，与调度器时区（TZ）一致。
-- ========================================

CREATE TABLE IF NOT EXISTS usage_daily (
    id                TEXT PRIMARY KEY,
    user_id           TEXT NOT NULL,
    platform          TEXT NOT NULL,
    account_id        TEXT NOT NULL,
    account_name      TEXT NOT NULL DEFAULT '',
    model             TEXT NOT NULL,
    day               TEXT NOT NULL,
    requests          INTEGER NOT NULL DEFAULT 0,
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    updated_at        REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_usage_daily_user_day ON usage_daily(user_id, day);
CREATE INDEX IF NOT EXISTS idx_usage_daily_user_plat_account
    ON usage_daily(user_id, platform, account_id);

-- ========================================
-- VERSION:v1.3.0
-- WebDAV 双向数据同步（本地 ↔ 远程各部署一套，账号增删互相同步）。
--
-- sync_settings：每用户一条同步配置。password / passphrase 经 core.at_rest
--   （SECRET_KEY 派生 HKDF 密钥 + AES-256-GCM）加密后落盘，库里不出现明文
--   口令；两者用途标签不同，互不可解。url / username 不是秘密，明文存。
--   passphrase 是同步文件的**端到端加密口令**：WebDAV 链路上传的是密文，
--   WebDAV 服务端与中间人都拿不到账号凭证。
-- sync_state：每用户一份同步水位（上次同步时间、远端 ETag、上次成功同步时的
--   记录快照 + 墓碑）。用 meta_json 存整份 JSON，避免为「每账号一行」
--   再建一张表——同步是整体读写，逐行拆开只会让事务更长。
-- ========================================

CREATE TABLE IF NOT EXISTS sync_settings (
    user_id       TEXT PRIMARY KEY,
    enabled       INTEGER NOT NULL DEFAULT 0,
    url           TEXT NOT NULL DEFAULT '',
    username      TEXT NOT NULL DEFAULT '',
    password_enc  TEXT NOT NULL DEFAULT '',
    passphrase_enc TEXT NOT NULL DEFAULT '',
    directory     TEXT NOT NULL DEFAULT '',
    filename      TEXT NOT NULL DEFAULT 'wc-checkin-sync.json',
    auth_type     TEXT NOT NULL DEFAULT 'basic',
    ca_bundle     TEXT NOT NULL DEFAULT '',
    allow_plain_http INTEGER NOT NULL DEFAULT 0,
    allow_insecure_tls INTEGER NOT NULL DEFAULT 0,
    interval_minutes INTEGER NOT NULL DEFAULT 5,
    last_run_at   REAL,
    last_ok_at    REAL,
    last_error    TEXT,
    updated_at    REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS sync_state (
    user_id    TEXT PRIMARY KEY,
    etag       TEXT,
    last_sync_at REAL,
    meta_json  TEXT NOT NULL DEFAULT '{}',
    updated_at REAL NOT NULL DEFAULT 0
);

-- ========================================
-- VERSION:v1.3.1
-- 账号级并发上限：accounts 加 max_concurrency。
--
-- NULL / 列为空 = 跟随平台插件声明（PlatformSpec.max_concurrency，0 = 不限）；
-- 0 = 该账号显式不限并发；>0 = 该账号硬上限。只约束反代的 (账号, 通道) 在途数，
-- 与额度/冷却状态机无关；忙码动态收窄仍与生效上限取小者（只降不升）。
-- ========================================

ALTER TABLE accounts ADD COLUMN max_concurrency INTEGER;

-- ========================================
-- VERSION:v1.4.0
-- 同步删除意图日志（智能同步）：删除/覆盖导入时记录被删记录的自然键，
-- 供下一轮 WebDAV 同步区分「用户真删了」与「本地库被清空/回滚」。
--
-- 曾用「待删条数阈值 + 设置页人工确认」拦截大量删除，但它分不清意图：
-- 用户真删 20 条也被拦；而误清库后点一次确认照样把事故传播出去。
-- 改为意图判定：有日志的删除直接传播；无意图的整库清空从远端拉回自愈；
-- 远端文件回退（缺记录且无墓碑）则把本地推回远端修复。含删除的轮次会
-- 预先在 sync_state.meta.prev 存快照，可一键撤销整轮删除。
--
-- 每用户每键一行（保留最近一次删除意图）；记录复活（新增钩子）或墓碑
-- 成功传播后即清除；超 90 天（与墓碑 TTL 一致）随同步轮清理。
-- ========================================

CREATE TABLE IF NOT EXISTS sync_delete_journal (
    user_id    TEXT NOT NULL,
    key        TEXT NOT NULL,
    deleted_at REAL NOT NULL,
    origin     TEXT NOT NULL DEFAULT 'user',
    PRIMARY KEY (user_id, key)
);

CREATE INDEX IF NOT EXISTS idx_sync_delete_journal_user
    ON sync_delete_journal(user_id);

-- ========================================
-- VERSION:v1.5.0
-- 1) 平台优先级：账号管理页拖拽平台根重排，越靠上优先级越高。
--    优先级用于平台树 / 模型清单 / 规则同步成员等默认排序。
--    user_platform_order 只存用户显式拖过的平台；未入表的平台按目录自然顺序
--    排在已排序平台之后，新平台加入不会打乱既有优先级。
-- 2) 聚合路由成员方式：
--    manual=手动（当前拖拽添加/排序）；rule=规则（按 member_rules 自动同步）。
--    member_rules 为多行文本，每行 ``平台/模型``，两侧支持 * 通配。
--    规则同步结果落 last_synced_at / last_sync_summary，供管理页展示。
-- ========================================

CREATE TABLE IF NOT EXISTS user_platform_order (
    user_id   TEXT NOT NULL,
    platform  TEXT NOT NULL,
    sort_order INTEGER NOT NULL,
    PRIMARY KEY (user_id, platform)
);

ALTER TABLE entry_models ADD COLUMN member_mode TEXT NOT NULL DEFAULT 'manual';
ALTER TABLE entry_models ADD COLUMN member_rules TEXT NOT NULL DEFAULT '';
ALTER TABLE entry_models ADD COLUMN last_synced_at REAL;
ALTER TABLE entry_models ADD COLUMN last_sync_summary TEXT NOT NULL DEFAULT '';

-- ========================================
-- VERSION:v1.5.1
-- API Key 落盘加密：key 列存密文（at_rest 的 api-key 用途），另加 key_hash
-- 列（sha256，唯一索引）供反代按值反查。反代热路径只做一次哈希即可命中，
-- 不必解密全表；界面仍能显示/复制原始 Key（服务端可解密），而只拿到数据库
-- 文件的人得不到任何可直接使用的 Key。
-- ========================================

ALTER TABLE api_keys ADD COLUMN key_hash TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS idx_api_keys_hash ON api_keys(key_hash);

-- ========================================
-- VERSION:v1.5.2
-- 聚合路由「健康值」：entry_member_stats 增加最近 30 次请求样本窗口。
-- recent_json 为 JSON 数组，每项 [ok, ttfb_ms, speed_tps]；失败样本用 0 +
-- null/null 记录，只参与成功率计算。旧行默认空窗口。
-- ========================================

ALTER TABLE entry_member_stats ADD COLUMN recent_json TEXT NOT NULL DEFAULT '[]';
