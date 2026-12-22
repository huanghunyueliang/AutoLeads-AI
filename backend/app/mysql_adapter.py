"""MySQL 可选后端适配层（sqlite3 风格接口 + SQL/DDL 方言转译）。

设计目标：
- 业务代码继续写 SQLite 风格的 `?` 占位符、INSERT OR IGNORE、ON CONFLICT 等，
  由本模块在连接层转译为 MySQL 方言，避免改动数百处业务 SQL。
- 租户物理隔离沿用现有模型：主库一个 database，每租户一个独立 database
  （默认 autoleads_master + al_tenant_<id>），业务 SQL 无需加 tenant_id 条件。
- 默认后端仍是 SQLite；仅当 AL_DB_BACKEND=mysql 时启用本模块。
"""
import os
import re

try:
    import pymysql
except ImportError:  # 未安装时仅在切换 mysql 后端才报错，不影响默认 SQLite 运行
    pymysql = None

from . import envcfg

# 项目根目录 .env 在 main.py 导入前加载；独立脚本调用时这里兜底加载一次
envcfg.load_env(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), ".env"))


class MySQLUnavailable(RuntimeError):
    pass


def _pymysql():
    if pymysql is None:
        raise MySQLUnavailable("未安装 pymysql，请执行：pip install \"pymysql>=1.1\"")
    return pymysql


def backend() -> str:
    return (os.getenv("AL_DB_BACKEND") or "sqlite").strip().lower()


def is_mysql() -> bool:
    return backend() in ("mysql", "mariadb")


def config() -> dict:
    """读取 MySQL 连接配置；所有参数均可用环境变量覆盖。"""
    try:
        port = int(os.getenv("AL_MYSQL_PORT") or "3306")
    except ValueError:
        port = 3306
    return {
        "host": os.getenv("AL_MYSQL_HOST") or "127.0.0.1",
        "port": port,
        "user": os.getenv("AL_MYSQL_USER") or "root",
        "password": os.getenv("AL_MYSQL_PASSWORD") or "",
        "database": os.getenv("AL_MYSQL_DATABASE") or "autoleads_master",
        "prefix": os.getenv("AL_MYSQL_PREFIX") or "al_",
        "charset": os.getenv("AL_MYSQL_CHARSET") or "utf8mb4",
        "unix_socket": os.getenv("AL_MYSQL_UNIX_SOCKET") or None,
    }


def master_database() -> str:
    return _safe_db_name(config()["database"])


def tenant_database(tenant_id) -> str:
    return _safe_db_name(f"{config()['prefix']}tenant_{int(tenant_id)}")


def _safe_db_name(name: str) -> str:
    s = str(name or "").strip().lower()
    if not re.match(r"^[a-z0-9_]{1,64}$", s):
        raise ValueError(f"非法 MySQL 数据库名：{name}")
    return s


def connect_mysql(database: str = None, autocommit: bool = False):
    """建立 pymysql 连接并包成 sqlite3 风格对象。"""
    p = _pymysql()
    cfg = config()
    kw = {
        "host": cfg["host"],
        "port": cfg["port"],
        "user": cfg["user"],
        "password": cfg["password"],
        "charset": cfg["charset"],
        "autocommit": autocommit,
        "cursorclass": p.cursors.Cursor,
        "connect_timeout": 10,
        "read_timeout": 60,
        "write_timeout": 60,
    }
    if cfg["unix_socket"]:
        kw["unix_socket"] = cfg["unix_socket"]
    db_name = database if database is not None else master_database()
    if db_name:
        kw["database"] = _safe_db_name(db_name)
    return MySQLConnection(p.connect(**kw))


