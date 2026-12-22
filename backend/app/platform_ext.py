"""平台管理端增强接口（运营账号、企业详情、备注、强制下线、归档注销、系统设置、审计与安全事件、CSV 导出、邮件测试）。

权限模型：
- superadmin（超级管理员）：全部平台能力（含修改配置 / 配额 / 授权码 / 运营账号 / 注销企业）
- operator（平台运营 / 客服）：查看全部信息，执行日常支持操作（发改密链接、续费提醒、强制下线、代管、备注、导出）
所有敏感操作写入 platform_activities（审计日志）与 security_events（安全事件）。
"""
import csv
import io
import json
import os
import sqlite3
from datetime import date, datetime

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel
from typing import Optional

from . import auth, db, license, mailer, mysql_adapter, platform, platform_llm, platform_settings, security, services
from .platform import _actor, _is_owner, _require_owner, _tenant_payload

router = APIRouter()

PLATFORM_ADMIN_ROLES = ("superadmin", "operator")
ROLE_LABELS = {"superadmin": "超级管理员", "operator": "平台运营"}


def _now() -> str:
    return db.now()


# ---------------- 系统设置 ----------------
class PlatformSettingsIn(BaseModel):
    site_name: Optional[str] = None
    support_email: Optional[str] = None
    announcement: Optional[str] = None
    registration_enabled: Optional[bool] = None
    default_plan: Optional[str] = None
    default_ai_limit: Optional[int] = None
    default_max_users: Optional[int] = None
    default_daily_send_limit: Optional[int] = None
    hunter_enabled: Optional[bool] = None
    hunter_api_key: Optional[str] = None
    hunter_trial_limit: Optional[int] = None
    apollo_enabled: Optional[bool] = None
    apollo_api_key: Optional[str] = None
    apollo_trial_limit: Optional[int] = None


@router.get("/api/platform/settings")
def get_settings(request: Request):
    _actor(request)
    return platform_settings.public_config()


@router.put("/api/platform/settings")
def put_settings(payload: PlatformSettingsIn, request: Request):
    actor = _require_owner(request, "修改平台系统设置")
    data = payload.model_dump(exclude_none=True)
    em = (data.get("support_email") or "").strip()
    if em:
        err = auth.validate_email(em)
        if err:
            raise HTTPException(400, "支持邮箱格式不正确")
    if "site_name" in data:
        name = (data["site_name"] or "").strip()
        if not name or len(name) > 60:
            raise HTTPException(400, "站点名称不能为空且不超过 60 字")
        data["site_name"] = name
    if "announcement" in data and len(data["announcement"] or "") > 500:
        raise HTTPException(400, "登录页公告不能超过 500 字")
    if "default_plan" in data and data["default_plan"] not in platform_settings.PLANS:
        raise HTTPException(400, "默认套餐只能是 trial / standard / pro")
    if "default_ai_limit" in data:
        data["default_ai_limit"] = platform._clamp(data["default_ai_limit"], 0, 100000, "默认 AI 使用次数", 10)
    if "default_max_users" in data:
        data["default_max_users"] = platform._clamp(data["default_max_users"], 1, 1000, "默认账号上限", 10)
    if "default_daily_send_limit" in data:
        data["default_daily_send_limit"] = platform._clamp(data["default_daily_send_limit"], 0, 100000, "默认每日发信上限", 0)
    if "hunter_trial_limit" in data:
        data["hunter_trial_limit"] = platform._clamp(data["hunter_trial_limit"], 0, 1000, "Hunter 免费体验次数", 1)
    if "apollo_trial_limit" in data:
        data["apollo_trial_limit"] = platform._clamp(data["apollo_trial_limit"], 0, 1000, "Apollo 免费体验次数", 1)
    cfg = platform_settings.save_config(data, actor.get("username") or "")
    auth.log_activity(0, "platform_settings",
                      f"平台管理员 {actor.get('username')} 更新系统设置（自助注册：{'开启' if cfg['registration_enabled'] else '关闭'}，"
                      f"默认 AI 次数 {cfg['default_ai_limit']}，默认账号上限 {cfg['default_max_users']}）")
    security.log_event("settings_changed", f"平台管理员 {actor.get('username')} 更新了系统设置", request,
                       username=str(actor.get("username") or ""), severity="notice")
    pub = platform_settings.public_config()
    return {"ok": True, **pub}


# ---------------- 平台共享 Apollo Key 连通性测试 ----------------
class PlatformApolloTestIn(BaseModel):
    api_key: Optional[str] = None


@router.post("/api/platform/apollo-config/test")
def test_platform_apollo(payload: PlatformApolloTestIn, request: Request):
    """用传入 Key 或已保存的平台共享 Key 真实探测 Apollo 连通性；只返回结果，绝不回显 Key。"""
    _require_owner(request, "测试平台共享 Apollo")
    key = (payload.api_key or "").strip()
    if key.startswith("****") or not key:
        key = platform_settings.get_config().get("apollo_api_key") or ""
    if not key:
        raise HTTPException(400, "请先填写 Apollo API Key 并保存，或在上方输入 Key 后直接测试")
    try:
        return {"ok": True, **services.verify_email_source("apollo", key)}
    except services.SourceVerifyError as e:
        raise HTTPException(502 if e.kind in ("network", "unknown") else 400,
                            f"Apollo 连接失败：{e}")


