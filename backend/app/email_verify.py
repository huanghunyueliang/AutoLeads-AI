"""ZeroBounce 邮箱验证层。

在人工发信前验证收件邮箱，降低退信率、保护发信域名信誉。
只接受企业自有 Key；验证结果写回主邮箱与全部同名备用邮箱，并保留活动记录。
绝不自动发信，也不会修改邮箱地址。
"""
import re

import httpx

from . import db

API_BASE = "https://api.zerobounce.net/v2"
_EMAIL_RE = re.compile(r"^[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}$", re.I)


class VerifyError(RuntimeError):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def _get(path, params, timeout=15.0):
    try:
        resp = httpx.get(API_BASE + path, params=params, timeout=httpx.Timeout(timeout, connect=min(8.0, timeout)))
    except httpx.TimeoutException:
        raise VerifyError("ZeroBounce 连接超时，请稍后重试")
    except Exception as e:
        raise VerifyError("无法连接 ZeroBounce：" + str(e)[:100])
    if resp.status_code in (401, 403):
        raise VerifyError("ZeroBounce API Key 无效或已过期", 401)
    if resp.status_code == 429:
        raise VerifyError("ZeroBounce 请求过于频繁或额度已耗尽", 429)
    if resp.status_code < 200 or resp.status_code >= 300:
        raise VerifyError("ZeroBounce 返回异常状态 " + str(resp.status_code))
    try:
        return resp.json() or {}
    except Exception:
        raise VerifyError("ZeroBounce 返回了无法解析的数据")


def verify_credentials(api_key, timeout=15.0):
    key = str(api_key or "").strip()
    if not key:
        raise VerifyError("请先填写 ZeroBounce API Key", 400)
    payload = _get("/getcredits", {"api_key": key}, timeout=timeout)
    try:
        credits = int(payload.get("credits"))
    except (TypeError, ValueError):
        credits = -1
    if credits < 0:
        raise VerifyError("ZeroBounce API Key 无效", 401)
    return {"ok": True, "message": "ZeroBounce 连接成功，剩余 %d credits" % credits, "credits": credits}


def _normalize(payload):
    status = str(payload.get("status") or payload.get("result") or "unknown").strip().lower()
    sub_status = str(payload.get("sub_status") or payload.get("reason") or "").strip()
    if status == "valid":
        return "valid", "low"
    if status in ("invalid", "abuse", "spam trap", "spamtrap", "do_not_mail"):
        return "invalid", "high"
    if status in ("catch-all", "catch_all"):
        return "catch-all", "medium"
    return "unknown", "medium"


def verify_email(email, api_key, timeout=20.0):
    email = str(email or "").strip().lower()
    if not _EMAIL_RE.match(email):
        raise VerifyError("邮箱格式不正确", 400)
    key = str(api_key or "").strip()
    payload = _get("/validate", {"api_key": key, "email": email, "ip_address": ""}, timeout=timeout)
    status, risk = _normalize(payload)
    return {
        "email": email, "status": status, "sub_status": str(payload.get("sub_status") or "")[:120],
        "deliverability_risk": risk, "provider": "ZeroBounce",
        "mx_found": bool(payload.get("mx_found")), "free_email": bool(payload.get("free_email")),
        "accept_all": bool(payload.get("accept_all")), "did_you_mean": str(payload.get("did_you_mean") or "")[:160],
    }


def verify_lead_email(lead_id):
    """验证某条线索当前的主邮箱，并同步全部同名备用邮箱。"""
    from . import services
    cfg = services.email_source_config("zerobounce")
    if not cfg.get("enabled") or not cfg.get("api_key"):
        raise VerifyError("未配置 ZeroBounce API Key，请在「邮箱搜索来源」中填写并启用", 400)
    conn = db.connect()
    lead = conn.execute("SELECT id,email FROM leads WHERE id=?", (int(lead_id),)).fetchone()
    conn.close()
    if not lead:
        raise VerifyError("线索不存在", 404)
    email = str(lead["email"] or "").strip().lower()
    if not email:
        raise VerifyError("该线索没有主邮箱，暂无法验证", 400)
    result = verify_email(email, cfg["api_key"])
    ts = db.now()
    conn = db.connect()
    conn.execute("UPDATE leads SET email_verification=?,updated_at=? WHERE id=?",
                 (result["status"], ts, int(lead_id)))
    conn.execute("UPDATE lead_contacts SET verification_status=?,deliverability_risk=?,verified_at=?,updated_at=? "
                 "WHERE lead_id=? AND lower(email)=?", (result["status"], result["deliverability_risk"], ts, ts,
                                                       int(lead_id), email))
    note = ("ZeroBounce 邮箱验证：%s → %s%s。验证不改变邮箱地址，也不自动发信。" %
            (email, result["status"], ("（" + result["sub_status"] + "）") if result["sub_status"] else ""))
    conn.execute("INSERT INTO lead_activities(lead_id,type,content,created_at) VALUES(?,?,?,?)",
                 (int(lead_id), "note", note[:2000], ts))
    conn.commit()
    conn.close()
    return result
