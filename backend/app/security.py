"""安全基础设施（防入侵与审计加固）。

- 安全事件日志：登录成功/失败、锁定、两步验证、来源校验拦截、限流、平台敏感操作等，写入主库 security_events
- 接口限流：按客户端 IP 的滑动窗口限流（本机 / 测试客户端不限制，便于本地开发与自动化测试）
- 登录 IP 级防爆破：同一 IP 跨账号连续失败达到阈值后临时封禁，防止撞库 / 密码喷洒
- 请求来源校验：对会改变状态的请求校验 Origin / Sec-Fetch-Site，配合 SameSite Cookie 形成 CSRF 纵深防御
- 两步验证（TOTP，RFC 6238，纯标准库实现）+ 一次性备用码
- CSV 导出单元格清洗（防公式注入）
"""
import base64
import hashlib
import hmac
import os
import re
import secrets
import struct
import threading
import time
from datetime import datetime
from urllib.parse import quote, urlparse

from . import db

# ---------------- 客户端识别 ----------------
def client_ip(request) -> str:
    """客户端 IP。X-Forwarded-For 取最右一段（由最近的可信代理写入），避免客户端伪造首段绕过限流。"""
    if request is None:
        return ""
    xff = request.headers.get("x-forwarded-for") or ""
    parts = [p.strip() for p in xff.split(",") if p.strip()]
    if parts:
        return parts[-1]
    return (request.client.host if request.client else "") or ""


_LOOPBACK_RE = re.compile(r"^(127\.|::1$|localhost$|testclient$)")


def is_local_ip(ip: str) -> bool:
    ip = (ip or "").strip().lower()
    return bool(_LOOPBACK_RE.match(ip)) or ip in ("", "0.0.0.0", "::")


# ---------------- 安全事件 ----------------
_SAFE_DETAIL_RE = re.compile(r"(sk-[A-Za-z0-9]{4})[A-Za-z0-9\-_]+")


def scrub(text: str) -> str:
    """避免任何疑似 API Key 的片段进入安全日志。"""
    return _SAFE_DETAIL_RE.sub(r"\1****", str(text or ""))


def log_event(kind: str, detail: str = "", request=None, username: str = "",
              tenant_code: str = "", severity: str = "info"):
    """记录一条安全事件；任何异常都不影响主流程。"""
    try:
        ip = client_ip(request) if request is not None else ""
        ua = ((request.headers.get("user-agent") or "") if request is not None else "")[:180]
        m = db.master_connect()
        m.execute(
            "INSERT INTO security_events(created_at,kind,severity,ip,username,tenant_code,detail,ua) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (db.now(), (kind or "")[:40], (severity or "info")[:16], (ip or "")[:64],
             (username or "")[:64], (tenant_code or "")[:40], scrub(detail)[:400], ua))
        m.commit()
        m.close()
    except Exception:
        pass


def list_events(limit: int = 100, kind: str = "", q: str = "", severity: str = "") -> list:
    try:
        limit = max(1, min(int(limit or 100), 500))
    except (TypeError, ValueError):
        limit = 100
    where, args = [], []
    if kind:
        where.append("kind=?"); args.append(kind.strip()[:40])
    if severity:
        where.append("severity=?"); args.append(severity.strip()[:16])
    if q:
        like = "%" + q.strip()[:80] + "%"
        where.append("(detail LIKE ? OR username LIKE ? OR ip LIKE ? OR tenant_code LIKE ?)")
        args.extend([like, like, like, like])
    sql = "SELECT * FROM security_events"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    out = []
    try:
        m = db.master_connect()
        rows = m.execute(sql, tuple(args)).fetchall()
        m.close()
        out = [dict(r) for r in rows]
    except Exception:
        pass
    return out


def count_events_since(iso_time: str, kind: str = "") -> int:
    try:
        m = db.master_connect()
        if kind:
            n = m.execute("SELECT COUNT(*) c FROM security_events WHERE created_at>=? AND kind=?",
                          (iso_time, kind)).fetchone()["c"]
        else:
            n = m.execute("SELECT COUNT(*) c FROM security_events WHERE created_at>=?", (iso_time,)).fetchone()["c"]
        m.close()
        return int(n or 0)
    except Exception:
        return 0


