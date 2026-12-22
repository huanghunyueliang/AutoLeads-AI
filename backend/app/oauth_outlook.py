"""Outlook / Microsoft 账号 OAuth2（设备代码流）授权。

背景：微软已停用 outlook.com 个人邮箱的 SMTP/IMAP「账号密码 / 应用密码」基础认证
（SMTP 535 5.7.139 SmtpClientAuthentication is disabled；IMAP Basic authentication is disabled）。
因此 Outlook 邮箱统一走 OAuth2 现代认证：
  1) 用户在「发信设置」填入自己在 Azure 免费注册的公开客户端 Client ID；
  2) 后端向微软申请设备码（user_code + verification_uri），用户在微软官方页面登录并授权；
  3) 后端轮询换取 access_token / refresh_token 并落库（自动续期、自动轮换 refresh_token）；
  4) 发信走 Graph /me/sendMail（支持 HTML 图文正文），收信走 Graph 收件箱消息列表。

接口：
  GET    /api/oauth/outlook/status
  PUT    /api/oauth/outlook/config      {client_id, tenant}
  POST   /api/oauth/outlook/device-code -> {device_code, user_code, verification_uri, ...}
  POST   /api/oauth/outlook/poll        {device_code} -> {status: pending|ok, email}
  DELETE /api/oauth/outlook            解除授权（清空令牌）
"""
import base64
import json
import re
import time
from typing import Optional

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from . import db

router = APIRouter()

GRAPH = "https://graph.microsoft.com/v1.0"
SCOPES = "offline_access User.Read Mail.Send Mail.ReadWrite"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"


# ---------------- 持久层 ----------------
def _row() -> Optional[dict]:
    conn = db.connect()
    row = conn.execute("SELECT * FROM oauth_outlook WHERE id=1").fetchone()
    conn.close()
    return dict(row) if row else None


def _upsert(**fields):
    """仅更新传入的列；不存在则插入。"""
    conn = db.connect()
    exists = conn.execute("SELECT id FROM oauth_outlook WHERE id=1").fetchone()
    if not exists:
        conn.execute("INSERT INTO oauth_outlook(id,updated_at) VALUES(1,?)", (db.now(),))
    sets = ", ".join(f"{k}=?" for k in fields)
    args = list(fields.values())
    if sets:
        args.append(db.now())
        conn.execute(f"UPDATE oauth_outlook SET {sets}, updated_at=? WHERE id=1", args)
    conn.commit()
    conn.close()


def _client_id() -> str:
    r = _row()
    return (r or {}).get("client_id", "") or ""


def _tenant() -> str:
    r = _row()
    return ((r or {}).get("tenant") or "common").strip() or "common"


def _auth_base() -> str:
    return f"https://login.microsoftonline.com/{_tenant()}/oauth2/v2.0"


def is_connected() -> bool:
    r = _row()
    return bool(r and r.get("connected") and r.get("refresh_token"))


# ---------------- 令牌管理 ----------------
def _jwt_claims(token: str) -> dict:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload).decode("utf-8"))
    except Exception:
        return {}


def _store_token(j: dict):
    """保存令牌响应；若返回新的 refresh_token 则轮换保存。"""
    old = _row() or {}
    rt = j.get("refresh_token") or old.get("refresh_token") or ""
    claims = _jwt_claims(j.get("id_token", "")) if j.get("id_token") else {}
    email = claims.get("preferred_username") or claims.get("email") or old.get("email") or ""
    _upsert(access_token=j.get("access_token", ""), refresh_token=rt,
            expires_at=int(time.time()) + int(j.get("expires_in", 3600)) - 120,
            email=email, connected=1,
            connected_at=old.get("connected_at") or db.now())


def _refresh() -> str:
    r = _row() or {}
    cid, rt = r.get("client_id", ""), r.get("refresh_token", "")
    if not cid or not rt:
        raise RuntimeError("Outlook 尚未连接授权，请先在「发信设置」完成 Outlook 授权。")
    try:
        resp = httpx.post(f"{_auth_base()}/token", data={
            "grant_type": "refresh_token", "client_id": cid,
            "refresh_token": rt, "scope": SCOPES}, timeout=30)
        j = resp.json()
    except Exception as e:
        raise RuntimeError(f"刷新 Outlook 授权失败（网络错误）：{e}")
    if resp.status_code >= 400 or "access_token" not in j:
        err = j.get("error", "")
        desc = j.get("error_description", "")
        if err in ("invalid_grant", "interaction_required", "consent_required"):
            _upsert(connected=0, access_token="")
            raise RuntimeError("Outlook 授权已过期或被撤销，请到「发信设置」重新点击连接授权。")
        raise RuntimeError(f"刷新 Outlook 授权失败：{err} {desc[:160]}")
    _store_token(j)
    return j["access_token"]


