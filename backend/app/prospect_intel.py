"""AI 找客户增强与客户深度分析。

两条链路：
1) 多角度 AI 发现候选公司 -> 官网公开页面证据核验 -> 用户确认后导入；
2) 汇总客户主数据、联系人、往来邮件、订单与官网公开快照 -> 结构化深度分析。

硬规则：不生成、不预测邮箱；导入只采信官网公开页面或可靠数据源实际返回的邮箱，
并保留来源页。AI 的匹配分、痛点与职位建议只作为人工决策参考。
"""
import html as html_lib
import json
import math
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, urlparse

import httpx

from . import db, services

_UA = "Mozilla/5.0 (compatible; AutoLeadsAI/1.0; +https://your-domain.example.com)"
_EMAIL_RE = re.compile(r"^[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}$", re.I)
_DOMAIN_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$", re.I)


class ProspectIntelError(RuntimeError):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def _domain(raw):
    value = str(raw or "").strip().lower()
    if not value:
        return ""
    if "://" not in value:
        value = "https://" + value
    try:
        host = (urlparse(value).hostname or "").lower().rstrip(".")
    except Exception:
        return ""
    if host.startswith("www."):
        host = host[4:]
    return host if _DOMAIN_RE.match(host) and not services._is_private_host(host) else ""


def _valid_url(value):
    value = str(value or "").strip()
    if not value.startswith(("https://", "http://")):
        return ""
    try:
        return value if (urlparse(value).hostname or "") else ""
    except Exception:
        return ""


def _clean_text(html):
    text = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", html or "")
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = html_lib.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _meta(html, name):
    m = re.search(r"(?is)<meta[^>]+(?:name|property)=[\"']%s[\"'][^>]+content=[\"']([^\"']*)" % re.escape(name), html or "")
    if not m:
        m = re.search(r"(?is)<meta[^>]+content=[\"']([^\"']*)[\"'][^>]+(?:name|property)=[\"']%s[\"']" % re.escape(name), html or "")
    return html_lib.unescape(m.group(1)).strip() if m else ""


def _get_page(url, timeout=6.0):
    try:
        with httpx.Client(headers={"User-Agent": _UA}, timeout=httpx.Timeout(timeout, connect=min(4.0, timeout)),
                          follow_redirects=False) as client:
            resp = services.safe_http_get(client, url)
        if resp is None or resp.status_code < 200 or resp.status_code >= 400:
            return None
        ctype = str(resp.headers.get("content-type") or "").lower()
        if ctype and "html" not in ctype and "text/plain" not in ctype:
            return None
        return resp
    except Exception:
        return None


def _contact_links(base_url, html):
    out = []
    for m in re.finditer(r"(?is)href=[\"']([^\"']+)[\"']", html or ""):
        url = urljoin(base_url, html_lib.unescape(m.group(1)))
        if not url.startswith(("https://", "http://")):
            continue
        if url.split("#")[0].rstrip("/") == base_url.split("#")[0].rstrip("/"):
            continue
        low = url.lower()
        if any(k in low for k in ("about", "contact", "company", "team", "impressum", "kontakt")):
            if url not in out:
                out.append(url)
        if len(out) >= 2:
            break
    return out


