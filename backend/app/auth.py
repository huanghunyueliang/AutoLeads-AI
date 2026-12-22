"""账号与登录（多租户版）。

- 主库 users 表：tenant_id=0 为平台超管（superadmin）；tenant_id>0 为各租户的企业管理员（admin）/ 成员（member）
- 登录：企业代码（租户 code，可在登录页填写或链接 ?t=code 带入）+ 用户名 + 密码；平台超管不填企业代码
- 用户名在同一租户内唯一，不同租户都可以有 admin
- 密码永不明文落库：PBKDF2-SHA256；会话令牌只存 SHA-256 摘要（主库 sessions）
- /api/* 默认全部需要登录，仅 PUBLIC_PATHS 放行；默认密码/首次登录强制改密期间仅放行改密相关接口
"""
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from . import db, mailer, platform_settings, security

router = APIRouter()

COOKIE_NAME = "al_session"
SESSION_DAYS = 7
REMEMBER_DAYS = 30
PBKDF2_ITERS = 260_000

DEFAULT_USERNAME = "admin"
DEFAULT_PASSWORD = os.getenv("AL_DEFAULT_PASSWORD", "123456")
SUPER_USERNAME = "superadmin"
DEFAULT_SUPER_PASSWORD = os.getenv("AL_SUPER_PASSWORD", "123456")

MAX_FAILS = 5
LOCK_SECONDS = 300

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{3,32}$")
TENANT_CODE_RE = re.compile(r"^[a-z0-9][a-z0-9\-_]{1,30}$")

# 无需登录即可访问的 /api 路径
PUBLIC_PATHS = {
    "/api/auth/login",
    "/api/auth/me",
    "/api/auth/logout",
    "/api/auth/register",
    "/api/auth/verify-email",
    "/api/auth/resend-verification",
    "/api/auth/forgot-password",
    "/api/auth/reset-password",
    "/api/health",
    "/api/site/config",
}

# 默认密码/首次登录强制改密期间，仍允许访问的接口（其余业务接口一律 403，必须改完密码才能用）
FORCE_CHANGE_ALLOWED = {
    "/api/auth/change-password",
    "/api/auth/me",
    "/api/auth/logout",
}

# 登录失败限流：key -> {"fails": [时间戳...], "lock_until": float}
_attempts: dict = {}

# 注册 / 邮件类接口的频率限制（单进程内存桶，防刷注册与邮件轰炸）
_throttle_lock = threading.Lock()
_throttle_buckets: dict = {}


def _throttle_hit(bucket: str, key: str, limit: int, window: int = 600):
    """窗口内超过 limit 次则 429；成功计数 +1。"""
    now = time.time()
    full_key = f"{bucket}|{key}"
    with _throttle_lock:
        if len(_throttle_buckets) > 5000:
            cut = now - 3600
            for k in [k for k, v in _throttle_buckets.items() if not any(t > cut for t in v)]:
                _throttle_buckets.pop(k, None)
        hits = [t for t in _throttle_buckets.get(full_key, []) if now - t < window]
        if len(hits) >= limit:
            _throttle_buckets[full_key] = hits
            raise HTTPException(429, "操作过于频繁，请稍后再试")
        hits.append(now)
        _throttle_buckets[full_key] = hits


# ---------------- 密码哈希 ----------------
def hash_password(password: str, salt: Optional[str] = None) -> str:
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), PBKDF2_ITERS)
    return f"pbkdf2_sha256${PBKDF2_ITERS}${salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt, digest = (stored or "").split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), int(iters))
        return hmac.compare_digest(dk.hex(), digest)
    except Exception:
        return False


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


# ---------------- 初始化（实际由 db.init_db 完成，保留兼容入口） ----------------
def ensure_seed():
    db.init_db()


# ---------------- 公共用户信息 ----------------
def _subscription_state(expires_at) -> str:
    """企业订阅状态：trial（未正式开通）/ active / expiring（临期）/ expired（已到期）。"""
    txt = (expires_at or "").strip()
    if not txt:
        return "trial"
    try:
        from . import license as _license
        return _license.subscription_from_fields(None, "", txt).get("state") or "trial"
    except Exception:
        return "trial"


def public_user(row) -> dict:
    """把主库 users 行（可能带 tenants 联表字段）转成前端可见的安全字段（绝不含密码哈希）。"""
    d = dict(row)
    tid = int(d.get("tenant_id") or 0)
    tenant = None
    if tid > 0:
        tenant = {"id": tid, "code": d.get("tenant_code") or "", "name": d.get("tenant_name") or ""}
    exp = (d.get("tenant_subscription_expires_at") or "") if tid > 0 else ""
    return {
        "id": d.get("id"),
        "username": d.get("username"),
        "role": d.get("role") or ("superadmin" if tid == 0 else "member"),
        "display_name": d.get("display_name") or "",
        "must_change_password": bool(d.get("must_change_pw")),
        "email": d.get("email") or "",
        "email_verified": bool(d.get("email_verified")),
        "last_login": d.get("last_login"),
        "tenant_id": tid,
        "tenant_code": d.get("tenant_code") or (tenant["code"] if tenant else ""),
        "tenant_name": d.get("tenant_name") or (tenant["name"] if tenant else ""),
        "tenant_status": d.get("tenant_status") or ("active" if tid == 0 else ""),
        "tenant_plan": (d.get("tenant_plan") or "standard") if tid > 0 else "",
        "tenant_subscription_expires_at": exp,
        "tenant_subscription_state": _subscription_state(exp) if tid > 0 else "",
        "tenant": tenant,
        "impersonating": bool(d.get("impersonating")),
        "real_role": d.get("real_role") or "",
        "totp_enabled": bool(d.get("totp_enabled")) if tid == 0 else False,
        "is_platform": tid == 0,
    }


def _load_user(master, uid):
    return master.execute(
        "SELECT u.*, t.code AS tenant_code, t.name AS tenant_name, t.status AS tenant_status, "
        "t.plan AS tenant_plan, t.subscription_expires_at AS tenant_subscription_expires_at "
        "FROM users u LEFT JOIN tenants t ON t.id=u.tenant_id WHERE u.id=?", (uid,)).fetchone()


# ---------------- 会话 ----------------
def token_from_request(request: Request) -> str:
    # 优先读自定义头：线上网关会用自己的 Authorization 覆盖/注入，标准头拿不到原始令牌
    x = (request.headers.get("x-al-token") or "").strip()
    if x:
        return x
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.cookies.get(COOKIE_NAME) or ""


