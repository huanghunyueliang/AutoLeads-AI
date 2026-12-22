"""数据层（多租户 SaaS，默认 SQLite，可选 MySQL）。

结构：
- SQLite：主库 data/master.db；每租户独立业务库 data/tenants/tenant_<id>.db
- MySQL：主库 autoleads_master；每租户独立 database al_tenant_<id>（由 AL_MYSQL_PREFIX 控制）
- 请求进入时由鉴权中间件把 tenant_id 写入 ContextVar，所有业务代码照常调用 db.connect() 即自动连到当前租户的库，
  租户之间物理隔离（不同文件 / 不同 database），互不可见。
- 环境变量：AL_DB_BACKEND=sqlite|mysql（默认 sqlite）；AL_MYSQL_HOST/PORT/USER/PASSWORD/DATABASE/PREFIX 配置 MySQL；
  AL_DATA_DIR 指定 SQLite 数据目录（自动化测试用，互不污染正式库）；
  兼容旧变量 AL_DB_PATH（仅作为旧版单租户库路径用于一次性自动迁移）。
"""
import contextvars
import json
import os
import re
import shutil
import sqlite3
from datetime import datetime

from . import mysql_adapter

IS_MYSQL = mysql_adapter.is_mysql()
if IS_MYSQL:
    import pymysql
    DBError = pymysql.Error
    IntegrityError = pymysql.IntegrityError
else:
    DBError = sqlite3.Error
    IntegrityError = sqlite3.IntegrityError

_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.getenv("AL_DATA_DIR") or os.path.join(_BACKEND_DIR, "data")
MASTER_DB_PATH = os.getenv("AL_MASTER_DB") or os.path.join(DATA_DIR, "master.db")
TENANTS_DIR = os.getenv("AL_TENANTS_DIR") or os.path.join(DATA_DIR, "tenants")
LEGACY_DB_PATH = os.getenv("AL_DB_PATH") or os.path.join(DATA_DIR, "autoleads.db")
# 兼容旧代码里对 db.DB_PATH 的引用（现在指向主库）
DB_PATH = MASTER_DB_PATH

_current_tenant = contextvars.ContextVar("al_current_tenant", default=None)

# 主库（控制面）：租户 / 用户 / 会话 / 平台日志
MASTER_SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    status TEXT DEFAULT 'active',
    source TEXT DEFAULT 'platform',
    plan TEXT DEFAULT 'standard',
    contact TEXT DEFAULT '',
    contact_email TEXT DEFAULT '',
    notes TEXT DEFAULT '',
    max_users INTEGER DEFAULT 10,
    daily_send_limit INTEGER DEFAULT 0,
    ai_trial_limit INTEGER DEFAULT 0,
    subscription_started_at TEXT DEFAULT '',
    subscription_expires_at TEXT DEFAULT '',
    ai_period_start TEXT DEFAULT '',
    last_reminder_at TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    suspended_at TEXT
);
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id INTEGER NOT NULL DEFAULT 0,
    username TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT DEFAULT 'member',
    display_name TEXT DEFAULT '',
    must_change_pw INTEGER DEFAULT 0,
    email TEXT DEFAULT '',
    email_verified INTEGER DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_login TEXT,
    disabled INTEGER DEFAULT 0,
    totp_secret TEXT DEFAULT '',
    totp_enabled INTEGER DEFAULT 0,
    totp_last_step INTEGER DEFAULT 0,
    totp_fail_count INTEGER DEFAULT 0,
    UNIQUE(tenant_id, username)
);
CREATE TABLE IF NOT EXISTS email_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    purpose TEXT NOT NULL,
    email TEXT DEFAULT '',
    expires_at TEXT NOT NULL,
    used_at TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS platform_settings (
    key TEXT PRIMARY KEY,
    value TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    last_seen TEXT,
    ua TEXT DEFAULT '',
    impersonate_tenant INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS platform_activities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id INTEGER DEFAULT 0,
    type TEXT,
    detail TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS license_codes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT UNIQUE NOT NULL,
    plan TEXT DEFAULT 'standard',
    days INTEGER DEFAULT 365,
    ai_quota INTEGER DEFAULT 0,
    max_users INTEGER DEFAULT 0,
    note TEXT DEFAULT '',
    status TEXT DEFAULT 'unused',
    created_by TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    used_by_tenant INTEGER DEFAULT 0,
    used_by_name TEXT DEFAULT '',
    used_at TEXT,
    expires_at TEXT,
    subscription_start TEXT
);
CREATE TABLE IF NOT EXISTS subscription_grants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id INTEGER NOT NULL,
    tenant_name TEXT DEFAULT '',
    plan TEXT DEFAULT 'standard',
    days INTEGER DEFAULT 365,
    ai_quota INTEGER DEFAULT 0,
    max_users INTEGER DEFAULT 0,
    note TEXT DEFAULT '',
    operator TEXT DEFAULT '',
    previous_expires_at TEXT DEFAULT '',
    expires_at TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mail_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id INTEGER DEFAULT 0,
    user_id INTEGER DEFAULT 0,
    email TEXT DEFAULT '',
    purpose TEXT DEFAULT '',
    status TEXT DEFAULT '',
    detail TEXT DEFAULT '',
    operator TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS security_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    kind TEXT DEFAULT '',
    severity TEXT DEFAULT 'info',
    ip TEXT DEFAULT '',
    username TEXT DEFAULT '',
    tenant_code TEXT DEFAULT '',
    detail TEXT DEFAULT '',
    ua TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS tenant_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id INTEGER NOT NULL,
    operator TEXT DEFAULT '',
    content TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS user_backup_codes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    code_hash TEXT NOT NULL,
    used_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_license_codes_status ON license_codes(status, created_at);