# ---------------- 词法安全的方言转译 ----------------
def _split_literals(sql: str):
    """切分 SQL：单引号/双引号/反引号包裹的内容标记为字面量，不参与关键字替换。"""
    out, buf, in_lit, quote = [], [], False, ""
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if not in_lit:
            if ch in ("'", '"', "`"):
                if buf:
                    out.append(("".join(buf), False))
                    buf = []
                in_lit, quote = True, ch
                buf.append(ch)
            else:
                buf.append(ch)
        else:
            buf.append(ch)
            if ch == quote:
                if i + 1 < n and sql[i + 1] == quote:
                    buf.append(sql[i + 1])
                    i += 2
                    continue
                in_lit = False
                out.append(("".join(buf), True))
                buf = []
        i += 1
    if buf:
        out.append(("".join(buf), in_lit))
    return out


_RE_INSERT_IGNORE = re.compile(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", re.I)
_RE_INSERT_REPLACE = re.compile(r"\bINSERT\s+OR\s+REPLACE\s+INTO\b", re.I)
_RE_CONFLICT_UPDATE = re.compile(r"\bON\s+CONFLICT\s*\([^)]*\)\s*DO\s+UPDATE\s+SET\b", re.I)
_RE_CONFLICT_NOTHING = re.compile(r"\bON\s+CONFLICT\s*\([^)]*\)\s*DO\s+NOTHING\b", re.I)
_RE_EXCLUDED = re.compile(r"\bexcluded\.([A-Za-z_]\w*)\b", re.I)
_RE_IF_NOT_EXISTS = re.compile(r"\bCREATE\s+(UNIQUE\s+)?INDEX\s+IF\s+NOT\s+EXISTS\b", re.I)
_RE_AUTOINC = re.compile(r"\bAUTOINCREMENT\b", re.I)
_RE_PRAGMA_TABLE = re.compile(r"^\s*PRAGMA\s+table_info\(\s*['\"]?([A-Za-z_]\w*)['\"]?\s*\)\s*$", re.I)
_RE_BEGIN_IMMEDIATE = re.compile(r"\bBEGIN\s+IMMEDIATE\b", re.I)
_RE_ALTER_TEXT_DEFAULT = re.compile(
    r"\bTEXT\s+DEFAULT\s+('(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|[^\s,]+)", re.I
)


def _translate_plain(seg: str) -> str:
    seg = _RE_BEGIN_IMMEDIATE.sub("START TRANSACTION", seg)
    seg = _RE_INSERT_IGNORE.sub("INSERT IGNORE INTO", seg)
    seg = _RE_INSERT_REPLACE.sub("REPLACE INTO", seg)
    seg = _RE_CONFLICT_UPDATE.sub("ON DUPLICATE KEY UPDATE", seg)
    seg = _RE_CONFLICT_NOTHING.sub("", seg)
    if "ON DUPLICATE KEY UPDATE" in seg.upper():
        seg = _RE_EXCLUDED.sub(lambda m: f"VALUES({m.group(1)})", seg)
    seg = _RE_IF_NOT_EXISTS.sub(lambda m: "CREATE " + (m.group(1) or "") + "INDEX", seg)
    seg = _RE_AUTOINC.sub("", seg)
    # MySQL 8 的 TEXT 不能像 SQLite 一样直接带字面量 DEFAULT；旧库补列统一改为 VARCHAR。
    if re.match(r"^\s*ALTER\s+TABLE\b", seg, re.I):
        seg = _RE_ALTER_TEXT_DEFAULT.sub(lambda m: "VARCHAR(1000) DEFAULT " + m.group(1), seg)
    seg = seg.replace("?", "%s")
    return seg


def translate_named_params(sql: str) -> str:
    """SQLite 的 :name 命名参数转 MySQL 的 %(name)s；跳过字符串字面量。"""
    out, buf, in_lit, quote = [], [], False, ""
    i, n = 0, len(sql or "")
    while i < n:
        ch = sql[i]
        if in_lit:
            buf.append(ch)
            if ch == quote:
                if i + 1 < n and sql[i + 1] == quote:
                    buf.append(sql[i + 1])
                    i += 2
                    continue
                in_lit = False
        else:
            if ch in ("'", '"', "`"):
                in_lit, quote = True, ch
                buf.append(ch)
            elif ch == ":" and i + 1 < n and re.match(r"[A-Za-z_]", sql[i + 1]):
                m = re.match(r":([A-Za-z_]\w*)", sql[i:])
                if m:
                    buf.append("%(" + m.group(1) + ")s")
                    i += len(m.group(0))
                    continue
                buf.append(ch)
            else:
                buf.append(ch)
        i += 1
    return "".join(buf)


def translate_sql(sql: str, escape_percent: bool = False) -> str:
    """把单条 SQLite DML/简单 DDL 转成 MySQL 方言。

    escape_percent：带参数执行时 pymysql 会对整条 SQL 再做一次 `%` 格式化，
    因此字符串字面量里的 `%`（如 LIKE 'https://hunter.io/%'）必须转义成 `%%`，
    否则会抛 ValueError: unsupported format character。
    """
    if not sql:
        return sql
    # ALTER 的默认值可能被字面量切分，先整句转换 TEXT DEFAULT，再按词法安全切分。
    if re.match(r"^\s*ALTER\s+TABLE\b", sql, re.I):
        sql = _RE_ALTER_TEXT_DEFAULT.sub(lambda m: "VARCHAR(1000) DEFAULT " + m.group(1), sql)
    parts = _split_literals(sql)
    if escape_percent:
        return "".join(p.replace("%", "%%") if is_lit else _translate_plain(p) for p, is_lit in parts)
    return "".join(p if is_lit else _translate_plain(p) for p, is_lit in parts)


def split_statements(sql: str):
    """按分号拆语句，忽略字符串字面量内的分号与 -- 行注释。"""
    stmts, buf, in_lit, quote = [], [], False, ""
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if in_lit:
            buf.append(ch)
            if ch == quote:
                if i + 1 < n and sql[i + 1] == quote:
                    buf.append(sql[i + 1])
                    i += 2
                    continue
                in_lit = False
        else:
            if ch in ("'", '"', "`"):
                in_lit, quote = True, ch
                buf.append(ch)
            elif ch == "-" and i + 1 < n and sql[i + 1] == "-":
                while i < n and sql[i] != "\n":
                    i += 1
                continue
            elif ch == ";":
                s = "".join(buf).strip()
                if s:
                    stmts.append(s)
                buf = []
            else:
                buf.append(ch)
        i += 1
    s = "".join(buf).strip()
    if s:
        stmts.append(s)
    return stmts


# MySQL 中不能带 DEFAULT 的 TEXT 类长字段（CREATE TABLE 中这些列去掉 DEFAULT，保留 NOT NULL）
LONGTEXT_COLUMNS = {
    "data", "payload", "config", "raw_payload", "sources_json", "body_text", "body_html",
    "intro", "content", "result", "error", "detail", "notes", "summary", "draft", "versions",
    "value", "password_hash", "totp_secret", "access_token", "refresh_token", "flag",
}
_RE_CREATE_TABLE = re.compile(r"^CREATE\s+TABLE\b", re.I)
_RE_CHARSET = re.compile(r"\bENGINE\s*=|\bDEFAULT\s+CHARSET\s*=|\bCHARSET\s*=", re.I)
_RE_COLUMN_DEF = re.compile(r"^([A-Za-z_]\w*)(\s+)(INTEGER|TEXT|REAL)\b(.*)$", re.I | re.S)

# 短标识列：MySQL 索引列不能使用无前缀的 TEXT，统一用 VARCHAR(255)
SHORT_COLUMNS = {
    "email", "username", "domain", "kind", "created_at", "updated_at", "received_at",
    "last_seen_at", "last_search_at", "expires_at", "used_at", "code", "token_hash",
    "source", "status", "stage", "role", "key", "company", "website", "contact_email",
    "ip", "severity", "tenant_code", "message_id", "order_no", "purpose", "provider",
}


def _indexed_columns(sql: str):
    """两遍扫描：收集所有被 PRIMARY KEY / UNIQUE / CREATE INDEX 使用的列。"""
    out = {}
    for stmt in split_statements(sql):
        if _RE_CREATE_TABLE.match(stmt):
            tm = re.search(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z_]\w*)", stmt, re.I)
            start, end = stmt.find("("), stmt.rfind(")")
            if not tm or start < 0 or end < 0:
                continue
            tbl = tm.group(1).lower()
            for item in _split_top_level(stmt[start + 1:end]):
                if re.match(r"^(?:PRIMARY\s+KEY|UNIQUE)\b", item, re.I):
                    cm = re.search(r"\(([^)]*)\)", item)
                    if cm:
                        for part in cm.group(1).split(","):
                            col = re.sub(r"[^A-Za-z0-9_]", "", part.strip().split()[0] if part.strip() else "")
                            if col:
                                out.setdefault(tbl, set()).add(col.lower())
        else:
            im = re.match(r"^CREATE\s+(?:UNIQUE\s+)?INDEX\s+[A-Za-z_]\w*\s+ON\s+([A-Za-z_]\w*)\s*\(([^)]*)\)",
                          stmt, re.I)
            if im:
                tbl = im.group(1).lower()
                for part in im.group(2).split(","):
                    col = re.sub(r"[^A-Za-z0-9_]", "", part.strip().split()[0] if part.strip() else "")
                    if col:
                        out.setdefault(tbl, set()).add(col.lower())
    # init_tenant_db 中单独补建的索引列
    out.setdefault("leads", set()).add("email")
    out.setdefault("replies", set()).add("lead_id")
    out.setdefault("orders", set()).add("lead_id")
    out.setdefault("sent_emails", set()).add("lead_id")
    return out