def user_from_token(token: str) -> Optional[dict]:
    if not token:
        return None
    conn = db.master_connect()
    row = conn.execute(
        "SELECT u.id,u.username,u.role,u.display_name,u.must_change_pw,u.email,u.email_verified,"
        "u.last_login,u.tenant_id,u.totp_enabled,"
        " t.code AS tenant_code,t.name AS tenant_name,t.status AS tenant_status,"
        " t.plan AS tenant_plan,t.subscription_expires_at AS tenant_subscription_expires_at,"
        " s.expires_at,s.token_hash,s.impersonate_tenant "
        "FROM sessions s JOIN users u ON u.id=s.user_id "
        "LEFT JOIN tenants t ON t.id=u.tenant_id AND u.tenant_id>0 "
        "WHERE s.token_hash=?", (_token_hash(token),)).fetchone()
    if not row:
        conn.close()
        return None
    if row["expires_at"] < _iso(datetime.now()):
        conn.execute("DELETE FROM sessions WHERE token_hash=?", (_token_hash(token),))
        conn.commit()
        conn.close()
        return None
    conn.execute("UPDATE sessions SET last_seen=? WHERE token_hash=?", (db.now(), row["token_hash"]))
    conn.commit()
    impersonate = int(row["impersonate_tenant"] or 0)
    # 超管代管：以目标企业管理员身份进入其数据空间，保留原始超管身份便于审计/退出
    if impersonate > 0 and row["role"] in ("superadmin", "operator"):
        t = conn.execute("SELECT id,code,name,status,plan,subscription_expires_at FROM tenants WHERE id=?",
                         (impersonate,)).fetchone()
        if t and (t["status"] or "active") == "active":
            d = dict(row)
            d.update({"tenant_id": t["id"], "tenant_code": t["code"], "tenant_name": t["name"],
                      "tenant_status": t["status"], "role": "admin",
                      "tenant_plan": t["plan"] or "standard",
                      "tenant_subscription_expires_at": t["subscription_expires_at"] or "",
                      "impersonating": True, "real_role": row["role"],
                      "real_username": row["username"]})
            conn.close()
            return public_user(d)
    u = public_user(row)
    conn.close()
    return u


MAX_SESSIONS_PER_USER = int(os.getenv("AL_MAX_SESSIONS_PER_USER", "20") or 20)


def _create_session(conn, user_id: int, days: int, ua: str = "") -> str:
    token = secrets.token_urlsafe(32)
    now = datetime.now()
    conn.execute(
        "INSERT INTO sessions(token_hash,user_id,created_at,expires_at,last_seen,ua) VALUES(?,?,?,?,?,?)",
        (_token_hash(token), user_id, _iso(now), _iso(now + timedelta(days=days)), _iso(now), (ua or "")[:180]))
    conn.execute("DELETE FROM sessions WHERE expires_at < ?", (_iso(now),))
    # 同一账号最多保留最近 MAX_SESSIONS_PER_USER 个登录设备，超出时自动下线最早的会话
    if MAX_SESSIONS_PER_USER > 0:
        conn.execute(
            "DELETE FROM sessions WHERE user_id=? AND token_hash NOT IN ("
            "SELECT token_hash FROM sessions WHERE user_id=? ORDER BY COALESCE(last_seen,created_at) DESC, created_at DESC LIMIT ?)",
            (user_id, user_id, MAX_SESSIONS_PER_USER))
    return token


def _is_https(request: Request) -> bool:
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return proto == "https" or request.url.scheme == "https"


def _set_cookie(response: Response, request: Request, token: str, days: int):
    response.set_cookie(COOKIE_NAME, token, max_age=days * 86400, httponly=True,
                        samesite="lax", secure=_is_https(request), path="/")


def _client_ip(request: Request) -> str:
    return security.client_ip(request)


def _is_loopback(request: Request) -> bool:
    """是否为服务器本机访问（本地开发模式用）。

    安全：线上（AL_RUNTIME=cloud）绝不能仅凭 IP / X-Forwarded-For 判定为本机——
    攻击者在无反代覆盖 XFF 时可伪造 `X-Forwarded-For: x, 127.0.0.1` 骗过判定，
    从而绕过「未配置发信邮箱」拦截并让改密/验证链接（dev_link）回传给攻击者，
    造成账户接管。云运行环境一律禁用 IP 判定，只有显式 AL_DEV_MAIL_LINKS=1 才放行。
    本地 start.bat 直启时 AL_RUNTIME 默认 local，行为不变。
    """
    if (os.getenv("AL_DEV_MAIL_LINKS") or "").strip().lower() in ("1", "true", "yes"):
        return True
    if (os.getenv("AL_RUNTIME") or "").strip().lower() == "cloud":
        return False
    ip = (_client_ip(request) or "").strip().lower()
    return ip in ("127.0.0.1", "::1", "localhost", "testclient") or ip.startswith("127.")


def mail_ready_or_local(request: Request) -> bool:
    """系统邮件能力是否可用：已配置发信邮箱，或访问来自本机（本地开发模式）。"""
    return mailer.configured() or _is_loopback(request)


# ---------------- 校验规则 ----------------
def validate_password(pw: str) -> Optional[str]:
    if not isinstance(pw, str) or len(pw) < 8:
        return "新密码至少 8 位"
    if len(pw) > 64:
        return "新密码不能超过 64 位"
    if not re.search(r"[A-Za-z]", pw) or not re.search(r"\d", pw):
        return "新密码需同时包含字母和数字"
    if pw.strip() != pw:
        return "密码首尾不能有空格"
    return None


def validate_username(name: str) -> Optional[str]:
    if not USERNAME_RE.match(name or ""):
        return "用户名需为 3–32 位字母、数字、下划线、点或短横线"
    return None


def validate_tenant_code(code: str) -> Optional[str]:
    if not TENANT_CODE_RE.match((code or "").lower()):
        return "企业代码需为 2–31 位小写字母、数字、短横线或下划线，且以字母或数字开头"
    return None


EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def validate_email(email: str) -> Optional[str]:
    em = normalize_email(email)
    if not em or len(em) > 120 or ".." in em:
        return "请输入正确的邮箱地址"
    if not EMAIL_RE.match(em):
        return "请输入正确的邮箱地址"
    return None