def get_access_token(force: bool = False) -> str:
    r = _row()
    if not r or not r.get("connected"):
        raise RuntimeError("Outlook 尚未连接授权，请先在「发信设置」完成 Outlook 授权。")
    if not force and r.get("access_token") and int(r.get("expires_at") or 0) > time.time() + 30:
        return r["access_token"]
    return _refresh()


def _graph(method: str, path: str, **kw) -> httpx.Response:
    """带自动续期重试的 Graph 调用。"""
    url = path if path.startswith("http") else GRAPH + path
    token = get_access_token()
    resp = httpx.request(method, url, headers={"Authorization": f"Bearer {token}",
                                               "Content-Type": "application/json"}, timeout=40, **kw)
    if resp.status_code == 401:
        token = get_access_token(force=True)
        resp = httpx.request(method, url, headers={"Authorization": f"Bearer {token}",
                                                   "Content-Type": "application/json"}, timeout=40, **kw)
    if resp.status_code >= 400:
        msg = ""
        try:
            j = resp.json()
            msg = (j.get("error") or {}).get("message") or str(j)
        except Exception:
            msg = resp.text[:200]
        raise RuntimeError(f"Microsoft Graph 返回 {resp.status_code}：{msg[:240]}")
    return resp


# ---------------- 业务：发信 / 收信 ----------------
def send_mail(to: str, subject: str, body: str = "", html: str = "") -> dict:
    """通过 Graph /me/sendMail 发信（HTML 图文正文优先），自动存入「已发送」。"""
    content = html or body or ""
    ctype = "HTML" if html else "Text"
    payload = {
        "message": {
            "subject": subject,
            "body": {"contentType": ctype, "content": content},
            "toRecipients": [{"emailAddress": {"address": to}}],
        },
        "saveToSentItems": True,
    }
    _graph("POST", "/me/sendMail", json=payload)
    return {"ok": True, "provider": "outlook_oauth", "to": to}