# ---------------- 接口限流（按 IP 滑动窗口） ----------------
_rl_lock = threading.Lock()
_rl_hits: dict = {}
_rl_logged: dict = {}
RL_LIMIT = int(os.getenv("AL_RATE_LIMIT_PER_MIN", "600") or 600)
RL_WINDOW = 60


def api_rate_limited(request) -> bool:
    """全局 /api 限流：同一 IP 每分钟最多 RL_LIMIT 次请求；本机与测试客户端不限制。"""
    if RL_LIMIT <= 0:
        return False
    ip = client_ip(request)
    if is_local_ip(ip):
        return False
    now = time.time()
    key = ip
    with _rl_lock:
        if len(_rl_hits) > 5000:
            for k in [k for k, v in _rl_hits.items() if not any(now - t < RL_WINDOW for t in v)]:
                _rl_hits.pop(k, None)
                _rl_logged.pop(k, None)
        hits = [t for t in _rl_hits.get(key, []) if now - t < RL_WINDOW]
        hits.append(now)
        _rl_hits[key] = hits
        over = len(hits) > RL_LIMIT
        should_log = over and (now - _rl_logged.get(key, 0) > 60)
        if should_log:
            _rl_logged[key] = now
    if over and should_log:
        log_event("rate_limited", f"IP 请求过于频繁（{RL_LIMIT} 次/分钟），已返回 429",
                  request=request, severity="warning")
    return over


# ---------------- 登录 IP 级防爆破 ----------------
IP_MAX_FAILS = int(os.getenv("AL_LOGIN_IP_MAX_FAILS", "30") or 30)
IP_WINDOW = 600
IP_LOCK_SECONDS = int(os.getenv("AL_LOGIN_IP_LOCK_SECONDS", "600") or 600)
_login_lock = threading.Lock()
_login_ip: dict = {}


def login_ip_blocked(ip: str) -> int:
    """返回该 IP 剩余封禁秒数（0 表示未封禁）。本机 / 测试客户端不封禁。"""
    if is_local_ip(ip):
        return 0
    now = time.time()
    with _login_lock:
        rec = _login_ip.get(ip)
        if not rec:
            return 0
        if rec.get("lock_until", 0) > now:
            return int(rec["lock_until"] - now) + 1
        return 0


def note_login_fail(ip: str) -> int:
    """记录一次登录失败；达到阈值后封禁该 IP，返回剩余封禁秒数（0 表示未封禁）。"""
    if is_local_ip(ip):
        return 0
    now = time.time()
    with _login_lock:
        if len(_login_ip) > 5000:
            for k in [k for k, v in _login_ip.items()
                      if v.get("lock_until", 0) <= now and not any(now - t < IP_WINDOW for t in v.get("fails", []))]:
                _login_ip.pop(k, None)
        rec = _login_ip.setdefault(ip, {"fails": [], "lock_until": 0})
        if rec["lock_until"] > now:
            return int(rec["lock_until"] - now) + 1
        rec["fails"] = [t for t in rec["fails"] if now - t < IP_WINDOW]
        rec["fails"].append(now)
        if len(rec["fails"]) >= IP_MAX_FAILS:
            rec["lock_until"] = now + IP_LOCK_SECONDS
            rec["fails"] = []
            return IP_LOCK_SECONDS
        return 0


def clear_login_ip(ip: str):
    with _login_lock:
        _login_ip.pop(ip, None)


# ---------------- 请求来源校验（CSRF 纵深防御） ----------------
def allowed_origins() -> list:
    raw = os.getenv("AL_ALLOWED_ORIGINS") or "https://your-domain.example.com"
    return [o.strip().lower().rstrip("/") for o in raw.split(",") if o.strip()]


def _origin_host(origin: str) -> str:
    try:
        p = urlparse(origin)
        return (p.netloc or "").lower()
    except Exception:
        return ""


