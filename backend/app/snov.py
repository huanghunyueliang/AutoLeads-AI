"""Snov.io 域名联系人与邮箱适配器。

只调用官方只读 API；邮箱必须来自 Snov 明确返回的联系人邮箱，并保留可核验的
source_page（通常是公开 LinkedIn / 企业页面）。没有来源页的邮箱一律跳过，绝不预测。

企业自有凭据在「邮箱搜索来源」中填写，格式：API User ID:API Secret。
凭据只从当前租户配置读取，不写入日志、不回显前端。
"""
import hashlib
import json
import re
import time
from urllib.parse import urljoin, urlparse

import httpx

from . import db

API_BASE = "https://api.snov.io"
_EMAIL_RE = re.compile(r"^[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}$", re.I)
_DOMAIN_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$", re.I)
_TOKEN_CACHE = {}
_POSITIONS = ["CEO", "Founder", "Owner", "Managing Director", "Sales Manager", "Purchasing Manager",
              "Procurement Manager", "Import Manager", "Export Manager", "Business Development Manager"]


class SnovError(RuntimeError):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def normalize_domain(raw):
    value = str(raw or "").strip()
    if not value:
        raise SnovError("请填写客户官网域名，例如 example.com", 400)
    if "://" not in value:
        value = "https://" + value
    try:
        host = (urlparse(value).hostname or "").lower().rstrip(".")
    except Exception:
        raise SnovError("官网域名格式不正确", 400)
    if host.startswith("www."):
        host = host[4:]
    if not _DOMAIN_RE.match(host) or host in {"localhost", "example.com", "example.org", "example.net"}:
        raise SnovError("请填写有效的客户官网域名", 400)
    return host


def _credential_parts(secret):
    value = str(secret or "").strip()
    if ":" not in value:
        raise SnovError("Snov.io 凭据格式应为 API User ID:API Secret", 400)
    client_id, client_secret = value.split(":", 1)
    client_id, client_secret = client_id.strip(), client_secret.strip()
    if not client_id or not client_secret:
        raise SnovError("Snov.io API User ID 或 API Secret 为空", 400)
    return client_id, client_secret


def _request(method, url, token="", timeout=20.0, **kwargs):
    headers = dict(kwargs.pop("headers") or {})
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        resp = httpx.request(method, url, headers=headers, timeout=httpx.Timeout(timeout, connect=min(8.0, timeout)),
                             **kwargs)
    except httpx.TimeoutException:
        raise SnovError("Snov.io 连接超时，请稍后重试")
    except Exception as e:
        raise SnovError("无法连接 Snov.io：" + str(e)[:100])
    if resp.status_code in (401, 403):
        raise SnovError("Snov.io 凭据无效或已过期", 401)
    if resp.status_code == 429:
        raise SnovError("Snov.io 请求过于频繁或额度已耗尽", 429)
    if resp.status_code < 200 or resp.status_code >= 300:
        raise SnovError("Snov.io 返回异常状态 " + str(resp.status_code))
    try:
        return resp.json() or {}
    except Exception:
        raise SnovError("Snov.io 返回了无法解析的数据")


def get_access_token(secret, timeout=15.0):
    """用企业自有 Client ID / Secret 换 access token；进程内缓存 50 分钟。"""
    client_id, client_secret = _credential_parts(secret)
    cache_key = hashlib.sha256((client_id + ":" + client_secret).encode("utf-8")).hexdigest()[:24]
    cached = _TOKEN_CACHE.get(cache_key)
    if cached and cached[1] > time.time():
        return cached[0]
    payload = _request("POST", API_BASE + "/v1/oauth/access_token", timeout=timeout,
                       data={"grant_type": "client_credentials", "client_id": client_id,
                             "client_secret": client_secret})
    token = str(payload.get("access_token") or "").strip()
    if not token:
        raise SnovError("Snov.io 认证失败：未返回 access token", 401)
    try:
        ttl = int(payload.get("expires_in") or 3600)
    except (TypeError, ValueError):
        ttl = 3600
    _TOKEN_CACHE[cache_key] = (token, time.time() + max(60, min(3000, ttl - 600)))
    return token


