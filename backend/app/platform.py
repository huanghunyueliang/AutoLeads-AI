"""多租户 SaaS 控制面：
- /api/platform/*   平台超管（superadmin）专用：开通企业租户、停用/启用、编辑配额、重置企业管理员密码、总览
- /api/users*       企业管理员（admin）专用：管理本企业成员账号（新增/改角色/重置密码/删除）
所有查询都限定在调用者有权访问的租户范围内；跨租户访问一律 404/403。
"""
import json
import os
import sqlite3
import time
from datetime import date, datetime, timedelta

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from typing import Optional

from . import ai_quota, auth, db, license, mailer, mysql_adapter, platform_llm, platform_settings, security, services

router = APIRouter()


# ---------------- 工具 ----------------
def _actor(request: Request) -> dict:
    u = getattr(request.state, "user", None)
    if not u:
        raise HTTPException(401, "未登录或登录已失效，请重新登录")
    return u


def _is_owner(u: dict) -> bool:
    return bool(u) and u.get("role") == "superadmin" and not u.get("real_role")


def _require_owner(request: Request, action: str = "此操作") -> dict:
    """平台控制台分权：superadmin（超级管理员）拥有全部权限；operator（平台运营/客服）只做日常支持操作。"""
    u = _actor(request)
    if not _is_owner(u):
        raise HTTPException(403, f"仅平台超级管理员可执行{action}（当前为平台运营账号）")
    return u


def _tenant_db_bytes(tid: int, conn) -> int:
    if db.IS_MYSQL:
        try:
            r = conn.execute("SELECT COALESCE(SUM(DATA_LENGTH+INDEX_LENGTH),0) b "
                             "FROM information_schema.TABLES WHERE TABLE_SCHEMA=%s",
                             (mysql_adapter.tenant_database(tid),)).fetchone()
            return int(r["b"] or 0)
        except Exception:
            return 0
    return os.path.getsize(db.tenant_db_path(tid))


def _tenant_stats(tid: int) -> dict:
    if not db.tenant_db_exists(tid):
        return {"leads": 0, "emails": 0, "sent": 0, "replies": 0, "orders": 0, "products": 0,
                "db_bytes": 0, "last_activity": ""}
    try:
        conn = db.tenant_connect(tid)
        out = {"db_bytes": _tenant_db_bytes(tid, conn)}
        for key, sql in (("leads", "SELECT COUNT(*) c FROM leads"),
                         ("emails", "SELECT COUNT(*) c FROM emails"),
                         ("sent", "SELECT COUNT(*) c FROM sent_emails"),
                         ("replies", "SELECT COUNT(*) c FROM replies"),
                         ("orders", "SELECT COUNT(*) c FROM orders"),
                         ("products", "SELECT COUNT(*) c FROM products")):
            try:
                out[key] = conn.execute(sql).fetchone()["c"]
            except Exception:
                out[key] = 0
        last = ""
        for q in ("SELECT MAX(created_at) m FROM leads", "SELECT MAX(created_at) m FROM sent_emails",
                  "SELECT MAX(created_at) m FROM replies", "SELECT MAX(updated_at) m FROM orders"):
            try:
                v = conn.execute(q).fetchone()["m"]
                if v and str(v) > last:
                    last = str(v)
            except Exception:
                pass
        out["last_activity"] = last
        conn.close()
        return out
    except Exception:
        return {"leads": 0, "emails": 0, "sent": 0, "replies": 0, "orders": 0, "products": 0,
                "db_bytes": 0, "last_activity": ""}


def _usage_counts(tid: int) -> dict:
    """读取某企业当日/近 30 天用量，供平台按企业计费与运行情况看板使用。"""
    today = date.today().isoformat()
    d30 = (date.today() - timedelta(days=29)).isoformat()
    out = {"sent_today": 0, "sent_30d": 0, "leads_today": 0, "leads_30d": 0,
           "ai_calls_today": 0, "ai_calls_30d": 0,
           "searches_today": 0, "searches_30d": 0,
           "email_sources": {}, "last_activity": ""}
    if not db.tenant_db_exists(tid):
        return out
    try:
        conn = db.tenant_connect(tid)
        def count(sql, params=()):
            try:
                return int(conn.execute(sql, params).fetchone()[0] or 0)
            except Exception:
                return 0
        out["sent_today"] = count("SELECT COUNT(*) FROM sent_emails WHERE created_at>=?", (today,))
        out["sent_30d"] = count("SELECT COUNT(*) FROM sent_emails WHERE created_at>=?", (d30,))
        out["leads_today"] = count("SELECT COUNT(*) FROM leads WHERE created_at>=?", (today,))
        out["leads_30d"] = count("SELECT COUNT(*) FROM leads WHERE created_at>=?", (d30,))
        kinds = ("ai_call", "web_email_search", "hunter_search", "apollo_email_search", "apollo_search")
        per = {}
        for kind in kinds:
            per[kind] = {
                "today": count("SELECT COALESCE(SUM(amount),0) FROM usage_log WHERE kind=? AND created_at>=?", (kind, today)),
                "d30": count("SELECT COALESCE(SUM(amount),0) FROM usage_log WHERE kind=? AND created_at>=?", (kind, d30)),
            }
        out["usage_by_kind"] = per
        out["ai_calls_today"] = sum(per[k]["today"] for k in ("ai_call",))
        out["ai_calls_30d"] = sum(per[k]["d30"] for k in ("ai_call",))
        out["searches_today"] = sum(per[k]["today"] for k in ("web_email_search", "hunter_search", "apollo_email_search", "apollo_search"))
        out["searches_30d"] = sum(per[k]["d30"] for k in ("web_email_search", "hunter_search", "apollo_email_search", "apollo_search"))
        try:
            for r in conn.execute("SELECT source,enabled,api_key FROM email_source_config").fetchall():
                out["email_sources"][r["source"]] = {"enabled": bool(r["enabled"]), "configured": bool(r["api_key"])}
        except Exception:
            pass
        last = ""
        for q in ("SELECT MAX(created_at) m FROM leads", "SELECT MAX(created_at) m FROM sent_emails",
                  "SELECT MAX(created_at) m FROM usage_log", "SELECT MAX(created_at) m FROM replies",
                  "SELECT MAX(updated_at) m FROM orders"):
            try:
                v = conn.execute(q).fetchone()["m"]
                if v and str(v) > last:
                    last = str(v)
            except Exception:
                pass
        out["last_activity"] = last
        conn.close()
    except Exception:
        pass
    return out


