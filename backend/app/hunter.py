"""Hunter.io 域名联系人检索适配器。

只调用官方只读接口；邮箱必须来自 Hunter 响应，绝不预测或拼接。
API Key 仅从当前租户配置读取，不写入日志或返回前端。
"""
import json
import os
import re
import uuid
from datetime import datetime, timedelta
from urllib.parse import urlparse

import httpx

from . import db, platform_settings

API_BASE = "https://api.hunter.io/v2"
_EMAIL_RE = re.compile(r"^[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}$", re.I)
_DOMAIN_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$", re.I)


class HunterError(RuntimeError):
    """可安全展示给用户的 Hunter 调用错误（不包含 Key 或上游原始响应）。"""

    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def normalize_domain(raw):
    value = str(raw or "").strip()
    if not value:
        raise HunterError("请填写客户官网域名，例如 example.com", 400)
    if "://" not in value:
        value = "https://" + value
    try:
        host = (urlparse(value).hostname or "").lower().rstrip(".")
    except Exception:
        raise HunterError("官网域名格式不正确，例如 example.com", 400)
    if host.startswith("www."):
        host = host[4:]
    if not _DOMAIN_RE.match(host) or host in {"localhost", "example.com", "example.org", "example.net"}:
        raise HunterError("请填写有效的客户官网域名，例如 example.com", 400)
    return host


def _verification(person):
    verification = person.get("verification") or {}
    status = str(verification.get("status") or person.get("verification_status") or "unknown").strip().lower()
    if status == "valid":
        risk = "low"
    elif status in {"invalid", "risky", "undeliverable", "bounced"}:
        risk = "high"
    else:
        risk = "medium"
    return status or "unknown", str(verification.get("date") or ""), risk


def _sources(person):
    out = []
    for item in person.get("sources") or []:
        if not isinstance(item, dict):
            continue
        uri = str(item.get("uri") or "").strip()
        if uri.startswith(("https://", "http://")):
            out.append({"domain": str(item.get("domain") or ""),
                        "url": uri,
                        "extracted_on": str(item.get("extracted_on") or ""),
                        "last_seen_on": str(item.get("last_seen_on") or ""),
                        "still_on_page": bool(item.get("still_on_page"))})
    return out


def parse_contact(person, domain):
    if not isinstance(person, dict):
        return None
    email = str(person.get("value") or "").strip().lower()
    if not _EMAIL_RE.match(email):
        return None
    email_domain = email.rsplit("@", 1)[1].lower()
    if email_domain != domain and not email_domain.endswith("." + domain):
        return None
    sources = _sources(person)
    # 硬规则：没有可核验来源页的邮箱不进入线索。
    if not sources:
        return None
    first = str(person.get("first_name") or "").strip()
    last = str(person.get("last_name") or "").strip()
    status, verified_at, risk = _verification(person)
    try:
        confidence = max(0, min(100, int(person.get("confidence") or 0)))
    except (TypeError, ValueError):
        confidence = 0
    return {
        "email": email,
        "name": " ".join(x for x in (first, last) if x),
        "position": str(person.get("position") or person.get("position_raw") or "").strip(),
        "seniority": str(person.get("seniority") or "").strip(),
        "department": str(person.get("department") or "").strip(),
        "confidence": confidence,
        "phone": str(person.get("phone_number") or "").strip(),
        "linkedin": str(person.get("linkedin") or "").strip(),
        "twitter": str(person.get("twitter") or "").strip(),
        "verification_status": status,
        "verified_at": verified_at,
        "deliverability_risk": risk,
        "sources": sources,
        "source_url": sources[0]["url"],
    }