def probe_website(website, timeout=6.0, max_pages=3):
    """读取官网公开页面，返回可审计的标题 / 正文摘要 / 邮箱 / 联系方式证据。

    只做公开页面可达与内容证据核验，不宣称逐页语义确认采购需求。
    """
    domain = _domain(website)
    if not domain:
        return {"site_checked": True, "site_verified": False, "pages_tried": [], "public_email": "",
                "email_source_url": "", "channels": {}, "title": "", "summary": "", "evidence_urls": []}
    base = "https://" + domain
    first = _get_page(base, timeout=timeout)
    used_base = base
    if first is None:
        used_base = "http://" + domain
        first = _get_page(used_base, timeout=timeout)
    if first is None:
        return {"site_checked": True, "site_verified": False, "pages_tried": [base], "public_email": "",
                "email_source_url": "", "channels": {}, "title": "", "summary": "", "evidence_urls": []}
    pages = [(str(first.url), first.text)]
    for link in _contact_links(str(first.url), first.text):
        if len(pages) >= max_pages:
            break
        resp = _get_page(link, timeout=timeout)
        if resp is not None:
            pages.append((str(resp.url), resp.text))
    channels = {}
    title, summary, evidence_urls, pages_tried = "", "", [], []
    email, email_source_url = "", ""
    for page_url, page_html in pages:
        pages_tried.append(page_url)
        if _valid_url(page_url):
            evidence_urls.append(page_url)
        page_title = ""
        m = re.search(r"(?is)<title[^>]*>(.*?)</title>", page_html)
        if m:
            page_title = _clean_text(m.group(1))[:200]
        if not title and page_title:
            title = page_title
        desc = _meta(page_html, "description") or _meta(page_html, "og:description")
        text = _clean_text(page_html)
        if not summary and (desc or text):
            summary = (desc + " " + text)[:1200]
        for em in services.extract_emails_from_html(page_html):
            em = em.strip().lower()
            em_domain = em.rsplit("@", 1)[1]
            if em_domain == domain or em_domain.endswith("." + domain):
                if not email or services._email_rank(em, domain) < services._email_rank(email, domain):
                    email, email_source_url = em, page_url
        new_channels = services._extract_channels(page_html, page_url)
        services._merge_channels(channels, new_channels, page_url)
    verified = bool(title or summary)
    return {"site_checked": True, "site_verified": verified, "pages_tried": pages_tried,
            "public_email": email, "email_source_url": email_source_url, "channels": channels,
            "title": title, "summary": summary, "evidence_urls": evidence_urls,
            "final_url": pages[-1][0] if pages else used_base}


def _llm_json(llm, prompt, system, want="object"):
    raw = llm.generate(prompt, system=system)
    text = (raw or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I)
    if want == "array":
        match = re.search(r"\[[\s\S]*\]", text)
    else:
        match = re.search(r"\{[\s\S]*\}", text)
    if not match:
        raise ValueError("大模型未返回合法 JSON")
    return json.loads(match.group(0))


def _exclude_domains(icp):
    out = set()
    for d in (icp or {}).get("exclude_domains") or []:
        host = _domain(d)
        if host:
            out.add(host)
    return out