def _tenant_payload(m, row) -> dict:
    d = dict(row)
    admin = m.execute("SELECT id,username,display_name,last_login,email,email_verified FROM users "
                      "WHERE tenant_id=? AND role='admin' ORDER BY id LIMIT 1", (d["id"],)).fetchone()
    ucount = m.execute("SELECT COUNT(*) c FROM users WHERE tenant_id=?", (d["id"],)).fetchone()["c"]
    sub = license.subscription_of_row(d)
    ai = ai_quota.snapshot(d["id"])
    return {
        "id": d["id"], "code": d["code"], "name": d["name"], "status": d["status"],
        "plan": d.get("plan") or "standard", "contact": d.get("contact") or "",
        "source": d.get("source") or ("self" if "自助注册" in (d.get("notes") or "") else "platform"),
        "contact_email": d.get("contact_email") or "", "notes": d.get("notes") or "",
        "max_users": int(d.get("max_users") or 0), "daily_send_limit": int(d.get("daily_send_limit") or 0),
        "ai_trial_limit": int(d.get("ai_trial_limit") or 0),
        "created_at": d["created_at"], "updated_at": d["updated_at"],
        "suspended_at": d.get("suspended_at"),
        "subscription_started_at": d.get("subscription_started_at") or "",
        "subscription_expires_at": d.get("subscription_expires_at") or "",
        "subscription": sub,
        "ai": ai,
        "user_count": ucount,
        "admin_user_id": admin["id"] if admin else 0,
        "admin_username": admin["username"] if admin else "",
        "admin_email": (admin["email"] if admin else "") or "",
        "admin_email_verified": bool(admin["email_verified"]) if admin else False,
        "admin_last_login": admin["last_login"] if admin else None,
        "stats": _tenant_stats(d["id"]),
        "usage": _usage_counts(d["id"]),
    }


def _clamp(v, lo, hi, label, default):
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise HTTPException(400, f"{label}必须是整数")
    if n < lo or n > hi:
        raise HTTPException(400, f"{label}需在 {lo}–{hi} 之间")
    return n


# ---------------- Schemas ----------------
class TenantCreateIn(BaseModel):
    name: str
    code: str
    contact: str = ""
    contact_email: str = ""
    notes: str = ""
    plan: Optional[str] = None
    max_users: Optional[int] = None
    daily_send_limit: Optional[int] = None
    ai_trial_limit: Optional[int] = None
    admin_username: str = "admin"
    subscription_expires_at: Optional[str] = None


class TenantUpdateIn(BaseModel):
    name: Optional[str] = None
    status: Optional[str] = None
    plan: Optional[str] = None
    contact: Optional[str] = None
    contact_email: Optional[str] = None
    notes: Optional[str] = None
    max_users: Optional[int] = None
    daily_send_limit: Optional[int] = None
    ai_trial_limit: Optional[int] = None
    subscription_expires_at: Optional[str] = None   # 手工设置到期时间（YYYY-MM-DD 或 ISO）；空串表示清空


class SubscriptionGrantIn(BaseModel):
    plan: str = "standard"
    days: int = 365
    ai_quota: int = 1000      # 本周期 AI 使用次数（0 表示不限次数）
    max_users: int = 0        # 0 表示不调整企业账号上限
    note: str = ""
    start_mode: str = "extend"  # extend=未到期顺延；reset=从今天起算


class LicenseCodeIn(BaseModel):
    count: int = 1
    plan: str = "standard"
    days: int = 365
    ai_quota: int = 1000      # 本周期 AI 使用次数（0 表示不限次数）
    max_users: int = 0        # 0 表示不调整企业账号上限
    note: str = ""


class AiAllocateIn(BaseModel):
    ai_quota: int = 0         # 设置总额 / 增额数量（0 表示不限次数）
    reset_used: bool = False  # 是否从当前时刻重新计算本周期已用次数
    mode: str = "set"        # set=设置总额；add=在现有有效额度上增加


class TeamUserCreateIn(BaseModel):
    username: str
    role: str = "member"
    display_name: str = ""
    email: str = ""


class TeamUserUpdateIn(BaseModel):
    role: Optional[str] = None
    display_name: Optional[str] = None
    email: Optional[str] = None   # None=不改，""=清空，非空=校验后设置
    reset_password: Optional[bool] = None


# ---------------- 平台超管：租户管理 ----------------
@router.get("/api/platform/overview")
def platform_overview(request: Request):
    _actor(request)
    m = db.master_connect()
    rows = m.execute("SELECT * FROM tenants ORDER BY id").fetchall()
    tenants = [_tenant_payload(m, r) for r in rows]
    users_total = m.execute("SELECT COUNT(*) c FROM users WHERE tenant_id>0").fetchone()["c"]
    super_cnt = m.execute("SELECT COUNT(*) c FROM users WHERE tenant_id=0").fetchone()["c"]
    m.close()
    totals = {k: sum(t["stats"].get(k, 0) for t in tenants) for k in ("leads", "sent", "replies", "orders")}
    totals["sent_today"] = sum(t["usage"].get("sent_today", 0) for t in tenants)
    totals["ai_calls_30d"] = sum(t["usage"].get("ai_calls_30d", 0) for t in tenants)
    totals["searches_30d"] = sum(t["usage"].get("searches_30d", 0) for t in tenants)
    totals["ai_used_period"] = sum(int((t.get("ai") or {}).get("used") or 0) for t in tenants)
    totals["ai_allocated_period"] = sum(
        int((t.get("ai") or {}).get("limit") or 0) for t in tenants if not (t.get("ai") or {}).get("unlimited"))
    totals["ai_calls_today"] = sum(t["usage"].get("ai_calls_today", 0) for t in tenants)
    totals["products"] = sum(t["stats"].get("products", 0) for t in tenants)
    expiring = [{"id": t["id"], "code": t["code"], "name": t["name"],
                 "expires_at": t["subscription_expires_at"], "days_left": t["subscription"]["days_left"],
                 "state": t["subscription"]["state"], "admin_email": t["admin_email"]}
                for t in tenants if t["status"] == "active" and t["subscription"]["state"] in ("expiring", "expired")]
    today = date.today()
    d7 = (today - timedelta(days=6)).isoformat()
    d30 = (today - timedelta(days=29)).isoformat()
    new7 = sum(1 for t in tenants if (t.get("created_at") or "")[:10] >= d7)
    new30 = sum(1 for t in tenants if (t.get("created_at") or "")[:10] >= d30)
    active7 = 0
    for t in tenants:
        last = max((t["usage"].get("last_activity") or ""), (t["stats"].get("last_activity") or ""),
                   (t.get("admin_last_login") or ""))
        if last[:10] >= d7:
            active7 += 1
    plans = {}
    for t in tenants:
        plans[t["plan"]] = plans.get(t["plan"], 0) + 1
    since24 = (datetime.now() - timedelta(hours=24)).isoformat(timespec="seconds")
    sec_events_24h = security.count_events_since(since24)
    failed_24h = (security.count_events_since(since24, "login_failed")
                  + security.count_events_since(since24, "totp_failed"))
    llm_pub = platform_llm.public_config()
    m = db.master_connect()
    platform_admins = []
    try:
        for r in m.execute("SELECT id,username,role,display_name,last_login,disabled,totp_enabled "
                           "FROM users WHERE tenant_id=0 ORDER BY id").fetchall():
            platform_admins.append(dict(r))
    except Exception:
        platform_admins = []
    m.close()
    return {
        "tenants_total": len(tenants),
        "tenants_active": sum(1 for t in tenants if t["status"] == "active"),
        "tenants_suspended": sum(1 for t in tenants if t["status"] != "active"),
        "tenants_pending": sum(1 for t in tenants if t["status"] == "pending"),
        "tenants_trial": sum(1 for t in tenants if t["subscription"]["state"] == "trial"),
        "tenants_sub_active": sum(1 for t in tenants if t["subscription"]["state"] == "active"),
        "tenants_expiring": sum(1 for t in tenants if t["subscription"]["state"] == "expiring"),
        "tenants_expired": sum(1 for t in tenants if t["subscription"]["state"] == "expired"),
        "tenants_self_registered": sum(1 for t in tenants if t.get("source") == "self"),
        "new_tenants_7d": new7,
        "new_tenants_30d": new30,
        "active_tenants_7d": active7,
        "plan_counts": plans,
        "expiring_tenants": expiring,
        "tenant_users": users_total,
        "platform_users": super_cnt,
        "platform_admins": platform_admins,
        "totals": totals,
        "security": {"events_24h": sec_events_24h, "failed_logins_24h": failed_24h},
        "health": {
            "smtp_configured": mailer.configured(),
            "platform_llm_available": bool(llm_pub.get("available")),
            "platform_llm_cooling_down": bool(llm_pub.get("cooling_down")),
            "reminder_thread": bool(getattr(license.start_reminder_thread, "_started", False)),
            "reminder_days": license.REMIND_DAYS,
        },
        "runtime": os.getenv("AL_RUNTIME", "local"),
    }