def verify_credentials(secret, timeout=15.0):
    """只做认证，不发起会消耗 credits 的域名检索。"""
    get_access_token(secret, timeout=timeout)
    return {"ok": True, "message": "Snov.io 认证成功，Key 有效（未消耗检索额度）"}


def _task_hash(payload):
    if not isinstance(payload, dict):
        return ""
    for obj in (payload, payload.get("meta"), payload.get("data")):
        if isinstance(obj, dict):
            for key in ("task_hash", "task_id", "hash"):
                if obj.get(key):
                    return str(obj[key])
    return ""


def _result_url(payload, fallback):
    if isinstance(payload, dict):
        links = payload.get("links") or {}
        if isinstance(links, dict) and links.get("result"):
            return urljoin(API_BASE + "/", str(links["result"]))
        for key in ("result", "result_url"):
            if isinstance(payload.get(key), str) and payload[key].startswith(("http://", "https://")):
                return payload[key]
    return fallback


def _poll_result(url, token, deadline, timeout=20.0):
    """轮询异步任务；返回最终 payload。超时抛出可读错误。"""
    last = {}
    while time.time() < deadline:
        remaining = max(1.0, deadline - time.time())
        last = _request("GET", url, token=token, timeout=min(timeout, remaining))
        status = str(last.get("status") or (last.get("meta") or {}).get("status") or "").lower()
        if status in ("completed", "complete", "finished", "done", "success"):
            return last
        if not status and last.get("data") is not None:
            return last
        if status in ("failed", "error"):
            raise SnovError("Snov.io 检索任务失败，请检查额度或稍后重试")
        time.sleep(0.8)
    raise SnovError("Snov.io 检索超时，请稍后重试")


def _valid_url(value):
    value = str(value or "").strip()
    if not value.startswith(("https://", "http://")):
        return ""
    try:
        host = urlparse(value).hostname or ""
    except Exception:
        return ""
    return value if host and host not in {"localhost", "127.0.0.1"} else ""


def _source_url(obj):
    for key in ("source_page", "source_url", "profile_url", "linkedin", "linkedin_url"):
        url = _valid_url(obj.get(key))
        if url:
            return url
    sources = obj.get("sources") or []
    if isinstance(sources, list):
        for item in sources:
            if isinstance(item, dict):
                url = _valid_url(item.get("uri") or item.get("url") or item.get("source_page"))
                if url:
                    return url
            else:
                url = _valid_url(item)
                if url:
                    return url
    return ""


def _verification(value):
    status = str(value or "unknown").strip().lower()
    if status in ("valid", "verified", "green", "deliverable", "ok"):
        return "valid", "low"
    if status in ("invalid", "not_valid", "red", "undeliverable", "bounced", "risky"):
        return "invalid", "high"
    return "unknown", "medium"