def _convert_column(line: str, indexed_cols=None) -> str:
    m = _RE_COLUMN_DEF.match(line.strip())
    if not m:
        return line
    col, sp, typ, rest = m.groups()
    typ_l = typ.lower()
    rest = _RE_AUTOINC.sub("", rest)
    if typ_l == "integer":
        new_typ = "BIGINT"
        if re.search(r"\bPRIMARY\s+KEY\b", rest, re.I) and not re.search(r"\bCHECK\s*\(", rest, re.I):
            rest = re.sub(r"\bPRIMARY\s+KEY\b", "AUTO_INCREMENT PRIMARY KEY", rest, count=1, flags=re.I)
    elif typ_l == "real":
        new_typ = "DOUBLE"
    else:  # TEXT
        rest_u = rest.upper()
        if ("PRIMARY KEY" in rest_u or "UNIQUE" in rest_u or col.lower() in SHORT_COLUMNS
                or (indexed_cols and col.lower() in indexed_cols)):
            new_typ = "VARCHAR(255)"
        elif col.lower() in LONGTEXT_COLUMNS:
            rest = re.sub(r"\s+DEFAULT\s+(?:'[^']*'|\"[^\"]*\"|\S+)", "", rest, flags=re.I)
            new_typ = "LONGTEXT"
        elif re.search(r"\bDEFAULT\s+", rest, re.I):
            new_typ = "VARCHAR(1000)"
        else:
            new_typ = "LONGTEXT"
    return f"{col}{sp}{new_typ}{rest}"