@router.get("/api/platform/health-probe")
def platform_health_probe(request: Request):
    """系统健康度：逐项真实探测各功能/接口/后台线程，返回状态、错误详情与检查时间。
    只读探测，不修改任何数据；单项失败不影响其它项，也不让整个接口失败。"""
    _actor(request)
    checked = db.now()
    items = []

    def add(key, name, ok, detail, error="", warn=False):
        items.append({"key": key, "name": name,
                      "status": "error" if not ok else ("warn" if warn else "ok"),
                      "detail": str(detail or ""), "error": str(error or ""),
                      "checked_at": checked})

    # 1. 主库读写
    try:
        m = db.master_connect()
        n = m.execute("SELECT COUNT(*) c FROM tenants").fetchone()["c"]
        m.close()
        add("master_db", "主数据库", True, f"可读，共 {n} 家企业")
    except Exception as e:
        add("master_db", "主数据库", False, "主库不可访问", str(e))

    # 2. 租户业务库可读性（逐个尝试）
    try:
        m = db.master_connect()
        rows = m.execute("SELECT id,code FROM tenants ORDER BY id").fetchall()
        m.close()
        bad, okcnt = [], 0
        for r in rows:
            if not db.tenant_db_exists(r["id"]):
                bad.append(f"{r['code']}(缺库文件)"); continue
            try:
                c = db.tenant_connect(r["id"])
                c.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
                c.close()
                okcnt += 1
            except Exception as e:
                bad.append(f"{r['code']}({e})")
        add("tenant_db", "租户业务库", not bad,
            f"{okcnt}/{len(rows)} 个租户库可读" + (f"；异常：{'、'.join(bad)}" if bad else ""),
            "；".join(bad) if bad else "", warn=bool(bad) and okcnt > 0)
    except Exception as e:
        add("tenant_db", "租户业务库", False, "无法枚举租户", str(e))

    # 3. 系统发信 SMTP
    try:
        mc = mailer.public_config()
        add("smtp", "系统邮件（SMTP）", bool(mc.get("configured")),
            (f"已配置 {mc.get('user')} · {mc.get('host')}:{mc.get('port')}" if mc.get("configured")
             else "未配置：线上无法发送验证/找回/续费邮件"),
            "" if mc.get("configured") else "SMTP 未配置")
    except Exception as e:
        add("smtp", "系统邮件（SMTP）", False, "探测失败", str(e))

    # 4. 平台共享 AI 大模型
    try:
        lc = platform_llm.public_config()
        cool = bool(lc.get("cooling_down"))
        ok = bool(lc.get("available")) and not cool
        label = lc.get("provider_label") or lc.get("provider") or "平台默认模型"
        detail = (f"{label} / {lc.get('model')}" if lc.get("available") else "未启用或未配置 Key")
        if cool:
            detail += f" · 冷却中（剩余 {lc.get('cooldown_left_seconds', 0)} 秒）"
        add("platform_llm", "平台共享 AI 模型", ok, detail,
            lc.get("last_error") or "" if cool else "", warn=cool)
    except Exception as e:
        add("platform_llm", "平台共享 AI 模型", False, "探测失败", str(e))

    # 5. Apollo 平台共享 Key
    try:
        pc = platform_settings.get_config()
        enabled = bool(pc.get("apollo_enabled"))
        has_key = bool(pc.get("apollo_api_key"))
        add("apollo", "Apollo 平台共享", has_key or not enabled,
            (f"已启用 · 平台 Key 已配置" if enabled and has_key
             else ("已启用但未配置平台 Key" if enabled else "已关闭（企业须用自有 Key）")),
            "已启用但缺少平台 Key" if enabled and not has_key else "",
            warn=enabled and not has_key)
    except Exception as e:
        add("apollo", "Apollo 平台共享", False, "探测失败", str(e))

    # 6. Hunter 平台共享 Key
    try:
        pc = platform_settings.get_config()
        enabled = bool(pc.get("hunter_enabled"))
        has_key = bool(pc.get("hunter_api_key"))
        add("hunter", "Hunter 平台共享", has_key or not enabled,
            (f"已启用 · 平台 Key 已配置 · 免费体验 {pc.get('hunter_trial_limit', 0)} 次" if enabled and has_key
             else ("已启用但未配置平台 Key" if enabled else "已关闭（企业须用自有 Key）")),
            "已启用但缺少平台 Key" if enabled and not has_key else "",
            warn=enabled and not has_key)
    except Exception as e:
        add("hunter", "Hunter 平台共享", False, "探测失败", str(e))

    # 7. 续费提醒后台线程
    try:
        started = bool(getattr(license.start_reminder_thread, "_started", False))
        disabled = bool(os.getenv("AL_DISABLE_REMINDER_THREAD"))
        add("reminder_thread", "续费提醒线程", started or disabled,
            ("已运行" if started else ("已按配置禁用" if disabled else "未启动")),
            "" if (started or disabled) else "线程未启动", warn=disabled)
    except Exception as e:
        add("reminder_thread", "续费提醒线程", False, "探测失败", str(e))

    # 8. 自动接待后台线程
    try:
        from . import loop
        started = bool(getattr(loop, "_autopilot_thread_started", False))
        add("autopilot_thread", "AI 自动接待线程", True,
            ("已运行" if started else "待命（按需启动）"),
            "", warn=not started)
    except Exception as e:
        add("autopilot_thread", "AI 自动接待线程", True, "未能读取状态（不阻断）", str(e), warn=True)

    # 9. 安全事件（24h）
    try:
        since = (datetime.now() - timedelta(hours=24)).isoformat(timespec="seconds")
        ev = security.count_events_since(since)
        failed = (security.count_events_since(since, "login_failed")
                  + security.count_events_since(since, "totp_failed"))
        add("security", "安全与审计", True,
            f"近 24h {ev} 起事件，其中失败登录/TOTP {failed} 次", "",
            warn=failed >= 10)
    except Exception as e:
        add("security", "安全与审计", True, "未能读取事件（不阻断）", str(e), warn=True)

    # 10. 运行环境
    add("runtime", "运行环境", True,
        ("线上演示环境（cloud）" if os.getenv("AL_RUNTIME") == "cloud" else "本地环境（local）"))

    ok_cnt = sum(1 for x in items if x["status"] == "ok")
    warn_cnt = sum(1 for x in items if x["status"] == "warn")
    err_cnt = sum(1 for x in items if x["status"] == "error")
    score = round((ok_cnt + warn_cnt * 0.5) / len(items) * 100) if items else 0
    return {"ok": True, "score": score, "checked_at": checked,
            "summary": {"total": len(items), "ok": ok_cnt, "warn": warn_cnt, "error": err_cnt},
            "items": items}