def _walk_dicts(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            for item in _walk_dicts(child):
                yield item
    elif isinstance(value, list):
        for child in value:
            for item in _walk_dicts(child):
                yield item


def _contacts_from_payload(payload, domain, context=None):
    """从多种 Snov 响应结构中提取邮箱；来源页缺失的候选直接丢弃。"""
    context = context or {}
    out, seen = [], set()
    for obj in _walk_dicts(payload):
        email = ""
        for key in ("email", "value", "email_address", "address"):
            candidate = str(obj.get(key) or "").strip().lower()
            if _EMAIL_RE.match(candidate):
                email = candidate
                break
        if not email:
            continue
        email_domain = email.rsplit("@", 1)[1]
        if email_domain != domain and not email_domain.endswith("." + domain):
            continue
        if email in seen:
            continue
        merged = dict(context)
        merged.update(obj)
        source_url = _source_url(merged)
        if not source_url:
            continue
        seen.add(email)
        first = str(merged.get("first_name") or "").strip()
        last = str(merged.get("last_name") or "").strip()
        name = " ".join(x for x in (first, last) if x) or str(merged.get("name") or "").strip()
        verification = merged.get("verification") or {}
        raw_status = (merged.get("verification_status") or merged.get("email_status") or
                      merged.get("status") or (verification.get("status") if isinstance(verification, dict) else ""))
        status, risk = _verification(raw_status)
        out.append({
            "email": email,
            "name": name[:160],
            "position": str(merged.get("position") or merged.get("title") or "").strip()[:160],
            "seniority": str(merged.get("seniority") or "").strip()[:80],
            "department": str(merged.get("department") or "").strip()[:80],
            "confidence": 75 if status == "valid" else 55,
            "verification_status": status,
            "verified_at": str(merged.get("verified_at") or ""),
            "deliverability_risk": risk,
            "phone": str(merged.get("phone") or merged.get("phone_number") or "").strip()[:80],
            "linkedin": _valid_url(merged.get("linkedin") or merged.get("source_page")),
            "source": "Snov.io API",
            "source_url": source_url,
            "sources": [{"url": source_url}],
        })
    return out


def search_domain(domain, secret, limit=10, timeout=35.0):
    """按域名检索联系人并补全邮箱；只返回带可核验来源页的联系人。"""
    domain = normalize_domain(domain)
    limit = max(1, min(20, int(limit or 10)))
    token = get_access_token(secret)
    deadline = time.time() + max(12.0, float(timeout or 35.0))
    start = _request("POST", API_BASE + "/v2/domain-search/prospects/start", token=token,
                     params={"domain": domain, "page": 1, "positions[]": _POSITIONS})
    task_hash = _task_hash(start)
    if not task_hash:
        raise SnovError("Snov.io 未返回检索任务标识")
    result_url = _result_url(start, API_BASE + "/v2/domain-search/prospects/result/" + task_hash)
    payload = _poll_result(result_url, token, deadline)
    prospects = payload.get("data") or []
    if isinstance(prospects, dict):
        prospects = prospects.get("prospects") or prospects.get("data") or []
    if not isinstance(prospects, list):
        prospects = []
    contacts, errors, seen = [], [], set()
    for prospect in prospects[:max(limit * 2, limit)]:
        if len(contacts) >= limit or time.time() >= deadline:
            break
        if not isinstance(prospect, dict) or not _source_url(prospect):
            continue
        search_url = str(prospect.get("search_emails_start") or "").strip()
        if not search_url.startswith(("https://", "http://")):
            continue
        try:
            started = _request("POST", search_url, token=token, timeout=min(15.0, max(1.0, deadline - time.time())))
            h = _task_hash(started)
            if not h:
                continue
            url = _result_url(started, API_BASE + "/v2/domain-search/prospects/search-emails/result/" + h)
            email_payload = _poll_result(url, token, deadline)
            for contact in _contacts_from_payload(email_payload, domain, context=prospect):
                if contact["email"] not in seen:
                    seen.add(contact["email"])
                    contacts.append(contact)
                    if len(contacts) >= limit:
                        break
        except SnovError as e:
            errors.append(str(e))
            continue
    organization = domain
    for obj in _walk_dicts(payload):
        if obj.get("company_name") or obj.get("organization"):
            organization = str(obj.get("company_name") or obj.get("organization"))[:200]
            break
    return {"domain": domain, "organization": organization, "contacts": contacts,
            "results_total": len(contacts), "errors": errors[:5],
            "source_url": "https://app.snov.io/domain-search?domain=" + domain}


def verify_email(email, secret, timeout=25.0):
    """使用 Snov.io 官方邮箱验证器验证单个邮箱。"""
    email = str(email or "").strip().lower()
    if not _EMAIL_RE.match(email):
        raise SnovError("邮箱格式不正确", 400)
    token = get_access_token(secret)
    deadline = time.time() + max(12.0, float(timeout or 25.0))
    started = _request("POST", API_BASE + "/v2/email-verification/start", token=token,
                       params=[("emails[]", email)])
    h = _task_hash(started)
    if not h:
        raise SnovError("Snov.io 未返回邮箱验证任务标识")
    url = _result_url(started, API_BASE + "/v2/email-verification/result/" + h)
    payload = _poll_result(url, token, deadline)
    found = None
    for obj in _walk_dicts(payload):
        candidate = str(obj.get("email") or obj.get("value") or "").strip().lower()
        if candidate == email:
            found = obj
            break
    found = found or {}
    status, risk = _verification(found.get("status") or found.get("verification_status") or
                                 (found.get("verification") or {}).get("status"))
    return {"email": email, "status": status, "deliverability_risk": risk,
            "reason": str(found.get("reason") or found.get("sub_status") or "")[:200],
            "provider": "Snov.io"}


def _contact_values(contact, ts):
    return {
        "name": contact.get("name") or "", "position": contact.get("position") or "",
        "seniority": contact.get("seniority") or "", "department": contact.get("department") or "",
        "confidence": int(contact.get("confidence") or 0),
        "verification_status": contact.get("verification_status") or "unknown",
        "deliverability_risk": contact.get("deliverability_risk") or "medium",
        "phone": contact.get("phone") or "", "linkedin": contact.get("linkedin") or "",
        "twitter": contact.get("twitter") or "", "source": "Snov.io API",
        "source_url": contact.get("source_url") or "",
        "sources_json": json.dumps(contact.get("sources") or [], ensure_ascii=False),
        "verified_at": contact.get("verified_at") or "", "created_at": ts, "updated_at": ts,
    }


def persist_search_result(result):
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
        detail = "Snov.io 企业 API 按官网域名检索公开联系人；邮箱、职位与来源页均来自 Snov，不预测邮箱。"
        cur = conn.execute(
            "INSERT INTO leads(company,website,country,industry,score,status,source,created_at,updated_at,source_detail,source_url,stage) "
            "VALUES(?,?,'','',50,'potential','Snov.io',?,?,?,?,'new')",
            (result.get("organization") or domain, domain, ts, ts, detail,
             result.get("source_url") or ("https://app.snov.io/domain-search?domain=" + domain)))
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
        source_url = _valid_url(contact.get("source_url"))
        if not email or not source_url:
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
            {"lead_id": lid, "email": email, **vals})
        saved += 1
        if not chosen:
            chosen = email
    if chosen:
        conn.execute("UPDATE lead_contacts SET role='secondary' WHERE lead_id=? AND lower(email)<>?", (lid, chosen))
        conn.execute("UPDATE lead_contacts SET role='primary' WHERE lead_id=? AND lower(email)=?", (lid, chosen))
        c = conn.execute("SELECT * FROM lead_contacts WHERE lead_id=? AND lower(email)=? LIMIT 1", (lid, chosen)).fetchone()
        if not old_email or created:
            conn.execute("UPDATE leads SET email=?,email_source=?,email_source_url=?,email_confidence=?,email_verification=?,contact_name=?,contact_position=?,updated_at=? WHERE id=?",
                         (c["email"], c["source"], c["source_url"], c["confidence"], c["verification_status"], c["name"], c["position"], ts, lid))
        else:
            conn.execute("UPDATE leads SET updated_at=? WHERE id=?", (ts, lid))
    else:
        conn.execute("UPDATE leads SET updated_at=? WHERE id=?", (ts, lid))
    note = ("Snov.io 自动保存客户资源：保存 %d 个带来源页的邮箱，跳过 %d 个重复 / 跨客户 / 无来源页邮箱。" % (saved, skipped))
    if result.get("errors"):
        note += " 部分联系人查询失败：" + "；".join(result["errors"][:3])
    conn.execute("INSERT INTO lead_activities(lead_id,type,content,created_at) VALUES(?,?,?,?)", (lid, "note", note[:2000], ts))
    conn.commit()
    conn.close()
    return {"lead_id": lid, "contacts_saved": saved, "contacts_skipped": skipped,
            "created": created, "source_url": result.get("source_url") or ""}


def run_search(domain, limit=10):
    """读取当前租户自有 Snov.io 凭据并执行检索 / 持久化。"""
    from . import services
    cfg = services.email_source_config("snov")
    if not cfg.get("enabled") or not cfg.get("api_key"):
        raise SnovError("未配置 Snov.io 企业凭据，请在「邮箱搜索来源」中填写 API User ID:API Secret", 400)
    result = search_domain(domain, cfg["api_key"], limit=limit)
    persisted = persist_search_result(result)
    return {**result, **persisted}