# ---------------- 套餐设置 ----------------
class PlanDefsIn(BaseModel):
    defs: dict


@router.get("/api/platform/plans")
def get_plans(request: Request):
    _actor(request)
    return {"plans": list(platform_settings.PLANS),
            "plan_defs": platform_settings.get_plan_defs(),
            "defaults": platform_settings.PLAN_DEFS_DEFAULT}


@router.put("/api/platform/plans")
def put_plans(payload: PlanDefsIn, request: Request):
    actor = _require_owner(request, "修改套餐设置")
    try:
        defs = platform_settings.save_plan_defs(payload.defs)
    except ValueError as e:
        raise HTTPException(400, str(e))
    auth.log_activity(0, "plan_settings",
                      f"平台管理员 {actor.get('username')} 更新套餐设置："
                      + "，".join(f"{k}({v['name']} AI{v['ai_quota']}/成员{v['max_users']})"
                                 for k, v in sorted(defs.items(), key=lambda x: x[1].get("sort", 0))))
    security.log_event("settings_changed", f"平台管理员 {actor.get('username')} 更新了套餐设置", request,
                       username=str(actor.get("username") or ""), severity="notice")
    return {"ok": True, "plan_defs": defs}


# ---------------- 平台运营账号管理 ----------------
class PlatformAdminCreateIn(BaseModel):
    username: str
    role: str = "operator"
    display_name: str = ""
    email: str = ""


class PlatformAdminUpdateIn(BaseModel):
    role: Optional[str] = None
    display_name: Optional[str] = None
    email: Optional[str] = None
    disabled: Optional[bool] = None
    reset_password: Optional[bool] = None


def _admin_row(m, uid: int):
    return m.execute("SELECT * FROM users WHERE id=? AND tenant_id=0", (uid,)).fetchone()


def _admin_public(m, row) -> dict:
    sc = m.execute("SELECT COUNT(*) c FROM sessions WHERE user_id=? AND expires_at>=?",
                   (row["id"], db.now())).fetchone()["c"]
    return {
        "id": row["id"], "username": row["username"], "role": row["role"],
        "role_label": ROLE_LABELS.get(row["role"], row["role"]),
        "display_name": row["display_name"] or "", "email": row["email"] or "",
        "must_change_pw": bool(row["must_change_pw"]),
        "must_change_password": bool(row["must_change_pw"]),
        "disabled": bool(row["disabled"]),
        "totp_enabled": bool(row["totp_enabled"]), "last_login": row["last_login"],
        "created_at": row["created_at"], "sessions": int(sc or 0),
    }


def _other_active_superadmins(m, uid: int) -> int:
    return m.execute(
        "SELECT COUNT(*) c FROM users WHERE tenant_id=0 AND role='superadmin' AND disabled=0 AND id<>?",
        (uid,)).fetchone()["c"]


@router.get("/api/platform/admins")
def list_platform_admins(request: Request):
    _actor(request)
    m = db.master_connect()
    rows = m.execute("SELECT * FROM users WHERE tenant_id=0 ORDER BY id").fetchall()
    out = [_admin_public(m, r) for r in rows]
    m.close()
    return {"admins": out}


@router.post("/api/platform/admins", status_code=201)
def create_platform_admin(payload: PlatformAdminCreateIn, request: Request):
    actor = _require_owner(request, "新增平台运营账号")
    username = (payload.username or "").strip()
    err = auth.validate_username(username)
    if err:
        raise HTTPException(400, err)
    role = (payload.role or "operator").strip().lower()
    if role not in PLATFORM_ADMIN_ROLES:
        raise HTTPException(400, "角色只能是 superadmin（超级管理员）或 operator（平台运营）")
    email = auth.normalize_email(payload.email or "")
    if email:
        err = auth.validate_email(email)
        if err:
            raise HTTPException(400, "邮箱格式不正确")
    m = db.master_connect()
    if m.execute("SELECT 1 FROM users WHERE tenant_id=0 AND username=?", (username,)).fetchone():
        m.close()
        raise HTTPException(409, f"平台账号「{username}」已存在")
    if email and m.execute("SELECT 1 FROM users WHERE email<>'' AND lower(email)=? AND id<>0", (email,)).fetchone():
        m.close()
        raise HTTPException(409, "该邮箱已被其他账号使用")
    temp_pw = security.random_password()
    ts = _now()
    m.execute(
        "INSERT INTO users(tenant_id,username,password_hash,role,display_name,must_change_pw,email,email_verified,"
        "disabled,created_at,updated_at) VALUES(0,?,?,?,?,1,?,?,0,?,?)",
        (username, auth.hash_password(temp_pw), role, (payload.display_name or "").strip()[:40],
         email, 1 if email else 0, ts, ts))
    adm = m.execute("SELECT * FROM users WHERE tenant_id=0 AND username=?", (username,)).fetchone()
    m.commit()
    pub = _admin_public(m, adm)
    m.close()
    auth.log_activity(0, "platform_admin_created",
                      f"平台管理员 {actor.get('username')} 新增平台账号 {username}（{ROLE_LABELS.get(role, role)}）")
    security.log_event("platform_admin_created",
                       f"新增平台账号 {username}（{role}），操作人 {actor.get('username')}", request,
                       username=str(actor.get("username") or ""), severity="notice")
    return {"ok": True, "admin": pub,
            "credentials": {"username": username, "password": temp_pw, "must_change_password": True}}