@router.get("/api/platform/tenants")
def list_tenants(request: Request, q: str = "", status: str = "", sub: str = ""):
    """企业列表；支持按关键字（名称 / 代码 / 管理员 / 邮箱）、状态、订阅状态筛选。"""
    _actor(request)
    m = db.master_connect()
    rows = m.execute("SELECT * FROM tenants ORDER BY id").fetchall()
    out = [_tenant_payload(m, r) for r in rows]
    m.close()
    kw = (q or "").strip().lower()
    if kw:
        def hit(t):
            blob = " ".join(str(t.get(k) or "") for k in
                            ("name", "code", "plan", "contact", "contact_email", "admin_username", "admin_email", "notes")).lower()
            return kw in blob
        out = [t for t in out if hit(t)]
    st = (status or "").strip().lower()
    if st:
        out = [t for t in out if (t.get("status") or "") == st]
    sb = (sub or "").strip().lower()
    if sb:
        out = [t for t in out if ((t.get("subscription") or {}).get("state") or "") == sb]
    return out


@router.post("/api/platform/impersonate/{tid}")
def impersonate_tenant(tid: int, request: Request):
    """平台超管进入指定企业工作台代管：当前会话临时以该企业管理员身份操作，
    可编辑该企业的客户（线索）等全部业务信息。退出调用 /api/auth/impersonate-exit。"""
    actor = _actor(request)
    # 仅真正的平台超管可进入代管（代管中的会话 role 已是 admin，不能再进入）
    if actor.get("role") not in ("superadmin", "operator") or actor.get("real_role"):
        raise HTTPException(403, "仅平台管理员可进入企业代管")
    m = db.master_connect()
    t = m.execute("SELECT id,code,name,status FROM tenants WHERE id=?", (tid,)).fetchone()
    if not t:
        m.close()
        raise HTTPException(404, "企业不存在")
    if (t["status"] or "active") != "active":
        m.close()
        raise HTTPException(403, "该企业已停用，无法进入代管")
    token = auth.token_from_request(request)
    if not token:
        m.close()
        raise HTTPException(401, "未登录")
    m.execute("UPDATE sessions SET impersonate_tenant=? WHERE token_hash=?",
              (tid, auth._token_hash(token)))
    m.execute("INSERT INTO platform_activities(tenant_id,type,detail,created_at) VALUES(?,?,?,?)",
              (tid, "impersonate", f"平台管理员 {actor.get('username')} 进入企业 [{t['code']}] 代管", db.now()))
    m.commit()
    m.close()
    security.log_event("impersonate_start",
                       f"平台管理员 {actor.get('username')} 进入企业「{t['name']}」（{t['code']}）代管",
                       request, username=str(actor.get("username") or ""), tenant_code=str(t["code"] or ""),
                       severity="notice")
    # 返回代管后的身份
    fresh = auth.user_from_token(token)
    return {"ok": True, "user": fresh}


@router.get("/api/platform/usage")
def platform_usage(request: Request):
    """平台用量看板：逐企业运行情况、今日/近 30 天用量与配额，供计费参考。"""
    _actor(request)
    m = db.master_connect()
    rows = m.execute("SELECT id,code,name,status,plan,max_users,daily_send_limit,subscription_started_at,"
                     "subscription_expires_at FROM tenants ORDER BY id").fetchall()
    out = []
    for r in rows:
        tid = r["id"]
        admin = m.execute("SELECT username,last_login,email FROM users WHERE tenant_id=? ORDER BY (role='admin') DESC, id LIMIT 1", (tid,)).fetchone()
        users = m.execute("SELECT COUNT(*) c FROM users WHERE tenant_id=?", (tid,)).fetchone()["c"]
        ai = ai_quota.snapshot(tid)
        out.append({
            "id": tid, "code": r["code"], "name": r["name"], "status": r["status"], "plan": r["plan"],
            "admin_username": admin["username"] if admin else "",
            "admin_email": (admin["email"] if admin else "") or "",
            "admin_last_login": admin["last_login"] if admin else None,
            "user_count": users, "max_users": int(r["max_users"] or 0),
            "daily_send_limit": int(r["daily_send_limit"] or 0),
            "subscription": license.subscription_of_row(r),
            "ai": ai,
            "stats": _tenant_stats(tid), "usage": _usage_counts(tid),
        })
    m.close()
    return {"tenants": out, "today": date.today().isoformat()}


@router.post("/api/platform/tenants", status_code=201)
def create_tenant(payload: TenantCreateIn, request: Request):
    actor = _require_owner(request, "开通新企业")
    name = (payload.name or "").strip()
    if not name or len(name) > 60:
        raise HTTPException(400, "请填写企业名称（不超过 60 字）")
    code = (payload.code or "").strip().lower()
    err = auth.validate_tenant_code(code)
    if err:
        raise HTTPException(400, err)
    admin_username = (payload.admin_username or "admin").strip()
    err = auth.validate_username(admin_username)
    if err:
        raise HTTPException(400, err)
    pcfg = platform_settings.get_config()
    max_users = _clamp(payload.max_users if payload.max_users is not None else pcfg.get("default_max_users"),
                       1, 1000, "最大成员账号数", 10)
    send_limit = _clamp(payload.daily_send_limit if payload.daily_send_limit is not None else pcfg.get("default_daily_send_limit"),
                        0, 100000, "每日发信上限", 0)
    ai_limit = _clamp(payload.ai_trial_limit if payload.ai_trial_limit is not None else pcfg.get("default_ai_limit"),
                      0, 100000, "AI 体验次数上限", 10)
    plan = (payload.plan if payload.plan is not None else pcfg.get("default_plan") or "trial").strip()
    if plan not in platform_settings.PLANS:
        raise HTTPException(400, "套餐只能是 trial / standard / pro")
    contact_email = (payload.contact_email or "").strip()[:120]
    admin_email = auth.normalize_email(contact_email)
    if admin_email:
        err = auth.validate_email(admin_email)
        if err:
            raise HTTPException(400, "联系邮箱格式不正确")
    subscription_expires_at = ""
    if payload.subscription_expires_at is not None:
        try:
            subscription_expires_at = license.normalize_expiry(payload.subscription_expires_at)
        except ValueError as e:
            raise HTTPException(400, str(e))
    m = db.master_connect()
    if m.execute("SELECT 1 FROM tenants WHERE lower(code)=?", (code,)).fetchone():
        m.close()
        raise HTTPException(409, f"企业代码「{code}」已被占用，请换一个")
    if admin_email and m.execute("SELECT 1 FROM users WHERE email<>'' AND lower(email)=?", (admin_email,)).fetchone():
        m.close()
        raise HTTPException(409, "该联系邮箱已被其他账号使用，请更换邮箱")
    ts = db.now()
    try:
        cur = m.execute(
            "INSERT INTO tenants(code,name,status,source,plan,contact,contact_email,notes,max_users,daily_send_limit,"
            "ai_trial_limit,subscription_started_at,subscription_expires_at,ai_period_start,created_at,updated_at) "
            "VALUES(?,?,'active','platform',?,?,?,?,?,?,?,?,?,?,?,?)",
            (code, name, plan, (payload.contact or "").strip()[:60], contact_email,
             (payload.notes or "").strip()[:400], max_users, send_limit, ai_limit,
             ts if subscription_expires_at else "", subscription_expires_at, db.now_us(), ts, ts))
        tid = cur.lastrowid
        m.execute(
            "INSERT INTO users(tenant_id,username,password_hash,role,display_name,must_change_pw,email,email_verified,created_at,updated_at) "
            "VALUES(?,?,?,'admin',?,1,?,?,?,?)",
            (tid, admin_username, auth.hash_password(auth.DEFAULT_PASSWORD), "企业管理员",
             admin_email, 1 if admin_email else 0, ts, ts))
        m.commit()
    except db.IntegrityError:
        m.rollback()
        m.close()
        raise HTTPException(409, "企业代码或管理员账号冲突，请检查后重试")
    # 初始化该租户的独立业务空库（不复制任何模板客户数据）
    try:
        db.init_tenant_db(tid, blank=True, company=name)
    except Exception as e:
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
    row = m.execute("SELECT * FROM tenants WHERE id=?", (tid,)).fetchone()
    t = _tenant_payload(m, row)
    m.execute("INSERT INTO platform_activities(tenant_id,type,detail,created_at) VALUES(0,?,?,?)",
              ("tenant_created", f"平台管理员 {actor['username']} 开通企业「{name}」（代码 {code}）", ts))
    m.commit()
    m.close()
    return {
        "ok": True, "tenant": t,
        "credentials": {
            "tenant_code": code, "username": admin_username, "password": auth.DEFAULT_PASSWORD,
            "must_change_password": True,
            "note": "请把企业代码、初始账号密码交给客户；客户首次登录必须修改密码。",
        },
    }