def _split_top_level(body: str):
    """按最外层逗号拆分表体，忽略字符串字面量与括号内的逗号。"""
    parts, buf, depth, in_lit, quote = [], [], 0, False, ""
    i, n = 0, len(body)
    while i < n:
        ch = body[i]
        if in_lit:
            buf.append(ch)
            if ch == quote:
                if i + 1 < n and body[i + 1] == quote:
                    buf.append(body[i + 1])
                    i += 2
                    continue
                in_lit = False
        else:
            if ch in ("'", '"', "`"):
                in_lit, quote = True, ch
                buf.append(ch)
            elif ch == "(":
                depth += 1
                buf.append(ch)
            elif ch == ")":
                depth -= 1
                buf.append(ch)
            elif ch == "," and depth == 0:
                parts.append("".join(buf).strip())
                buf = []
            else:
                buf.append(ch)
        i += 1
    last = "".join(buf).strip()
    if last:
        parts.append(last)
    return parts


def _convert_create_table(stmt: str, indexed_cols=None) -> str:
    start = stmt.find("(")
    if start < 0:
        return stmt
    depth, end, in_lit, quote = 0, -1, False, ""
    for i in range(start, len(stmt)):
        ch = stmt[i]
        if in_lit:
            if ch == quote:
                if i + 1 < len(stmt) and stmt[i + 1] == quote:
                    continue
                in_lit = False
        else:
            if ch in ("'", '"', "`"):
                in_lit, quote = True, ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    end = i
                    break
    if end < 0:
        return stmt
    head, body = stmt[:start + 1], stmt[start + 1:end]
    items = [_convert_column(p, indexed_cols) for p in _split_top_level(body)]
    new_stmt = head + "\n    " + ",\n    ".join(items) + "\n)" + stmt[end + 1:].strip()
    if not _RE_CHARSET.search(new_stmt):
        new_stmt = new_stmt.rstrip().rstrip(";") + " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"
    return new_stmt