def discover_with_ai(icp, limit=20, llm=None, verify_site=False):
    """多角度发现候选公司；可选对候选官网做公开页面证据核验。"""
    llm = llm or services.get_llm()
    if isinstance(llm, services.MockLLM):
        raise ProspectIntelError("未配置可用的大模型通道", 400)
    limit = max(1, min(50, int(limit or 20)))
    icp = icp if isinstance(icp, dict) else {}
    exclude = _exclude_domains(icp)
    industry = str(icp.get("industry") or "").strip()
    region = str(icp.get("region") or icp.get("country") or "").strip()
    buyer_type = str(icp.get("buyer_type") or "进口商、分销商、品牌商、零售商").strip()
    keywords = str(icp.get("keywords") or "").strip()
    brief = str(icp.get("text") or "").strip()[:500]
    angles = []
    base = " / ".join(x for x in (industry, region, buyer_type) if x)
    if base:
        angles.append(base)
    if keywords:
        angles.append(keywords + ("；目标市场：" + region if region else ""))
    if brief and len(angles) < 2:
        angles.append(brief)
    if not angles:
        angles.append("根据我方产品与目标市场寻找真实 B2B 潜在客户")
    angles = angles[:2]
    candidates, errors, seen = [], [], set()
    for idx, angle in enumerate(angles):
        remaining = limit - len(candidates)
        if remaining <= 0:
            break
        ask_n = max(3, int(math.ceil(remaining / max(1, len(angles) - idx))))
        prompt = (
            "你是 B2B 客户发现助手。围绕下面这个搜索角度，找出最多 %d 家真实存在的潜在客户企业。"
            "只输出严格 JSON 数组，不要 markdown。每项字段：company, website, country, industry, buyer_type, "
            "evidence_url, score, match_reason。website 只写官网域名；evidence_url 写可公开访问的企业官网或公开企业信息页；"
            "score 为 0-100 匹配分；match_reason 用一句中文说明为何匹配。"
            "不确定的字段填空，不要编造公司、网址或联系方式，尤其不要输出邮箱。\n\n搜索角度：\n%s\n\nICP：\n%s"
            % (min(50, ask_n), angle, json.dumps({k: v for k, v in icp.items() if k != "exclude_domains"}, ensure_ascii=False))
        )
        if exclude:
            prompt += "\n已收录域名（不要重复推荐）：" + ", ".join(sorted(exclude)[:100])
        try:
            items = _llm_json(llm, prompt, "只输出合法 JSON 数组；只收录真实企业，不生成邮箱。", want="array")
        except Exception as e:
            errors.append(str(e))
            continue
        if not isinstance(items, list):
            errors.append("大模型返回的不是数组")
            continue
        for item in items:
            if not isinstance(item, dict) or len(candidates) >= limit:
                continue
            company = str(item.get("company") or "").strip()[:160]
            host = _domain(item.get("website"))
            evidence = _valid_url(item.get("evidence_url"))
            if not company or not host or host in exclude or host in seen or not evidence:
                continue
            try:
                ev_host = (urlparse(evidence).hostname or "").lower()
            except Exception:
                continue
            if not ev_host or services._is_private_host(ev_host):
                continue
            seen.add(host)
            try:
                score = max(0, min(100, int(item.get("score") or 60)))
            except (TypeError, ValueError):
                score = 60
            candidates.append({
                "company": company, "website": host, "flag": "🌐",
                "country": str(item.get("country") or "").strip()[:80],
                "industry": str(item.get("industry") or industry).strip()[:120],
                "buyer_type": str(item.get("buyer_type") or buyer_type).strip()[:120],
                "match_products": "", "score": score, "status": "raw",
                "source": "AI搜索（大模型）", "email": "", "email_source": "", "email_source_url": "",
                "discovery_evidence_url": evidence,
                "match_reason": str(item.get("match_reason") or "").strip()[:400],
                "site_checked": False, "site_verified": False,
            })
    if not candidates and errors:
        raise ProspectIntelError("AI 搜索失败：" + "；".join(errors)[:300])
    if verify_site and candidates:
        to_check = candidates[:12]
        with ThreadPoolExecutor(max_workers=4) as pool:
            snapshots = list(pool.map(lambda c: probe_website(c["website"], timeout=5.0, max_pages=3), to_check))
        for candidate, snap in zip(to_check, snapshots):
            candidate.update({"site_checked": True, "site_verified": bool(snap.get("site_verified")),
                              "site_title": snap.get("title") or "", "site_summary": snap.get("summary") or "",
                              "site_evidence_url": (snap.get("evidence_urls") or [""])[0],
                              "site_public_email": snap.get("public_email") or "",
                              "site_email_source_url": snap.get("email_source_url") or "",
                              "site_pages_tried": snap.get("pages_tried") or [],
                              "site_channels": snap.get("channels") or {}})
            if snap.get("site_checked") and not snap.get("site_verified"):
                candidate["score"] = max(0, int(candidate.get("score") or 0) - 15)
                candidate["verification_note"] = "官网公开页面暂不可达或无可读内容，匹配分已下调；请人工核实"
    return candidates


def find_prospects(icp, limit=10, llm=None, verify_site=True):
    return discover_with_ai(icp, limit=limit, llm=llm, verify_site=verify_site)