def search_domain(domain, api_key, limit=10, timeout=20.0):
    """查询一个官网域名的联系人；返回结构化结果，找不到时 contacts 为空。"""
    domain = normalize_domain(domain)
    key = str(api_key or "").strip()
    if not key:
        raise HunterError("尚未配置 Hunter API Key，请先在「AI 设置 → 邮箱搜索来源」保存", 400)
    try:
        limit = max(1, min(10, int(limit or 10)))
    except (TypeError, ValueError):
        limit = 10
    try:
        response = httpx.get(
            API_BASE + "/domain-search",
            params={"domain": domain, "limit": limit, "offset": 0, "api_key": key},
            headers={"Accept": "application/json", "User-Agent": "AutoLeads-Hunter-Connector/1.0"},
            timeout=httpx.Timeout(timeout, connect=min(8.0, timeout)),
        )
    except httpx.TimeoutException:
        raise HunterError("Hunter 查询超时，请稍后重试", 504)
    except Exception:
        raise HunterError("无法连接 Hunter 服务，请检查服务器网络后重试", 502)

    if response.status_code in (401, 403):
        raise HunterError("Hunter API Key 无效、未激活或没有查询权限，请重新配置", 400)
    if response.status_code == 429:
        raise HunterError("Hunter 查询次数或额度已用完，请稍后重试或升级套餐", 429)
    if response.status_code == 402:
        raise HunterError("Hunter 账户额度不足，请充值或等待额度重置", 402)
    if response.status_code >= 400:
        raise HunterError("Hunter 查询失败（HTTP %s），请稍后重试" % response.status_code, 502)
    try:
        body = response.json()
    except Exception:
        raise HunterError("Hunter 返回了无法解析的数据，请稍后重试", 502)
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict):
        raise HunterError("Hunter 返回数据异常，请稍后重试", 502)

    contacts, seen = [], set()
    for person in data.get("emails") or []:
        contact = parse_contact(person, domain)
        if contact and contact["email"] not in seen:
            seen.add(contact["email"])
            contacts.append(contact)
    contacts.sort(key=lambda x: (x["deliverability_risk"] != "low", -x["confidence"], x["email"]))
    meta = body.get("meta") or {}
    try:
        total = max(0, int(meta.get("results") or len(contacts)))
    except (TypeError, ValueError):
        total = len(contacts)
    return {
        "domain": domain,
        "organization": str(data.get("organization") or "").strip(),
        "pattern": str(data.get("pattern") or "").strip(),
        "accept_all": bool(data.get("accept_all")),
        "results_total": total,
        "returned": len(contacts),
        "contacts": contacts,
    }


# ---------------- 租户额度与客户资源持久化 ----------------
def _tenant_master_row():
    tid = db.current_tenant_id()
    if not tid:
        return None
    conn = db.master_connect()
    row = conn.execute("SELECT id,source,status FROM tenants WHERE id=?", (int(tid),)).fetchone()
    conn.close()
    return dict(row) if row else None


def access_status():
    """当前企业 Hunter 使用资格；平台试用只给自助注册企业，自有 Key 不限次数。"""
    from . import services
    cfg = services.email_source_config("hunter")
    own = bool(cfg.get("enabled") and cfg.get("api_key"))
    pcfg = platform_settings.get_config()
    platform_ok = bool(cfg.get("enabled") and pcfg.get("hunter_enabled") and pcfg.get("hunter_api_key"))
    row = _tenant_master_row() or {}
    self_registered = row.get("source") == "self"
    mode = "own" if own else ("platform" if platform_ok and self_registered else "")
    limit = 0 if mode == "own" else (int(pcfg.get("hunter_trial_limit") or 0) if mode == "platform" else 0)
    used = 0
    if mode == "platform":
        conn = db.connect()
        used = int(conn.execute("SELECT COALESCE(SUM(amount),0) FROM usage_log WHERE kind='hunter_search' AND detail='mode:platform'").fetchone()[0] or 0)
        conn.close()
    remaining = None if mode == "own" else max(0, limit - used)
    reason = ""
    if not cfg.get("enabled"):
        reason = "Hunter 来源已停用，请先在「AI 设置 → 邮箱搜索来源」启用"
    elif not mode and not own:
        reason = "当前企业无免费 Hunter 体验资格，请配置企业自己的 Hunter API Key"
    elif remaining == 0:
        reason = "免费 Hunter 体验次数已用完，请配置企业自己的 Hunter API Key 无限使用"
    return {"enabled": bool(cfg.get("enabled")), "own_key": own, "mode": mode,
            "unlimited": mode == "own", "limit": limit, "used": used,
            "remaining": remaining, "available": bool(mode) and remaining != 0,
            "reason": reason, "key_hint": cfg.get("key_hint") or ""}