@router.put("/api/platform/tenants/{tid}")
def update_tenant(tid: int, payload: TenantUpdateIn, request: Request):
    actor = _require_owner(request, "修改企业配置（配额 / 状态 / 到期日）")
    m = db.master_connect()
    row = m.execute("SELECT * FROM tenants WHERE id=?", (tid,)).fetchone()
    if not row:
        m.close()
        raise HTTPException(404, "企业不存在")
    fields, args = [], []
    if payload.name is not None:
        name = payload.name.strip()
        if not name or len(name) > 60:
            m.close()
            raise HTTPException(400, "请填写企业名称（不超过 60 字）")
        fields.append("name=?"); args.append(name)
    if payload.plan is not None:
        plan = (payload.plan or "").strip()
        if plan not in platform_settings.PLANS:
            m.close()
            raise HTTPException(400, "套餐只能是 trial / standard / pro")
        fields.append("plan=?"); args.append(plan)
    if payload.contact is not None:
        fields.append("contact=?"); args.append(payload.contact.strip()[:60])
    contact_email_val = None
    if payload.contact_email is not None:
        contact_email_val = (payload.contact_email or "").strip()[:120]
        if contact_email_val:
            err = auth.validate_email(auth.normalize_email(contact_email_val))
            if err:
                m.close()
                raise HTTPException(400, "联系邮箱格式不正确")
        fields.append("contact_email=?"); args.append(contact_email_val)
    if payload.notes is not None:
        fields.append("notes=?"); args.append(payload.notes.strip()[:400])
    if payload.max_users is not None:
        n = _clamp(payload.max_users, 1, 1000, "最大成员账号数", 10)
        cur_users = m.execute("SELECT COUNT(*) c FROM users WHERE tenant_id=?", (tid,)).fetchone()["c"]
        if n < cur_users:
            m.close()
            raise HTTPException(400, f"该企业当前已有 {cur_users} 个账号，最大账号数不能小于 {cur_users}")
        fields.append("max_users=?"); args.append(n)
    if payload.daily_send_limit is not None:
        fields.append("daily_send_limit=?"); args.append(_clamp(payload.daily_send_limit, 0, 100000, "每日发信上限", 0))
    if payload.ai_trial_limit is not None:
        fields.append("ai_trial_limit=?"); args.append(_clamp(payload.ai_trial_limit, 0, 100000, "AI 使用次数上限", 10))
    if payload.subscription_expires_at is not None:
        try:
            exp = license.normalize_expiry(payload.subscription_expires_at)
        except ValueError as e:
            m.close()
            raise HTTPException(400, str(e))
        fields.append("subscription_expires_at=?"); args.append(exp)
        if exp:
            cur = m.execute("SELECT subscription_started_at, subscription_expires_at FROM tenants WHERE id=?", (tid,)).fetchone()
            if not (cur["subscription_started_at"] or "").strip() or not (cur["subscription_expires_at"] or "").strip():
                fields.append("subscription_started_at=?"); args.append(db.now())
                fields.append("ai_period_start=?"); args.append(db.now_us())
    status_changed_to = None
    if payload.status is not None:
        st = payload.status.strip().lower()
        if st not in ("active", "suspended"):
            m.close()
            raise HTTPException(400, "状态只能是 active（正常）或 suspended（停用）")
        fields.append("status=?"); args.append(st)
        if st == "suspended":
            fields.append("suspended_at=?"); args.append(db.now())
            status_changed_to = "suspended"
        else:
            fields.append("suspended_at=?"); args.append(None)
    if not fields:
        m.close()
        raise HTTPException(400, "没有需要修改的内容")
    fields.append("updated_at=?"); args.append(db.now())
    m.execute(f"UPDATE tenants SET {', '.join(fields)} WHERE id=?", (*args, tid))
    # 企业管理员尚未绑定邮箱时，自动把企业联系邮箱绑定为管理员邮箱，便于使用「发送改密链接」
    if contact_email_val:
        em = auth.normalize_email(contact_email_val)
        adm = m.execute(
            "SELECT id FROM users WHERE tenant_id=? AND role='admin' AND (email IS NULL OR email='') "
            "ORDER BY id LIMIT 1", (tid,)).fetchone()
        if adm and not m.execute("SELECT 1 FROM users WHERE email<>'' AND lower(email)=? AND id<>?",
                                 (em, adm["id"])).fetchone():
            m.execute("UPDATE users SET email=?, email_verified=1, updated_at=? WHERE id=?",
                      (em, db.now(), adm["id"]))
    if status_changed_to == "suspended":
        # 停用立即生效：踢掉该企业所有登录会话，并清除平台账号对该企业的代管状态
        m.execute("DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE tenant_id=?)", (tid,))
        m.execute("DELETE FROM sessions WHERE impersonate_tenant=?", (tid,))
    m.execute("INSERT INTO platform_activities(tenant_id,type,detail,created_at) VALUES(0,?,?,?)",
              ("tenant_updated", f"平台管理员 {actor['username']} 更新企业 #{tid}「{row['name']}」", db.now()))
    m.commit()
    row = m.execute("SELECT * FROM tenants WHERE id=?", (tid,)).fetchone()
    t = _tenant_payload(m, row)
    m.close()
    return {"ok": True, "tenant": t}