def import_prospects(items):
    """把用户确认的 AI 候选入库；邮箱与渠道由后端重新抓取，绝不采信前端提交的邮箱。"""
    items = list(items or [])[:20]
    if not items:
        raise ProspectIntelError("请至少选择一条候选客户", 400)
    conn = db.connect()
    results = []
    for item in items:
        if not isinstance(item, dict):
            continue
        host = _domain(item.get("website"))
        if not host:
            results.append({"website": str(item.get("website") or "")[:200], "ok": False, "reason": "官网域名无效"})
            continue
        existing = conn.execute("SELECT id FROM leads WHERE website=?", (host,)).fetchone()
        if existing:
            results.append({"website": host, "ok": False, "reason": "官网已在线索库", "lead_id": existing["id"]})
            continue
        try:
            found = services.find_public_email(host, timeout=6.0, max_pages=3)
        except Exception:
            found = {"email": "", "source": "", "source_url": "", "pages_tried": []}
        email = str(found.get("email") or "").strip().lower()
        channels = {k: str(found.get(k) or "").strip() for k in ("phone", "whatsapp", "linkedin", "contact_form", "channel_source_url")}
        if email and not services.valid_email(email):
            email = ""
        if email:
            duplicate = conn.execute("SELECT id FROM leads WHERE lower(email)=? LIMIT 1", (email,)).fetchone()
            duplicate = duplicate or conn.execute("SELECT l.id FROM lead_contacts c JOIN leads l ON l.id=c.lead_id WHERE lower(c.email)=? LIMIT 1", (email,)).fetchone()
            if duplicate:
                results.append({"website": host, "ok": False, "reason": "邮箱已归属其它客户", "lead_id": duplicate["id"]})
                continue
        if not email and not any(channels[k] for k in ("phone", "whatsapp", "linkedin", "contact_form")):
            results.append({"website": host, "ok": False, "reason": "官网未找到可核验邮箱或公开联系方式，未入库"})
            continue
        try:
            score = max(0, min(100, int(item.get("score") or 50)))
        except (TypeError, ValueError):
            score = 50
        status = "strong" if score >= 80 else ("potential" if score >= 50 else "excluded")
        evidence = _valid_url(item.get("discovery_evidence_url") or item.get("site_evidence_url"))
        source_url = evidence or channels.get("channel_source_url") or ("https://" + host)
        company = str(item.get("company") or host).strip()[:160]
        detail = "AI 多角度发现候选企业；导入时由后端重新检查官网公开页面，邮箱只来自官网实际抓取或可靠数据源，不预测、不拼接。"
        ts = db.now()
        try:
            cur = conn.execute(
                "INSERT INTO leads(company,website,flag,country,industry,match_products,score,status,source,created_at,updated_at,source_detail,source_url,email,email_source,email_source_url,contact_name,contact_position,stage,owner,tags,converted,converted_at,phone,whatsapp,linkedin,contact_form,channel_source_url) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (company, host, "🌐", str(item.get("country") or "")[:80], str(item.get("industry") or "")[:120],
                 "", score, status, "AI搜索（大模型）", ts, ts, detail, source_url, email,
                 (found.get("source") or "官网公开抓取") if email else "", (found.get("source_url") or "") if email else "",
                 "", "", "new", "", "", 0, "", channels["phone"][:200], channels["whatsapp"][:80],
                 channels["linkedin"][:300], channels["contact_form"][:300], channels["channel_source_url"][:300]))
            lid = cur.lastrowid
            if email:
                conn.execute(
                    "INSERT INTO lead_contacts(lead_id,email,role,name,position,confidence,verification_status,deliverability_risk,source,source_url,sources_json,created_at,updated_at) "
                    "VALUES(?,?,'primary','','',60,'unknown','medium',?,?,?,?,?)",
                    (lid, email, found.get("source") or "官网公开抓取", found.get("source_url") or "",
                     json.dumps([{"url": found.get("source_url") or ""}], ensure_ascii=False), ts, ts))
            note = "AI 找客户导入：" + ("已核验官网公开邮箱 " + email if email else "无公开邮箱，保存公开联系方式（非邮箱线索，仅人工触达）")
            conn.execute("INSERT INTO lead_activities(lead_id,type,content,created_at) VALUES(?,?,?,?)", (lid, "note", note[:2000], ts))
            conn.commit()
            results.append({"website": host, "ok": True, "lead_id": lid, "company": company,
                            "email": email, "email_source_url": found.get("source_url") or ""})
        except db.IntegrityError:
            conn.rollback()
            results.append({"website": host, "ok": False, "reason": "官网或邮箱重复"})
        except Exception as e:
            conn.rollback()
            results.append({"website": host, "ok": False, "reason": str(e)[:200]})
    conn.close()
    return {"imported": sum(1 for x in results if x.get("ok")), "skipped": sum(1 for x in results if not x.get("ok")),
            "results": results}


