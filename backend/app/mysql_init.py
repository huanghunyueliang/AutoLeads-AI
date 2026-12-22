"""MySQL 初始化：创建库、建表、初始化平台账号与租户业务库。

使用方式（任选其一）：
1. 环境变量 AL_DB_BACKEND=mysql + AL_MYSQL_*，启动应用时自动初始化（等价于 db.init_db()）
2. 命令行显式初始化：
   python backend/init_mysql.py --host 127.0.0.1 --user root --password xxx --database autoleads_master

隔离模型：主库 autoleads_master 存控制面；每租户独立 database（默认 al_tenant_<id>）存业务表，
与 SQLite 的「master.db + tenants/tenant_<id>.db」一一对应，租户之间仍为物理隔离。
"""
import json
import os
import re
import sys

from . import mysql_adapter

MYSQL_TABLE_OPTIONS = " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"
# 旧库补列之后再创建的索引（依赖 lead_id / email 等后补列）
TENANT_EXTRA_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_replies_lead ON replies(lead_id);
CREATE INDEX IF NOT EXISTS idx_orders_lead ON orders(lead_id);
CREATE INDEX IF NOT EXISTS idx_sent_lead ON sent_emails(lead_id);
CREATE INDEX IF NOT EXISTS idx_leads_email ON leads(email);
"""


def env_config(**overrides):
    """合并环境变量与命令行覆盖，并写回 os.environ 供后续 db 连接使用。"""
    cfg = mysql_adapter.config()
    for k, v in overrides.items():
        if v is not None and v != "":
            cfg[k] = v
    os.environ["AL_DB_BACKEND"] = "mysql"
    os.environ["AL_MYSQL_HOST"] = str(cfg["host"])
    os.environ["AL_MYSQL_PORT"] = str(cfg["port"])
    os.environ["AL_MYSQL_USER"] = str(cfg["user"])
    os.environ["AL_MYSQL_PASSWORD"] = str(cfg["password"])
    os.environ["AL_MYSQL_DATABASE"] = mysql_adapter._safe_db_name(cfg["database"])
    os.environ["AL_MYSQL_PREFIX"] = str(cfg["prefix"])
    return cfg


def _server_conn(**overrides):
    """连到 MySQL 服务（不指定 database），用于 CREATE DATABASE。"""
    cfg = env_config(**overrides)
    p = mysql_adapter._pymysql()
    kw = {
        "host": cfg["host"], "port": int(cfg["port"]),
        "user": cfg["user"], "password": cfg["password"],
        "charset": cfg["charset"], "autocommit": True, "connect_timeout": 10,
    }
    if cfg.get("unix_socket"):
        kw["unix_socket"] = cfg["unix_socket"]
    return mysql_adapter.MySQLConnection(p.connect(**kw))


def ensure_database(conn, db_name: str):
    name = mysql_adapter._safe_db_name(db_name)
    conn.execute(f"CREATE DATABASE IF NOT EXISTS `{name}` "
                 "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")


def _columns(conn, table: str):
    return {r["name"] for r in conn.execute(
        "SELECT COLUMN_NAME AS name FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s", (table,)).fetchall()}


def _tables(conn):
    return {r["name"] for r in conn.execute(
        "SELECT TABLE_NAME AS name FROM information_schema.TABLES "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_TYPE='BASE TABLE'").fetchall()}


def _indexes(conn, table: str):
    return {r["name"] for r in conn.execute(
        "SELECT DISTINCT INDEX_NAME AS name FROM information_schema.STATISTICS "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s", (table,)).fetchall()}


def _ensure_master_columns(m):
    """补齐旧版主库缺失的表与列（新库已由 schema 覆盖，此处幂等）。"""
    from . import db
    m.executescript(db.MASTER_SCHEMA)
    adds = (
        ("sessions", "impersonate_tenant", "BIGINT DEFAULT 0"),
        ("users", "email", "VARCHAR(255) DEFAULT ''"),
        ("users", "email_verified", "BIGINT DEFAULT 0"),
        ("users", "disabled", "BIGINT DEFAULT 0"),
        ("users", "totp_secret", "VARCHAR(255) DEFAULT ''"),
        ("users", "totp_enabled", "BIGINT DEFAULT 0"),
        ("users", "totp_last_step", "BIGINT DEFAULT 0"),
        ("users", "totp_fail_count", "BIGINT DEFAULT 0"),
        ("tenants", "source", "VARCHAR(64) DEFAULT 'platform'"),
        ("tenants", "ai_trial_limit", "BIGINT DEFAULT 0"),
        ("tenants", "subscription_started_at", "VARCHAR(64) DEFAULT ''"),
        ("tenants", "subscription_expires_at", "VARCHAR(64) DEFAULT ''"),
        ("tenants", "ai_period_start", "VARCHAR(64) DEFAULT ''"),
        ("tenants", "last_reminder_at", "VARCHAR(64) DEFAULT ''"),
    )
    for tbl, col, ddl in adds:
        if tbl in _tables(m) and col not in _columns(m, tbl):
            m.execute(f"ALTER TABLE `{tbl}` ADD COLUMN `{col}` {ddl}")
    if "users" in _tables(m) and "idx_users_email_uniq" not in _indexes(m, "users"):
        # MySQL 不支持 SQLite 的部分唯一索引；用生成列模拟「非空邮箱全局唯一」
        cols = _columns(m, "users")
        if "email_active" not in cols:
            m.execute("ALTER TABLE users ADD COLUMN email_active VARCHAR(255) "
                      "GENERATED ALWAYS AS (IF(email IS NULL OR email='', NULL, LOWER(email))) STORED")
        try:
            m.execute("CREATE UNIQUE INDEX idx_users_email_uniq ON users(email_active)")
        except Exception:
            pass
    if "tenants" in _tables(m) and "source" in _columns(m, "tenants"):
        try:
            m.execute("UPDATE tenants SET source='self' WHERE notes LIKE '%自助注册%' AND source='platform'")
        except Exception:
            pass
    m.commit()


def _ensure_superadmin(m):
    from . import db, auth
    row = m.execute("SELECT id FROM users WHERE tenant_id=0 AND role='superadmin' LIMIT 1").fetchone()
    if not row:
        ts = db.now()
        m.execute("INSERT INTO users(tenant_id,username,password_hash,role,display_name,must_change_pw,created_at,updated_at) "
                  "VALUES(0,?,?,?, ?,1,?,?)",
                  (auth.SUPER_USERNAME, auth.hash_password(auth.DEFAULT_SUPER_PASSWORD), "superadmin",
                   "平台管理员", ts, ts))
        m.commit()


def _create_default_tenant(m):
    from . import db, auth
    ts = db.now()
    cur = m.execute(
        "INSERT INTO tenants(code,name,status,plan,contact,contact_email,notes,max_users,daily_send_limit,created_at,updated_at) "
        "VALUES(?,?,'active','standard','','','默认企业，可在平台控制台修改或停用',20,0,?,?)",
        ("default", "默认企业", ts, ts))
    tid = cur.lastrowid
    m.execute("INSERT INTO users(tenant_id,username,password_hash,role,display_name,must_change_pw,created_at,updated_at) "
              "VALUES(?,?,?,?, ?,1,?,?)",
              (tid, auth.DEFAULT_USERNAME, auth.hash_password(auth.DEFAULT_PASSWORD), "admin", "企业管理员", ts, ts))
    m.commit()
    return tid


def init_tenant_db(tenant_id, blank=False, company="", seed_profile=None, seed_products=None):
    """创建/补齐某租户的 MySQL 业务库，逻辑与 SQLite 版 init_tenant_db 对齐。"""
    from . import db
    db_name = mysql_adapter.tenant_database(tenant_id)
    srv = _server_conn()
    try:
        ensure_database(srv, db_name)
    finally:
        srv.close()
    conn = mysql_adapter.connect_mysql(db_name)
    try:
        conn.executescript(db.TENANT_SCHEMA)
        for src in ("website", "manual", "apollo", "hunter", "snov", "zerobounce"):
            conn.execute("INSERT IGNORE INTO email_source_config(source,api_key,enabled,updated_at) VALUES(?,?,1,?)",
                         (src, "", db.now()))
        # 兼容从 SQLite 迁移过来的旧表结构
        col_adds = (
            ("leads", (("source_detail", "VARCHAR(1000) DEFAULT ''"), ("source_url", "VARCHAR(1000) DEFAULT ''"),
                       ("email", "VARCHAR(255) DEFAULT ''"), ("email_source", "VARCHAR(255) DEFAULT ''"),
                       ("email_source_url", "VARCHAR(1000) DEFAULT ''"), ("email_confidence", "BIGINT DEFAULT 0"),
                       ("email_verification", "VARCHAR(64) DEFAULT ''"), ("updated_at", "VARCHAR(64) DEFAULT ''"),
                       ("contact_name", "VARCHAR(255) DEFAULT ''"), ("contact_position", "VARCHAR(255) DEFAULT ''"),
                       ("stage", "VARCHAR(32) DEFAULT 'new'"), ("owner", "VARCHAR(255) DEFAULT ''"),
                       ("tags", "VARCHAR(1000) DEFAULT ''"), ("converted", "BIGINT DEFAULT 0"),
                       ("converted_at", "VARCHAR(64) DEFAULT ''"), ("ai_mode", "VARCHAR(32) DEFAULT 'ai'"),
                       ("phone", "VARCHAR(128) DEFAULT ''"), ("whatsapp", "VARCHAR(128) DEFAULT ''"),
                       ("linkedin", "VARCHAR(512) DEFAULT ''"), ("contact_form", "VARCHAR(512) DEFAULT ''"),
                       ("channel_source_url", "VARCHAR(1000) DEFAULT ''"))),
            ("campaigns", (("result", "LONGTEXT"), ("error", "LONGTEXT"))),
            ("products", (("price", "DOUBLE DEFAULT 0"), ("currency", "VARCHAR(16) DEFAULT 'USD'"),
                          ("moq", "BIGINT DEFAULT 0"), ("lead_time", "VARCHAR(64) DEFAULT ''"))),
            ("replies", (("auto_status", "VARCHAR(64) DEFAULT ''"), ("handoff_reason", "VARCHAR(512) DEFAULT ''"),
                         ("auto_at", "VARCHAR(64) DEFAULT ''"))),
        )
        existing = _tables(conn)
        for tbl, cols in col_adds:
            if tbl not in existing:
                continue
            have = _columns(conn, tbl)
            for col, ddl in cols:
                if col not in have:
                    conn.execute(f"ALTER TABLE `{tbl}` ADD COLUMN `{col}` {ddl}")
        for tbl in ("replies", "orders", "sent_emails"):
            if tbl in existing and "lead_id" not in _columns(conn, tbl):
                conn.execute(f"ALTER TABLE `{tbl}` ADD COLUMN lead_id BIGINT")
        conn.executescript(TENANT_EXTRA_INDEXES)
        conn.commit()
        # 数据清洗与归属回填（与 SQLite 版一致）
        conn.execute("UPDATE leads SET updated_at=created_at WHERE updated_at IS NULL OR updated_at=''")
        conn.execute("UPDATE leads SET stage='new' WHERE stage IS NULL OR stage=''")
        conn.execute("UPDATE leads SET email='', email_source='', email_source_url='' "
                     "WHERE email_source LIKE '%推测%' OR email_source LIKE '%按域名%' OR email_source LIKE '%猜测%'")
        conn.execute(
            "INSERT IGNORE INTO lead_contacts(lead_id,email,role,name,position,confidence,verification_status,"
            "source,source_url,created_at,updated_at) "
            "SELECT id,lower(email),'primary',contact_name,contact_position,email_confidence,email_verification,"
            "email_source,email_source_url,COALESCE(NULLIF(updated_at,''),created_at),COALESCE(NULLIF(updated_at,''),created_at) "
            "FROM leads WHERE COALESCE(email,'')<>'' AND (email_source IS NULL OR email_source NOT LIKE '%推测%')")
        conn.execute("UPDATE lead_contacts SET role='secondary' WHERE role='primary' AND id NOT IN "
                     "(SELECT min_id FROM (SELECT MIN(id) AS min_id FROM lead_contacts WHERE role='primary' GROUP BY lead_id) x)")
        conn.commit()
        db.backfill_lead_links(conn)
        db.backfill_customers(conn)
        if conn.execute("SELECT COUNT(*) c FROM profile").fetchone()["c"] == 0:
            data = db.blank_profile(company) if blank else (seed_profile or db.blank_profile(company))
            conn.execute("INSERT INTO profile(id,data,updated_at) VALUES(1,?,?)",
                         (json.dumps(data, ensure_ascii=False), db.now()))
        if conn.execute("SELECT COUNT(*) c FROM products").fetchone()["c"] == 0 and not blank:
            for em, name, desc, cat in (seed_products or db.SEED_PRODUCTS):
                conn.execute("INSERT INTO products(emoji,name,description,category,created_at) VALUES(?,?,?,?,?)",
                             (em, name, desc, cat, db.now()))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_mysql(seed=True, **overrides):
    """完整初始化：建主库与控制面表 → 超管 → 默认企业 → 所有租户业务库。"""
    from . import db
    cfg = env_config(**overrides)
    server = _server_conn()
    try:
        ensure_database(server, cfg["database"])
    finally:
        server.close()
    m = mysql_adapter.connect_mysql(cfg["database"])
    try:
        _ensure_master_columns(m)
        _ensure_superadmin(m)
        rows = m.execute("SELECT id FROM tenants ORDER BY id").fetchall()
        if not rows and seed:
            tid = _create_default_tenant(m)
        else:
            tid = None
        tenant_ids = [r["id"] for r in rows] + ([tid] if tid else [])
    finally:
        m.close()
    for tid in tenant_ids:
        init_tenant_db(tid, blank=True)
    return {"backend": "mysql", "master": cfg["database"], "tenants": tenant_ids,
            "prefix": cfg["prefix"], "host": cfg["host"], "port": cfg["port"]}


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="初始化 AutoLeads AI 的 MySQL 数据库")
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--user", default=None)
    ap.add_argument("--password", default=None)
    ap.add_argument("--database", default=None, help="主库名，默认 autoleads_master")
    ap.add_argument("--prefix", default=None, help="租户库前缀，默认 al_")
    ap.add_argument("--no-seed", action="store_true", help="不创建默认企业与管理员账号")
    args = ap.parse_args(argv)
    try:
        info = init_mysql(seed=not args.no_seed, host=args.host, port=args.port, user=args.user,
                          password=args.password, database=args.database, prefix=args.prefix)
    except Exception as e:
        print(f"[失败] MySQL 初始化未完成：{e}", file=sys.stderr)
        return 1
    print(f"[完成] MySQL 初始化成功：主库 {info['master']}，租户库 {info['tenants']}，"
          f"地址 {info['host']}:{info['port']}")
    print("后续启动平台请设置环境变量 AL_DB_BACKEND=mysql（脚本会自动读取 .env 中的 AL_MYSQL_*）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