def _reserve_platform_use():
    """原子占用一次平台体验额度；并发请求也不会突破上限。"""
    pcfg = platform_settings.get_config()
    limit = max(0, int(pcfg.get("hunter_trial_limit") or 0))
    conn = db.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        used = int(conn.execute("SELECT COALESCE(SUM(amount),0) FROM usage_log WHERE kind='hunter_search' AND detail='mode:platform'").fetchone()[0] or 0)
        if used >= limit:
            conn.rollback()
            return False
        cur = conn.execute("INSERT INTO usage_log(kind,amount,detail,created_at) VALUES('hunter_search',1,'mode:platform',?)", (db.now_us(),))
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def _refund_platform_use(usage_id):
    """只退本次请求的占额记录，避免并发失败时误退其它请求的额度。"""
    if not usage_id:
        return
    conn = db.connect()
    conn.execute("DELETE FROM usage_log WHERE id=? AND kind='hunter_search' AND detail='mode:platform'", (usage_id,))
    conn.commit()
    conn.close()


def _record_own_use():
    try:
        db.track_usage("hunter_search", 1, "mode:own")
    except Exception:
        pass


def _contact_values(contact, ts):
    return {"email": contact.get("email") or "", "name": contact.get("name") or "",
            "position": contact.get("position") or "", "seniority": contact.get("seniority") or "",
            "department": contact.get("department") or "", "confidence": int(contact.get("confidence") or 0),
            "verification_status": contact.get("verification_status") or "",
            "deliverability_risk": contact.get("deliverability_risk") or "", "phone": contact.get("phone") or "",
            "linkedin": contact.get("linkedin") or "", "twitter": contact.get("twitter") or "",
            "source": "Hunter.io（企业 API）", "source_url": contact.get("source_url") or "",
            "sources_json": json.dumps(contact.get("sources") or [], ensure_ascii=False),
            "verified_at": contact.get("verified_at") or "", "created_at": ts, "updated_at": ts}