def _latest_lead_context(lead_id):
    conn = db.connect()
    lead = conn.execute("SELECT * FROM leads WHERE id=?", (int(lead_id),)).fetchone()
    if not lead:
        conn.close()
        raise ProspectIntelError("线索不存在", 404)
    lead = dict(lead)
    contacts = [dict(r) for r in conn.execute(
        "SELECT email,role,name,position,seniority,department,confidence,verification_status,source,source_url "
        "FROM lead_contacts WHERE lead_id=? ORDER BY CASE role WHEN 'primary' THEN 0 ELSE 1 END,id LIMIT 20", (int(lead_id),)).fetchall()]
    replies = [dict(r) for r in conn.execute(
        "SELECT subject,intent,summary,body,received_at FROM replies WHERE lead_id=? ORDER BY id DESC LIMIT 8", (int(lead_id),)).fetchall()]
    sent = [dict(r) for r in conn.execute(
        "SELECT subject,body_text,created_at FROM sent_emails WHERE lead_id=? ORDER BY id DESC LIMIT 5", (int(lead_id),)).fetchall()]
    orders = [dict(r) for r in conn.execute(
        "SELECT order_no,product,qty,amount,currency,status,notes,created_at FROM orders WHERE lead_id=? ORDER BY id DESC LIMIT 5", (int(lead_id),)).fetchall()]
    activities = [dict(r) for r in conn.execute(
        "SELECT type,content,created_at FROM lead_activities WHERE lead_id=? ORDER BY id DESC LIMIT 10", (int(lead_id),)).fetchall()]
    profile_row = conn.execute("SELECT data FROM profile WHERE id=1").fetchone()
    products = [dict(r) for r in conn.execute("SELECT name,description,category FROM products LIMIT 30").fetchall()]
    conn.close()
    try:
        profile = json.loads(profile_row["data"] or "{}") if profile_row else {}
    except Exception:
        profile = {}
    return lead, contacts, replies, sent, orders, activities, profile, products


def _safe_list(value, max_items=8, max_len=240):
    if not isinstance(value, list):
        return []
    out = []
    for item in value[:max_items]:
        text = str(item or "").strip()[:max_len]
        if text and text not in out:
            out.append(text)
    return out