@router.post("/api/platform/tenants/{tid}/reset-admin")
def reset_tenant_admin(tid: int, request: Request):
    actor = _require_owner(request, "重置企业管理员密码")
    m = db.master_connect()
    row = m.execute("SELECT * FROM tenants WHERE id=?", (tid,)).fetchone()
    if not row:
        m.close()
        raise HTTPException(404, "企业不存在")
    admins = m.execute("SELECT id,username FROM users WHERE tenant_id=? AND role='admin' ORDER BY id", (tid,)).fetchall()
    ts = db.now()
    if admins:
        target = admins[0]
        m.execute("UPDATE users SET password_hash=?,must_change_pw=1,updated_at=? WHERE id=?",
                  (auth.hash_password(auth.DEFAULT_PASSWORD), ts, target["id"]))
        uname = target["username"]
    else:
        uname = auth.DEFAULT_USERNAME
        if m.execute("SELECT 1 FROM users WHERE tenant_id=? AND username=?", (tid, uname)).fetchone():
            uname = f"admin{int(ts[11:13] + ts[14:16])}"
        m.execute("INSERT INTO users(tenant_id,username,password_hash,role,display_name,must_change_pw,created_at,updated_at) "
                  "VALUES(?,?,?,'admin','企业管理员',1,?,?)",
                  (tid, uname, auth.hash_password(auth.DEFAULT_PASSWORD), ts, ts))
    m.execute("DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE tenant_id=?)", (tid,))
    m.execute("INSERT INTO platform_activities(tenant_id,type,detail,created_at) VALUES(0,?,?,?)",
              ("tenant_reset_admin", f"平台管理员 {actor['username']} 重置企业「{row['name']}」管理员密码", ts))
    m.commit()
    m.close()
    return {"ok": True, "credentials": {"tenant_code": row["code"], "username": uname,
                                        "password": auth.DEFAULT_PASSWORD, "must_change_password": True}}


@router.post("/api/platform/tenants/{tid}/send-reset-link")
def send_tenant_reset_link(tid: int, request: Request):
    """平台后台通过邮箱向企业管理员发送「重置密码」链接。"""
    actor = _actor(request)
    m = db.master_connect()
    row = m.execute("SELECT * FROM tenants WHERE id=?", (tid,)).fetchone()
    if not row:
        m.close()
        raise HTTPException(404, "企业不存在")
    users = m.execute("SELECT id,username,email FROM users WHERE tenant_id=? ORDER BY (role='admin') DESC, id",
                      (tid,)).fetchall()
    m.close()
    target = next((u for u in users if (u["email"] or "").strip()), None)
    if not target:
        raise HTTPException(400, "该企业账号尚未绑定邮箱，无法发送改密链接；请先在客户资料中补充邮箱或使用重置管理员密码")
    email = auth.normalize_email(target["email"])
    mail = auth.send_reset_email(target["id"], email, request,
                                 operator=f"平台管理员 {actor['username']}", purpose="reset_admin")
    auth.log_activity(0, "tenant_reset_link",
                      f"平台管理员 {actor['username']} 向企业「{row['name']}」账号 {target['username']} 的邮箱 {email} 发送改密链接")
    return {"ok": True, "email": email, "username": target["username"], "sent": bool(mail.get("sent")),
            "dev_link": mail.get("dev_link") or "", "message": mail.get("message", "")}


# ---------------- 平台直接授权（主流程） / 备用授权码 / AI 次数分配 / 续费提醒 ----------------
@router.post("/api/platform/tenants/{tid}/subscription-grant")
def grant_tenant_subscription(tid: int, payload: SubscriptionGrantIn, request: Request):
    """平台直接给企业开通 / 续费：保存后立即生效，企业端无需输入授权码。"""
    actor = _require_owner(request, "直接授权企业订阅")
    data = license.grant_subscription(
        tid, payload.plan, payload.days, payload.ai_quota, payload.max_users,
        payload.note, actor.get("username") or "", payload.start_mode)
    sub = data.get("subscription") or {}
    ai = data.get("ai") or {}
    ai_txt = "不限次数" if ai.get("unlimited") else f"{ai.get('limit', 0)} 次"
    prev = data.get("previous_state") or {}
    action = data.get("action") or "授权"
    exp_txt = str(sub.get("expires_at") or "").replace('T', ' ')[:16]
    if data.get("repeat"):
        message = (f"已重复授权并立即生效（{action}）：{sub.get('plan')} 到期由 "
                   f"{str(prev.get('expires_at') or '').replace('T', ' ')[:16]} 顺延至 {exp_txt} · AI {ai_txt}。"
                   "企业端无需任何操作。")
    else:
        message = (f"已直接授权并立即生效（{action}）：{sub.get('plan')} · 到期 {exp_txt} · AI {ai_txt}。"
                   "企业端无需任何操作。")
    return {"ok": True, "message": message,
            "license": data, "subscription": sub, "ai": ai,
            "previous_state": prev, "action": action, "repeat": bool(data.get("repeat"))}


@router.get("/api/platform/subscription-grants")
def get_subscription_grants(request: Request, limit: int = 100, tenant_id: int = 0):
    """平台直接授权历史（主流程记录）。"""
    _actor(request)
    return {"grants": license.list_grants(limit, tenant_id)}


@router.get("/api/platform/license-codes")
def get_license_codes(request: Request, limit: int = 300):
    """平台管理端：授权码列表（未使用 / 已使用 / 已作废）。"""
    _actor(request)
    return {"codes": license.list_codes(limit)}


@router.post("/api/platform/license-codes", status_code=201)
def create_license_codes(payload: LicenseCodeIn, request: Request):
    """平台管理端：批量生成授权码（绑定套餐、有效天数、AI 使用次数、成员账号上限）。"""
    actor = _require_owner(request, "生成授权码")
    count = _clamp(payload.count, 1, 50, "生成数量", 1)
    days = _clamp(payload.days, 1, 3650, "有效天数", 365)
    ai_q = _clamp(payload.ai_quota, 0, 100000000, "AI 使用次数", 1000)
    max_users = _clamp(payload.max_users, 0, 1000, "成员账号上限", 0)
    plan = (payload.plan or "standard").strip()
    if plan not in platform_settings.PLANS:
        raise HTTPException(400, "套餐只能是 trial / standard / pro")
    note = (payload.note or "").strip()[:200]
    codes = license.create_codes(count, plan, days, ai_q, max_users, note, actor.get("username") or "")
    auth.log_activity(0, "license_codes_created",
                      f"平台管理员 {actor.get('username')} 生成 {count} 个授权码（套餐 {plan}，{days} 天，AI 次数 {('不限' if ai_q <= 0 else ai_q)}）")
    return {"ok": True, "codes": codes, "count": len(codes)}


@router.post("/api/platform/license-codes/{cid}/revoke")
def revoke_license_code(cid: int, request: Request):
    actor = _require_owner(request, "作废授权码")
    r = license.revoke_code(cid)
    auth.log_activity(0, "license_code_revoked", f"平台管理员 {actor.get('username')} 作废授权码 #{cid}")
    return r