def persist_search_result(result, key_mode="own", search_id=None):
    """永久保存公司资源、全部联系人与主次邮箱；返回客户主线索 ID。"""
    domain = result["domain"]
    contacts = result.get("contacts") or []
    conn = db.connect()
    ts = db.now()
    existing = conn.execute("SELECT * FROM leads WHERE website=?", (domain,)).fetchone()
    created = False
    if existing:
        lid = existing["id"]
    else:
        detail = "Hunter.io 企业 API 按官网域名检索公开收录联系人；邮箱、职位、置信度与来源页均来自 Hunter，不预测邮箱。"
        cur = conn.execute(
            "INSERT INTO leads(company,website,country,industry,score,status,source,created_at,updated_at,source_detail,source_url,stage) "
            "VALUES(?,?,'','',50,'potential','Hunter API',?,?,?,?,'new')",
            (result.get("organization") or domain, domain, ts, ts, detail, "https://hunter.io/domains/" + domain))
        lid = cur.lastrowid
        created = True
        existing = conn.execute("SELECT * FROM leads WHERE id=?", (lid,)).fetchone()

    primary = conn.execute("SELECT * FROM lead_contacts WHERE lead_id=? AND role='primary' ORDER BY id LIMIT 1", (lid,)).fetchone()
    old_email = (existing["email"] or "").strip().lower()
    if not primary and old_email:
        primary = conn.execute("SELECT * FROM lead_contacts WHERE lead_id=? AND lower(email)=? ORDER BY id LIMIT 1", (lid, old_email)).fetchone()
    chosen = primary["email"] if primary else ""
    saved, skipped = 0, 0
    for contact in contacts:
        email = (contact.get("email") or "").strip().lower()
        if not email:
            skipped += 1
            continue
        duplicate = conn.execute("SELECT c.id FROM lead_contacts c JOIN leads l ON l.id=c.lead_id WHERE lower(c.email)=? AND c.lead_id<>? LIMIT 1", (email, lid)).fetchone()
        duplicate = duplicate or conn.execute("SELECT id FROM leads WHERE lower(email)=? AND id<>? LIMIT 1", (email, lid)).fetchone()
        if duplicate:
            skipped += 1
            continue
        vals = _contact_values(contact, ts)
        conn.execute(
            "INSERT INTO lead_contacts(lead_id,email,role,name,position,seniority,department,confidence,"
            "verification_status,deliverability_risk,phone,linkedin,twitter,source,source_url,sources_json,verified_at,created_at,updated_at) "
            "VALUES(:lead_id,:email,'secondary',:name,:position,:seniority,:department,:confidence,"
            ":verification_status,:deliverability_risk,:phone,:linkedin,:twitter,:source,:source_url,:sources_json,:verified_at,:created_at,:updated_at) "
            "ON CONFLICT(lead_id,email) DO UPDATE SET name=excluded.name,position=excluded.position,seniority=excluded.seniority,"
            "department=excluded.department,confidence=excluded.confidence,verification_status=excluded.verification_status,"
            "deliverability_risk=excluded.deliverability_risk,phone=excluded.phone,linkedin=excluded.linkedin,twitter=excluded.twitter,"
            "source=excluded.source,source_url=excluded.source_url,sources_json=excluded.sources_json,verified_at=excluded.verified_at,updated_at=excluded.updated_at",
            {"lead_id": lid, **vals})
        saved += 1
        if not chosen:
            chosen = email
    if chosen:
        conn.execute("UPDATE lead_contacts SET role='secondary' WHERE lead_id=? AND lower(email)<>?", (lid, chosen))
        conn.execute("UPDATE lead_contacts SET role='primary' WHERE lead_id=? AND lower(email)=?", (lid, chosen))
        c = conn.execute("SELECT * FROM lead_contacts WHERE lead_id=? AND lower(email)=? LIMIT 1", (lid, chosen)).fetchone()
        if not old_email or "hunter" in (existing["email_source"] or "").lower() or created:
            conn.execute("UPDATE leads SET email=?,email_source=?,email_source_url=?,email_confidence=?,email_verification=?,contact_name=?,contact_position=?,updated_at=? WHERE id=?",
                         (c["email"], c["source"], c["source_url"], c["confidence"], c["verification_status"], c["name"], c["position"], ts, lid))
        else:
            conn.execute("UPDATE leads SET updated_at=? WHERE id=?", (ts, lid))
    else:
        conn.execute("UPDATE leads SET updated_at=? WHERE id=?", (ts, lid))

    payload = json.dumps(result, ensure_ascii=False)
    conn.execute(
        "INSERT INTO customer_resources(lead_id,domain,organization,pattern,accept_all,results_total,raw_payload,search_count,last_search_at,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,1,?,?,?) ON CONFLICT(lead_id) DO UPDATE SET organization=excluded.organization,pattern=excluded.pattern,"
        "accept_all=excluded.accept_all,results_total=excluded.results_total,raw_payload=excluded.raw_payload,"
        "search_count=customer_resources.search_count+1,last_search_at=excluded.last_search_at,updated_at=excluded.updated_at",
        (lid, domain, result.get("organization") or "", result.get("pattern") or "", 1 if result.get("accept_all") else 0,
         int(result.get("results_total") or len(contacts)), payload, ts, ts, ts))
    sid = search_id or uuid.uuid4().hex
    conn.execute("INSERT OR IGNORE INTO hunter_searches(id,domain,payload,key_mode,created_at) VALUES(?,?,?,?,?)",
                 (sid, domain, payload, key_mode, ts))
    conn.execute("DELETE FROM hunter_search_cache WHERE created_at<?", ((datetime.now() - timedelta(minutes=30)).isoformat(timespec="seconds"),))
    conn.execute("INSERT INTO hunter_search_cache(id,domain,payload,created_at) VALUES(?,?,?,?)", (sid, domain, payload, ts))
    note = f"Hunter 自动保存客户资源：收录 {result.get('results_total') or len(contacts)} 个，本次保存 {saved} 个邮箱，跳过 {skipped} 个重复/跨客户邮箱。"
    conn.execute("INSERT INTO lead_activities(lead_id,type,content,created_at) VALUES(?,?,?,?)", (lid, "note", note[:2000], ts))
    conn.commit()
    conn.close()
    return {"lead_id": lid, "contacts_saved": saved, "contacts_skipped": skipped, "created": created, "search_id": sid}