def origin_allowed(request) -> bool:
    """会改变状态的 /api 请求：若浏览器带了 Origin，必须同源或在白名单内；Sec-Fetch-Site=cross-site 一律拒绝。"""
    sfs = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sfs == "cross-site":
        return False
    origin = (request.headers.get("origin") or "").strip().lower().rstrip("/")
    if not origin:
        return True
    if origin == "null":
        return False
    if origin in allowed_origins():
        return True
    netloc = _origin_host(origin)
    if not netloc:
        return False
    hosts = set()
    for h in (request.headers.get("host"), request.headers.get("x-forwarded-host")):
        if h:
            hosts.add(h.split(",")[0].strip().lower())
    base = (os.getenv("AL_PUBLIC_BASE_URL") or "").strip().lower().rstrip("/")
    if base:
        hosts.add(_origin_host(base))
    if netloc in hosts:
        return True
    host_only = netloc.split(":")[0]
    return any(host_only == (x.split(":")[0]) for x in hosts if x)


# ---------------- 两步验证（TOTP，RFC 6238） ----------------
TOTP_PERIOD = 30
TOTP_DIGITS = 6
TOTP_ISSUER = "AutoLeads AI"


def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _b32decode(secret: str) -> bytes:
    s = re.sub(r"[^A-Z2-7]", "", (secret or "").upper())
    s += "=" * ((8 - len(s) % 8) % 8)
    return base64.b32decode(s)


def totp_at(secret: str, step: int) -> str:
    key = _b32decode(secret)
    digest = hmac.new(key, struct.pack(">Q", int(step)), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF) % (10 ** TOTP_DIGITS)
    return str(code).zfill(TOTP_DIGITS)


def totp_step_now() -> int:
    return int(time.time()) // TOTP_PERIOD


def totp_verify(secret: str, code: str, last_step: int = 0, window: int = 1) -> int:
    """校验 6 位动态码，返回匹配的时间步（用于防重放）；失败返回 0。"""
    code = re.sub(r"\s+", "", str(code or ""))
    if not re.fullmatch(r"\d{6}", code) or not secret:
        return 0
    now_step = totp_step_now()
    for step in range(now_step - window, now_step + window + 1):
        if step <= int(last_step or 0):
            continue
        try:
            expect = totp_at(secret, step)
        except Exception:
            return 0
        if hmac.compare_digest(expect, code):
            return step
    return 0


def otpauth_uri(secret: str, account: str, issuer: str = TOTP_ISSUER) -> str:
    label = quote(f"{issuer}:{account}", safe="")
    return (f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer)}"
            f"&algorithm=SHA1&digits={TOTP_DIGITS}&period={TOTP_PERIOD}")


BACKUP_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def generate_backup_codes(n: int = 8) -> list:
    """生成一次性备用码（格式 XXXX-XXXX）。"""
    out = []
    for _ in range(n):
        raw = "".join(secrets.choice(BACKUP_ALPHABET) for _ in range(8))
        out.append(raw[:4] + "-" + raw[4:])
    return out


def normalize_backup_code(code: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(code or "").upper())


def hash_backup_code(user_id: int, code: str) -> str:
    norm = normalize_backup_code(code)
    return hashlib.sha256(f"al-backup|{int(user_id)}|{norm}".encode("utf-8")).hexdigest()


def random_password(length: int = 12) -> str:
    """生成随机初始密码（同时包含字母与数字，剔除易混淆字符）。"""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"
    while True:
        pw = "".join(secrets.choice(alphabet) for _ in range(max(10, length)))
        if re.search(r"[A-Za-z]", pw) and re.search(r"\d", pw):
            return pw


# ---------------- CSV 输出安全 ----------------
def csv_safe(v):
    """防 Excel 公式注入：以 = + - @ 开头的内容前加单引号。"""
    if v is None:
        return ""
    s = str(v)
    if s[:1] in ("=", "+", "-", "@") or s[:1] in ("\t", "\r"):
        return "'" + s
    return s


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")