@router.post("/api/platform/tenants/{tid}/ai-quota")
def allocate_ai_quota(tid: int, payload: AiAllocateIn, request: Request):
    """平台管理端：设置或增加 AI 额度；试用有功能保底，订阅按分配值执行。"""
    actor = _require_owner(request, "分配企业 AI 使用次数")
    amount = _clamp(payload.ai_quota, 0, 100000000, "AI 使用次数", 0)
    mode = str(payload.mode or "set").strip().lower()
    if mode not in ("set", "add"):
        raise HTTPException(400, "额度模式只能是 set（设置总额）或 add（增额）")
    m = db.master_connect()
    row = m.execute("SELECT * FROM tenants WHERE id=?", (tid,)).fetchone()
    if not row:
        m.close()
        raise HTTPException(404, "企业不存在")
    ts = db.now()
    before = ai_quota.snapshot(tid)
    if mode == "add":
        if amount <= 0:
            m.close()
            raise HTTPException(400, "增额数量必须大于 0；改为不限次数请使用设置总额模式")
        if before.get("unlimited"):
            m.close()
            raise HTTPException(400, "当前企业已是不限次数，无需增额")
        base = int(before.get("limit") or 0)
        ai_q = base + amount
    else:
        ai_q = amount
    if payload.reset_used:
        m.execute("UPDATE tenants SET ai_trial_limit=?, ai_period_start=?, updated_at=? WHERE id=?",
                  (ai_q, db.now_us(), ts, tid))
    else:
        m.execute("UPDATE tenants SET ai_trial_limit=?, updated_at=? WHERE id=?",
                  (ai_q, ts, tid))
    action = "增额" if mode == "add" else "设置 AI 总额"
    detail = (f"平台管理员 {actor.get('username')} 为企业「{row['name']}」{action}："
              f"{'不限次数' if ai_q <= 0 else str(ai_q) + ' 次'}" + ("（已重置本周期已用计数）" if payload.reset_used else ""))
    m.execute("INSERT INTO platform_activities(tenant_id,type,detail,created_at) VALUES(?,?,?,?)",
              (tid, "ai_quota_allocated", detail, ts))
    m.commit()
    row = m.execute("SELECT * FROM tenants WHERE id=?", (tid,)).fetchone()
    t = _tenant_payload(m, row)
    m.close()
    return {"ok": True, "tenant": t, "message": detail}


@router.post("/api/platform/tenants/{tid}/send-renewal-reminder")
def send_tenant_renewal_reminder(tid: int, request: Request):
    """平台管理端：立即给临期 / 到期企业的管理员邮箱发送续费提醒。"""
    actor = _actor(request)
    res = license.send_reminder(tid, operator=f"平台管理员 {actor.get('username')}", force=True)
    return res


@router.post("/api/platform/subscriptions/remind-expiring")
def remind_expiring_tenants(request: Request):
    """平台管理端：一键给所有临期 / 到期企业发送续费提醒（强制发送）。"""
    actor = _actor(request)
    r = license.run_reminder_cycle(force=True)
    auth.log_activity(0, "renewal_remind_batch",
                      f"平台管理员 {actor.get('username')} 触发批量续费提醒：检查 {r.get('checked', 0)} 家，发送 {r.get('sent', 0)} 封")
    return r


@router.get("/api/platform/mail-logs")
def platform_mail_logs(request: Request, limit: int = 50, tenant_id: int = 0):
    """平台管理端：系统邮件发送记录（验证 / 改密链接 / 续费提醒），用于确认邮件是否真实发出。"""
    _actor(request)
    return {"logs": mailer.list_logs(limit, tenant_id)}


# ---------------- 平台系统邮件配置（注册验证 / 改密链接发信邮箱） ----------------
class PlatformMailIn(BaseModel):
    host: str = ""
    port: int = 587
    user: str = ""
    password: str = ""
    from_addr: str = ""
    from_name: str = "AutoLeads AI"


@router.get("/api/platform/mail-config")
def get_platform_mail_config(request: Request):
    _actor(request)
    return mailer.public_config()


@router.put("/api/platform/mail-config")
def put_platform_mail_config(payload: PlatformMailIn, request: Request):
    actor = _require_owner(request, "修改系统邮件发信配置")
    host = (payload.host or "").strip()
    user = (payload.user or "").strip()
    pwd = (payload.password or "").strip()
    if not host or not user:
        raise HTTPException(400, "请填写 SMTP 服务器地址与发信邮箱账号")
    if auth.validate_email(user):
        raise HTTPException(400, "发信邮箱地址格式不正确")
    old = mailer.public_config()
    if not pwd and not old.get("password_set"):
        raise HTTPException(400, "请填写 SMTP 授权码 / 密码")
    mailer.save_config(host, payload.port, user, pwd, payload.from_addr, payload.from_name)
    auth.log_activity(0, "mail_config", f"平台管理员 {actor['username']} 更新了系统邮件发信配置（{user}）")
    return {"ok": True, **mailer.public_config()}


# ---------------- 平台共享模型配置（服务商不限 DeepSeek，注册企业免填 Key 直接选用） ----------------
class PlatformLLMIn(BaseModel):
    provider: str = ""       # deepseek / openai / qwen / doubao / kimi / glm / custom；留空按地址推断
    api_key: str = ""
    base_url: str = ""
    model: str = ""
    enabled: bool = True


@router.get("/api/platform/llm-config")
def get_platform_llm_config(request: Request):
    _actor(request)
    return platform_llm.public_config()


@router.put("/api/platform/llm-config")
def put_platform_llm_config(payload: PlatformLLMIn, request: Request):
    actor = _require_owner(request, "修改平台共享模型配置")
    base = (payload.base_url or "").strip()
    if base and not base.startswith(("http://", "https://")):
        raise HTTPException(400, "接口地址 Base URL 需以 http(s):// 开头")
    prov = (payload.provider or "").strip().lower()
    if prov and prov not in platform_llm.PROVIDERS:
        raise HTTPException(400, "不支持的模型服务商，可选：" + "、".join(platform_llm.PROVIDERS))
    key = (payload.api_key or "").strip()
    old = platform_llm.public_config()
    if payload.enabled and not (key and not key.startswith("****")) and not old.get("api_key_set"):
        raise HTTPException(400, "请填写模型 API Key；若暂不配置，请将状态改为「停用」后再保存")
    pub = platform_llm.save_config(key, base, payload.model, payload.enabled,
                                   actor.get("username") or "", provider=prov)
    label = pub.get("provider_label") or "平台默认模型"
    auth.log_activity(0, "platform_llm",
                      f"平台管理员 {actor.get('username')} 更新了平台共享模型配置（{label}，{'启用' if pub['available'] else '未启用'}）")
    return {"ok": True, **pub}


@router.post("/api/platform/llm-config/test")
def test_platform_llm_config(request: Request):
    actor = _require_owner(request, "测试平台共享模型")
    if not platform_llm.available():
        raise HTTPException(400, "平台共享模型未启用或未填写 API Key")
    cfg = platform_llm.get_config()
    t0 = time.time()
    try:
        llm = services.OpenAILLM(api_key=cfg["api_key"], base_url=cfg["base_url"], model=cfg["model"])
        reply = llm.generate("请只回复四个字：连接成功", system="你是一个 API 连通性测试助手，严格按用户要求回复。")
    except Exception as e:
        hint = services.llm_error_hint(e)
        platform_llm.mark_failure(f"{hint}（{services.redact_error(e)[:100]}）")
        raise HTTPException(502, f"{hint}（{services.redact_error(e)[:160]}）")
    platform_llm.mark_success()
    return {"ok": True, "provider": "platform_deepseek", "model": cfg["model"],
            "vendor": cfg.get("provider") or "deepseek",
            "provider_label": cfg.get("provider_label") or "平台默认模型",
            "latency_ms": int((time.time() - t0) * 1000), "reply": (reply or "").strip()[:80]}