def run_search(domain, limit=10):
    """执行一次 Hunter 查询并自动永久保存；平台免费体验先占额度，失败退回。"""
    from . import services
    st = access_status()
    if not st["available"]:
        status = 400 if not st.get("enabled") else (429 if st["remaining"] == 0 else 400)
        raise HunterError(st["reason"] or "Hunter 暂不可用", status)
    cfg = services.email_source_config("hunter")
    pcfg = platform_settings.get_config()
    key = cfg["api_key"] if st["mode"] == "own" else pcfg.get("hunter_api_key")
    usage_id = False
    if st["mode"] == "platform":
        usage_id = _reserve_platform_use()
        if not usage_id:
            raise HunterError("免费 Hunter 体验次数已用完，请配置企业自己的 Hunter API Key 无限使用", 429)
    try:
        result = search_domain(domain, key, limit=limit)
        saved = persist_search_result(result, st["mode"])
    except Exception:
        if st["mode"] == "platform":
            _refund_platform_use(usage_id)
        raise
    if st["mode"] == "own":
        _record_own_use()
    return {**result, **saved, "key_mode": st["mode"],
            "note": "客户资料与全部返回邮箱已永久保存；主邮箱用于发信，其余为备用邮箱。Hunter 历史收录不等于已确认可投递。" if result.get("contacts") else "Hunter 已返回公司资料并永久保存；本次没有符合来源规则的可收录邮箱，未预测或拼接邮箱。"}


def set_primary_contact(lead_id, contact_id):
    conn = db.connect()
    lead = conn.execute("SELECT * FROM leads WHERE id=?", (lead_id,)).fetchone()
    contact = conn.execute("SELECT * FROM lead_contacts WHERE id=? AND lead_id=?", (contact_id, lead_id)).fetchone()
    if not lead or not contact:
        conn.close()
        raise ValueError("联系人或客户不存在")
    ts = db.now()
    conn.execute("UPDATE lead_contacts SET role='secondary',updated_at=? WHERE lead_id=?", (ts, lead_id))
    conn.execute("UPDATE lead_contacts SET role='primary',updated_at=? WHERE id=?", (ts, contact_id))
    conn.execute("UPDATE leads SET email=?,email_source=?,email_source_url=?,email_confidence=?,email_verification=?,contact_name=?,contact_position=?,updated_at=? WHERE id=?",
                 (contact["email"], contact["source"], contact["source_url"], contact["confidence"], contact["verification_status"],
                  contact["name"], contact["position"], ts, lead_id))
    conn.execute("INSERT INTO lead_activities(lead_id,type,content,created_at) VALUES(?,?,?,?)",
                 (lead_id, "note", f"已将 {contact['email']} 设为主邮箱，原主邮箱保留为备用。", ts))
    conn.commit()
    conn.close()
    return dict(contact)