@router.put("/api/platform/admins/{uid}")
def update_platform_admin(uid: int, payload: PlatformAdminUpdateIn, request: Request):
    actor = _require_owner(request, "修改平台运营账号")
    m = db.master_connect()
    row = _admin_row(m, uid)
    if not row:
        m.close()
        raise HTTPException(404, "平台账号不存在")
    is_self = int(uid) == int(actor.get("id") or 0)
    fields, args = [], []
    notes = []
    if payload.role is not None:
        new_role = (payload.role or "").strip().lower()
        if new_role not in PLATFORM_ADMIN_ROLES:
            m.close()
            raise HTTPException(400, "角色只能是 superadmin（超级管理员）或 operator（平台运营）")
        if new_role != row["role"]:
            if is_self:
                m.close()
                raise HTTPException(400, "不能修改自己的角色，请由其他超级管理员操作")
            if row["role"] == "superadmin" and _other_active_superadmins(m, uid) < 1:
                m.close()
                raise HTTPException(400, "至少保留 1 个启用中的超级管理员")
            fields.append("role=?"); args.append(new_role); notes.append(f"角色 {row['role']}→{new_role}")
    if payload.display_name is not None:
        fields.append("display_name=?"); args.append(payload.display_name.strip()[:40])
    if payload.email is not None:
        email = auth.normalize_email(payload.email or "")
        if email:
            err = auth.validate_email(email)
            if err:
                m.close()
                raise HTTPException(400, "邮箱格式不正确")
            if m.execute("SELECT 1 FROM users WHERE email<>'' AND lower(email)=? AND id<>?", (email, uid)).fetchone():
                m.close()
                raise HTTPException(409, "该邮箱已被其他账号使用")
        fields.append("email=?"); args.append(email)
        fields.append("email_verified=?"); args.append(1 if email else 0)
    if payload.disabled is not None:
        dis = 1 if payload.disabled else 0
        if dis and is_self:
            m.close()
            raise HTTPException(400, "不能停用当前登录的账号")
        if dis and row["role"] == "superadmin" and _other_active_superadmins(m, uid) < 1:
            m.close()
            raise HTTPException(400, "至少保留 1 个启用中的超级管理员")
        fields.append("disabled=?"); args.append(dis); notes.append("停用" if dis else "启用")
    reset_pw = ""
    if payload.reset_password:
        if is_self:
            m.close()
            raise HTTPException(400, "重置自己的密码请使用右上角「修改密码」")
        reset_pw = security.random_password()
        fields.append("password_hash=?"); args.append(auth.hash_password(reset_pw))
        fields.append("must_change_pw=?"); args.append(1)
        fields.append("totp_enabled=?"); args.append(0)
        fields.append("totp_secret=?"); args.append("")
        fields.append("totp_last_step=?"); args.append(0)
        notes.append("重置密码（需重新绑定两步验证）")
    if not fields:
        m.close()
        raise HTTPException(400, "没有需要修改的内容")
    fields.append("updated_at=?"); args.append(_now())
    m.execute(f"UPDATE users SET {', '.join(fields)} WHERE id=?", (*args, uid))
    if reset_pw or payload.disabled:
        m.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
    if reset_pw:
        m.execute("DELETE FROM user_backup_codes WHERE user_id=?", (uid,))
    m.commit()
    row2 = _admin_row(m, uid)
    pub = _admin_public(m, row2)
    m.close()
    detail = f"平台管理员 {actor.get('username')} 修改平台账号 {row['username']}" + (f"：{'；'.join(notes)}" if notes else "")
    auth.log_activity(0, "platform_admin_updated", detail)
    security.log_event("platform_admin_updated", detail, request,
                       username=str(actor.get("username") or ""), severity="notice")
    return {"ok": True, "admin": pub, "temp_password": reset_pw or None}


@router.delete("/api/platform/admins/{uid}")
def delete_platform_admin(uid: int, request: Request):
    actor = _require_owner(request, "删除平台运营账号")
    if int(uid) == int(actor.get("id") or 0):
        raise HTTPException(400, "不能删除当前登录的账号")
    m = db.master_connect()
    row = _admin_row(m, uid)
    if not row:
        m.close()
        raise HTTPException(404, "平台账号不存在")
    if row["role"] == "superadmin" and _other_active_superadmins(m, uid) < 1:
        m.close()
        raise HTTPException(400, "至少保留 1 个启用中的超级管理员，不能删除最后一个超级管理员")
    m.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
    m.execute("DELETE FROM user_backup_codes WHERE user_id=?", (uid,))
    m.execute("DELETE FROM users WHERE id=? AND tenant_id=0", (uid,))
    m.commit()
    m.close()
    auth.log_activity(0, "platform_admin_deleted",
                      f"平台管理员 {actor.get('username')} 删除平台账号 {row['username']}（{row['role']}）")
    security.log_event("platform_admin_deleted",
                       f"删除平台账号 {row['username']}，操作人 {actor.get('username')}", request,
                       username=str(actor.get("username") or ""), severity="warning")
    return {"ok": True}