CREATE INDEX IF NOT EXISTS idx_subscription_grants_tenant ON subscription_grants(tenant_id, id);
CREATE INDEX IF NOT EXISTS idx_mail_log_time ON mail_log(created_at);
CREATE INDEX IF NOT EXISTS idx_security_events_time ON security_events(created_at, kind);
CREATE INDEX IF NOT EXISTS idx_tenant_notes_tenant ON tenant_notes(tenant_id, created_at);
CREATE INDEX IF NOT EXISTS idx_user_backup_codes_user ON user_backup_codes(user_id);
CREATE INDEX IF NOT EXISTS idx_platform_activities_tenant ON platform_activities(tenant_id, id);
CREATE INDEX IF NOT EXISTS idx_platform_activities_type ON platform_activities(type, id);
"""

# 租户业务库：与旧版业务表一致（不含 users / sessions —— 账号统一在主库）
TENANT_SCHEMA = """
CREATE TABLE IF NOT EXISTS profile (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    data TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    emoji TEXT, name TEXT, description TEXT, category TEXT,
    price REAL DEFAULT 0, currency TEXT DEFAULT 'USD', moq INTEGER DEFAULT 0, lead_time TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS leads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company TEXT, website TEXT UNIQUE, flag TEXT, country TEXT,
    industry TEXT, match_products TEXT, score INTEGER,
    status TEXT, source TEXT, created_at TEXT NOT NULL, updated_at TEXT DEFAULT '',
    source_detail TEXT DEFAULT '', source_url TEXT DEFAULT '',
    email TEXT DEFAULT '', email_source TEXT DEFAULT '', email_source_url TEXT DEFAULT '',
    email_confidence INTEGER DEFAULT 0, email_verification TEXT DEFAULT '',
    contact_name TEXT DEFAULT '', contact_position TEXT DEFAULT '',
    stage TEXT DEFAULT 'new', owner TEXT DEFAULT '', tags TEXT DEFAULT '',
    converted INTEGER DEFAULT 0, converted_at TEXT DEFAULT '',
    ai_mode TEXT DEFAULT 'ai',
    phone TEXT DEFAULT '', whatsapp TEXT DEFAULT '', linkedin TEXT DEFAULT '',
    contact_form TEXT DEFAULT '', channel_source_url TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS lead_activities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id INTEGER NOT NULL, type TEXT DEFAULT 'note', content TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lead_activities_lead ON lead_activities(lead_id);
CREATE TABLE IF NOT EXISTS lead_ai_analyses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id INTEGER NOT NULL,
    fit_score INTEGER DEFAULT 0,
    analysis TEXT NOT NULL,
    provider TEXT DEFAULT '', model TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lead_ai_analyses_lead ON lead_ai_analyses(lead_id, id);
CREATE TABLE IF NOT EXISTS campaigns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT, status TEXT, step_state TEXT,
    created_at TEXT NOT NULL, finished_at TEXT,
    result TEXT DEFAULT '', error TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS emails (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id INTEGER, campaign_id INTEGER,
    subject TEXT, versions TEXT, approved INTEGER DEFAULT 0,
    sent INTEGER DEFAULT 0, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS activities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT, detail TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS smtp_config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    provider TEXT, host TEXT, port INTEGER, user_email TEXT,
    app_password TEXT, from_name TEXT, use_tls INTEGER DEFAULT 1,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS llm_config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    provider TEXT DEFAULT 'deepseek', api_key TEXT DEFAULT '',
    base_url TEXT DEFAULT '', model TEXT DEFAULT '',
    updated_at TEXT NOT NULL
);
-- 邮箱搜索来源（每租户独立配置；website/manual 为系统默认，apollo/hunter 填 Key 即接入）
CREATE TABLE IF NOT EXISTS email_source_config (
    source TEXT PRIMARY KEY,
    api_key TEXT DEFAULT '',
    enabled INTEGER DEFAULT 1,
    updated_at TEXT NOT NULL
);
-- Hunter 搜索结果短期缓存：避免搜索后导入重复消耗第三方额度（租户库物理隔离）
CREATE TABLE IF NOT EXISTS hunter_search_cache (
    id TEXT PRIMARY KEY,
    domain TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hunter_cache_domain ON hunter_search_cache(domain, created_at);
-- 客户资源与多邮箱：公司资源永久保留，联系人邮箱分主次；同一客户邮箱唯一
CREATE TABLE IF NOT EXISTS customer_resources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id INTEGER NOT NULL UNIQUE,
    domain TEXT NOT NULL UNIQUE,
    organization TEXT DEFAULT '',
    pattern TEXT DEFAULT '',
    accept_all INTEGER DEFAULT 0,
    results_total INTEGER DEFAULT 0,
    raw_payload TEXT NOT NULL DEFAULT '{}',
    search_count INTEGER DEFAULT 1,
    last_search_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lead_contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id INTEGER NOT NULL,
    email TEXT NOT NULL,
    role TEXT DEFAULT 'secondary' CHECK(role IN ('primary','secondary')),
    name TEXT DEFAULT '', position TEXT DEFAULT '', seniority TEXT DEFAULT '', department TEXT DEFAULT '',
    confidence INTEGER DEFAULT 0, verification_status TEXT DEFAULT '', deliverability_risk TEXT DEFAULT '',
    phone TEXT DEFAULT '', linkedin TEXT DEFAULT '', twitter TEXT DEFAULT '',
    source TEXT DEFAULT 'Hunter.io（企业 API）', source_url TEXT DEFAULT '',
    sources_json TEXT DEFAULT '[]', verified_at TEXT DEFAULT '',
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    UNIQUE(lead_id,email)
);
CREATE INDEX IF NOT EXISTS idx_lead_contacts_lead ON lead_contacts(lead_id, role, id);
CREATE INDEX IF NOT EXISTS idx_lead_contacts_email ON lead_contacts(email);
CREATE TABLE IF NOT EXISTS hunter_searches (
    id TEXT PRIMARY KEY,
    domain TEXT NOT NULL,
    payload TEXT NOT NULL,
    key_mode TEXT DEFAULT 'own',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hunter_searches_domain ON hunter_searches(domain, created_at);
-- 计费/用量事件（AI 调用、邮箱查询、线索写入等）
CREATE TABLE IF NOT EXISTS usage_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    amount INTEGER DEFAULT 1,
    detail TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usage_log_kind_time ON usage_log(kind, created_at);
CREATE TABLE IF NOT EXISTS pipeline_config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    config TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
-- 获客流水线内部状态/缓存：ICP 画像缓存、Apollo 翻页游标等
CREATE TABLE IF NOT EXISTS pipeline_kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
-- 发现过的域名（含未收录的）：避免 AI/Apollo 每次重复推荐、重复抓官网与重复调 Hunter
CREATE TABLE IF NOT EXISTS discovery_seen (
    domain TEXT PRIMARY KEY,
    company TEXT DEFAULT '',
    source TEXT DEFAULT '',
    outcome TEXT DEFAULT '',
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);
-- Apollo 按查询条件缓存分页结果，避免重复运行消耗同一页接口额度
CREATE TABLE IF NOT EXISTS discovery_cache (
    source TEXT NOT NULL,
    query_key TEXT NOT NULL,
    page INTEGER NOT NULL DEFAULT 1,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (source, query_key, page)
);
CREATE TABLE IF NOT EXISTS replies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT UNIQUE,
    from_email TEXT, from_name TEXT, subject TEXT, body TEXT,
    received_at TEXT,
    intent TEXT DEFAULT '', summary TEXT DEFAULT '', draft TEXT DEFAULT '',
    handled INTEGER DEFAULT 0, source TEXT DEFAULT 'imap', lead_id INTEGER,
    auto_status TEXT DEFAULT '', handoff_reason TEXT DEFAULT '', auto_at TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS autopilot_config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    enabled INTEGER DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no TEXT, company TEXT, contact TEXT, email TEXT, country TEXT,
    product TEXT, qty REAL DEFAULT 0, unit_price REAL DEFAULT 0,
    currency TEXT DEFAULT 'USD', amount REAL DEFAULT 0,
    incoterm TEXT DEFAULT 'FOB',
    payment_term TEXT DEFAULT 'T/T 30% deposit, 70% before shipment',
    lead_time TEXT DEFAULT '25-30 working days',
    status TEXT DEFAULT 'draft', notes TEXT DEFAULT '', lead_id INTEGER,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sent_emails (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    to_addr TEXT, subject TEXT, body_text TEXT, body_html TEXT,
    provider TEXT, lead_id INTEGER, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_outlook (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    client_id TEXT DEFAULT '', tenant TEXT DEFAULT 'common',
    email TEXT DEFAULT '', access_token TEXT DEFAULT '', refresh_token TEXT DEFAULT '',
    expires_at INTEGER DEFAULT 0, connected INTEGER DEFAULT 0,
    connected_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_leads_website ON leads(website);
"""

SEED_PRODUCTS = [
    ("🪵", "Wood Wool Fire Starters (50/70/108 PCS)", "三规格盒装 · 松木毛+食品级蜡 · 8–10 分钟燃烧 · 多款盒面 · OEM/ODM", "Wood Wool Fire Starters"),
    ("🔥", "Firelighter Cubes", "石蜡引火块 · IP 346 认证 · 无异味 · 大包装 · 超市自有标签", "Firelighter Cubes"),
    ("🌲", "Fatwood Fire Starters", "天然富树脂松木 · 免助燃剂 · 户外/壁炉即用", "Fatwood"),
    ("🧶", "Braided Wax Sticks", "编织蜡条 · 稳定燃烧 · BBQ/露营两用", "Braided Wax Sticks"),
    ("🥥", "Coconut Fiber Fire Starters", "压制椰壳纤维 · 天然无添加 · 稳定燃点", "Coconut Fiber"),
    ("💧", "Firelighter Gel", "引火凝胶 · 方便使用 · 多规格包装", "Firelighter Gel"),
    ("🏠", "Chimney Starter", "烟囱引火器 · 烧烤硬件引流款 · 可与耗材组套", "Ignition Hardware"),
    ("⚡", "Electric Starters & Heat Guns", "电热引火器/热风枪/喷灯 · 6 类点火硬件 · OEM 定制", "Ignition Hardware"),
]

SEED_PROFILE = {
    "company": "DemoFire",
    "website": "https://www.example.com/",
    "intro": "DemoFire is a demo fire starter supplier serving European and North American markets with one-stop supply of fire-starter consumables and ignition hardware. Eight consumable lines (firelighter cubes, fire starter rolls, wood wool, Fatwood, braided wax sticks, coconut fiber, firelighter gel, firelighting sticks) and six ignition-hardware lines (chimney starters, electric starters, heat guns, blowtorches, portable starters, electric hybrid starters). Consumables drive repeat purchases; hardware opens usage scenarios and is offered in hardware + consumables bundles.",
    "market": "Europe & North America B2B · Importers / Supermarket private labels / Outdoor brands / Cross-border e-commerce",
    "business_model": "OEM/ODM · Private label · Wholesale · Hardware + consumables bundles · One-stop supply",
    "certifications": "EN 1860-3:2023 · UN Test N.1 · IP 346 (Paraffin) · FSC · CPSC · California Prop 65 · REACH/CLP · SDS/UFI",
    "factory": "Liuyang, Hunan, China · Source factory for fire starters · 14 product lines (8 consumables + 6 hardware) · 24h quote response · Mon–Sat 9:00–18:00 (GMT+8)",
    "contact_name": "Demo Contact",
    "contact_role": "Export Desk",
    "email": "demo@example.com",
    "whatsapp": "+86 13800000000",
    "signature": "Best regards,\nDemo Contact | Export Desk, DemoFire\nFire Starter Supplier\nexample.com",
    "seed_customers": ["EU Supermarket Private-Label Fire Starters（欧洲·超市自有品牌）", "Outdoor Brand OEM Cooperation（欧美·户外品牌）", "E-Commerce Seller Bundle Kits（北美·跨境电商）"],
}

SEED_LEADS = [
    ("Fireplace World Ltd", "fireplaceworld.co.uk", "🇬🇧", "英国", "壁炉零售商", "Wood Fire Starters · Pine Cones", 94, "strong", "Apollo"),
    ("Grill & Fire GmbH", "grillundfire.de", "🇩🇪", "德国", "BBQ 分销商", "Firelighters · Magic Powder", 91, "strong", "Apollo"),
    ("CampNorth Oy", "campnorth.fi", "🇫🇮", "芬兰", "露营用品", "Fire Starters · Wax Torches", 88, "strong", "Apollo"),
    ("Hearth & Home Co", "hearthandhome.com", "🇺🇸", "美国", "壁炉专卖店", "Fire Starters · Pine Cones", 86, "strong", "Apollo"),
    ("Nordic Outdoor AB", "nordicoutdoor.se", "🇸🇪", "瑞典", "户外零售", "Fire Starters · Wax Torches", 84, "strong", "Apollo"),
    ("LuxeFire Maison", "luxefire.fr", "🇫🇷", "法国", "奢侈品壁炉", "高端壁炉（价格带过高）", 22, "excluded", "Apollo"),
    ("BBQ Depot Australia", "bbqdepot.com.au", "🇦🇺", "澳大利亚", "BBQ 批发", "Firelighters · Fire Starters", 88, "strong", "Apollo"),
    ("GardenCentre Group", "gardencentre.nl", "🇳🇱", "荷兰", "花园中心", "Pine Cones · Wax Torches", 66, "potential", "SEO"),
    ("FirePit Direct", "firepitdirect.com", "🇺🇸", "美国", "火坑配件", "Fire Pit Props · Fire Starters", 90, "strong", "Apollo"),
    ("CampingWorld NZ", "campingworld.co.nz", "🇳🇿", "新西兰", "露营用品", "Fire Starters", 58, "potential", "SEO"),
    ("Timber & Ember", "timberandember.ca", "🇨🇦", "加拿大", "壁炉燃料", "Firewood · Fire Starters", 85, "strong", "Apollo"),
    ("EventFlame Ltd", "eventflame.co.uk", "🇬🇧", "英国", "活动策划", "Magic Fire Powder（活动级）", 62, "potential", "SEO"),
    ("LeatherGoods Co", "leathergoods.it", "🇮🇹", "意大利", "皮具（非目标品类）", "皮带 / 包包（非产品线）", 8, "excluded", "Apollo"),
    ("PremiumHearth SA", "premiumhearth.ch", "🇨🇭", "瑞士", "高端壁炉（价格过高）", "奢华壁炉", 15, "excluded", "Apollo"),
    ("OutdoorLive BV", "outdoorlive.be", "🇧🇪", "比利时", "户外用品", "Fire Starters · Wax Torches", 70, "potential", "SEO"),
    ("FlameRight Inc", "flameright.com", "🇺🇸", "美国", "烧烤设备批发", "Firelighters · Magic Powder", 89, "strong", "Apollo"),
]

# 「客户信息源」说明：来源渠道 → 获取方式 / 可信度
SOURCE_META = {
    "AI搜索": {
        "detail": "通过 Google / Bing 公开检索目标国家的壁炉、烧烤、户外用品零售商与批发商，逐家打开官网核对首页标题与主营品类后收录（部分站点有 Cloudflare 防护，但官网真实存在）。",
        "verified": 1,
    },
    "Hunter": {
        "detail": "历史数据源（Hunter.io，已停用）：该来源已下线，早期由此收录的线索与邮箱予以保留，来源仅作历史追溯。",
        "verified": 1,
    },
    "Hunter API": {
        "detail": "Hunter.io 企业 API：按客户官网域名检索公开收录的联系人与邮箱，保留置信度、验证状态和原始来源页；不预测邮箱。",
        "verified": 1,
    },
    "Snov.io": {
        "detail": "Snov.io 企业 API：按官网域名检索公开联系人并补全邮箱，只保存带可核验来源页的邮箱，保留姓名、职位与验证状态；不预测邮箱。",
        "verified": 1,
    },
    "AI搜索（大模型）": {
        "detail": "大模型基于企业 ICP 发现真实潜在客户官网；邮箱仅来自官网公开页面或 Hunter / Apollo，不生成或预测邮箱。",
        "verified": 0,
    },
    "Apollo": {
        "detail": "Apollo 数据源：按理想客户画像（行业 / 地区 / 规模）批量检索公司；配置企业自有 API Key 后接入实时接口。",
        "verified": 0,
    },
    "Apollo（企业 API）": {
        "detail": "Apollo 企业 API：按理想客户画像实时检索公司；邮箱仍须来自真实来源页。",
        "verified": 0,
    },
    "SEO": {
        "detail": "SEO 自然搜索：从目标关键词（fire starter / firelighter / fireplace accessories 等）搜索结果页收录的潜在客户；当前版本为演示种子数据。",
        "verified": 0,
    },
    "manual": {
        "detail": "手动录入，或从「客户开发」页粘贴客户官网后自动加入。",
        "verified": 0,
    },
}


def now():
    return datetime.now().isoformat(timespec="seconds")


def now_us():
    """微秒级时间戳：用于 AI 用量周期起点等需要区分同一秒内先后顺序的场景。"""
    return datetime.now().isoformat(timespec="microseconds")


# ---------------- 租户上下文 ----------------
def set_current_tenant(tenant_id):
    return _current_tenant.set(int(tenant_id) if tenant_id else None)


def reset_current_tenant(token):
    try:
        _current_tenant.reset(token)
    except Exception:
        _current_tenant.set(None)


def current_tenant_id():
    return _current_tenant.get()


def tenant_db_path(tenant_id) -> str:
    return os.path.join(TENANTS_DIR, f"tenant_{int(tenant_id)}.db")


def tenant_db_exists(tenant_id) -> bool:
    """跨后端判断某租户业务库是否已初始化。"""
    if IS_MYSQL:
        c = mysql_adapter.connect_mysql(mysql_adapter.master_database())
        try:
            row = c.execute("SELECT 1 FROM information_schema.SCHEMATA WHERE SCHEMA_NAME=%s LIMIT 1",
                            (mysql_adapter.tenant_database(tenant_id),)).fetchone()
            return bool(row)
        finally:
            c.close()
    return os.path.exists(tenant_db_path(tenant_id))


def days_since_sql(expr: str) -> str:
    """返回「距今天数」的跨后端 SQL 表达式（用于陈旧判断与超时任务回收）。"""
    if IS_MYSQL:
        return f"TIMESTAMPDIFF(DAY, ({expr}), NOW())"
    return f"julianday('now') - julianday(({expr}))"


def concat_sql(*parts) -> str:
    """字符串拼接的跨后端 SQL 表达式。"""
    if IS_MYSQL:
        return "CONCAT(" + ", ".join(parts) + ")"
    return " || ".join(parts)


# ---------------- 连接 ----------------
def _sqlite(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def master_connect():
    if IS_MYSQL:
        return mysql_adapter.connect_mysql(mysql_adapter.master_database())
    return _sqlite(MASTER_DB_PATH)


def tenant_connect(tenant_id):
    if IS_MYSQL:
        name = mysql_adapter.tenant_database(tenant_id)
        if not tenant_db_exists(tenant_id):
            init_tenant_db(tenant_id, blank=True)
        return mysql_adapter.connect_mysql(name)
    path = tenant_db_path(tenant_id)
    if not os.path.exists(path):
        init_tenant_db(tenant_id, blank=True)
    return _sqlite(path)


def connect():
    """业务库连接：连到当前请求所属租户的独立数据库。"""
    tid = _current_tenant.get()
    if tid is None:
        raise RuntimeError("未设置租户上下文：业务数据访问必须先在登录鉴权后绑定租户")
    return tenant_connect(tid)


def rows_to_dicts(rows):
    return [dict(r) for r in rows]


def track_usage(kind: str, amount: int = 1, detail: str = ""):
    """记录当前租户的一次计费/用量事件；任何异常都不影响主业务流程。"""
    try:
        conn = connect()
        conn.execute("INSERT INTO usage_log(kind,amount,detail,created_at) VALUES(?,?,?,?)",
                     (str(kind or "other"), max(0, int(amount or 0)), str(detail or "")[:300], now()))
        conn.commit()
        conn.close()
    except Exception:
        pass


def blank_profile(company=""):
    return {
        "company": (company or "").strip() or "我的企业",
        "website": "",
        "intro": "",
        "market": "",
        "business_model": "",
        "certifications": "",
        "factory": "",
        "contact_name": "",
        "contact_role": "",
        "email": "",
        "whatsapp": "",
        "signature": "",
        "seed_customers": [],
    }


# ---------------- 客户归属解析（把回复/订单/发信挂到唯一客户主体） ----------------
def _norm_domain(raw: str) -> str:
    """从邮箱地址或网址中取归一化域名；非域名/邮箱返回空串。"""
    s = (raw or "").strip().lower()
    if not s:
        return ""
    if "@" in s:
        s = s.rsplit("@", 1)[1]
    s = re.sub(r"^https?://", "", s).strip().strip("/")
    s = s.split("/")[0]
    s = re.sub(r"^www\.", "", s)
    return s if re.match(r"^[a-z0-9.-]+\.[a-z]{2,}$", s) else ""


def resolve_lead_id(conn, email: str = "", company: str = "", domain: str = ""):
    """把一条客户信息归属到线索：邮箱精确匹配 → 公司名匹配 → 域名匹配。
    匹配不到返回 None（保留为孤儿，不强行建线索）。"""
    em = (email or "").strip().lower()
    co = (company or "").strip()
    dom = _norm_domain(domain) or _norm_domain(email)
    if em:
        r = conn.execute("SELECT id FROM leads WHERE lower(email)=? LIMIT 1", (em,)).fetchone()
        if r:
            return r["id"]
        # 多邮箱客户：备用邮箱也必须能归属到同一个客户主体
        r = conn.execute("SELECT lead_id FROM lead_contacts WHERE lower(email)=? LIMIT 1", (em,)).fetchone()
        if r:
            return r["lead_id"]
    if co:
        r = conn.execute("SELECT id FROM leads WHERE lower(company)=? LIMIT 1", (co.lower(),)).fetchone()
        if r:
            return r["id"]
    if dom:
        r = conn.execute("SELECT id FROM leads WHERE website=? LIMIT 1", (dom,)).fetchone()
        if r:
            return r["id"]
    return None


_STAGE_RANK = {"new": 0, "contacted": 1, "replied": 2, "qualified": 3, "quoting": 4, "won": 5, "lost": 5}
_STAGE_LABEL_ZH = {"new": "新线索", "contacted": "已联系", "replied": "已回复",
                   "qualified": "已确认意向", "quoting": "报价中", "won": "成交", "lost": "流失"}


def stage_rank(stage):
    return _STAGE_RANK.get(str(stage or "new"), 0)


def can_advance_stage(current, target):
    """销售阶段只前进不后退；won / lost 是终态。"""
    cur = str(current or "new")
    dst = str(target or "new")
    if cur in ("won", "lost") or dst not in _STAGE_RANK:
        return False
    return _STAGE_RANK[dst] > _STAGE_RANK.get(cur, 0)


def advance_stage(conn, lead_id, target, ts=None):
    """推进单个客户阶段并写时间线；不提交事务，由调用方决定原子边界。"""
    if not can_advance_stage((conn.execute("SELECT stage FROM leads WHERE id=?", (lead_id,)).fetchone() or [None])[0], target):
        return False
    ts = ts or now()
    conn.execute("UPDATE leads SET stage=?,updated_at=? WHERE id=?", (target, ts, lead_id))
    conn.execute("INSERT INTO lead_activities(lead_id,type,content,created_at) VALUES(?,?,?,?)",
                 (lead_id, "stage", f"自动推进阶段 → {_STAGE_LABEL_ZH.get(target, target)}", ts))
    return True


def promote_to_customer(conn, lead_id, ts=None):
    """把线索浮现为正式客户（幂等）：仅首次写入 converted_at，重复调用不覆盖。"""
    ts = ts or now()
    conn.execute(
        "UPDATE leads SET converted=1, converted_at=COALESCE(NULLIF(converted_at,''), ?) "
        "WHERE id=? AND COALESCE(converted,0)=0", (ts, lead_id))


def touch_lead(conn, lead_id, advance_to=None):
    """刷新客户活跃时间；可选按生命周期单一主线推进阶段（只前进不后退，成交/流失为终态）。
    「客户自动浮现」：一旦发生实质互动（已回复及以后）就自动转为正式客户；仅发开发信(contacted)不算，
    仍是线索——客户是产生了双向互动或商务推进的关系，而不是单方面触达的对象。
    阶段推进会自动写一条跟进时间线，保证流转可追溯。"""
    ts = now()
    # 实质互动（rank >= replied）自动进客户池；幂等，不覆盖已有 transformed 记录
    if advance_to and _STAGE_RANK.get(advance_to, 0) >= _STAGE_RANK["replied"]:
        promote_to_customer(conn, lead_id, ts)
    if advance_to and advance_to in _STAGE_RANK:
        row = conn.execute("SELECT stage FROM leads WHERE id=?", (lead_id,)).fetchone()
        if row:
            cur = row["stage"] or "new"
            if cur not in ("won", "lost") and _STAGE_RANK[advance_to] > _STAGE_RANK.get(cur, 0):
                conn.execute("UPDATE leads SET stage=?, updated_at=? WHERE id=?", (advance_to, ts, lead_id))
                try:
                    conn.execute(
                        "INSERT INTO lead_activities(lead_id,type,content,created_at) VALUES(?,?,?,?)",
                        (lead_id, "stage", f"自动推进阶段 → {_STAGE_LABEL_ZH.get(advance_to, advance_to)}", ts))
                except DBError:
                    pass
                conn.commit()
                return
    conn.execute("UPDATE leads SET updated_at=? WHERE id=?", (ts, lead_id))
    conn.commit()


def backfill_lead_links(conn):
    """历史数据一次性归属回填（幂等：只处理 lead_id 为空的记录）。
    回复按 from_email / from_name；订单按 email / company / 官网域；已发信按 to_addr。"""
    try:
        for r in conn.execute("SELECT id,from_email,from_name FROM replies WHERE lead_id IS NULL").fetchall():
            lid = resolve_lead_id(conn, email=r["from_email"], company="", domain=r["from_email"])
            if lid:
                conn.execute("UPDATE replies SET lead_id=? WHERE id=?", (lid, r["id"]))
        for r in conn.execute("SELECT id,email,company FROM orders WHERE lead_id IS NULL").fetchall():
            lid = resolve_lead_id(conn, email=r["email"], company=r["company"], domain=r["email"])
            if lid:
                conn.execute("UPDATE orders SET lead_id=? WHERE id=?", (lid, r["id"]))
        for r in conn.execute("SELECT id,to_addr FROM sent_emails WHERE lead_id IS NULL").fetchall():
            lid = resolve_lead_id(conn, email=r["to_addr"], domain=r["to_addr"])
            if lid:
                conn.execute("UPDATE sent_emails SET lead_id=? WHERE id=?", (lid, r["id"]))
        conn.commit()
    except DBError:
        pass


def backfill_customers(conn):
    """历史数据一次性浮现：已有实质互动（回复/订单/阶段≥replied）的线索自动转正式客户。
    幂等：只处理尚未转的；不发信(contacted)不计入，避免把单方面触达的对象当客户。"""
    try:
        ts = now()
        ids = set()
        for r in conn.execute("SELECT DISTINCT lead_id FROM replies WHERE lead_id IS NOT NULL").fetchall():
            ids.add(r["lead_id"])
        for r in conn.execute("SELECT DISTINCT lead_id FROM orders WHERE lead_id IS NOT NULL").fetchall():
            ids.add(r["lead_id"])
        for r in conn.execute(
                "SELECT id FROM leads WHERE stage IN ('replied','qualified','quoting','won','lost')").fetchall():
            ids.add(r["id"])
        for lid in ids:
            promote_to_customer(conn, lid, ts)
        conn.commit()
    except DBError:
        pass


# ---------------- 租户库初始化 ----------------
def init_tenant_db(tenant_id, blank=False, company="", seed_profile=None, seed_products=None):
    """创建/补齐某租户的业务库。blank=True 时只建空表（新开通的客户）；seed_* 用于默认/迁移租户。"""
    if IS_MYSQL:
        from . import mysql_init
        return mysql_init.init_tenant_db(tenant_id, blank=blank, company=company,
                                         seed_profile=seed_profile, seed_products=seed_products)
    os.makedirs(TENANTS_DIR, exist_ok=True)
    conn = _sqlite(tenant_db_path(tenant_id))
    conn.executescript(TENANT_SCHEMA)
    # 默认邮箱搜索来源：系统数据获取方式（官网抓取 + 内置买家池 + 人工录入）始终可用，
    # Apollo / Hunter 由企业自行填 Key 接入；已有配置不覆盖。
    for _src in ("website", "manual", "apollo", "hunter", "snov", "zerobounce"):
        conn.execute("INSERT OR IGNORE INTO email_source_config(source,api_key,enabled,updated_at) VALUES(?,?,1,?)",
                     (_src, "", now()))
    # 兼容旧库缺列
    try:
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(leads)").fetchall()]
        for col, ddl in (("source_detail", "TEXT DEFAULT ''"), ("source_url", "TEXT DEFAULT ''"),
                         ("email", "TEXT DEFAULT ''"), ("email_source", "TEXT DEFAULT ''"),
                         ("email_source_url", "TEXT DEFAULT ''"),
                         ("email_confidence", "INTEGER DEFAULT 0"),
                         ("email_verification", "TEXT DEFAULT ''"),
                         ("updated_at", "TEXT DEFAULT ''"),
                         ("contact_name", "TEXT DEFAULT ''"), ("contact_position", "TEXT DEFAULT ''"),
                         ("stage", "TEXT DEFAULT 'new'"), ("owner", "TEXT DEFAULT ''"),
                         ("tags", "TEXT DEFAULT ''"),
                         ("converted", "INTEGER DEFAULT 0"), ("converted_at", "TEXT DEFAULT ''"),
                         ("ai_mode", "TEXT DEFAULT 'ai'"),
                         # 非邮箱线索池：公开电话 / WhatsApp / LinkedIn / 官网表单（均来自官网公开页面，可核验）
                         ("phone", "TEXT DEFAULT ''"), ("whatsapp", "TEXT DEFAULT ''"),
                         ("linkedin", "TEXT DEFAULT ''"), ("contact_form", "TEXT DEFAULT ''"),
                         ("channel_source_url", "TEXT DEFAULT ''")):
            if col not in cols:
                conn.execute(f"ALTER TABLE leads ADD COLUMN {col} {ddl}")
        # 流水线任务结果持久化（旧库升级）
        ccols = [r["name"] for r in conn.execute("PRAGMA table_info(campaigns)").fetchall()]
        for col, ddl in (("result", "TEXT DEFAULT ''"), ("error", "TEXT DEFAULT ''")):
            if col not in ccols:
                conn.execute(f"ALTER TABLE campaigns ADD COLUMN {col} {ddl}")
        # 产品价格参数（AI 报价单必须引用真实单价，不能编造）：旧库升级补列
        pcols = [r["name"] for r in conn.execute("PRAGMA table_info(products)").fetchall()]
        for col, ddl in (("price", "REAL DEFAULT 0"), ("currency", "TEXT DEFAULT 'USD'"),
                         ("moq", "INTEGER DEFAULT 0"), ("lead_time", "TEXT DEFAULT ''")):
            if col not in pcols:
                conn.execute(f"ALTER TABLE products ADD COLUMN {col} {ddl}")
        # 三张「孤岛表」补 lead_id 归属外键（旧库升级）
        for tbl in ("replies", "orders", "sent_emails"):
            tcols = [r["name"] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()]
            if "lead_id" not in tcols:
                conn.execute(f"ALTER TABLE {tbl} ADD COLUMN lead_id INTEGER")
        # AI + 人工接管：回复的自动处理状态 / 转人工原因；线索是否被人工接管（AI 暂停自动回复）
        rcols = [r["name"] for r in conn.execute("PRAGMA table_info(replies)").fetchall()]
        for col, ddl in (("auto_status", "TEXT DEFAULT ''"), ("handoff_reason", "TEXT DEFAULT ''"),
                         ("auto_at", "TEXT DEFAULT ''")):
            if col not in rcols:
                conn.execute(f"ALTER TABLE replies ADD COLUMN {col} {ddl}")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_replies_lead ON replies(lead_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_lead ON orders(lead_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sent_lead ON sent_emails(lead_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_leads_email ON leads(email)")
        # 老线索补更新时间（取收录时间），便于按活跃度排序 / 陈旧召回；补默认阶段
        conn.execute("UPDATE leads SET updated_at=created_at WHERE updated_at IS NULL OR updated_at=''")
        conn.execute("UPDATE leads SET stage='new' WHERE stage IS NULL OR stage=''")
        # 规则：不预测邮箱。历史上按域名推测出来的邮箱一律清空，不再参与开发与发信
        conn.execute("UPDATE leads SET email='', email_source='', email_source_url='' "
                     "WHERE email_source LIKE '%推测%' OR email_source LIKE '%按域名%' OR email_source LIKE '%猜测%'")
        # 历史主邮箱迁移为联系人资源；仅迁移真实来源，保持主次关系可追溯
        conn.execute(
            "INSERT OR IGNORE INTO lead_contacts(lead_id,email,role,name,position,confidence,verification_status,"
            "source,source_url,created_at,updated_at) "
            "SELECT id,lower(email),'primary',contact_name,contact_position,email_confidence,email_verification,"
            "email_source,email_source_url,COALESCE(NULLIF(updated_at,''),created_at),COALESCE(NULLIF(updated_at,''),created_at) "
            "FROM leads WHERE COALESCE(email,'')<>'' AND (email_source IS NULL OR email_source NOT LIKE '%推测%')")
        conn.execute("UPDATE lead_contacts SET role='secondary' WHERE role='primary' AND id NOT IN "
                     "(SELECT MIN(id) FROM lead_contacts WHERE role='primary' GROUP BY lead_id)")
        conn.commit()
        # 历史归属回填：把回复/订单/已发信按邮箱→公司→域名匹配挂到线索；匹配不上保留为孤儿（lead_id 为空）
        backfill_lead_links(conn)
        # 客户自动浮现：已有回复/订单/实质阶段的线索进客户池（幂等）
        backfill_customers(conn)
    except DBError:
        pass
    if conn.execute("SELECT COUNT(*) c FROM profile").fetchone()["c"] == 0:
        data = blank_profile(company) if blank else (seed_profile or blank_profile(company))
        conn.execute("INSERT INTO profile(id,data,updated_at) VALUES(1,?,?)",
                     (json.dumps(data, ensure_ascii=False), now()))
    if conn.execute("SELECT COUNT(*) c FROM products").fetchone()["c"] == 0 and not blank:
        for em, name, desc, cat in (seed_products or SEED_PRODUCTS):
            conn.execute("INSERT INTO products(emoji,name,description,category,created_at) VALUES(?,?,?,?,?)",
                         (em, name, desc, cat, now()))
    conn.commit()
    conn.close()


# ---------------- 主库初始化 / 迁移 ----------------
def _table_names(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}


def _master_ready():
    if IS_MYSQL:
        try:
            c = master_connect()
            names = _table_names(c)
            ok = {"tenants", "users", "sessions"} <= names
            n = c.execute("SELECT COUNT(*) FROM tenants").fetchone()[0] if ok else 0
            c.close()
            return ok and n > 0
        except DBError:
            return False
    if not os.path.exists(MASTER_DB_PATH):
        return False
    try:
        c = _sqlite(MASTER_DB_PATH)
        names = _table_names(c)
        ok = {"tenants", "users", "sessions"} <= names
        if ok:
            n = c.execute("SELECT COUNT(*) FROM tenants").fetchone()[0]
        c.close()
        return ok and n > 0
    except DBError:
        return False


def _is_legacy_single_db(path):
    if IS_MYSQL or not os.path.exists(path) or os.path.abspath(path) == os.path.abspath(MASTER_DB_PATH):
        return False
    try:
        c = _sqlite(path)
        names = _table_names(c)
        if "profile" not in names or "users" not in names:
            c.close()
            return False
        cols = [r[1] for r in c.execute("PRAGMA table_info(users)").fetchall()]
        c.close()
        return "tenant_id" not in cols
    except DBError:
        return False


def _slugify(name, fallback="tenant"):
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    s = s[:28].strip("-")
    if len(s) < 2:
        s = fallback
    return s


def _unique_code(conn, base):
    code = _slugify(base, "tenant")
    n, cand = 1, code
    while conn.execute("SELECT 1 FROM tenants WHERE code=?", (cand,)).fetchone():
        n += 1
        cand = f"{code}-{n}"[:32]
    return cand


def _migrate_legacy(legacy_path):
    """把旧版单租户库平滑迁成：主库 + 1 号租户业务库；原用户与密码哈希原样保留。"""
    os.makedirs(TENANTS_DIR, exist_ok=True)
    m = _sqlite(MASTER_DB_PATH)
    m.executescript(MASTER_SCHEMA)

    lc = _sqlite(legacy_path)
    profile = {}
    try:
        row = lc.execute("SELECT data FROM profile WHERE id=1").fetchone()
        if row:
            profile = json.loads(row["data"] or "{}")
    except Exception:
        profile = {}
    finally:
        try:
            lc.close()
        except Exception:
            pass
    company = (profile.get("company") or "").strip() or "默认企业"
    # 迁移时按公司名生成企业代码（如 DemoFire -> demofire）；占位符可在此扩展。
    code = _slugify(company, "default")
    # 若 code 已被占用则加后缀
    if m.execute("SELECT 1 FROM tenants WHERE code=?", (code,)).fetchone():
        code = _unique_code(m, code)

    tdb_path = tenant_db_path(1)
    if not os.path.exists(tdb_path):
        shutil.copyfile(legacy_path, tdb_path)
    tc = _sqlite(tdb_path)
    tc.executescript(TENANT_SCHEMA)
    # 取出旧账号（保留密码哈希 / 强制改密状态）
    old_users = [dict(r) for r in tc.execute(
        "SELECT username,password_hash,role,must_change_pw,created_at,updated_at,last_login FROM users ORDER BY id").fetchall()] \
        if "users" in _table_names(tc) else []
    # 旧会话全部作废
    for t in ("sessions", "users"):
        if t in _table_names(tc):
            tc.execute(f"DROP TABLE {t}")
    tc.commit()
    tc.close()

    ts = now()
    m.execute("INSERT INTO tenants(id,code,name,status,plan,contact,contact_email,notes,max_users,daily_send_limit,created_at,updated_at) "
              "VALUES(1,?,?,'active','standard',?,?,'',20,0,?,?)",
              (code, company, profile.get("contact_name") or "", profile.get("email") or "", ts, ts))
    if not old_users:
        from . import auth
        old_users = [{"username": auth.DEFAULT_USERNAME, "password_hash": auth.hash_password(auth.DEFAULT_PASSWORD),
                      "role": "admin", "must_change_pw": 1, "created_at": ts, "updated_at": ts, "last_login": None}]
    for u in old_users:
        role = "admin" if (u.get("role") or "").lower() in ("admin", "owner") else "member"
        try:
            m.execute("INSERT INTO users(tenant_id,username,password_hash,role,display_name,must_change_pw,created_at,updated_at,last_login) "
                      "VALUES(1,?,?,?, '', ?,?,?,?)",
                      (u["username"], u["password_hash"], role, int(u.get("must_change_pw") or 0),
                       u.get("created_at") or ts, u.get("updated_at") or ts, u.get("last_login")))
        except IntegrityError:
            pass
    m.commit()
    m.close()
    # 旧文件留一份改名备份，避免误用；正式数据已在 tenants/tenant_1.db
    try:
        if os.path.abspath(legacy_path) != os.path.abspath(MASTER_DB_PATH):
            bak = legacy_path + ".single_tenant_backup"
            if not os.path.exists(bak):
                shutil.move(legacy_path, bak)
    except Exception:
        pass


def _ensure_superadmin():
    from . import auth
    m = master_connect()
    row = m.execute("SELECT id FROM users WHERE tenant_id=0 AND role='superadmin' LIMIT 1").fetchone()
    if not row:
        ts = now()
        m.execute("INSERT INTO users(tenant_id,username,password_hash,role,display_name,must_change_pw,created_at,updated_at) "
                  "VALUES(0,?,?,?, ?,1,?,?)",
                  (auth.SUPER_USERNAME, auth.hash_password(auth.DEFAULT_SUPER_PASSWORD), "superadmin",
                   "平台管理员", ts, ts))
        m.commit()
    m.close()


def _create_default_tenant():
    """全新部署（无旧库）时的首个默认企业，便于本地直接体验；线上可由超管改配置/开通新企业。"""
    from . import auth
    m = master_connect()
    ts = now()
    code = "default"
    cur = m.execute("INSERT INTO tenants(code,name,status,plan,contact,contact_email,notes,max_users,daily_send_limit,created_at,updated_at) "
                    "VALUES(?,?,'active','standard','','','默认企业，可在平台控制台修改或停用',20,0,?,?)",
                    (code, "默认企业", ts, ts))
    tid = cur.lastrowid
    m.execute("INSERT INTO users(tenant_id,username,password_hash,role,display_name,must_change_pw,created_at,updated_at) "
              "VALUES(?,?,?,?, ?,1,?,?)",
              (tid, auth.DEFAULT_USERNAME, auth.hash_password(auth.DEFAULT_PASSWORD), "admin", "企业管理员", ts, ts))
    m.commit()
    m.close()
    init_tenant_db(tid, blank=True, company="默认企业")


def _ensure_tenant_dbs():
    m = master_connect()
    rows = m.execute("SELECT id FROM tenants ORDER BY id").fetchall()
    m.close()
    for r in rows:
        # 已存在的租户库也要走一遍（补齐新增列 / 清理历史上的推测邮箱），不覆盖已有画像与业务数据
        init_tenant_db(r["id"], blank=True)


def _ensure_master_columns():
    """给已存在的主库补表/补列（租户与账号的新增字段），不改动任何业务数据。"""
    m = master_connect()
    try:
        # 补齐旧主库缺失的新表（email_tokens / platform_settings），CREATE IF NOT EXISTS 对已有表无影响
        m.executescript(MASTER_SCHEMA)
        source_added = False
        for tbl, col, ddl in (
            ("sessions", "impersonate_tenant", "INTEGER DEFAULT 0"),
            ("users", "email", "TEXT DEFAULT ''"),
            ("users", "email_verified", "INTEGER DEFAULT 0"),
            ("users", "disabled", "INTEGER DEFAULT 0"),
            ("users", "totp_secret", "TEXT DEFAULT ''"),
            ("users", "totp_enabled", "INTEGER DEFAULT 0"),
            ("users", "totp_last_step", "INTEGER DEFAULT 0"),
            ("users", "totp_fail_count", "INTEGER DEFAULT 0"),
            ("tenants", "source", "TEXT DEFAULT 'platform'"),
            ("tenants", "ai_trial_limit", "INTEGER DEFAULT 0"),
            ("tenants", "subscription_started_at", "TEXT DEFAULT ''"),
            ("tenants", "subscription_expires_at", "TEXT DEFAULT ''"),
            ("tenants", "ai_period_start", "TEXT DEFAULT ''"),
            ("tenants", "last_reminder_at", "TEXT DEFAULT ''"),
        ):
            cols = [r["name"] for r in m.execute(f"PRAGMA table_info({tbl})").fetchall()]
            if col not in cols:
                m.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {ddl}")
                if tbl == "tenants" and col == "source":
                    source_added = True
        # 邮箱全局唯一（不区分大小写；空邮箱不参与唯一约束）
        try:
            m.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_uniq ON users(lower(email)) WHERE email <> ''")
        except DBError:
            pass
        # 历史企业来源回填：仅在首次新增 source 列时执行一次，避免后续编辑备注改变来源
        if source_added:
            try:
                m.execute("UPDATE tenants SET source='self' WHERE notes LIKE '%自助注册%'")
            except DBError:
                pass
        # 历史企业：把企业联系邮箱绑定到尚未绑定邮箱的管理员账号，便于后台「发送改密链接」与自助找回密码
        try:
            _bind_legacy_admin_emails(m)
        except DBError:
            pass
        m.commit()
    finally:
        m.close()


_EMAIL_RE = re.compile(r"^[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}$")


def _bind_legacy_admin_emails(m):
    """给历史上通过平台开通、管理员未绑定邮箱的企业补绑联系邮箱（只填补空值，不覆盖已有邮箱）。"""
    rows = m.execute("SELECT id, contact_email FROM tenants WHERE contact_email IS NOT NULL AND contact_email<>''").fetchall()
    for t in rows:
        em = (t["contact_email"] or "").strip().lower()
        if not em or len(em) > 120 or ".." in em or not _EMAIL_RE.match(em):
            continue
        adm = m.execute(
            "SELECT id FROM users WHERE tenant_id=? AND role='admin' AND (email IS NULL OR email='') "
            "ORDER BY id LIMIT 1", (t["id"],)).fetchone()
        if not adm:
            continue
        if m.execute("SELECT 1 FROM users WHERE email<>'' AND lower(email)=? AND id<>?", (em, adm["id"])).fetchone():
            continue
        m.execute("UPDATE users SET email=?, email_verified=1, updated_at=? WHERE id=?",
                  (em, now(), adm["id"]))


def init_db():
    if IS_MYSQL:
        from . import mysql_init
        return mysql_init.init_mysql()
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(TENANTS_DIR, exist_ok=True)
    ready = _master_ready()
    if not ready:
        m = _sqlite(MASTER_DB_PATH)
        m.executescript(MASTER_SCHEMA)
        m.close()
        if _is_legacy_single_db(LEGACY_DB_PATH):
            _migrate_legacy(LEGACY_DB_PATH)
    _ensure_master_columns()
    _ensure_superadmin()
    m = master_connect()
    n_tenants = m.execute("SELECT COUNT(*) c FROM tenants").fetchone()["c"]
    m.close()
    if n_tenants == 0:
        _create_default_tenant()
    _ensure_tenant_dbs()