# ---------------- 企业租户：团队账号管理 ----------------
@router.get("/api/users")
def list_team_users(request: Request):
    actor = _actor(request)
    tid = int(actor.get("tenant_id") or 0)
    if tid <= 0:
        raise HTTPException(400, "平台管理员没有企业成员")
    m = db.master_connect()
    rows = m.execute(
        "SELECT id,username,role,display_name,email,email_verified,must_change_pw,last_login,created_at FROM users "
        "WHERE tenant_id=? ORDER BY (role='admin') DESC, id", (tid,)).fetchall()
    trow = m.execute("SELECT max_users FROM tenants WHERE id=?", (tid,)).fetchone()
    m.close()
    out = []
    for r in rows:
        d = dict(r)
        d["username"] = d["username"]
        d["must_change_pw"] = bool(d["must_change_pw"])
        d["email_verified"] = bool(d["email_verified"])
        d["is_self"] = d["id"] == actor.get("id")
        out.append(d)
    return {"users": out, "max_users": int(trow["max_users"] or 0) if trow else 0}


@router.post("/api/users", status_code=201)
def create_team_user(payload: TeamUserCreateIn, request: Request):
    actor = _actor(request)
    tid = int(actor.get("tenant_id") or 0)
    if tid <= 0:
        raise HTTPException(400, "平台管理员不能在租户下创建账号")
    username = (payload.username or "").strip()
    err = auth.validate_username(username)
    if err:
        raise HTTPException(400, err)
    role = (payload.role or "member").strip().lower()
    if role not in ("admin", "member"):
        raise HTTPException(400, "角色只能是 admin（管理员）或 member（成员）")
    m = db.master_connect()
    trow = m.execute("SELECT max_users,name FROM tenants WHERE id=?", (tid,)).fetchone()
    cnt = m.execute("SELECT COUNT(*) c FROM users WHERE tenant_id=?", (tid,)).fetchone()["c"]
    if trow and cnt >= int(trow["max_users"] or 0):
        m.close()
        raise HTTPException(400, f"已达到该企业账号数上限（{trow['max_users']} 个），请联系平台管理员调整配额")
    if m.execute("SELECT 1 FROM users WHERE tenant_id=? AND username=?", (tid, username)).fetchone():
        m.close()
        raise HTTPException(409, f"用户名「{username}」在本企业已存在")
    # 邮箱：留空则不绑定（成员仍可在「账号与安全」自助补绑）；非空则格式校验 + 全局唯一
    email = auth.normalize_email(payload.email or "")
    if email:
        err = auth.validate_email(email)
        if err:
            m.close()
            raise HTTPException(400, "邮箱：" + err)
        if m.execute("SELECT 1 FROM users WHERE email<>'' AND lower(email)=?", (email,)).fetchone():
            m.close()
            raise HTTPException(409, "该邮箱已被其他账号使用")
    ts = db.now()
    cur = m.execute(
        "INSERT INTO users(tenant_id,username,password_hash,role,display_name,must_change_pw,email,email_verified,created_at,updated_at) "
        "VALUES(?,?,?,?,?,1,?,?,?,?)",
        (tid, username, auth.hash_password(auth.DEFAULT_PASSWORD), role,
         (payload.display_name or "").strip()[:40], email, 1 if email else 0, ts, ts))
    m.commit()
    uid = cur.lastrowid
    m.close()
    auth.log_activity(tid, "team", f"管理员 {actor['username']} 新增成员账号 {username}（{role}）" + (f"，绑定邮箱 {email}" if email else ""))
    return {"ok": True, "id": uid, "username": username, "role": role, "email": email,
            "initial_password": auth.DEFAULT_PASSWORD, "must_change_password": True}


@router.put("/api/users/{uid}")
def update_team_user(uid: int, payload: TeamUserUpdateIn, request: Request):
    actor = _actor(request)
    tid = int(actor.get("tenant_id") or 0)
    m = db.master_connect()
    row = m.execute("SELECT * FROM users WHERE id=? AND tenant_id=?", (uid, tid)).fetchone() if tid > 0 else None
    if not row:
        m.close()
        raise HTTPException(404, "成员不存在")
    fields, args = [], []
    new_role = None
    if payload.role is not None:
        new_role = payload.role.strip().lower()
        if new_role not in ("admin", "member"):
            m.close()
            raise HTTPException(400, "角色只能是 admin（管理员）或 member（成员）")
        if row["role"] == "admin" and new_role != "admin":
            admins = m.execute("SELECT COUNT(*) c FROM users WHERE tenant_id=? AND role='admin'", (tid,)).fetchone()["c"]
            if admins <= 1:
                m.close()
                raise HTTPException(400, "至少保留 1 个企业管理员，不能把最后一个管理员降为成员")
        fields.append("role=?"); args.append(new_role)
    if payload.display_name is not None:
        fields.append("display_name=?"); args.append(payload.display_name.strip()[:40])
    # 邮箱：None=不改，""=清空，非空=格式校验 + 全局唯一
    email_changed = False
    if payload.email is not None:
        email = auth.normalize_email(payload.email or "")
        if email:
            err = auth.validate_email(email)
            if err:
                m.close()
                raise HTTPException(400, "邮箱：" + err)
            if m.execute("SELECT 1 FROM users WHERE email<>'' AND lower(email)=? AND id<>?", (email, uid)).fetchone():
                m.close()
                raise HTTPException(409, "该邮箱已被其他账号使用")
        fields.append("email=?"); args.append(email)
        fields.append("email_verified=?"); args.append(1 if email else 0)
        email_changed = email != (row["email"] or "")
    reset = bool(payload.reset_password)
    if reset:
        if uid == actor.get("id"):
            m.close()
            raise HTTPException(400, "重置自己的密码请使用右上角「账号与安全」")
        fields.append("password_hash=?"); args.append(auth.hash_password(auth.DEFAULT_PASSWORD))
        fields.append("must_change_pw=?"); args.append(1)
    if not fields:
        m.close()
        raise HTTPException(400, "没有需要修改的内容")
    fields.append("updated_at=?"); args.append(db.now())
    m.execute(f"UPDATE users SET {', '.join(fields)} WHERE id=?", (*args, uid))
    if reset:
        m.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
    m.commit()
    m.close()
    detail = f"管理员 {actor['username']} 更新成员 {row['username']}"
    if email_changed:
        detail += f"（邮箱变更为 {payload.email.strip() or '空'}）"
    auth.log_activity(tid, "team", detail)
    return {"ok": True, "reset_password": reset, "email_changed": email_changed,
            "initial_password": auth.DEFAULT_PASSWORD if reset else None}


@router.delete("/api/users/{uid}")
def delete_team_user(uid: int, request: Request):
    actor = _actor(request)
    tid = int(actor.get("tenant_id") or 0)
    if uid == actor.get("id"):
        raise HTTPException(400, "不能删除当前登录的账号")
    m = db.master_connect()
    row = m.execute("SELECT * FROM users WHERE id=? AND tenant_id=?", (uid, tid)).fetchone() if tid > 0 else None
    if not row:
        m.close()
        raise HTTPException(404, "成员不存在")
    if row["role"] == "admin":
        admins = m.execute("SELECT COUNT(*) c FROM users WHERE tenant_id=? AND role='admin'", (tid,)).fetchone()["c"]
        if admins <= 1:
            m.close()
            raise HTTPException(400, "至少保留 1 个企业管理员，不能删除最后一个管理员")
    m.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
    m.execute("DELETE FROM users WHERE id=?", (uid,))
    m.commit()
    m.close()
    auth.log_activity(tid, "team", f"管理员 {actor['username']} 删除成员 {row['username']}")
    return {"ok": True}