# ---------------- 企业详情 / 备注 / 强制下线 / 归档注销 ----------------
class NoteIn(BaseModel):
    content: str = ""


class TenantDeleteIn(BaseModel):
    confirm_code: str = ""


def _tenant_db_snapshot(tid: int) -> dict:
    """读取企业业务库中的配置状态与最近动态（绝不返回密码 / Key 明文）。"""
    out = {"smtp": {"configured": False}, "llm": {"provider": "", "model": "", "has_key": False},
           "email_sources": {}, "outlook": {"connected": False}, "profile": {"company": "", "website": "", "products": 0},
           "recent_activities": []}
    if not db.tenant_db_exists(tid):
        return out
    try:
        c = db.tenant_connect(tid)
        try:
            r = c.execute("SELECT provider,host,port,user_email,from_name,app_password FROM smtp_config WHERE id=1").fetchone()
            if r:
                out["smtp"] = {"configured": bool(r["host"] and r["user_email"] and r["app_password"]),
                               "provider": r["provider"] or "", "host": r["host"] or "",
                               "port": int(r["port"] or 587), "user_email": r["user_email"] or "",
                               "from_name": r["from_name"] or ""}
        except Exception:
            pass
        try:
            r = c.execute("SELECT provider,api_key,base_url,model FROM llm_config WHERE id=1").fetchone()
            if r:
                out["llm"] = {"provider": r["provider"] or "auto", "model": r["model"] or "",
                              "base_url": r["base_url"] or "", "has_key": bool((r["api_key"] or "").strip())}
        except Exception:
            pass
        try:
            for r in c.execute("SELECT source,enabled,api_key FROM email_source_config").fetchall():
                out["email_sources"][r["source"]] = {"enabled": bool(r["enabled"]), "configured": bool(r["api_key"])}
        except Exception:
            pass
        try:
            r = c.execute("SELECT connected,email FROM oauth_outlook WHERE id=1").fetchone()
            if r:
                out["outlook"] = {"connected": bool(r["connected"]), "email": r["email"] or ""}
        except Exception:
            pass
        try:
            r = c.execute("SELECT data FROM profile WHERE id=1").fetchone()
            if r and r["data"]:
                data = json.loads(r["data"] or "{}")
                if isinstance(data, dict):
                    out["profile"] = {"company": str(data.get("company") or "")[:80],
                                      "website": str(data.get("website") or "")[:120],
                                      "products": c.execute("SELECT COUNT(*) FROM products").fetchone()[0]}
        except Exception:
            pass
        try:
            out["recent_activities"] = [dict(r) for r in c.execute(
                "SELECT id,type,detail,created_at FROM activities ORDER BY id DESC LIMIT 30").fetchall()]
        except Exception:
            pass
        c.close()
    except Exception:
        pass
    return out


@router.get("/api/platform/tenants/{tid}")
def tenant_detail(tid: int, request: Request):
    """企业 360 详情：账号成员、配额与用量、配置状态、订阅与授权码历史、操作日志、邮件记录、跟进备注。"""
    _actor(request)
    m = db.master_connect()
    row = m.execute("SELECT * FROM tenants WHERE id=?", (tid,)).fetchone()
    if not row:
        m.close()
        raise HTTPException(404, "企业不存在")
    base = _tenant_payload(m, row)
    users = []
    urows = m.execute(
        "SELECT id,username,role,display_name,email,email_verified,must_change_pw,last_login,created_at,disabled "
        "FROM users WHERE tenant_id=? ORDER BY (role='admin') DESC, id", (tid,)).fetchall()
    sess = {r["user_id"]: r["c"] for r in m.execute(
        "SELECT s.user_id, COUNT(*) c FROM sessions s JOIN users u ON u.id=s.user_id "
        "WHERE u.tenant_id=? AND s.expires_at>=? GROUP BY s.user_id", (tid, db.now())).fetchall()}
    for r in urows:
        d = dict(r)
        d["email_verified"] = bool(d["email_verified"])
        d["must_change_pw"] = bool(d["must_change_pw"])
        d["disabled"] = bool(d["disabled"])
        d["sessions"] = int(sess.get(r["id"], 0))
        users.append(d)
    notes = [dict(r) for r in m.execute(
        "SELECT id,operator,content,created_at FROM tenant_notes WHERE tenant_id=? ORDER BY id DESC LIMIT 50",
        (tid,)).fetchall()]
    lic = [dict(r) for r in m.execute(
        "SELECT id,code,plan,days,ai_quota,max_users,status,note,created_by,used_at,expires_at,subscription_start "
        "FROM license_codes WHERE used_by_tenant=? ORDER BY COALESCE(used_at,'') DESC, id DESC LIMIT 30",
        (tid,)).fetchall()]
    grants = license.list_grants(30, tid)
    pacts = [dict(r) for r in m.execute(
        "SELECT id,type,detail,created_at FROM platform_activities WHERE tenant_id=? ORDER BY id DESC LIMIT 30",
        (tid,)).fetchall()]
    m.close()
    snap = _tenant_db_snapshot(tid)
    return {
        "tenant": base,
        "users": users,
        "sessions_active": sum(int(x or 0) for x in sess.values()),
        "notes": notes,
        "grant_history": grants,
        "license_history": lic,
        "platform_activities": pacts,
        "tenant_activities": snap.pop("recent_activities", []),
        "config": snap,
        "mail_logs": mailer.list_logs(20, tid),
        "server_time": db.now(),
    }