def analyze_lead(lead_id, llm=None):
    """基于客户全触点信息生成结构化深度分析，并持久化历史。"""
    llm = llm or services.get_llm()
    if isinstance(llm, services.MockLLM):
        raise ProspectIntelError("当前未启用大模型，请先在「AI 设置」配置 API Key", 400)
    lead, contacts, replies, sent, orders, activities, profile, products = _latest_lead_context(lead_id)
    snapshot = {}
    if lead.get("website"):
        try:
            snapshot = probe_website(lead["website"], timeout=5.0, max_pages=3)
        except Exception:
            snapshot = {}
    allowed_urls = []
    for value in (lead.get("source_url"), lead.get("email_source_url"), lead.get("channel_source_url")):
        if _valid_url(value):
            allowed_urls.append(value)
    for c in contacts:
        if _valid_url(c.get("source_url")):
            allowed_urls.append(c["source_url"])
    for value in snapshot.get("evidence_urls") or []:
        if _valid_url(value):
            allowed_urls.append(value)
    allowed_urls = list(dict.fromkeys(allowed_urls))[:30]
    context = {
        "lead": {k: lead.get(k) for k in ("company", "website", "country", "industry", "score", "status", "source",
                                          "email", "email_source", "email_verification", "contact_name", "contact_position",
                                          "stage", "tags", "created_at", "updated_at")},
        "contacts": contacts,
        "recent_replies": [{**r, "body": str(r.get("body") or "")[:700]} for r in replies],
        "recent_sent": [{**r, "body_text": str(r.get("body_text") or "")[:500]} for r in sent],
        "orders": orders,
        "recent_activities": [{**r, "content": str(r.get("content") or "")[:400]} for r in activities],
        "seller_profile": {k: profile.get(k) for k in ("company", "intro", "industry", "market", "business_model")},
        "seller_products": products,
        "website_public_snapshot": {k: snapshot.get(k) for k in ("site_verified", "title", "summary", "public_email",
                                                                 "email_source_url", "channels", "evidence_urls")},
        "allowed_evidence_urls": allowed_urls,
    }
    prompt = (
        "你是 B2B 销售研究分析师。请只根据下方 JSON 中的事实，对目标客户做深度分析。"
        "不得编造公司、联系人、邮箱或证据链接；decision_roles 只写建议接触的职位角色，不写虚构人名；"
        "evidence_urls 只能从 allowed_evidence_urls 中选取。输出严格 JSON 对象，不要 markdown，字段：\n"
        "fit_score(0-100整数), fit_reason(中文字符串), buyer_type(进口商/分销商/品牌商/零售商/制造商/未知), "
        "pain_points(字符串数组), decision_roles(字符串数组), talking_points(字符串数组), "
        "risk_flags(字符串数组), next_action(中文字符串), evidence_urls(字符串数组)。\n\n客户上下文：\n"
        + json.dumps(context, ensure_ascii=False)
    )
    try:
        data = _llm_json(llm, prompt, "只输出合法 JSON 对象；只基于给定事实，不编造联系人与证据。", want="object")
    except Exception as e:
        raise ProspectIntelError("AI 分析失败：" + services.llm_error_hint(e))
    if not isinstance(data, dict):
        raise ProspectIntelError("AI 分析返回格式不正确")
    try:
        fit_score = max(0, min(100, int(data.get("fit_score") or 0)))
    except (TypeError, ValueError):
        fit_score = 0
    analysis = {
        "fit_score": fit_score,
        "fit_reason": str(data.get("fit_reason") or "").strip()[:1200],
        "buyer_type": str(data.get("buyer_type") or "未知").strip()[:120],
        "pain_points": _safe_list(data.get("pain_points")),
        "decision_roles": _safe_list(data.get("decision_roles")),
        "talking_points": _safe_list(data.get("talking_points")),
        "risk_flags": _safe_list(data.get("risk_flags")),
        "next_action": str(data.get("next_action") or "").strip()[:800],
        "evidence_urls": [u for u in _safe_list(data.get("evidence_urls"), max_items=10, max_len=500) if u in allowed_urls],
    }
    cfg = services.llm_config()
    provider = getattr(llm, "last_provider", "") or cfg.get("provider", "")
    model = getattr(llm, "last_model", "") or cfg.get("model", "")
    ts = db.now()
    conn = db.connect()
    cur = conn.execute(
        "INSERT INTO lead_ai_analyses(lead_id,fit_score,analysis,provider,model,created_at) VALUES(?,?,?,?,?,?)",
        (int(lead_id), fit_score, json.dumps(analysis, ensure_ascii=False), provider, model, ts))
    analysis_id = cur.lastrowid
    note = ("AI 客户深度分析：匹配度 %d/100；买家类型 %s；建议下一步：%s。分析仅供人工参考，不自动改阶段、不自动发信。" %
            (fit_score, analysis["buyer_type"], analysis["next_action"] or "人工评估"))
    conn.execute("INSERT INTO lead_activities(lead_id,type,content,created_at) VALUES(?,?,?,?)",
                 (int(lead_id), "ai_analysis", note[:2000], ts))
    conn.commit()
    conn.close()
    return {"id": analysis_id, "lead_id": int(lead_id), "created_at": ts, "provider": provider,
            "model": model, **analysis}


def latest_analysis(lead_id):
    conn = db.connect()
    row = conn.execute("SELECT * FROM lead_ai_analyses WHERE lead_id=? ORDER BY id DESC LIMIT 1", (int(lead_id),)).fetchone()
    conn.close()
    if not row:
        return None
    out = dict(row)
    try:
        out.update(json.loads(out.pop("analysis") or "{}"))
    except Exception:
        out["analysis"] = {}
    return out