def translate_schema(sql: str) -> str:
    """把 SQLite schema 转成 MySQL 可执行的完整脚本（多语句，分号连接）。"""
    idx = _indexed_columns(sql)
    out = []
    for stmt in split_statements(sql):
        if _RE_CREATE_TABLE.match(stmt):
            tm = re.search(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z_]\w*)", stmt, re.I)
            cols = idx.get(tm.group(1).lower()) if tm else None
            out.append(_convert_create_table(stmt, cols))
        elif re.match(r"^CREATE\s+(UNIQUE\s+)?INDEX\b", stmt, re.I):
            # MySQL 不支持部分索引（... WHERE ...），跳过由应用层保证
            if re.search(r"\bWHERE\b", stmt, re.I):
                continue
            out.append(_RE_IF_NOT_EXISTS.sub(lambda m: "CREATE " + (m.group(1) or "") + "INDEX", stmt))
        else:
            out.append(stmt)
    return ";\n".join(out)


# ---------------- sqlite3 风格连接封装 ----------------
class Row:
    """同时支持 r['col']、r[0]、keys()、dict(r) 的行对象。"""

    __slots__ = ("_columns", "_values", "_map")

    def __init__(self, columns, values):
        self._columns = tuple(columns)
        self._values = tuple(values)
        self._map = dict(zip(self._columns, self._values))

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        return self._map[key]

    def get(self, key, default=None):
        return self._map.get(key, default)

    def keys(self):
        return self._columns

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def __repr__(self):
        return f"Row({self._map!r})"


class Cursor:
    """预取结果的游标快照，行为与 sqlite3.Cursor 一致（fetchone/fetchall 可独立调用）。"""

    def __init__(self, rows=None, columns=(), lastrowid=0, rowcount=-1):
        self._rows = list(rows or [])
        self._columns = tuple(columns)
        self._pos = 0
        self.lastrowid = lastrowid
        self.rowcount = rowcount
        self.description = [(c,) for c in self._columns] if self._columns else None

    def fetchone(self):
        if self._pos >= len(self._rows):
            return None
        r = self._rows[self._pos]
        self._pos += 1
        return Row(self._columns, r)

    def fetchall(self):
        rest = self._rows[self._pos:]
        self._pos = len(self._rows)
        return [Row(self._columns, r) for r in rest]

    def close(self):
        self._rows = []
        self._pos = 0

    def __iter__(self):
        return iter(self.fetchall())