@router.post("/api/platform/tenants/{tid}/notes", status_code=201)
def add_tenant_note(tid: int, payload: NoteIn, request: Request):
    actor = _actor(request)
    content = (payload.content or "").strip()
    if not content:
        raise HTTPException(400, "请填写跟进备注内容")
    if len(content) > 1000:
        raise HTTPException(400, "备注不能超过 1000 字")
    m = db.master_connect()
    t = m.execute("SELECT id,code,name FROM tenants WHERE id=?", (tid,)).fetchone()
    if not t:
        m.close()
        raise HTTPException(404, "企业不存在")
    m.execute("INSERT INTO tenant_notes(tenant_id,operator,content,created_at) VALUES(?,?,?,?)",
              (tid, (actor.get("username") or "")[:60], content, _now()))
    m.commit()
    notes = [dict(r) for r in m.execute(
        "SELECT id,operator,content,created_at FROM tenant_notes WHERE tenant_id=? ORDER BY id DESC LIMIT 50",
        (tid,)).fetchall()]
    m.close()
    auth.log_activity(0, "tenant_note", f"平台管理员 {actor.get('username')} 为企业「{t['name']}」添加跟进备注")
    return {"ok": True, "notes": notes}


@router.post("/api/platform/tenants/{tid}/force-logout")
def force_logout_tenant(tid: int, request: Request):
    """强制指定企业全部账号下线（立即失效其所有登录会话）。"""
    actor = _actor(request)
    m = db.master_connect()
    t = m.execute("SELECT id,code,name FROM tenants WHERE id=?", (tid,)).fetchone()
    if not t:
        m.close()
        raise HTTPException(404, "企业不存在")
    cur = m.execute("DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE tenant_id=?)", (tid,))
    imp = m.execute("DELETE FROM sessions WHERE impersonate_tenant=?", (tid,))
    revoked = (cur.rowcount or 0) + (imp.rowcount or 0)
    m.execute("INSERT INTO platform_activities(tenant_id,type,detail,created_at) VALUES(?,?,?,?)",
              (tid, "force_logout", f"平台管理员 {actor.get('username')} 强制企业「{t['name']}」全部账号下线（{revoked} 个会话）", _now()))
    m.commit()
    m.close()
    security.log_event("force_logout", f"平台管理员 {actor.get('username')} 强制企业「{t['name']}」下线 {revoked} 个会话",
                       request, username=str(actor.get("username") or ""), tenant_code=str(t["code"] or ""),
                       severity="notice")
    return {"ok": True, "revoked": revoked, "message": f"已强制下线 {revoked} 个登录会话"}


def _backup_mysql_tenant(tid: int, bdir: str):
    """MySQL 模式下归档租户业务库：逐表导出为 JSON（含列名），供人工恢复。"""
    db_name = mysql_adapter.tenant_database(tid)
    conn = mysql_adapter.connect_mysql(db_name)
    try:
        tables = [r["name"] for r in conn.execute(
            "SELECT TABLE_NAME AS name FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA=%s AND TABLE_TYPE='BASE TABLE' ORDER BY TABLE_NAME", (db_name,)).fetchall()]
        data = {"database": db_name, "tables": {}}
        for t in tables:
            cols = [r["name"] for r in conn.execute(
                "SELECT COLUMN_NAME AS name FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s ORDER BY ORDINAL_POSITION",
                (db_name, t)).fetchall()]
            rows = conn.execute(f"SELECT * FROM `{t}`").fetchall()
            data["tables"][t] = {"columns": cols, "rows": [dict(r) for r in rows]}
        with open(os.path.join(bdir, "tenant_db.json"), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, default=str)
    finally:
        conn.close()