def sync_inbox(limit: int = 25) -> dict:
    """拉取 Outlook 收件箱最近 N 封邮件，清洗后写入 replies（按 Message-ID 去重）。"""
    from .loop import _clean_reply  # 延迟导入避免循环依赖
    r = _row() or {}
    me = (r.get("email") or "").lower()
    n = max(1, min(int(limit or 25), 100))
    path = ("/me/mailFolders/inbox/messages?$top=%d&$orderby=receivedDateTime%%20desc"
            "&$select=id,internetMessageId,from,subject,body,receivedDateTime" % n)
    data = _graph("GET", path).json()
    items = data.get("value", []) or []
    fetched = stored = skipped = 0
    conn = db.connect()
    known_addrs, known_domains = set(), set()
    for table, column in (("sent_emails", "to_addr"), ("leads", "email"), ("lead_contacts", "email")):
        try:
            for rr in conn.execute(f"SELECT {column} FROM {table}").fetchall():
                addr = (rr[0] or "").strip().lower()
                if "@" in addr:
                    known_addrs.add(addr); known_domains.add(addr.split("@", 1)[1])
        except Exception:
            continue
    for it in items:
        fetched += 1
        try:
            frm = ((it.get("from") or {}).get("emailAddress") or {})
            from_email = (frm.get("address") or "").strip().lower()
            from_name = frm.get("name") or ""
            if not from_email or from_email == me:
                continue
            if re.match(r"^(no-?reply|do-?not-?reply|mailer-daemon|postmaster|notifications?|service|alert|system|newsletter)", from_email):
                skipped += 1
                continue
            subj = (it.get("subject") or "").strip()
            dom = from_email.split("@", 1)[1]
            is_reply = bool(re.match(r"^\s*(re|aw|sv|回复|答复|fw|fwd)\s*[:：]", subj or "", re.I))
            if not (from_email in known_addrs or dom in known_domains or is_reply):
                skipped += 1
                continue
            mid = (it.get("internetMessageId") or "").strip() or ("g-" + str(it.get("id", "")))
            dt = (it.get("receivedDateTime") or "").replace("Z", "")[:19] or db.now()
            raw_body = ((it.get("body") or {}).get("content") or "")
            body = _clean_reply(raw_body)
            lead_id = db.resolve_lead_id(conn, email=from_email, domain=from_email)
            cur = conn.execute(
                "INSERT OR IGNORE INTO replies(message_id,from_email,from_name,subject,body,received_at,source,created_at,lead_id) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (mid, from_email, from_name, subj, body, dt, "outlook", db.now(), lead_id))
            if cur.rowcount > 0:
                stored += 1
                if lead_id:
                    db.touch_lead(conn, lead_id, "replied")
        except Exception:
            continue
    conn.commit()
    conn.close()
    return {"ok": True, "fetched": fetched, "stored": stored, "skipped": skipped, "host": "outlook.office365.com (Graph OAuth)"}


# ---------------- 对外接口 ----------------
class OAuthConfigIn(BaseModel):
    client_id: str
    tenant: str = "common"


class PollIn(BaseModel):
    device_code: str


@router.get("/api/oauth/outlook/status")
def oauth_status():
    r = _row() or {}
    connected = is_connected()
    return {"configured": bool(r.get("client_id")), "connected": connected,
            "email": r.get("email", "") if connected else "",
            "client_id": r.get("client_id", ""), "tenant": r.get("tenant") or "common",
            "connected_at": r.get("connected_at") if connected else None}


@router.put("/api/oauth/outlook/config")
def oauth_config(payload: OAuthConfigIn):
    cid = payload.client_id.strip()
    if not re.match(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$", cid):
        raise HTTPException(400, "Client ID 格式不对：应是 Azure 应用注册页里的「应用程序(客户端) ID」，形如 8-4-4-4-12 位的 GUID。")
    tenant = (payload.tenant or "common").strip() or "common"
    old = _row() or {}
    if old.get("client_id") and old.get("client_id") != cid:
        # 换了应用，旧令牌作废
        _upsert(client_id=cid, tenant=tenant, access_token="", refresh_token="",
                expires_at=0, connected=0, email="", connected_at=None)
    else:
        _upsert(client_id=cid, tenant=tenant)
    return {"ok": True, "configured": True, "client_id": cid, "tenant": tenant}


@router.post("/api/oauth/outlook/device-code")
def oauth_device_code():
    cid = _client_id()
    if not cid:
        raise HTTPException(400, "请先填写并保存 Azure 应用的 Client ID。")
    try:
        resp = httpx.post(f"{_auth_base()}/devicecode", data={"client_id": cid, "scope": SCOPES}, timeout=30)
        j = resp.json()
    except Exception as e:
        raise HTTPException(502, f"连接微软登录服务失败：{e}")
    if resp.status_code >= 400 or "device_code" not in j:
        desc = j.get("error_description") or j.get("error") or str(j)
        raise HTTPException(400, f"微软拒绝生成授权码：{desc[:220]}（请确认 Client ID 正确、租户选 common、且已开启「允许公共客户端流」）")
    return {"device_code": j["device_code"], "user_code": j.get("user_code", ""),
            "verification_uri": j.get("verification_uri") or j.get("verification_url") or "https://microsoft.com/devicelogin",
            "expires_in": j.get("expires_in", 900), "interval": j.get("interval", 5),
            "message": j.get("message", "")}


@router.post("/api/oauth/outlook/poll")
def oauth_poll(payload: PollIn):
    cid = _client_id()
    if not cid:
        raise HTTPException(400, "请先保存 Client ID。")
    try:
        resp = httpx.post(f"{_auth_base()}/token", data={
            "grant_type": DEVICE_GRANT, "client_id": cid, "device_code": payload.device_code}, timeout=30)
        j = resp.json()
    except Exception as e:
        raise HTTPException(502, f"连接微软登录服务失败：{e}")
    if resp.status_code < 400 and "access_token" in j:
        _store_token(j)
        # 用 Graph /me 补全邮箱地址（id_token 缺字段时）
        if not (_row() or {}).get("email"):
            try:
                me = _graph("GET", "/me?$select=mail,userPrincipalName").json()
                _upsert(email=me.get("mail") or me.get("userPrincipalName") or "")
            except Exception:
                pass
        st = oauth_status()
        return {"status": "ok", "email": st["email"]}
    err = j.get("error", "")
    if err == "authorization_pending":
        return {"status": "pending"}
    if err == "slow_down":
        return {"status": "pending", "slow_down": True}
    if err == "expired_token":
        raise HTTPException(400, "授权码已过期，请重新生成。")
    if err in ("authorization_declined", "access_denied"):
        raise HTTPException(400, "你在微软页面拒绝了授权，请重新生成授权码并同意授权。")
    raise HTTPException(400, f"授权失败：{err} {(j.get('error_description') or '')[:200]}")


@router.delete("/api/oauth/outlook")
def oauth_disconnect():
    _upsert(access_token="", refresh_token="", expires_at=0, connected=0, email="", connected_at=None)
    return {"ok": True, "connected": False}