def _base_url(request: Request) -> str:
    """对外可访问的站点地址。生产环境优先使用 AL_PUBLIC_BASE_URL，避免被伪造的 Host / 转发头带偏。"""
    fixed = (os.getenv("AL_PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if fixed:
        return fixed
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower() or request.url.scheme or "http"
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host")
            or request.url.netloc or "127.0.0.1:8000").split(",")[0].strip()
    return f"{proto}://{host}".rstrip("/")


# ---------------- 邮箱验证 / 重置密码令牌 ----------------
VERIFY_TOKEN_HOURS = 24
RESET_TOKEN_MINUTES = 60


def _new_email_token(master, user_id: int, purpose: str, email: str, ttl_minutes: int) -> str:
    token = secrets.token_urlsafe(32)
    now_dt = datetime.now()
    # 同一用户同一用途只保留最新一条未使用令牌
    master.execute("DELETE FROM email_tokens WHERE user_id=? AND purpose=? AND used_at IS NULL", (user_id, purpose))
    master.execute(
        "INSERT INTO email_tokens(token_hash,user_id,purpose,email,expires_at,used_at,created_at) VALUES(?,?,?,?,?,NULL,?)",
        (_token_hash(token), user_id, purpose, normalize_email(email), _iso(now_dt + timedelta(minutes=ttl_minutes)),
         _iso(now_dt)))
    return token


def _find_valid_token(master, token: str, purpose: str):
    if not token:
        return None
    row = master.execute(
        "SELECT * FROM email_tokens WHERE token_hash=? AND purpose=? AND used_at IS NULL",
        (_token_hash(token), purpose)).fetchone()
    if not row:
        return None
    if row["expires_at"] < _iso(datetime.now()):
        return None
    # 令牌绑定的邮箱必须与用户当前邮箱一致：用户改邮箱（如旧邮箱被盗/误绑）后，
    # 旧邮箱持有者手里的链接不得再重置密码或验证。verify/reset 两条链路都受此约束。
    cur = master.execute("SELECT email FROM users WHERE id=?", (row["user_id"],)).fetchone()
    if not cur or normalize_email(cur["email"] or "") != (row["email"] or ""):
        return None
    return row


def send_verify_email(user_id: int, email: str, request: Request) -> dict:
    """生成验证令牌并发送验证邮件；返回 {sent, dev_link, message}。"""
    m = db.master_connect()
    token = _new_email_token(m, user_id, "verify", email, VERIFY_TOKEN_HOURS * 60)
    urow = m.execute("SELECT tenant_id FROM users WHERE id=?", (user_id,)).fetchone()
    m.commit()
    m.close()
    link = f"{_base_url(request)}/?verify={token}"
    subject, text, html = mailer.verify_email_html(link, VERIFY_TOKEN_HOURS * 60)
    res = mailer.send(email, subject, text, html)
    # 仅在「未配置系统发信邮箱且本机访问」的开发模式下回传链接；线上或无 SMTP 配置时绝不向公网返回链接
    dev_link, message = "", res.get("message", "")
    if not res.get("ok") and not res.get("configured"):
        if _is_loopback(request):
            dev_link = link
        else:
            message = "系统发信邮箱尚未配置，暂时无法发送邮件，请联系平台管理员配置系统邮件发信邮箱"
    mailer.log_mail(int(urow["tenant_id"] or 0) if urow else 0, user_id, email, "verify", res,
                    operator="用户自助", detail="注册验证：" + message)
    return {"sent": bool(res.get("ok")), "dev_link": dev_link, "message": message}


def send_reset_email(user_id: int, email: str, request: Request, operator: str = "用户自助",
                     purpose: str = "reset") -> dict:
    """生成重置密码令牌并发送改密链接邮件；返回 {sent, dev_link, message}。"""
    m = db.master_connect()
    token = _new_email_token(m, user_id, "reset", email, RESET_TOKEN_MINUTES)
    urow = m.execute("SELECT tenant_id FROM users WHERE id=?", (user_id,)).fetchone()
    m.commit()
    m.close()
    link = f"{_base_url(request)}/?reset={token}"
    subject, text, html = mailer.reset_password_html(link, RESET_TOKEN_MINUTES)
    res = mailer.send(email, subject, text, html)
    dev_link, message = "", res.get("message", "")
    if not res.get("ok") and not res.get("configured"):
        if _is_loopback(request):
            dev_link = link
        else:
            message = "系统发信邮箱尚未配置，暂时无法发送邮件，请联系平台管理员配置系统邮件发信邮箱"
    mailer.log_mail(int(urow["tenant_id"] or 0) if urow else 0, user_id, email,
                    purpose or "reset", res, operator=operator, detail="改密链接：" + message)
    return {"sent": bool(res.get("ok")), "dev_link": dev_link, "message": message}


def log_activity(tenant_id: int, typ: str, detail: str, master=None):
    """写一条操作日志到对应租户业务库（平台账号写主库）；日志失败绝不影响主流程。"""
    try:
        if tenant_id and int(tenant_id) > 0:
            c = db.tenant_connect(int(tenant_id))
            c.execute("INSERT INTO activities(type,detail,created_at) VALUES(?,?,?)", (typ, detail, db.now()))
            c.commit()
            c.close()
        else:
            m = master or db.master_connect()
            m.execute("INSERT INTO platform_activities(tenant_id,type,detail,created_at) VALUES(0,?,?,?)",
                      (typ, detail, db.now()))
            m.commit()
    except Exception:
        pass


# ---------------- Schemas ----------------
class LoginIn(BaseModel):
    username: str
    password: str
    remember: bool = True
    tenant: str = ""          # 企业代码（租户 code）；平台超管留空
    totp: str = ""            # 平台账号开启两步验证后的 6 位动态码或备用码


class ChangePwIn(BaseModel):
    current_password: str
    new_password: str = ""
    new_username: str = ""
    # None = 不改；"" = 清空；非空 = 校验后设置
    email: Optional[str] = None
    display_name: Optional[str] = None


class RegisterIn(BaseModel):
    company: str
    email: str
    password: str
    username: str = ""


class EmailOnlyIn(BaseModel):
    email: str


class TokenIn(BaseModel):
    token: str


class ResetPwIn(BaseModel):
    token: str
    new_password: str


# ---------------- 接口 ----------------
@router.post("/api/auth/login")
def login(payload: LoginIn, request: Request, response: Response):
    username = (payload.username or "").strip()
    password = payload.password or ""
    code = (payload.tenant or "").strip().lower()
    ip = _client_ip(request)
    key = f"{ip}|{code}|{username.lower()}"
    now = time.time()
    # IP 级防爆破：同一 IP 跨账号连续失败过多时临时封禁（防撞库 / 密码喷洒）
    ip_wait = security.login_ip_blocked(ip)
    if ip_wait:
        security.log_event("login_ip_blocked", "尝试使用仍处于临时限制期的 IP 登录", request,
                           username=username, tenant_code=code, severity="warning")
        raise HTTPException(429, f"该来源登录失败次数过多，请 {ip_wait} 秒后再试")
    rec = _attempts.setdefault(key, {"fails": [], "lock_until": 0})
    if rec["lock_until"] > now:
        wait = int(rec["lock_until"] - now) + 1
        raise HTTPException(429, f"尝试次数过多，请 {wait} 秒后再试")
    rec["fails"] = [t for t in rec["fails"] if now - t < LOCK_SECONDS]
    if not username or not password:
        raise HTTPException(400, "请输入用户名和密码")

    conn = db.master_connect()
    row = None
    em_id = normalize_email(username)
    if code:
        t = conn.execute("SELECT * FROM tenants WHERE lower(code)=?", (code,)).fetchone()
        if t:
            row = conn.execute(
                "SELECT u.*, t.code AS tenant_code, t.name AS tenant_name, t.status AS tenant_status, "
                "t.plan AS tenant_plan, t.subscription_expires_at AS tenant_subscription_expires_at "
                "FROM users u JOIN tenants t ON t.id=u.tenant_id "
                "WHERE u.tenant_id=? AND (u.username=? OR (u.email<>'' AND lower(u.email)=?))",
                (t["id"], username, em_id)).fetchone()
    else:
        # 平台超管（tenant_id=0）
        row = conn.execute(
            "SELECT u.*, '' AS tenant_code, '' AS tenant_name, 'active' AS tenant_status "
            "FROM users u WHERE u.tenant_id=0 AND u.username=?", (username,)).fetchone()
        if not row:
            # 非超管：支持用户名或注册邮箱登录；只在唯一时允许不填企业代码
            rows = conn.execute(
                "SELECT u.*, t.code AS tenant_code, t.name AS tenant_name, t.status AS tenant_status, "
                "t.plan AS tenant_plan, t.subscription_expires_at AS tenant_subscription_expires_at "
                "FROM users u JOIN tenants t ON t.id=u.tenant_id "
                "WHERE u.username=? OR (u.email<>'' AND lower(u.email)=?)", (username, em_id)).fetchall()
            if len(rows) > 1:
                conn.close()
                raise HTTPException(400, "该账号在多个企业下存在，请填写企业代码后再登录")
            if len(rows) == 1:
                row = rows[0]
    if not row or not verify_password(password, row["password_hash"]):
        conn.close()
        rec["fails"].append(now)
        ip_lock = security.note_login_fail(ip)
        security.log_event("login_failed", "账号不存在或密码错误", request,
                           username=username, tenant_code=code, severity="warning")
        if ip_lock:
            security.log_event("login_ip_locked", f"同一 IP 连续登录失败，临时限制 {ip_lock} 秒",
                               request, username=username, tenant_code=code, severity="warning")
            raise HTTPException(429, f"登录失败次数过多，该来源已被临时限制，请 {ip_lock // 60} 分钟后再试")
        left = MAX_FAILS - len(rec["fails"])
        if left <= 0:
            rec["lock_until"] = now + LOCK_SECONDS
            rec["fails"] = []
            security.log_event("login_locked", f"连续输错 {MAX_FAILS} 次，账号临时锁定 {LOCK_SECONDS} 秒",
                               request, username=username, tenant_code=code, severity="warning")
            raise HTTPException(429, f"连续输错 {MAX_FAILS} 次，账号已临时锁定 {LOCK_SECONDS // 60} 分钟")
        hint = "（请确认企业代码是否填写正确）" if code else ""
        raise HTTPException(401, f"用户名或密码错误{hint}，还可尝试 {left} 次")
    if int(row["tenant_id"] or 0) == 0 and int(row["disabled"] or 0):
        conn.close()
        security.log_event("login_disabled", "已停用的平台账号尝试登录", request,
                           username=username, tenant_code=code, severity="warning")
        raise HTTPException(403, "该平台账号已停用，请联系超级管理员")
    if row["tenant_id"] and (row["tenant_status"] or "active") == "pending":
        conn.close()
        raise HTTPException(403, "企业账号尚未完成邮箱验证：请先打开注册邮箱中的验证链接完成验证，再登录")
    if row["tenant_id"] and row["email"] and not int(row["email_verified"] or 0):
        conn.close()
        raise HTTPException(403, "邮箱尚未验证：请先打开注册邮箱中的验证链接完成验证，再登录（可重新发送验证邮件）")
    if row["tenant_id"] and (row["tenant_status"] or "active") != "active":
        conn.close()
        raise HTTPException(403, "该企业账号已停用，请联系平台管理员")
    # 平台账号两步验证（TOTP 动态码或一次性备用码）
    two_fa_used = ""
    if int(row["tenant_id"] or 0) == 0 and int(row["totp_enabled"] or 0):
        code2 = (payload.totp or "").strip()
        if not code2:
            conn.close()
            raise HTTPException(401, "请输入两步验证码（6 位动态码或备用码）")
        step = security.totp_verify(row["totp_secret"] or "", code2, int(row["totp_last_step"] or 0))
        if step:
            conn.execute("UPDATE users SET totp_last_step=?, totp_fail_count=0 WHERE id=?",
                         (step, row["id"]))
            two_fa_used = "totp"
        else:
            h = security.hash_backup_code(row["id"], code2)
            bc = conn.execute(
                "SELECT id FROM user_backup_codes WHERE user_id=? AND code_hash=? AND used_at IS NULL",
                (row["id"], h)).fetchone()
            if bc:
                conn.execute("UPDATE user_backup_codes SET used_at=? WHERE id=?", (db.now(), bc["id"]))
                conn.execute("UPDATE users SET totp_fail_count=0 WHERE id=?", (row["id"],))
                two_fa_used = "backup"
            else:
                fails = int(row["totp_fail_count"] or 0) + 1
                conn.execute("UPDATE users SET totp_fail_count=? WHERE id=?", (fails, row["id"]))
                conn.commit()
                conn.close()
                security.log_event("totp_failed", "两步验证码校验失败", request,
                                   username=username, severity="warning")
                left = 5 - fails
                if left <= 0:
                    # 连续失败达到 5 次：锁定该账号 5 分钟，同时重置失败计数
                    conn = db.master_connect()
                    conn.execute("UPDATE users SET totp_fail_count=0 WHERE id=?", (row["id"],))
                    conn.commit()
                    conn.close()
                    rec["lock_until"] = now + LOCK_SECONDS
                    security.log_event("totp_locked", f"两步验证连续失败 {MAX_FAILS} 次，临时锁定",
                                       request, username=username, severity="warning")
                    raise HTTPException(429, f"两步验证连续失败 {MAX_FAILS} 次，请 {LOCK_SECONDS // 60} 分钟后再试")
                raise HTTPException(401, f"两步验证码不正确或已过期，还可尝试 {left} 次")

    rec["fails"] = []
    rec["lock_until"] = 0
    security.clear_login_ip(ip)
    days = REMEMBER_DAYS if payload.remember else SESSION_DAYS
    token = _create_session(conn, row["id"], days, request.headers.get("user-agent", ""))
    login_ts = db.now()
    conn.execute("UPDATE users SET last_login=? WHERE id=?", (login_ts, row["id"]))
    conn.commit()
    u = public_user({**dict(row), "last_login": login_ts})
    security.log_event("login_ok", "登录成功" + (f"（两步验证：{'备用码' if two_fa_used == 'backup' else '动态码'}）" if two_fa_used else ""),
                       request, username=row["username"], tenant_code=row["tenant_code"] or "")
    log_activity(row["tenant_id"], "login",
                 f"账号 {row['username']} 登录成功（{ip or 'unknown'}）", master=conn)
    conn.commit()
    conn.close()
    _set_cookie(response, request, token, days)
    return {"ok": True, "token": token, "expires_in_days": days, "user": u}


@router.post("/api/auth/register", status_code=201)
def register(payload: RegisterIn, request: Request):
    """企业用户自助注册：创建独立租户（待邮箱验证）+ 管理员账号，发送验证邮件；验证通过后才能登录。"""
    company = (payload.company or "").strip()
    if len(company) < 2 or len(company) > 60:
        raise HTTPException(400, "请填写企业名称（2–60 个字符）")
    email = normalize_email(payload.email)
    err = validate_email(email)
    if err:
        raise HTTPException(400, err)
    pw = payload.password or ""
    err = validate_password(pw)
    if err:
        raise HTTPException(400, err)
    username = (payload.username or "").strip()
    if not username:
        local = re.sub(r"[^A-Za-z0-9_.\-]", "", email.split("@")[0])[:32]
        if len(local) < 3:
            local = "admin"
        username = local
    err = validate_username(username)
    if err:
        raise HTTPException(400, "用户名：" + err)
    pcfg = platform_settings.get_config()
    if not pcfg.get("registration_enabled", True):
        raise HTTPException(403, "平台已暂停企业自助注册，请联系平台管理员开通账号")
    if not mail_ready_or_local(request):
        raise HTTPException(503, "系统发信邮箱尚未配置，暂时无法完成注册，请联系平台管理员配置系统邮件发信功能后再试")
    _throttle_hit("register_ip", _client_ip(request), 10, 600)

    m = db.master_connect()
    try:
        if m.execute("SELECT 1 FROM users WHERE email<>'' AND lower(email)=?", (email,)).fetchone():
            raise HTTPException(409, "该邮箱已注册，请直接登录或使用「忘记密码」找回")
        base = db._slugify(company, "")
        if len(base) < 2:
            base = "org-" + secrets.token_hex(3)
        code = db._unique_code(m, base)
        ts = db.now()
        def_plan = pcfg.get("default_plan") or "trial"
        def_users = int(pcfg.get("default_max_users") or 10)
        def_ai = int(pcfg.get("default_ai_limit") if pcfg.get("default_ai_limit") is not None else 10)
        def_send = int(pcfg.get("default_daily_send_limit") or 0)
        try:
            cur = m.execute(
                "INSERT INTO tenants(code,name,status,source,plan,contact,contact_email,notes,max_users,daily_send_limit,"
                "ai_trial_limit,ai_period_start,created_at,updated_at) "
                "VALUES(?,?,'pending','self',?,'',?,'自助注册，待邮箱验证',?,?,?,?,?,?)",
                (code, company, def_plan, email, def_users, def_send, def_ai, db.now_us(), ts, ts))
            tid = cur.lastrowid
            cur2 = m.execute(
                "INSERT INTO users(tenant_id,username,password_hash,role,display_name,must_change_pw,email,email_verified,"
                "created_at,updated_at) VALUES(?,?,?,'admin',?,0,?,0,?,?)",
                (tid, username, hash_password(pw), username, email, ts, ts))
            uid = cur2.lastrowid
            m.commit()
        except db.IntegrityError:
            m.rollback()
            raise HTTPException(409, "注册冲突：该邮箱或企业信息已被使用，请更换后重试")
    finally:
        m.close()

    # 初始化该企业的独立业务空库
    try:
        db.init_tenant_db(tid, blank=True, company=company)
    except Exception as e:
        m = db.master_connect()
        m.execute("DELETE FROM users WHERE tenant_id=?", (tid,))
        m.execute("DELETE FROM tenants WHERE id=?", (tid,))
        m.commit()
        m.close()
        try:
            p = db.tenant_db_path(tid)
            if os.path.exists(p):
                os.remove(p)
        except Exception:
            pass
        raise HTTPException(500, f"初始化企业数据空间失败：{e}")

    mail = send_verify_email(uid, email, request)
    if mail.get("sent"):
        msg = "注册成功！验证邮件已发送至您的邮箱，请点击邮件中的链接完成验证后登录。"
    elif mail.get("dev_link"):
        msg = "注册成功！当前未配置系统发信邮箱（本机开发模式），请直接点击下方验证链接完成邮箱验证。"
    else:
        msg = "注册成功，但验证邮件暂时发送失败：请稍后在登录页点击「重新发送验证邮件」，或联系平台管理员。"
    log_activity(0, "register", f"新企业自助注册「{company}」（{code}），管理员 {username} <{email}>，待邮箱验证")
    return {
        "ok": True,
        "message": msg,
        "tenant_code": code,
        "username": username,
        "email": email,
        "mail_sent": bool(mail.get("sent")),
        "dev_link": mail.get("dev_link") or "",
        "mail_message": mail.get("message", ""),
        "ai_trial_limit": def_ai,
    }


@router.post("/api/auth/verify-email")
def verify_email(payload: TokenIn):
    """验证注册邮箱：通过后激活企业账号并允许登录。"""
    token = (payload.token or "").strip()
    m = db.master_connect()
    row = _find_valid_token(m, token, "verify")
    if not row:
        m.close()
        hint = ("；请确认邮件链接指向当前运行的实例，再重新发送验证邮件"
                if os.getenv("AL_RUNTIME", "local") != "cloud"
                else "，请重新发送验证邮件")
        raise HTTPException(400, "验证链接无效或已过期" + hint)
    u = m.execute("SELECT * FROM users WHERE id=?", (row["user_id"],)).fetchone()
    if not u:
        m.close()
        raise HTTPException(400, "验证链接无效，请重新注册或联系平台管理员")
    ts = db.now()
    m.execute("UPDATE email_tokens SET used_at=? WHERE id=?", (ts, row["id"]))
    m.execute("UPDATE users SET email_verified=1, updated_at=? WHERE id=?", (ts, u["id"]))
    if u["tenant_id"]:
        m.execute("UPDATE tenants SET status='active', updated_at=? WHERE id=? AND status='pending'", (ts, u["tenant_id"]))
    trow = m.execute("SELECT code,name FROM tenants WHERE id=?", (u["tenant_id"],)).fetchone() if u["tenant_id"] else None
    m.execute("INSERT INTO platform_activities(tenant_id,type,detail,created_at) VALUES(?,?,?,?)",
              (u["tenant_id"], "email_verified", f"账号 {u['username']} 完成邮箱验证（{row['email']}）", ts))
    m.commit()
    m.close()
    log_activity(u["tenant_id"], "account", f"邮箱 {row['email']} 验证成功，账号已激活")
    return {"ok": True, "message": "邮箱验证成功，请使用注册邮箱（或用户名）和密码登录。",
            "tenant_code": trow["code"] if trow else "", "username": u["username"], "email": row["email"]}


@router.post("/api/auth/resend-verification")
def resend_verification(payload: EmailOnlyIn, request: Request):
    """重发验证邮件（不暴露邮箱是否已注册）。"""
    email = normalize_email(payload.email)
    err = validate_email(email)
    if err:
        raise HTTPException(400, err)
    if not mail_ready_or_local(request):
        raise HTTPException(503, "系统发信邮箱尚未配置，暂时无法发送邮件，请联系平台管理员配置系统邮件发信邮箱后再试")
    _throttle_hit("mail_ip", _client_ip(request), 20, 600)
    _throttle_hit("resend_email", email, 3, 600)
    m = db.master_connect()
    u = m.execute("SELECT * FROM users WHERE email<>'' AND lower(email)=?", (email,)).fetchone()
    m.close()
    out = {"ok": True, "message": "如果该邮箱已注册且尚未验证，验证邮件已重新发送，请查收（含垃圾箱）。",
           "sent": False, "dev_link": ""}
    if not u or int(u["email_verified"] or 0):
        return out
    mail = send_verify_email(u["id"], email, request)
    out["sent"] = bool(mail.get("sent"))
    out["dev_link"] = mail.get("dev_link") or ""
    return out


@router.post("/api/auth/forgot-password")
def forgot_password(payload: EmailOnlyIn, request: Request):
    """通过邮箱找回密码：向注册邮箱发送改密链接（不暴露邮箱是否已注册）。"""
    email = normalize_email(payload.email)
    err = validate_email(email)
    if err:
        raise HTTPException(400, err)
    if not mail_ready_or_local(request):
        raise HTTPException(503, "系统发信邮箱尚未配置，暂时无法发送邮件，请联系平台管理员配置系统邮件发信邮箱后再试")
    _throttle_hit("mail_ip", _client_ip(request), 20, 600)
    _throttle_hit("forgot_email", email, 3, 600)
    m = db.master_connect()
    u = m.execute("SELECT * FROM users WHERE email<>'' AND lower(email)=?", (email,)).fetchone()
    m.close()
    out = {"ok": True, "message": "如果该邮箱已注册，我们已向该邮箱发送重置密码链接，请查收（含垃圾箱）。",
           "sent": False, "dev_link": ""}
    if u:
        mail = send_reset_email(u["id"], email, request)
        out["sent"] = bool(mail.get("sent"))
        out["dev_link"] = mail.get("dev_link") or ""
        log_activity(u["tenant_id"], "account", f"申请找回密码，改密链接已发送至 {email}")
    return out


@router.post("/api/auth/reset-password")
def reset_password(payload: ResetPwIn):
    """使用邮件中的改密链接重置密码；重置后全部旧会话失效。"""
    token = (payload.token or "").strip()
    new_pw = payload.new_password or ""
    err = validate_password(new_pw)
    if err:
        raise HTTPException(400, err)
    m = db.master_connect()
    row = _find_valid_token(m, token, "reset")
    if not row:
        m.close()
        raise HTTPException(400, "重置链接无效或已过期，请重新申请「忘记密码」")
    u = m.execute("SELECT * FROM users WHERE id=?", (row["user_id"],)).fetchone()
    if not u:
        m.close()
        raise HTTPException(400, "重置链接无效，请重新申请「忘记密码」")
    if verify_password(new_pw, u["password_hash"]):
        m.close()
        raise HTTPException(400, "新密码不能与当前密码相同")
    ts = db.now()
    m.execute("UPDATE email_tokens SET used_at=? WHERE id=?", (ts, row["id"]))
    m.execute(
        "UPDATE users SET password_hash=?, must_change_pw=0, "
        "email_verified=CASE WHEN email<>'' THEN 1 ELSE email_verified END, updated_at=? WHERE id=?",
        (hash_password(new_pw), ts, u["id"]))
    if u["tenant_id"]:
        m.execute("UPDATE tenants SET status=CASE WHEN status='pending' THEN 'active' ELSE status END, updated_at=? "
                  "WHERE id=?", (ts, u["tenant_id"]))
    m.execute("DELETE FROM sessions WHERE user_id=?", (u["id"],))
    m.commit()
    m.close()
    log_activity(u["tenant_id"], "account", f"通过邮箱链接重置了账号 {u['username']} 的密码")
    return {"ok": True, "message": "密码已重置成功，请使用新密码登录。"}


@router.post("/api/auth/impersonate-exit")
def impersonate_exit(request: Request):
    """退出企业代管，恢复平台超管身份（仅当前会话受影响）。"""
    token = token_from_request(request)
    u = user_from_token(token)
    if not u:
        raise HTTPException(401, "未登录或登录已失效，请重新登录")
    conn = db.master_connect()
    conn.execute("UPDATE sessions SET impersonate_tenant=0 WHERE token_hash=?", (_token_hash(token),))
    now = db.now()
    conn.execute("INSERT INTO platform_activities(tenant_id,type,detail,created_at) VALUES(0,?,?,?)",
                 ("impersonate", f"平台管理员退出企业代管，恢复平台身份", now))
    conn.commit()
    conn.close()
    security.log_event("impersonate_end",
                       f"平台管理员 {u.get('real_username') or u.get('username')} 退出企业代管"
                       + (f"（企业 {u.get('tenant_code') or u.get('tenant_id')}）" if u.get("impersonating") else ""),
                       request, username=str(u.get("real_username") or u.get("username") or ""),
                       tenant_code=str(u.get("tenant_code") or ""))
    fresh = user_from_token(token)
    return {"ok": True, "user": fresh}


@router.get("/api/auth/me")
def me(request: Request):
    u = user_from_token(token_from_request(request))
    if not u:
        return {"authenticated": False, "user": None}
    return {"authenticated": True, "user": u}


@router.post("/api/auth/logout")
def logout(request: Request, response: Response):
    token = token_from_request(request)
    if token:
        conn = db.master_connect()
        conn.execute("DELETE FROM sessions WHERE token_hash=?", (_token_hash(token),))
        conn.commit()
        conn.close()
    response.delete_cookie(COOKIE_NAME, path="/")
    return {"ok": True}


@router.post("/api/auth/change-password")
def change_password(payload: ChangePwIn, request: Request, response: Response):
    token = token_from_request(request)
    u = user_from_token(token)
    if not u:
        raise HTTPException(401, "未登录或登录已失效，请重新登录")
    conn = db.master_connect()
    row = conn.execute("SELECT * FROM users WHERE id=?", (u["id"],)).fetchone()
    if not row or not verify_password(payload.current_password or "", row["password_hash"]):
        conn.close()
        raise HTTPException(400, "当前密码不正确")

    new_pw = payload.new_password or ""
    new_name = (payload.new_username or "").strip()
    new_email_raw = payload.email           # None=不改，""=清空
    new_display_raw = payload.display_name  # None=不改，""=清空
    if row["must_change_pw"] and not new_pw:
        conn.close()
        raise HTTPException(400, "首次登录必须设置新的登录密码（仅改用户名或资料不算完成）")
    if not new_pw and not new_name and new_email_raw is None and new_display_raw is None:
        conn.close()
        raise HTTPException(400, "请填写新密码、新用户名或要修改的资料")
    if new_pw:
        if new_pw == payload.current_password:
            conn.close()
            raise HTTPException(400, "新密码不能与当前密码相同")
        if new_pw in (DEFAULT_PASSWORD, DEFAULT_SUPER_PASSWORD):
            conn.close()
            raise HTTPException(400, "新密码不能使用系统默认密码，请换一个更安全的密码")
        err = validate_password(new_pw)
        if err:
            conn.close()
            raise HTTPException(400, err)
    if new_name and new_name != row["username"]:
        err = validate_username(new_name)
        if err:
            conn.close()
            raise HTTPException(400, err)
        dup = conn.execute("SELECT 1 FROM users WHERE tenant_id=? AND username=? AND id<>?",
                           (row["tenant_id"], new_name, u["id"])).fetchone()
        if dup:
            conn.close()
            raise HTTPException(409, "该用户名已被占用")

    # 邮箱：None=不改；""=清空；非空=格式校验 + 全局唯一性校验（登录按邮箱全局查找，必须全局唯一）
    new_email = None
    email_changed = False
    if new_email_raw is not None:
        if not new_email_raw.strip():
            new_email = ""
            email_changed = bool(row["email"])
        else:
            new_email = normalize_email(new_email_raw)
            err = validate_email(new_email)
            if err:
                conn.close()
                raise HTTPException(400, "邮箱：" + err)
            dup = conn.execute("SELECT 1 FROM users WHERE email<>'' AND lower(email)=? AND id<>?",
                               (new_email, u["id"])).fetchone()
            if dup:
                conn.close()
                raise HTTPException(409, "该邮箱已被其他账号使用")
            email_changed = new_email != (row["email"] or "")
    # 显示名：None=不改；""=清空；最长 40 字符
    new_display = None
    display_changed = False
    if new_display_raw is not None:
        new_display = (new_display_raw or "").strip()[:40]
        display_changed = new_display != (row["display_name"] or "")

    ts = db.now()
    final_name = new_name if (new_name and new_name != row["username"]) else row["username"]
    final_hash = hash_password(new_pw) if new_pw else row["password_hash"]
    fields = ["username=?", "password_hash=?", "must_change_pw=0", "updated_at=?"]
    args = [final_name, final_hash, ts]
    if new_email is not None:
        fields.append("email=?"); args.append(new_email)
        # 改邮箱已通过当前密码强验证身份，视同平台管理员改邮箱：有邮箱则已验证（避免租户用户被登录拦截锁死），清空则回到未验证
        fields.append("email_verified=?"); args.append(1 if new_email else 0)
    if new_display is not None:
        fields.append("display_name=?"); args.append(new_display)
    args.append(u["id"])
    conn.execute(f"UPDATE users SET {', '.join(fields)} WHERE id=?", args)
    # 邮箱变化时作废该用户所有未使用的邮件令牌（验证/改密）：旧邮箱持有者手里的链接立即失效，
    # 也避免「改回旧邮箱」时旧令牌复活。
    if email_changed:
        conn.execute("DELETE FROM email_tokens WHERE user_id=? AND used_at IS NULL", (u["id"],))
    # 改密后踢掉其它设备的会话，仅保留当前会话
    conn.execute("DELETE FROM sessions WHERE user_id=? AND token_hash<>?", (u["id"], _token_hash(token)))
    conn.commit()
    detail = f"账号 {row['username']} 更新了登录凭据"
    if email_changed:
        detail += f"（邮箱变更为 {new_email or '空'}）"
    if display_changed:
        detail += f"（显示名变更为 {new_display or '空'}）"
    log_activity(row["tenant_id"], "account", detail, master=conn)
    conn.commit()
    fresh = _load_user(conn, u["id"])
    conn.close()

    # 续期当前会话 Cookie，避免旧 Cookie 过期时间与新密码不一致
    _set_cookie(response, request, token, REMEMBER_DAYS)
    pu = public_user(fresh)
    return {"ok": True, "user": pu, "password_changed": bool(new_pw),
            "username_changed": final_name != row["username"],
            "email_changed": email_changed, "display_name_changed": display_changed}


# ---------------- 公开站点配置（登录页公告 / 注册开关） ----------------
@router.get("/api/site/config")
def site_config():
    """公开接口：登录页展示的站点名称、公告与自助注册开关（不含任何敏感配置）。"""
    return platform_settings.site_config()


# ---------------- 登录设备（会话）管理 ----------------
def _auth_user(request: Request) -> dict:
    u = user_from_token(token_from_request(request))
    if not u:
        raise HTTPException(401, "未登录或登录已失效，请重新登录")
    return u


class SessionRevokeIn(BaseModel):
    sid: str = ""
    others: bool = False


@router.get("/api/auth/sessions")
def list_sessions(request: Request):
    """当前账号的登录设备列表（仅返回令牌摘要前缀，不能用于反推令牌）。"""
    u = _auth_user(request)
    token = token_from_request(request)
    cur_hash = _token_hash(token) if token else ""
    m = db.master_connect()
    rows = m.execute(
        "SELECT token_hash,created_at,expires_at,last_seen,ua,impersonate_tenant FROM sessions "
        "WHERE user_id=? AND expires_at>=? ORDER BY COALESCE(last_seen,created_at) DESC LIMIT 50",
        (u["id"], db.now())).fetchall()
    m.close()
    out = []
    for r in rows:
        out.append({
            "sid": r["token_hash"][:16],
            "created_at": r["created_at"], "expires_at": r["expires_at"],
            "last_seen": r["last_seen"] or r["created_at"],
            "ua": r["ua"] or "", "current": r["token_hash"] == cur_hash,
            "impersonate": int(r["impersonate_tenant"] or 0) > 0,
        })
    return {"sessions": out, "total": len(out)}


@router.post("/api/auth/sessions/revoke")
def revoke_sessions(payload: SessionRevokeIn, request: Request):
    """下线指定登录设备或其它全部设备（保留当前设备）。"""
    u = _auth_user(request)
    token = token_from_request(request)
    cur_hash = _token_hash(token) if token else ""
    m = db.master_connect()
    revoked = 0
    if payload.others:
        cur = m.execute("DELETE FROM sessions WHERE user_id=? AND token_hash<>?", (u["id"], cur_hash))
        revoked = cur.rowcount or 0
    else:
        sid = (payload.sid or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{12,64}", sid):
            m.close()
            raise HTTPException(400, "设备标识不正确")
        if cur_hash.startswith(sid):
            m.close()
            raise HTTPException(400, "不能下线当前正在使用的设备；如需退出请使用右上角「退出登录」")
        cur = m.execute("DELETE FROM sessions WHERE user_id=? AND token_hash LIKE ?",
                        (u["id"], sid + "%"))
        revoked = cur.rowcount or 0
    m.commit()
    m.close()
    if revoked:
        security.log_event("sessions_revoked",
                           f"账号 {u.get('username')} 下线了 {'其它全部设备' if payload.others else '指定设备'}（{revoked} 个会话）",
                           request, username=str(u.get("username") or ""), tenant_code=str(u.get("tenant_code") or ""))
    return {"ok": True, "revoked": revoked}


# ---------------- 平台账号两步验证（TOTP） ----------------
class TotpPwIn(BaseModel):
    password: str = ""


class TotpEnableIn(BaseModel):
    code: str = ""


class TotpDisableIn(BaseModel):
    password: str = ""
    code: str = ""


def _require_platform_user(u: dict):
    if int(u.get("tenant_id") or 0) != 0 or u.get("impersonating"):
        raise HTTPException(403, "两步验证仅支持平台管理员账号（企业账号请使用企业自己的登录保护策略）")


def _totp_status(m, uid: int, enabled: bool) -> dict:
    left = m.execute("SELECT COUNT(*) c FROM user_backup_codes WHERE user_id=? AND used_at IS NULL",
                     (uid,)).fetchone()["c"]
    return {"enabled": bool(enabled), "backup_codes_left": int(left or 0)}


@router.get("/api/auth/2fa/status")
def twofa_status(request: Request):
    u = _auth_user(request)
    m = db.master_connect()
    row = m.execute("SELECT totp_enabled FROM users WHERE id=?", (u["id"],)).fetchone()
    st = _totp_status(m, u["id"], bool(row and row["totp_enabled"]))
    m.close()
    st["available"] = int(u.get("tenant_id") or 0) == 0 and not u.get("impersonating")
    return st


@router.post("/api/auth/2fa/setup")
def twofa_setup(payload: TotpPwIn, request: Request):
    """生成 TOTP 密钥（尚未启用），需先验证当前密码；页面据此展示密钥与 otpauth 链接。"""
    u = _auth_user(request)
    _require_platform_user(u)
    m = db.master_connect()
    row = m.execute("SELECT * FROM users WHERE id=?", (u["id"],)).fetchone()
    if not row or not verify_password(payload.password or "", row["password_hash"]):
        m.close()
        raise HTTPException(400, "当前密码不正确")
    if int(row["totp_enabled"] or 0):
        m.close()
        raise HTTPException(400, "已开启两步验证；如需更换密钥，请先关闭后再重新开启")
    secret = security.new_totp_secret()
    m.execute("UPDATE users SET totp_secret=?, totp_enabled=0, totp_last_step=0, updated_at=? WHERE id=?",
              (secret, db.now(), u["id"]))
    m.commit()
    m.close()
    security.log_event("totp_setup", f"平台账号 {u.get('username')} 生成两步验证密钥（待验证启用）",
                       request, username=str(u.get("username") or ""))
    return {"ok": True, "secret": secret, "issuer": security.TOTP_ISSUER, "account": u.get("username") or "",
            "otpauth": security.otpauth_uri(secret, u.get("username") or ""), "digits": security.TOTP_DIGITS,
            "period": security.TOTP_PERIOD, "message": "请把密钥添加到身份验证器 App，然后输入 App 显示的 6 位动态码完成启用。"}


@router.post("/api/auth/2fa/enable")
def twofa_enable(payload: TotpEnableIn, request: Request):
    u = _auth_user(request)
    _require_platform_user(u)
    m = db.master_connect()
    row = m.execute("SELECT * FROM users WHERE id=?", (u["id"],)).fetchone()
    if not row or not (row["totp_secret"] or ""):
        m.close()
        raise HTTPException(400, "请先生成两步验证密钥")
    if int(row["totp_enabled"] or 0):
        m.close()
        raise HTTPException(400, "两步验证已开启")
    step = security.totp_verify(row["totp_secret"], payload.code, 0)
    if not step:
        m.close()
        raise HTTPException(400, "动态码不正确或已过期，请确认身份验证器时间准确后重试")
    codes = security.generate_backup_codes(8)
    m.execute("UPDATE users SET totp_enabled=1, totp_last_step=?, totp_fail_count=0, updated_at=? WHERE id=?",
              (step, db.now(), u["id"]))
    m.execute("DELETE FROM user_backup_codes WHERE user_id=?", (u["id"],))
    for c in codes:
        m.execute("INSERT INTO user_backup_codes(user_id,code_hash,used_at) VALUES(?,?,NULL)",
                  (u["id"], security.hash_backup_code(u["id"], c)))
    m.commit()
    m.close()
    security.log_event("totp_enabled", f"平台账号 {u.get('username')} 开启了两步验证",
                       request, username=str(u.get("username") or ""), severity="notice")
    return {"ok": True, "backup_codes": codes,
            "message": "两步验证已开启。请立即保存以下 8 个一次性备用码（仅本次显示），手机丢失时每个备用码可使用一次。"}


@router.post("/api/auth/2fa/disable")
def twofa_disable(payload: TotpDisableIn, request: Request):
    u = _auth_user(request)
    _require_platform_user(u)
    m = db.master_connect()
    row = m.execute("SELECT * FROM users WHERE id=?", (u["id"],)).fetchone()
    if not row or not int(row["totp_enabled"] or 0):
        m.close()
        raise HTTPException(400, "当前未开启两步验证")
    if not verify_password(payload.password or "", row["password_hash"]):
        m.close()
        raise HTTPException(400, "当前密码不正确")
    code2 = (payload.code or "").strip()
    ok = bool(security.totp_verify(row["totp_secret"] or "", code2, 0))
    if not ok and code2:
        h = security.hash_backup_code(u["id"], code2)
        ok = bool(m.execute("SELECT 1 FROM user_backup_codes WHERE user_id=? AND code_hash=? AND used_at IS NULL",
                            (u["id"], h)).fetchone())
    if not ok:
        m.close()
        raise HTTPException(400, "请输入当前身份验证器上的 6 位动态码或一个未使用的备用码")
    m.execute("UPDATE users SET totp_enabled=0, totp_secret='', totp_last_step=0, totp_fail_count=0, updated_at=? WHERE id=?",
              (db.now(), u["id"]))
    m.execute("DELETE FROM user_backup_codes WHERE user_id=?", (u["id"],))
    m.commit()
    m.close()
    security.log_event("totp_disabled", f"平台账号 {u.get('username')} 关闭了两步验证",
                       request, username=str(u.get("username") or ""), severity="warning")
    return {"ok": True, "message": "两步验证已关闭"}