class MySQLConnection:
    """包装 pymysql.Connection，暴露 sqlite3.Connection 的最小兼容子集。"""

    def __init__(self, raw):
        self._raw = raw
        self.row_factory = Row

    @property
    def lastrowid(self):
        return self._raw.insert_id()

    def execute(self, sql, params=()):
        s = (sql or "").strip()
        has_params = bool(params)
        pragma = _RE_PRAGMA_TABLE.match(s)
        if pragma:
            tbl = pragma.group(1)
            sql = ("SELECT COLUMN_NAME AS name, DATA_TYPE AS type, IS_NULLABLE AS nullable "
                   "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s "
                   "ORDER BY ORDINAL_POSITION")
            params = (tbl,)
            has_params = True
        elif re.match(r"^SELECT\s+name\s+FROM\s+sqlite_master\b", s, re.I):
            sql = ("SELECT TABLE_NAME AS name FROM information_schema.TABLES "
                   "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_TYPE='BASE TABLE'")
            params = ()
            has_params = False
        elif re.match(r"^SELECT\s+1\s+FROM\s+sqlite_master\b", s, re.I):
            sql = "SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() LIMIT 1"
            params = ()
            has_params = False
        else:
            sql = translate_sql(s, escape_percent=has_params)
        cur = self._raw.cursor()
        try:
            if isinstance(params, dict):
                cur.execute(translate_named_params(sql), params)
            elif params:
                cur.execute(sql, tuple(params))
            else:
                cur.execute(sql)
            cols = [d[0] for d in (cur.description or [])]
            rows = cur.fetchall() if cols else []
            return Cursor(rows, cols, lastrowid=cur.lastrowid or 0, rowcount=cur.rowcount)
        finally:
            cur.close()

    def executemany(self, sql, seq):
        rows = list(seq)
        sql = translate_sql(sql, escape_percent=bool(rows))
        if rows and isinstance(rows[0], dict):
            sql = translate_named_params(sql)
        cur = self._raw.cursor()
        try:
            cur.executemany(sql, rows)
            return Cursor([], (), lastrowid=cur.lastrowid or 0, rowcount=cur.rowcount)
        finally:
            cur.close()

    def executescript(self, sql):
        """执行多语句脚本；索引存在则跳过，MySQL 不支持的语法安全忽略。"""
        for stmt in split_statements(translate_schema(sql)):
            up = stmt.upper()
            if re.match(r"^CREATE\s+(UNIQUE\s+)?INDEX\b", up):
                m = re.search(r"\bON\s+([A-Za-z_]\w*)\b", stmt, re.I)
                n = re.search(r"\bINDEX\s+([A-Za-z_]\w*)\b", stmt, re.I)
                if m and n:
                    tbl, idx = m.group(1), n.group(1)
                    exists = self.execute(
                        "SELECT 1 FROM information_schema.STATISTICS WHERE TABLE_SCHEMA=DATABASE() "
                        "AND TABLE_NAME=%s AND INDEX_NAME=%s LIMIT 1", (tbl, idx)).fetchone()
                    if exists:
                        continue
            try:
                self.execute(stmt)
            except Exception as e:
                msg = str(e).lower()
                # CREATE TABLE IF NOT EXISTS 在并发/元数据竞争下可能报错，忽略已存在类错误
                if "already exists" in msg or "1050" in msg:
                    continue
                # 旧表尚未补列时建索引会报 1072，补列后会再建一次
                if re.match(r"^CREATE\s+(UNIQUE\s+)?INDEX\b", stmt.upper()) and ("1072" in msg or "key column" in msg):
                    continue
                raise

    def commit(self):
        return self._raw.commit()

    def rollback(self):
        return self._raw.rollback()

    def close(self):
        return self._raw.close()

    def ping(self, reconnect=True):
        return self._raw.ping(reconnect=reconnect)