@router.delete("/api/platform/tenants/{tid}")
def delete_tenant(tid: int, payload: TenantDeleteIn, request: Request):
    """注销并归档企业：先完整备份（主库记录 + 业务库）到 data/backups，再删除租户与账号；历史审计与授权码记录保留。"""
    actor = _require_owner(request, "注销企业")
    confirm = (payload.confirm_code or "").strip().lower()
    m = db.master_connect()
    row = m.execute("SELECT * FROM tenants WHERE id=?", (tid,)).fetchone()
    if not row:
        m.close()
        raise HTTPException(404, "企业不存在")
    if confirm != (row["code"] or "").lower():
        m.close()
        raise HTTPException(400, "请输入正确的企业代码以确认注销")
    src_db = db.tenant_db_path(tid)
    if not db.tenant_db_exists(tid):
        m.close()
        raise HTTPException(500, "企业业务库不存在，无法保证完整备份，已中止注销；请先恢复业务库后再试")
    ts_tag = datetime.now().strftime("%Y%m%d_%H%M%S")
    bdir = os.path.join(db.DATA_DIR, "backups", f"tenant_{tid}_{ts_tag}")
    os.makedirs(bdir, exist_ok=True)
    users = [dict(r) for r in m.execute("SELECT * FROM users WHERE tenant_id=?", (tid,)).fetchall()]
    notes = [dict(r) for r in m.execute("SELECT * FROM tenant_notes WHERE tenant_id=?", (tid,)).fetchall()]
    lic = [dict(r) for r in m.execute("SELECT * FROM license_codes WHERE used_by_tenant=?", (tid,)).fetchall()]
    meta = {"backed_up_at": _now(), "operator": actor.get("username") or "", "tenant": dict(row),
            "users": users, "tenant_notes": notes, "license_codes": lic}
    with open(os.path.join(bdir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    s = d = None
    try:
        if db.IS_MYSQL:
            _backup_mysql_tenant(tid, bdir)
        else:
            s = sqlite3.connect(src_db)
            d = sqlite3.connect(os.path.join(bdir, "tenant.db"))
            s.backup(d)
            d.close()
            s.close()
    except Exception as e:
        try:
            if d is not None: d.close()
        except Exception:
            pass
        try:
            if s is not None: s.close()
        except Exception:
            pass
        raise HTTPException(500, f"备份企业业务库失败，已中止注销：{e}")
    # 备份成功后再清理：会话 / 备份码 / 账号 / 备注 / 租户行 / 业务库文件
    m.execute("DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE tenant_id=?)", (tid,))
    m.execute("DELETE FROM sessions WHERE impersonate_tenant=?", (tid,))
    m.execute("DELETE FROM user_backup_codes WHERE user_id IN (SELECT id FROM users WHERE tenant_id=?)", (tid,))
    m.execute("DELETE FROM users WHERE tenant_id=?", (tid,))
    m.execute("DELETE FROM tenant_notes WHERE tenant_id=?", (tid,))
    m.execute("DELETE FROM tenants WHERE id=?", (tid,))
    m.execute("INSERT INTO platform_activities(tenant_id,type,detail,created_at) VALUES(0,?,?,?)",
              ("tenant_deleted",
               f"平台管理员 {actor.get('username')} 注销企业「{row['name']}」（{row['code']}），已备份到 {os.path.basename(bdir)}", _now()))
    m.commit()
    m.close()
    if db.IS_MYSQL:
        try:
            conn = mysql_adapter.connect_mysql(mysql_adapter.master_database())
            try:
                conn.execute("DROP DATABASE IF EXISTS `" + mysql_adapter.tenant_database(tid) + "`")
            finally:
                conn.close()
        except Exception:
            pass
    else:
        for suffix in ("", "-wal", "-shm"):
            try:
                p = src_db + suffix
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass
    security.log_event("tenant_deleted",
                       f"平台管理员 {actor.get('username')} 注销企业「{row['name']}」（{row['code']}），备份目录 {os.path.basename(bdir)}",
                       request, username=str(actor.get("username") or ""), tenant_code=str(row["code"] or ""),
                       severity="warning")
    return {"ok": True, "backup": os.path.basename(bdir), "message": f"企业已注销；备份已保存到服务端 data/backups/{os.path.basename(bdir)}"}


# ---------------- 邮件测试 ----------------
class MailTestIn(BaseModel):
    to: str = ""


@router.post("/api/platform/mail-config/test")
def test_platform_mail(payload: MailTestIn, request: Request):
    actor = _require_owner(request, "发送系统邮件测试")
    to = auth.normalize_email(payload.to or actor.get("email") or "")
    if not to:
        raise HTTPException(400, "请填写测试收件邮箱（当前平台账号未绑定邮箱）")
    err = auth.validate_email(to)
    if err:
        raise HTTPException(400, err)
    subject = "【AutoLeads AI】系统发信配置测试"
    text = ("您好，\n\n这是一封来自 AutoLeads AI 平台控制台的测试邮件。\n"
            "收到本邮件说明系统发信邮箱配置正确，注册验证、找回密码、改密链接与续费提醒邮件可以正常发出。\n")
    html = ("<div style='font-family:Arial,sans-serif;font-size:14px;line-height:1.8;color:#1f2937'>"
            "<p>您好，</p><p>这是一封来自 <b>AutoLeads AI 平台控制台</b>的测试邮件。</p>"
            "<p>收到本邮件说明系统发信邮箱配置正确，注册验证、找回密码、改密链接与续费提醒邮件可以正常发出。</p></div>")
    res = mailer.send(to, subject, text, html)
    mailer.log_mail(0, 0, to, "test", res, operator=f"平台管理员 {actor.get('username')}",
                    detail="测试邮件：" + str(res.get("message") or ""))
    auth.log_activity(0, "mail_test", f"平台管理员 {actor.get('username')} 向 {to} 发送系统发信测试邮件")
    return {"ok": True, "sent": bool(res.get("ok")), "configured": bool(res.get("configured")),
            "to": to, "message": res.get("message") or ""}


# ---------------- 审计日志 / 安全事件 ----------------
@router.get("/api/platform/audit-logs")
def audit_logs(request: Request, limit: int = 100, tenant_id: int = 0, q: str = "", type: str = ""):
    _actor(request)
    try:
        limit = max(1, min(int(limit or 100), 500))
    except (TypeError, ValueError):
        limit = 100
    where, args = [], []
    if tenant_id:
        where.append("a.tenant_id=?"); args.append(int(tenant_id))
    if type:
        where.append("a.type=?"); args.append(type.strip()[:40])
    if q:
        like = "%" + q.strip()[:80] + "%"
        where.append("(a.detail LIKE ? OR t.name LIKE ? OR t.code LIKE ?)")
        args.extend([like, like, like])
    sql = ("SELECT a.id,a.tenant_id,a.type,a.detail,a.created_at,t.name AS tenant_name,t.code AS tenant_code "
           "FROM platform_activities a LEFT JOIN tenants t ON t.id=a.tenant_id")
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY a.id DESC LIMIT ?"
    args.append(limit)
    m = db.master_connect()
    rows = [dict(r) for r in m.execute(sql, tuple(args)).fetchall()]
    total = m.execute("SELECT COUNT(*) c FROM platform_activities").fetchone()["c"]
    types = [r["type"] for r in m.execute("SELECT DISTINCT type FROM platform_activities WHERE type IS NOT NULL ORDER BY type").fetchall()]
    m.close()
    return {"logs": rows, "total": int(total or 0), "types": types}


@router.get("/api/platform/security-events")
def security_events(request: Request, limit: int = 100, kind: str = "", q: str = "", severity: str = ""):
    _actor(request)
    events = security.list_events(limit, kind, q, severity)
    kinds = []
    try:
        m = db.master_connect()
        kinds = [r["kind"] for r in m.execute(
            "SELECT DISTINCT kind FROM security_events WHERE kind IS NOT NULL ORDER BY kind").fetchall()]
        m.close()
    except Exception:
        pass
    return {"events": events, "kinds": kinds}


# ---------------- CSV 导出 ----------------
def _csv_response(filename: str, headers: list, rows: list) -> Response:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(headers)
    for r in rows:
        w.writerow([security.csv_safe(x) for x in r])
    data = ("\ufeff" + buf.getvalue()).encode("utf-8")
    resp = Response(content=data, media_type="text/csv; charset=utf-8")
    resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/api/platform/export")
def export_csv(request: Request, type: str = "tenants"):
    _actor(request)
    kind = (type or "tenants").strip().lower()
    stamp = date.today().isoformat()
    if kind == "tenants":
        m = db.master_connect()
        rows_raw = m.execute("SELECT * FROM tenants ORDER BY id").fetchall()
        items = [_tenant_payload(m, r) for r in rows_raw]
        m.close()
        headers = ["ID", "企业代码", "企业名称", "状态", "来源", "套餐", "订阅状态", "到期日", "剩余天数",
                   "联系人", "联系邮箱", "管理员账号", "管理员邮箱", "邮箱已验证", "账号数", "账号上限",
                   "每日发信上限", "AI 上限", "AI 已用", "AI 剩余", "线索", "开发信", "已发", "回复", "订单",
                   "最近活跃", "创建时间", "备注"]
        rows = []
        for t in items:
            sub = t.get("subscription") or {}
            ai = t.get("ai") or {}
            st = t.get("stats") or {}
            u = t.get("usage") or {}
            rows.append([
                t["id"], t["code"], t["name"], t["status"], "自助注册" if t.get("source") == "self" else "平台开通",
                t.get("plan") or "", sub.get("state") or "", str(sub.get("expires_at") or "")[:10],
                sub.get("days_left") if sub.get("days_left") is not None else "",
                t.get("contact") or "", t.get("contact_email") or "", t.get("admin_username") or "",
                t.get("admin_email") or "", "是" if t.get("admin_email_verified") else "否",
                t.get("user_count") or 0, t.get("max_users") or 0, t.get("daily_send_limit") or 0,
                "不限" if ai.get("unlimited") else (ai.get("limit") if ai.get("limit") is not None else ""),
                ai.get("used") if ai.get("used") is not None else "",
                "不限" if ai.get("unlimited") else (ai.get("remaining") if ai.get("remaining") is not None else ""),
                st.get("leads", 0), st.get("emails", 0), st.get("sent", 0), st.get("replies", 0), st.get("orders", 0),
                u.get("last_activity") or t.get("admin_last_login") or "", t.get("created_at") or "",
                t.get("notes") or "",
            ])
        return _csv_response(f"autoleads_tenants_{stamp}.csv", headers, rows)
    if kind == "usage":
        data = platform.platform_usage(request)
        headers = ["企业ID", "企业代码", "企业名称", "状态", "套餐", "管理员", "管理员邮箱",
                   "订阅状态", "到期日", "账号数", "账号上限", "日发信上限",
                   "AI 上限", "AI 已用", "AI 剩余", "AI 不限", "订阅", "AI 本周期",
                   "今日发信", "今日新线索", "今日AI", "今日查邮箱",
                   "近30天发信", "近30天AI", "近30天查邮箱", "线索", "开发信", "已发", "回复", "订单", "最近活跃"]
        rows = []
        for t in data.get("tenants") or []:
            sub = t.get("subscription") or {}
            ai = t.get("ai") or {}
            u = t.get("usage") or {}
            s = t.get("stats") or {}
            rows.append([
                t["id"], t["code"], t["name"], t["status"], t.get("plan") or "",
                t.get("admin_username") or "", t.get("admin_email") or "",
                sub.get("state") or "", str(sub.get("expires_at") or "")[:10],
                t.get("user_count") or 0, t.get("max_users") or 0, t.get("daily_send_limit") or 0,
                ai.get("limit") if not ai.get("unlimited") else "不限",
                ai.get("used") if ai.get("used") is not None else "",
                ai.get("remaining") if not ai.get("unlimited") else "不限",
                "是" if ai.get("unlimited") else "否",
                sub.get("message") or "", ("已用 %s / %s" % (ai.get("used", 0), "不限" if ai.get("unlimited") else ai.get("limit", 0))),
                u.get("sent_today", 0), u.get("leads_today", 0), u.get("ai_calls_today", 0), u.get("searches_today", 0),
                u.get("sent_30d", 0), u.get("ai_calls_30d", 0), u.get("searches_30d", 0),
                s.get("leads", 0), s.get("emails", 0), s.get("sent", 0), s.get("replies", 0), s.get("orders", 0),
                u.get("last_activity") or "",
            ])
        return _csv_response(f"autoleads_usage_{stamp}.csv", headers, rows)
    if kind == "grants":
        grants = license.list_grants(1000)
        headers = ["ID", "企业ID", "企业名称", "套餐", "有效天数", "AI 次数", "账号上限", "起算方式/备注", "操作人", "原到期时间", "新到期时间", "授权时间"]
        rows = [[g.get("id"), g.get("tenant_id"), g.get("tenant_name") or "", g.get("plan") or "", g.get("days"),
                 "不限" if int(g.get("ai_quota") or 0) <= 0 else g.get("ai_quota"),
                 g.get("max_users") or "", g.get("note") or "", g.get("operator") or "",
                 g.get("previous_expires_at") or "", g.get("expires_at") or "", g.get("created_at") or ""] for g in grants]
        return _csv_response(f"autoleads_subscription_grants_{stamp}.csv", headers, rows)
    if kind == "license_codes":
        codes = license.list_codes(1000)
        headers = ["ID", "授权码", "套餐", "有效天数", "AI 次数", "账号上限", "状态", "使用企业", "兑换时间", "到期时间", "备注", "创建人", "创建时间"]
        rows = [[c.get("id"), c.get("code"), c.get("plan"), c.get("days"),
                 "不限" if int(c.get("ai_quota") or 0) <= 0 else c.get("ai_quota"),
                 c.get("max_users") or "", c.get("status_label") or c.get("status"),
                 c.get("used_by_name") or "", c.get("used_at") or "", c.get("expires_at") or "",
                 c.get("note") or "", c.get("created_by") or "", c.get("created_at") or ""] for c in codes]
        return _csv_response(f"autoleads_license_codes_{stamp}.csv", headers, rows)
    if kind == "mail_logs":
        logs = mailer.list_logs(500, 0)
        headers = ["时间", "收件邮箱", "用途", "企业", "触发方", "结果", "说明"]
        rows = [[x.get("created_at") or "", x.get("email") or "", x.get("purpose_label") or x.get("purpose") or "",
                 x.get("tenant_name") or "平台", x.get("operator") or "",
                 {"sent": "已发送", "skipped": "未真实发送", "failed": "发送失败"}.get(x.get("status"), x.get("status") or ""),
                 x.get("detail") or ""] for x in logs]
        return _csv_response(f"autoleads_mail_logs_{stamp}.csv", headers, rows)
    if kind == "audit":
        m = db.master_connect()
        rows_raw = m.execute(
            "SELECT a.id,a.tenant_id,a.type,a.detail,a.created_at,t.name AS tenant_name,t.code AS tenant_code "
            "FROM platform_activities a LEFT JOIN tenants t ON t.id=a.tenant_id ORDER BY a.id DESC LIMIT 5000").fetchall()
        m.close()
        headers = ["ID", "时间", "企业ID", "企业", "类型", "详情"]
        rows = [[r["id"], r["created_at"], r["tenant_id"],
                 (r["tenant_name"] or "") + (("（" + r["tenant_code"] + "）") if r["tenant_code"] else ""),
                 r["type"] or "", r["detail"] or ""] for r in rows_raw]
        return _csv_response(f"autoleads_audit_{stamp}.csv", headers, rows)
    if kind == "security":
        events = security.list_events(500)
        headers = ["ID", "时间", "类型", "级别", "IP", "账号", "企业代码", "详情", "User-Agent"]
        rows = [[e.get("id"), e.get("created_at"), e.get("kind"), e.get("severity"), e.get("ip"),
                 e.get("username"), e.get("tenant_code"), e.get("detail"), e.get("ua")] for e in events]
        return _csv_response(f"autoleads_security_{stamp}.csv", headers, rows)
    raise HTTPException(400, "不支持的导出类型（可选：tenants / usage / license_codes / mail_logs / audit / security）")
