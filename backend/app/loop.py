"""闭环后端：IMAP 收件箱、客户回复、订单/报价单、真实买家种子。

- POST /api/inbox/sync        用「发信设置」里同一邮箱的授权码拉取 Outlook/IMAP 回信
- GET/POST/PUT/DELETE /api/replies...  回复列表/手动录入/更新意向与草稿/删除
- GET/POST/PUT/DELETE /api/orders...   订单（报价单 PI）增删改查
- POST /api/leads/seed-real   把真实海外买家写入线索库（去重）
"""
import imaplib
import email
import logging
import json
import os
import re
import threading
import time
import uuid
import html as htmllib
import hashlib
from datetime import datetime
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from . import db, services, ai_quota, localization
from .real_buyers import REAL_BUYERS

router = APIRouter()
log = logging.getLogger("autoleads.loop")


# ---------------- IMAP 收件 ----------------
def _imap_host(smtp_host: str) -> str:
    h = (smtp_host or "").strip().lower()
    table = {
        "smtp-mail.outlook.com": "imap-mail.outlook.com",
        "smtp.office365.com": "outlook.office365.com",
        "smtp.qq.com": "imap.qq.com",
        "smtp.163.com": "imap.163.com",
        "smtp.126.com": "imap.126.com",
        "smtp.gmail.com": "imap.gmail.com",
        "smtp.exmail.qq.com": "imap.exmail.qq.com",
    }
    if h in table:
        return table[h]
    if h.startswith("smtp"):
        return "imap" + h[4:]
    return h


def _dec(s) -> str:
    if not s:
        return ""
    try:
        return str(make_header(decode_header(s)))
    except Exception:
        return str(s)


def _extract_body(msg) -> str:
    """优先取 text/plain，其次 text/html（去标签）。"""
    try:
        if msg.is_multipart():
            for part in msg.walk():
                if part.get_content_type() == "text/plain" and "attachment" not in str(part.get("Content-Disposition") or ""):
                    raw = part.get_payload(decode=True) or b""
                    return raw.decode(part.get_content_charset() or "utf-8", errors="ignore")
            for part in msg.walk():
                if part.get_content_type() == "text/html":
                    raw = part.get_payload(decode=True) or b""
                    return raw.decode(part.get_content_charset() or "utf-8", errors="ignore")
            return ""
        raw = msg.get_payload(decode=True) or b""
        text = raw.decode(msg.get_content_charset() or "utf-8", errors="ignore")
        if msg.get_content_type() == "text/html":
            text = re.sub(r"<[^>]+>", " ", text)
            text = htmllib.unescape(text)
        return text
    except Exception:
        return ""


def _clean_reply(text: str) -> str:
    """清理 HTML 残留、引用历史与签名分隔，只留客户新写的内容。"""
    text = text or ""
    text = re.sub(r"<style[\s\S]*?</style>|<script[\s\S]*?</script>", " ", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = htmllib.unescape(text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for ln in text.split("\n"):
        s = ln.strip()
        if s.startswith(">"):
            continue
        if re.match(r"^On .{0,120}wrote:\s*$", s):
            break
        if re.match(r"^-{2,}\s*Original Message\s*-{2,}$", s, re.I):
            break
        if re.match(r"^(From|发件人)\s*[:：].+", s) and len(lines) > 0:
            break
        lines.append(ln.rstrip())
    out = "\n".join(lines).strip()
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out[:5000]


def _with_autopilot(res):
    """收件箱同步完成后，若企业开启了「AI 自动接待」，顺势处理新回复（默认关闭）。"""
    try:
        conn = db.connect()
        on = _autopilot_cfg(conn)
        conn.close()
        if on:
            res = dict(res or {})
            res["auto"] = autopilot_process()
    except Exception as e:
        log.warning(f"AI 自动接待处理失败：{e}")
    return res


@router.post("/api/inbox/sync")
def inbox_sync(limit: int = 25):
    """拉取邮箱最近的回信存入数据库（去重）：Outlook OAuth 走 Graph，其它邮箱走 IMAP。"""
    # 0) Outlook OAuth2（微软已停用 outlook.com 的 IMAP 基础认证，统一走 Graph）
    try:
        from . import oauth_outlook
        if oauth_outlook.is_connected():
            try:
                return _with_autopilot(oauth_outlook.sync_inbox(limit))
            except RuntimeError as e:
                raise HTTPException(502, f"Outlook 收件箱同步失败：{e}")
    except HTTPException:
        raise
    except Exception:
        pass
    cfg = services.load_smtp_config()
    if not cfg or not cfg.get("user") or not cfg.get("pwd"):
        raise HTTPException(400, "尚未配置发信邮箱：请先到「发信设置」连接 Outlook 邮箱（OAuth2 授权），或填写其它邮箱的授权码")
    host = _imap_host(cfg["host"])
    me = (cfg.get("user") or "").lower()
    try:
        M = imaplib.IMAP4_SSL(host, 993, timeout=20)
    except Exception as e:
        raise HTTPException(502, f"连接 IMAP 服务器 {host} 失败：{e}")
    try:
        try:
            M.login(cfg["user"], cfg["pwd"])
        except imaplib.IMAP4.error as e:
            raw = str(e)
            if ("basic authentication is disabled" in raw.lower()) or ("outlook" in host and "authentication" in raw.lower()) or "office365" in host:
                raise HTTPException(401, "IMAP 登录被拒：微软已停用该邮箱的基础认证（Basic authentication is disabled）。"
                                         "请到「发信设置」顶部点「连接 Outlook 邮箱（OAuth2 授权）」，授权后收件箱会自动改走微软 Graph 接口。")
            raise HTTPException(401, f"IMAP 登录失败：{e}")
        M.select("INBOX")
        typ, data = M.search(None, "ALL")
        ids = (data[0] or b"").split() if typ == "OK" else []
        ids = ids[-max(1, min(limit, 100)):]
        fetched = 0
        stored = 0
        skipped = 0
        conn = db.connect()
        # 只收「与我们发过信的人 / 域名的来信」或主题为 Re:/回复 的回信，避免把邮箱里的系统通知、订阅邮件当客户回复
        known_addrs, known_domains = set(), set()
        for q in ("SELECT to_addr FROM sent_emails", "SELECT email FROM leads", "SELECT email FROM lead_contacts"):
            for rr in conn.execute(q).fetchall():
                a = (rr[0] or "").strip().lower()
                if "@" in a:
                    known_addrs.add(a)
                    known_domains.add(a.split("@", 1)[1])
        for num in ids:
            try:
                typ, msg_data = M.fetch(num, "(RFC822)")
            except Exception:
                continue
            if typ != "OK":
                continue
            raw = None
            for part in msg_data:
                if isinstance(part, tuple):
                    raw = part[1]
                    break
            if not raw:
                continue
            fetched += 1
            try:
                msg = email.message_from_bytes(raw)
                from_name, from_email = parseaddr(_dec(msg.get("From") or ""))
                from_email = (from_email or "").strip().lower()
                if not from_email or from_email == me:
                    continue
                if re.match(r"^(no-?reply|do-?not-?reply|mailer-daemon|postmaster|notifications?|service|alert|system|newsletter)", from_email) or from_email in ("service@example.com",):
                    continue
                subj = _dec(msg.get("Subject") or "").strip()
                # 相关性过滤：发件人是我们发过信的对象 / 同域名 / 主题是回复转发，三者之一才收录
                dom = from_email.split("@", 1)[1]
                is_reply = bool(re.match(r"^\s*(re|aw|sv|回复|答复|fw|fwd)\s*[:：]", subj or "", re.I))
                if not (from_email in known_addrs or dom in known_domains or is_reply):
                    skipped += 1
                    continue
                mid = (msg.get("Message-ID") or "").strip()
                if not mid:
                    mid = "h-" + hashlib.md5((from_email + subj + str(msg.get("Date"))).encode("utf-8")).hexdigest()
                try:
                    dt = parsedate_to_datetime(msg.get("Date")).isoformat(timespec="seconds")
                except Exception:
                    dt = db.now()
                body = _clean_reply(_extract_body(msg))
                # 归属：把回信挂到唯一客户主体（邮箱→公司→域名）；匹配不到保留为孤儿
                lead_id = db.resolve_lead_id(conn, email=from_email, domain=from_email)
                cur = conn.execute(
                    "INSERT OR IGNORE INTO replies(message_id,from_email,from_name,subject,body,received_at,source,created_at,lead_id) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (mid, from_email, from_name or "", subj, body, dt, "imap", db.now(), lead_id))
                if cur.rowcount > 0:
                    stored += 1
                    if lead_id:
                        db.touch_lead(conn, lead_id, "replied")
            except Exception:
                continue
        conn.commit()
        conn.close()
    finally:
        try:
            M.logout()
        except Exception:
            pass
    return _with_autopilot({"ok": True, "fetched": fetched, "stored": stored, "skipped": skipped, "host": host})


# ---------------- 回复 ----------------
class ReplyManualIn(BaseModel):
    from_email: str
    from_name: str = ""
    subject: str = ""
    body: str = ""


class ReplyUpdate(BaseModel):
    intent: Optional[str] = None
    summary: Optional[str] = None
    draft: Optional[str] = None
    handled: Optional[int] = None


@router.get("/api/replies")
def list_replies():
    conn = db.connect()
    rows = conn.execute(
        "SELECT r.*, COALESCE(l.ai_mode,'ai') AS lead_ai_mode, COALESCE(l.company,'') AS lead_company "
        "FROM replies r LEFT JOIN leads l ON l.id=r.lead_id "
        "ORDER BY COALESCE(r.received_at, r.created_at) DESC, r.id DESC LIMIT 200").fetchall()
    conn.close()
    return db.rows_to_dicts(rows)


@router.post("/api/replies/manual", status_code=201)
def add_reply_manual(payload: ReplyManualIn):
    conn = db.connect()
    em = payload.from_email.strip().lower()
    # 归属：邮箱→公司(from_name)→域名；匹配不到保留为孤儿
    lid = db.resolve_lead_id(conn, email=em, company=payload.from_name.strip(), domain=em)
    cur = conn.execute(
        "INSERT INTO replies(message_id,from_email,from_name,subject,body,received_at,source,created_at,lead_id) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        ("manual-" + uuid.uuid4().hex, em,
         payload.from_name.strip(), payload.subject.strip(), payload.body.strip(),
         db.now(), "manual", db.now(), lid))
    if lid:
        db.touch_lead(conn, lid, "replied")
    conn.commit()
    rid = cur.lastrowid
    conn.close()
    return {"ok": True, "id": rid, "lead_id": lid}


@router.put("/api/replies/{rid}")
def update_reply(rid: int, payload: ReplyUpdate):
    conn = db.connect()
    row = conn.execute("SELECT id FROM replies WHERE id=?", (rid,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "回复不存在")
    fields, args = [], []
    for k in ("intent", "summary", "draft", "handled"):
        v = getattr(payload, k)
        if v is not None:
            fields.append(f"{k}=?")
            args.append(v)
    if fields:
        args.append(rid)
        conn.execute(f"UPDATE replies SET {', '.join(fields)} WHERE id=?", args)
        conn.commit()
    conn.close()
    return {"ok": True}


def _core_capability_line(names, certs):
    """本地兜底用的能力一句话：只引用真实产品名/资质，不含任何价格/MOQ/交期数字。"""
    parts = []
    if names:
        parts.append("Our product range includes " + ", ".join(names[:6]) + ".")
    if certs:
        parts.append("We hold " + certs.strip()[:120] + ".")
    return " ".join(parts) or "We'll be glad to share our catalogue and detailed specifications."


def _fallback_reply_draft(body, from_name, names, certs, signature):
    """本地规则兜底英文回复：按客户问题给对应段落，绝不编造价格/MOQ/交期数字。"""
    body_low = str(body or "").lower()
    who = (from_name or "").strip() or "there"
    if any(k in body_low for k in ("price", "quote", "quotation", "cost", "报价", "价格")):
        ask = ("Thanks for asking about pricing. Could you share the specifications, pack sizes and estimated "
               "quantity you need? We'll prepare a formal quotation once we have these details.")
    elif any(k in body_low for k in ("sample", "样品")):
        ask = ("Thanks for your interest in samples. Could you confirm the exact model and shipping address? "
               "We'll arrange the sample accordingly.")
    else:
        ask = ("Thanks for getting back to us. Could you let us know the specifications and market you are "
               "targeting so we can share the most relevant options?")
    return f"Hi {who},\n\n{ask}\n\n{_core_capability_line(names, certs)}\n\n{signature}"


def _reply_llm():
    """获取大模型；本地规则模式（MockLLM）不再报错，由调用方走确定性兜底，保证「客户温度/意向看板」在无 Key 时也可用。"""
    return services.get_llm()


@router.post("/api/replies/{rid}/analyze")
def analyze_reply(rid: int):
    """用后端大模型判断客户回复的意向等级并给下一步建议（本地 DeepSeek / 线上云服务通用）。"""
    conn = db.connect()
    r = conn.execute("SELECT * FROM replies WHERE id=?", (rid,)).fetchone()
    conn.close()
    if not r:
        raise HTTPException(404, "回复不存在")
    llm = _reply_llm()
    prompt = (
        "下面是客户针对我们外贸开发信的回复。请判断客户意向等级并给下一步建议。只输出 JSON（不要代码块、不要多余文字）："
        '{"intent":"hot 或 warm 或 cold","summary":"一句中文摘要+下一步建议"}\n'
        "判断注意：不同国家/文化的表达习惯不同——日本、韩国、东南亚常以委婉方式拒绝或拖延，不要把客套当高意向；"
        "德语区/北欧/荷兰表达直接，字面意思即真实意向；中东、拉美、南欧更重关系与寒暄，也不要把热情当订单；"
        "按真实采购意向（是否要报价/规格/样品、是否有数量或时间表）判断。\n"
        f"客户：{r['from_name'] or ''} <{r['from_email'] or ''}>\n主题：{r['subject'] or ''}\n回复正文：{str(r['body'] or '')[:1500]}"
    )
    mock_mode = isinstance(llm, services.MockLLM)
    quota_ok, quota_reason = ai_quota.check("reply_intent") if not mock_mode else (False, "")
    degraded = mock_mode or not quota_ok
    text = ""
    if not mock_mode and quota_ok:
        try:
            text = llm.generate(prompt, system="你是 B2B 外贸获客专家，判断客户回复意向并给下一步建议。")
            ai_quota.record("reply_intent")
        except Exception as e:
            # AI 服务临时故障/Key 失效不应让「客户温度/意向看板」整体瘫痪：降级到本地关键词规则
            log.warning(f"意向分析 LLM 调用失败，降级本地规则：{services.llm_error_hint(e)}（{str(e)[:140]}）")
            degraded = True
            text = ""
    text = (text or "").strip()
    m = re.search(r"\{[\s\S]*\}", text)
    o = {}
    try:
        o = json.loads(m.group(0) if m else text)
    except Exception:
        o = {}
    if not isinstance(o, dict):
        o = {}
    raw_intent = str(o.get("intent") or "").lower()
    if "hot" in raw_intent:
        intent = "hot"
    elif "cold" in raw_intent:
        intent = "cold"
    elif "warm" in raw_intent:
        intent = "warm"
    else:
        # 模型没按 JSON 输出时，用回复正文里的强信号词兜底分级
        low = str(r["body"] or "").lower()
        if any(k in low for k in ("price", "quote", "quotation", "sample", "moq", "order", "catalog", "interested", "报价", "样品", "价格")):
            intent = "hot"
        elif any(k in low for k in (
                "not interested", "unsubscribe", "remove me", "no thank", "no, thanks",
                "kein interesse", "pas intéressé", "pas interesse", "no interes", "no estamos interesados",
                "non siamo interessati", "geen interesse", "nie jesteśmy zainteresowani",
                "ilgilenmiyorum", "не интерес", "không quan tâm", "ไม่สนใจ", "tidak tertarik",
                "結構です", "ご遠慮", "관심 없", "관심없", "不需要", "退订", "不考虑")):
            intent = "cold"
        else:
            intent = "warm"
    _intent_zh = {"hot": "高意向", "warm": "中意向", "cold": "低意向"}.get(intent, "待判断")
    _prefix = ("本地规则判断（AI 未启用）：" if mock_mode
               else ("本地规则判断（AI 体验次数已用完）：" if not quota_ok else "本地规则判断（AI 暂不可用）："))
    summary = str(o.get("summary") or "").strip()[:200] or (_prefix + _intent_zh)
    conn = db.connect()
    conn.execute("UPDATE replies SET intent=?, summary=? WHERE id=?", (intent, summary, rid))
    # 生命周期联动：意向明确（hot/warm）推进客户阶段到「已确认意向」
    rr = conn.execute("SELECT lead_id FROM replies WHERE id=?", (rid,)).fetchone()
    if rr and rr["lead_id"] and intent in ("hot", "warm"):
        db.touch_lead(conn, rr["lead_id"], "qualified")
    conn.commit()
    conn.close()
    return {"ok": True, "intent": intent, "summary": summary}


@router.post("/api/replies/{rid}/draft")
def draft_reply(rid: int):
    """用后端大模型为当前租户的客户回复起草英文回复邮件（基于本企业画像与产品库），存到该 reply 的 draft 字段。"""
    conn = db.connect()
    r = conn.execute("SELECT * FROM replies WHERE id=?", (rid,)).fetchone()
    if not r:
        conn.close()
        raise HTTPException(404, "回复不存在")
    profile = json.loads(conn.execute("SELECT data FROM profile WHERE id=1").fetchone()["data"])
    products = db.rows_to_dicts(conn.execute("SELECT name,description FROM products ORDER BY id").fetchall())
    lead_row = None
    if r["lead_id"]:
        lead_row = conn.execute("SELECT company,country,industry FROM leads WHERE id=?", (r["lead_id"],)).fetchone()
    if not lead_row and r["from_email"]:
        lead_row = conn.execute("SELECT company,country,industry FROM leads WHERE lower(email)=? LIMIT 1",
                                ((r["from_email"] or "").strip().lower(),)).fetchone()
    conn.close()
    llm = _reply_llm()
    # 对话语言策略：客户用什么语言来信，就用什么语言回复；并按客户所在市场调整礼仪与语气
    reply_lang = localization.detect_language(r["body"] or "")
    lead_country = (lead_row["country"] if lead_row else "") or ""
    market = localization.market_of(lead_country)
    brief = localization.prompt_brief(market, reply_lang, scene="reply", customer_text=r["body"] or "")
    lzh = localization.lang_zh(reply_lang)
    company = (profile.get("company") or "").strip() or "our company"
    contact = (profile.get("contact_name") or "").strip() or "Sales Team"
    role = (profile.get("contact_role") or "").strip()
    website = (profile.get("website") or "").strip()
    signature = (profile.get("signature") or "").strip()
    if not signature:
        sig = [f"Best regards,", contact + ((" | " + role) if role else ""), company]
        if website:
            sig.append(re.sub(r"^https?://", "", website).strip("/"))
        signature = "\n".join(sig)
    names = [x["name"] for x in products if x.get("name")]
    intro = (profile.get("intro") or "").strip()
    certs = (profile.get("certifications") or "").strip()
    business = (profile.get("business_model") or "").strip()
    facts = (f"我方公司：{company}。简介：{intro or '未提供'}。资质：{certs or '未提供'}。"
             f"产品线：{'、'.join(names) or '未提供'}。商业模式：{business or '未提供'}。")
    prompt = (
        f"你是 {company} 的外贸业务员 {contact}。针对下面客户（市场：{market['country_zh']}）的回复，写一封{lzh}回复邮件（约 80-120 英文词等量信息）："
        f"直接回答对方问题，只可引用我方资料里的资质与能力（{facts}），并给出明确的下一步（发送资料 / 寄样 / 后续报价）。"
        "铁律：你没有任何价格表、MOQ 数字、交期或折扣数据，绝对不得编造具体价格、MOQ 数量、折扣、交期或证书编号；"
        "客户问到价格 / MOQ / 样品费时，只说你会在确认对方的规格与包装后尽快核算并发正式报价与样品方案，不要给出任何数字。"
        f"落款：\n{signature}。只输出{lzh}邮件正文，不要主题、不要解释、不要中英对照。\n"
        f"客户回复（来自 {r['from_name'] or ''} <{r['from_email'] or ''}>，主题：{r['subject'] or ''}）：\n"
        f"{str(r['body'] or '')[:1500]}" + brief
    )
    quota_ok, _quota_reason = (False, "") if isinstance(llm, services.MockLLM) else ai_quota.check("reply_draft")
    out_lang = "en"
    if isinstance(llm, services.MockLLM) or not quota_ok:
        text = _fallback_reply_draft(r["body"], r["from_name"], names, certs, signature)
    else:
        try:
            text = llm.generate(prompt, system=f"你是 {company} 的资深外贸业务员，回复客户询盘：用客户来信的语言、符合当地商务礼仪，专业、简洁、具体，不编造资料。")
            ai_quota.record("reply_draft")
            out_lang = reply_lang
        except Exception as e:
            # AI 故障降级：给确定性模板，不中断客户跟进流程
            log.warning(f"回复起草 LLM 调用失败，降级本地模板：{services.llm_error_hint(e)}（{str(e)[:140]}）")
            text = _fallback_reply_draft(r["body"], r["from_name"], names, certs, signature)
    draft = (text or "").strip()[:4000]
    if not draft:
        raise HTTPException(502, "AI 返回为空，请稍后重试")
    conn = db.connect()
    conn.execute("UPDATE replies SET draft=? WHERE id=?", (draft, rid))
    conn.commit()
    conn.close()
    return {"ok": True, "draft": draft, "language": out_lang, "market": market.get("country_zh") or ""}


@router.delete("/api/replies/{rid}")
def delete_reply(rid: int):
    conn = db.connect()
    conn.execute("DELETE FROM replies WHERE id=?", (rid,))
    conn.commit()
    conn.close()
    return {"ok": True}


# ---------------- 订单 / 报价单 ----------------
class OrderIn(BaseModel):
    company: str
    contact: str = ""
    email: str = ""
    country: str = ""
    product: str = ""
    qty: float = 0
    unit_price: float = 0
    currency: str = "USD"
    incoterm: str = "FOB"
    payment_term: str = "T/T 30% deposit, 70% before shipment"
    lead_time: str = "25-30 working days"
    status: str = "draft"
    notes: str = ""
    lead_id: Optional[int] = None       # 显式归属（客户 360 页内建报价时带入）


class OrderUpdate(BaseModel):
    company: Optional[str] = None
    contact: Optional[str] = None
    email: Optional[str] = None
    country: Optional[str] = None
    product: Optional[str] = None
    qty: Optional[float] = None
    unit_price: Optional[float] = None
    currency: Optional[str] = None
    incoterm: Optional[str] = None
    payment_term: Optional[str] = None
    lead_time: Optional[str] = None
    status: Optional[str] = None
    notes: Optional[str] = None


@router.get("/api/orders")
def list_orders():
    conn = db.connect()
    rows = conn.execute("SELECT * FROM orders ORDER BY id DESC").fetchall()
    conn.close()
    return db.rows_to_dicts(rows)


@router.post("/api/orders", status_code=201)
def create_order(o: OrderIn):
    conn = db.connect()
    today = datetime.now().strftime("%Y%m%d")
    cnt = conn.execute("SELECT COUNT(*) c FROM orders WHERE order_no LIKE ?", (f"PI-{today}-%",)).fetchone()["c"]
    order_no = f"PI-{today}-{cnt + 1:03d}"
    amount = round((o.qty or 0) * (o.unit_price or 0), 2)
    now = db.now()
    # 归属：显式 lead_id 优先，否则按邮箱→公司→域名自动匹配；匹配不到保留为孤儿
    lid = o.lead_id
    if not lid:
        lid = db.resolve_lead_id(conn, email=o.email, company=o.company, domain=o.email)
    cur = conn.execute(
        "INSERT INTO orders(order_no,company,contact,email,country,product,qty,unit_price,currency,amount,"
        "incoterm,payment_term,lead_time,status,notes,created_at,updated_at,lead_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (order_no, o.company, o.contact, o.email, o.country, o.product, o.qty, o.unit_price,
         o.currency, amount, o.incoterm, o.payment_term, o.lead_time, o.status, o.notes, now, now, lid))
    oid = cur.lastrowid
    if lid:
        status = str(o.status or "").lower()
        target = "won" if status in ("won", "closed_won") else ("lost" if status in ("lost", "closed_lost", "cancelled") else "quoting")
        db.touch_lead(conn, lid, target)
    conn.commit()
    conn.close()
    return {"ok": True, "id": oid, "order_no": order_no, "amount": amount, "lead_id": lid}


@router.put("/api/orders/{oid}")
def update_order(oid: int, payload: OrderUpdate):
    conn = db.connect()
    row = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "订单不存在")
    d = dict(row)
    changed = False
    for k in ("company", "contact", "email", "country", "product", "qty", "unit_price",
              "currency", "incoterm", "payment_term", "lead_time", "status", "notes"):
        v = getattr(payload, k)
        if v is not None:
            d[k] = v
            changed = True
    if changed:
        d["amount"] = round((d.get("qty") or 0) * (d.get("unit_price") or 0), 2)
        conn.execute(
            "UPDATE orders SET company=?,contact=?,email=?,country=?,product=?,qty=?,unit_price=?,currency=?,amount=?,"
            "incoterm=?,payment_term=?,lead_time=?,status=?,notes=?,updated_at=? WHERE id=?",
            (d["company"], d["contact"], d["email"], d["country"], d["product"], d["qty"], d["unit_price"],
             d["currency"], d["amount"], d["incoterm"], d["payment_term"], d["lead_time"], d["status"],
             d["notes"], db.now(), oid))
        # 生命周期联动：订单赢单/丢单推进客户阶段（单一主线）
        lid = row["lead_id"] if "lead_id" in row.keys() else None
        new_status = str(d.get("status") or "").lower()
        if lid and new_status in ("won", "closed_won"):
            db.touch_lead(conn, lid, "won")
        elif lid and new_status in ("lost", "closed_lost", "cancelled"):
            db.touch_lead(conn, lid, "lost")
        conn.commit()
    conn.close()
    return {"ok": True}


@router.delete("/api/orders/{oid}")
def delete_order(oid: int):
    conn = db.connect()
    conn.execute("DELETE FROM orders WHERE id=?", (oid,))
    conn.commit()
    conn.close()
    return {"ok": True}


# ---------------- 真实买家种子 ----------------
@router.post("/api/leads/seed-real")
def seed_real_buyers():
    conn = db.connect()
    # 内置 16 家真实买家是火源/壁炉行业专用池；其它行业租户不允许被灌入不相关客户
    profile_row = conn.execute("SELECT data FROM profile WHERE id=1").fetchone()
    prod_rows = conn.execute("SELECT name,description,category FROM products").fetchall()
    blob = ((profile_row["data"] if profile_row else "") + " " + " ".join(
        f"{x['name'] or ''} {x['description'] or ''} {x['category'] or ''}" for x in prod_rows)).lower()
    fire_kw = ("fire starter", "firestarter", "firelighter", "firewood", "fire pit", "fireplace",
               "hearth", "stove", "chimney", "bbq", "grill", "charcoal", "引火", "壁炉", "烧烤", "篝火", "木柴")
    if not any(k in blob for k in fire_kw):
        conn.close()
        raise HTTPException(400, "内置海外买家池仅适用于火源/壁炉/烧烤行业；当前企业请通过「线索库 → 添加线索」或客户开发页录入自己的目标客户")
    added = 0
    skipped_no_email = 0
    meta = db.SOURCE_META["AI搜索"]
    from concurrent.futures import ThreadPoolExecutor
    from .services import find_public_email, valid_email

    # 规则：不预测邮箱。数据源（内置买家池）自带并经核验的邮箱直接用；
    # 没有邮箱的，只能去该企业官网公开页面抓真实邮箱；抓不到就不收录。
    need = [b for b in REAL_BUYERS if not valid_email((b.get("email") or "").strip())]
    fetched = {}
    if need:
        def _lookup(b):
            try:
                return b["website"], find_public_email(b["website"], timeout=6.0, max_pages=4)
            except Exception:
                return b["website"], {"email": "", "source_url": ""}
        with ThreadPoolExecutor(max_workers=6) as ex:
            for w, r in ex.map(_lookup, need):
                fetched[w] = r

    for b in REAL_BUYERS:
        src_url = "https://" + b["website"]
        this_email = (b.get("email") or "").strip().lower()
        this_src = (b.get("email_source") or "").strip()
        this_proof = (b.get("email_source_url") or "").strip()
        if not valid_email(this_email):
            r = fetched.get(b["website"]) or {}
            this_email = (r.get("email") or "").strip().lower()
            this_src = "官网公开抓取" if this_email else ""
            this_proof = (r.get("source_url") or "") if this_email else ""
        if not valid_email(this_email):
            skipped_no_email += 1
            continue
        if not this_src:
            this_src = "官网公开抓取" if this_proof else "数据源提供"
        exists = conn.execute("SELECT id FROM leads WHERE website=?", (b["website"],)).fetchone()
        if exists:
            # 已存在的线索：补上信息源说明、来源链接与来自真实页面的邮箱（不动其它字段）
            conn.execute("UPDATE leads SET source='AI搜索', source_detail=?, source_url=?, "
                         "email=CASE WHEN COALESCE(email,'')='' THEN ? ELSE email END, "
                         "email_source=CASE WHEN COALESCE(email,'')='' THEN ? ELSE email_source END, "
                         "email_source_url=CASE WHEN COALESCE(email,'')='' THEN ? ELSE email_source_url END WHERE id=?",
                         (meta["detail"], src_url, this_email, this_src, this_proof, exists["id"]))
            continue
        conn.execute(
            "INSERT INTO leads(company,website,flag,country,industry,match_products,score,status,source,created_at,source_detail,source_url,email,email_source,email_source_url) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (b["company"], b["website"], b["flag"], b["country"], b["industry"], b["match"],
             b["score"], b["status"], "AI搜索", db.now(), meta["detail"], src_url, this_email, this_src, this_proof))
        added += 1
    conn.commit()
    total = conn.execute("SELECT COUNT(*) c FROM leads").fetchone()["c"]
    real = conn.execute("SELECT COUNT(*) c FROM leads WHERE source='AI搜索'").fetchone()["c"]
    conn.close()
    return {"ok": True, "added": added, "total": total, "real_buyers": real,
            "skipped_no_email": skipped_no_email,
            "note": "不预测邮箱：仅收录数据源提供或官网公开页面可核实的邮箱" + (f"，{skipped_no_email} 家官网未公开邮箱已跳过" if skipped_no_email else "")}


# =====================================================================
# AI 成单推进（成交驾驶舱）
# 设计原则：AI 负责「判断下一步 + 生成内容草稿」，人只把关 4 个不可自动化的关口：
# 发信审核、真实单价、发送动作、成交确认。价格/资质一律只引用真实数据，不编造。
# =====================================================================
_FOLLOWUP_GAP_DAYS = 3      # 发信后多少天没回复触发跟进
_QUOTE_GAP_DAYS = 2         # 报价发出后多少天没动静触发跟进
_MAX_FOLLOWUPS = 3          # 同一客户最多自动跟进几封，之后提示换渠道/标记流失

_KIND_META = {
    # kind: (默认标题, 按钮文案, 优先级)
    "takeover": ("需人工接管", "人工接管", 6),
    "analyze_reply": ("新回复待判断意向", "AI 判断意向", 5),
    "draft_reply": ("高意向客户待回复", "AI 起草回复", 5),
    "send_reply": ("回复草稿待发送", "发送回复", 5),
    "send_quote": ("报价单待发送", "打开 PI 报价单", 5),
    "quote": ("高意向已回复，待报价", "生成报价单草稿", 4),
    "quote_followup": ("报价已发，待跟进", "生成跟进信", 4),
    "followup": ("已发信未回，建议跟进", "生成跟进信", 3),
    "pending_email": ("邮件待审核发送", "去开发信处理", 3),
    "first_email": ("尚未发开发信", "生成开发信", 2),
    "close_cold": ("低意向回复待归档", "标记已处理", 1),
}


def _days_since(ts):
    try:
        d = datetime.fromisoformat(str(ts)[:19])
    except Exception:
        return None
    return max(0, (datetime.now() - d).days)


def _profile_data(conn):
    row = conn.execute("SELECT data FROM profile WHERE id=1").fetchone()
    return json.loads(row["data"]) if row else {}


def _deal_signature(profile):
    contact = (profile.get("contact_name") or "").strip() or "Sales Team"
    role = (profile.get("contact_role") or "").strip()
    company = (profile.get("company") or "").strip()
    website = (profile.get("website") or "").strip()
    signature = (profile.get("signature") or "").strip()
    if signature:
        return signature
    sig = ["Best regards,", contact + ((" | " + role) if role else "")]
    if company:
        sig.append(company)
    if website:
        sig.append(re.sub(r"^https?://", "", website).strip("/"))
    return "\n".join(sig)


def _version_tags(versions_json):
    try:
        vs = json.loads(versions_json or "[]")
        return [str(v.get("tag") or "") for v in vs if isinstance(v, dict)]
    except Exception:
        return []


def _is_followup_row(row):
    return any("跟进" in t for t in _version_tags(row.get("versions")))


def _outreach_lang_mode(conn):
    """读取流水线配置的开发信语言策略：auto（跟随市场语言）/ english（统一英文）。"""
    try:
        row = conn.execute("SELECT config FROM pipeline_config WHERE id=1").fetchone()
        if row:
            cfg = json.loads(row["config"] or "{}")
            return str(cfg.get("outreach_language") or "auto").strip().lower()
    except Exception:
        pass
    return "auto"


def _create_followup_email(conn, lead, order=None):
    """为某个客户生成一封跟进信草稿（写入 emails 表，待人工审核后走既有发送链路）。不自动发送。"""
    lead = dict(lead)
    lid = lead["id"]
    em = (lead.get("email") or "").strip()
    if not em or not services.valid_email(em) or services.is_predicted_email_source(lead.get("email_source") or ""):
        raise HTTPException(400, "该客户没有真实有效的收件邮箱，无法生成跟进信；请先到「线索库」补全邮箱")
    rows = [dict(r) for r in conn.execute(
        "SELECT id,subject,versions,sent,approved,created_at FROM emails WHERE lead_id=? ORDER BY id", (lid,)).fetchall()]
    pending = next((r for r in rows if not r.get("sent")), None)
    if pending:
        raise HTTPException(409, "该客户已有一封待发送的邮件（待审核或待发送）：请先到「开发信」处理，避免重复触达")
    prev_follow = [r for r in rows if _is_followup_row(r)]
    if len(prev_follow) >= _MAX_FOLLOWUPS:
        raise HTTPException(400, f"该客户已跟进 {_MAX_FOLLOWUPS} 次仍无回复：建议更换联系人或多渠道触达，或把线索阶段标为「流失」")
    num = len(prev_follow) + 1
    profile = _profile_data(conn)
    company = (profile.get("company") or "").strip() or "our company"
    contact = (profile.get("contact_name") or "").strip() or "Sales Team"
    products = db.rows_to_dicts(conn.execute("SELECT name,description FROM products ORDER BY id").fetchall())
    pnames = [p["name"] for p in products if p.get("name")]
    certs = (profile.get("certifications") or "").strip()
    intro = (profile.get("intro") or "").strip()
    signature = _deal_signature(profile)
    last_mail = None
    for r in rows:
        if r.get("sent"):
            try:
                vs = json.loads(r["versions"] or "[]")
                body0 = str((vs[0] if vs else {}).get("body") or "")
            except Exception:
                body0 = ""
            last_mail = {"subject": r.get("subject") or "", "body": body0}
    if not last_mail:
        ls = conn.execute(
            "SELECT subject, body_text FROM sent_emails WHERE lead_id=? ORDER BY id DESC LIMIT 1", (lid,)).fetchone()
        if ls:
            last_mail = {"subject": ls["subject"] or "", "body": ls["body_text"] or ""}
    latest_reply = conn.execute(
        "SELECT body, from_name FROM replies WHERE lead_id=? ORDER BY received_at DESC, id DESC LIMIT 1", (lid,)).fetchone()
    who = ((latest_reply["from_name"] if latest_reply else "") or lead.get("contact_name") or "").strip() or "there"
    base_subj = ((last_mail or {}).get("subject") or "").strip()
    if base_subj:
        subject = base_subj if re.match(r"^\s*(re|回复)\s*[:：]", base_subj, re.I) else ("Re: " + base_subj)
    else:
        subject = f"Following up — {company}"
    flagship = pnames[0] if pnames else "our products"
    llm = _reply_llm()
    mock_mode = isinstance(llm, services.MockLLM)
    quota_ok, _r = (False, "") if mock_mode else ai_quota.check("followup")
    body, used_ai = "", False
    # 跟进信语言：与客户最新来信 / 上一封已发邮件保持一致；没有可参考的往来时按客户市场首选语言
    fu_lang = localization.thread_language(conn, lid, lead.get("country") or "", _outreach_lang_mode(conn))
    fu_market = localization.market_of(lead.get("country") or "")
    fu_brief = localization.prompt_brief(fu_market, fu_lang, scene="followup")
    fu_lzh = localization.lang_zh(fu_lang)
    order_txt = ""
    if order:
        order_txt = (f"PI {order['order_no']} · Product: {order['product']} · Qty: {order['qty']} · "
                     f"Unit price: {order['currency']} {order['unit_price']} · Total: {order['currency']} {order['amount']} · "
                     f"Incoterm: {order['incoterm']} · Payment: {order['payment_term']} · Lead time: {order['lead_time']}")
    if not mock_mode and quota_ok:
        try:
            facts = (f"我方公司：{company}；简介：{intro or '未提供'}；资质：{certs or '未提供'}；"
                     f"产品线：{'、'.join(pnames) or '未提供'}。")
            prev = (f"上一封邮件主题：{(last_mail or {}).get('subject') or '无'}；"
                    f"正文节选：{str((last_mail or {}).get('body') or '')[:500]}。")
            rep_txt = f"客户最近回复节选：{str(latest_reply['body'] or '')[:500]}。" if latest_reply else ""
            order_line = f"已发给客户的报价单：{order_txt}。" if order_txt else ""
            prompt = (
                f"你是 {company} 的外贸业务员 {contact}。给客户 {lead.get('company') or ''}（联系人 {who}，市场：{fu_market['country_zh']}）"
                f"写第 {num} 封{fu_lzh}跟进邮件（约 60-90 英文词等量信息）。"
                f"{facts}{prev}{rep_txt}{order_line}"
                "要求：简短、换一个新的角度或提供一个具体信息，结尾只问一个容易回答的问题；不要催单、不要重复上一封的卖点；"
                "铁律：不得编造任何价格、MOQ、折扣、交期或证书编号，只能引用上方已给出的真实信息；"
                f"落款：\n{signature}。只输出{fu_lzh}邮件正文，不要主题、不要解释、不要中英对照。" + fu_brief
            )
            body = (llm.generate(prompt, system=f"你是 {company} 的资深外贸业务员，用{fu_lzh}写自然、克制、符合当地商务礼仪的跟进邮件。") or "").strip()
            if body:
                ai_quota.record("followup")
                used_ai = True
        except Exception as e:
            log.warning(f"跟进信 AI 生成失败，降级本地模板：{services.llm_error_hint(e)}")
            body = ""
    if not body:
        if order:
            body = (f"Hi {who},\n\nJust following up on Proforma Invoice {order['order_no']} for {order['product']} "
                    f"({order['qty']} pcs, {order['currency']} {order['amount']}). Have you had a chance to review it? "
                    "I would be glad to clarify any item or adjust specifications for your market.\n\n"
                    f"Would you like us to hold these terms for your next order?\n\n{signature}")
        else:
            body = (f"Hi {who},\n\nJust following up on my earlier note about {flagship} for {lead.get('company') or 'your team'}. "
                    "I wanted to make sure it reached the right person — is this something your range is exploring at the moment?\n\n"
                    f"If useful, I can share a short spec overview for the formats you sell most.\n\n{signature}")
    # 报价跟进必须点到真实 PI 编号与金额（模型偶尔写得太泛，这里兜底补一句真实报价信息，不编造任何数据）
    if order and order["order_no"] not in body:
        intro = (f"Just following up on Proforma Invoice {order['order_no']} for {order['product']} "
                 f"({order['qty']} pcs, {order['currency']} {order['amount']}).")
        lines = body.split("\n")
        if lines and re.match(r"^\s*(hi|hello|dear|hey)\b", lines[0], re.I):
            body = "\n".join([lines[0], "", intro] + lines[1:])
        else:
            body = intro + "\n\n" + body
    versions = [{"tag": f"跟进信 · 第 {num} 封", "body": body[:4000]}]
    cur = conn.execute(
        "INSERT INTO emails(lead_id,campaign_id,subject,versions,approved,sent,created_at) VALUES(?,?,?,?,0,0,?)",
        (lid, None, subject[:200], json.dumps(versions, ensure_ascii=False), db.now()))
    eid = cur.lastrowid
    try:
        conn.execute("INSERT INTO lead_activities(lead_id,type,content,created_at) VALUES(?,?,?,?)",
                     (lid, "followup", f"AI 生成第 {num} 封跟进信草稿（待审核发送）", db.now()))
    except Exception:
        pass
    return {"ok": True, "email_id": eid, "lead_id": lid, "subject": subject, "tag": versions[0]["tag"],
            "body": body, "used_ai": used_ai, "followup_no": num, "language": (fu_lang if used_ai else "en")}


class FollowupIn(BaseModel):
    order_id: Optional[int] = None


@router.post("/api/leads/{lid}/followup")
def lead_followup(lid: int, payload: Optional[FollowupIn] = None):
    """为指定客户生成一封跟进信草稿（AI 起草，落到 emails 待审核；不会自动发出）。"""
    conn = db.connect()
    lead = conn.execute("SELECT * FROM leads WHERE id=?", (lid,)).fetchone()
    if not lead:
        conn.close()
        raise HTTPException(404, "线索不存在")
    order = None
    if payload and payload.order_id:
        order = conn.execute("SELECT * FROM orders WHERE id=? AND lead_id=?", (payload.order_id, lid)).fetchone()
    if order is None:
        order = conn.execute(
            "SELECT * FROM orders WHERE lead_id=? AND status IN ('draft','quoted','negotiating') ORDER BY id DESC LIMIT 1",
            (lid,)).fetchone()
    try:
        r = _create_followup_email(conn, lead, order)
        conn.commit()
    except HTTPException:
        conn.close()
        raise
    except Exception as e:
        conn.close()
        raise HTTPException(500, f"生成跟进信失败：{e}")
    conn.close()
    return r


# ---------- 回复直发 ----------
def _send_quota_blocked(tenant_id):
    """按租户「每日发信上限」（0=不限）拦截超额发送（人工发送 / AI 自动回复同一口径）。"""
    tid = int(tenant_id or 0)
    if tid <= 0:
        return
    m = db.master_connect()
    row = m.execute("SELECT daily_send_limit FROM tenants WHERE id=?", (tid,)).fetchone()
    m.close()
    limit = int(row["daily_send_limit"] or 0) if row else 0
    if limit <= 0:
        return
    conn = db.connect()
    today = datetime.now().date().isoformat()
    used = conn.execute("SELECT COUNT(*) c FROM sent_emails WHERE created_at LIKE ?", (today + "%",)).fetchone()["c"]
    conn.close()
    if used >= limit:
        raise HTTPException(429, f"该企业今日发信已达上限（{limit} 封/天），请联系平台管理员调整配额或明天再试")


def _check_send_quota(request: Request):
    u = getattr(request.state, "user", None) or {}
    _send_quota_blocked(u.get("tenant_id"))


class ReplySendIn(BaseModel):
    body: str = ""
    subject: str = ""


def _log_lead(conn, lead_id, kind, content):
    """写一条客户时间线 + 企业活动日志（失败不影响主流程）。"""
    ts = db.now()
    if lead_id:
        try:
            conn.execute("INSERT INTO lead_activities(lead_id,type,content,created_at) VALUES(?,?,?,?)",
                         (lead_id, kind, str(content)[:300], ts))
        except Exception:
            pass
    try:
        conn.execute("INSERT INTO activities(type,detail,created_at) VALUES(?,?,?)",
                     (kind, str(content)[:300], ts))
    except Exception:
        pass


def _deliver_reply(rid: int, body: str = "", subject: str = "", auto: bool = False):
    """把回复投递出去（人工点击发送 / AI 自动接待共用），归档到已发信、标记已处理、推进阶段。
    auto=True：AI 自动发出，不改变人工接管状态；auto=False：人工发出，视为人已接管该客户会话。"""
    conn = db.connect()
    r = conn.execute("SELECT * FROM replies WHERE id=?", (rid,)).fetchone()
    if not r:
        conn.close()
        raise HTTPException(404, "回复不存在")
    to = (r["from_email"] or "").strip()
    if not services.valid_email(to):
        conn.close()
        raise HTTPException(400, "该回复没有有效的发件邮箱，无法直接回复")
    body = str(body or r["draft"] or "").strip()
    if not body:
        conn.close()
        raise HTTPException(400, "还没有回复内容：请先点「AI 起草回复」或填写回复正文")
    subj = str(subject or "").strip()
    if not subj:
        base = (r["subject"] or "").strip()
        subj = base if re.match(r"^\s*(re|回复)\s*[:：]", base, re.I) else ("Re: " + (base or "Your inquiry"))
    try:
        result = services.get_email().send(to, subj, body)
    except HTTPException:
        conn.close()
        raise
    except Exception as e:
        conn.close()
        raise HTTPException(502, f"发信失败：{e}")
    sid = None
    if result.get("ok"):
        lid = r["lead_id"]
        if not lid:
            lid = db.resolve_lead_id(conn, email=to, domain=to)
        cur = conn.execute(
            "INSERT INTO sent_emails(to_addr,subject,body_text,provider,created_at,lead_id) VALUES(?,?,?,?,?,?)",
            (to, subj, body, str(result.get("provider", "smtp")), db.now(), lid))
        sid = cur.lastrowid
        if auto:
            conn.execute("UPDATE replies SET handled=1, auto_status='auto_sent', handoff_reason='', auto_at=? WHERE id=?",
                         (db.now(), rid))
        else:
            conn.execute("UPDATE replies SET handled=1, auto_status='human_sent' WHERE id=?", (rid,))
            if lid:
                conn.execute("UPDATE leads SET ai_mode='human', updated_at=? WHERE id=? AND COALESCE(ai_mode,'ai')<>'human'",
                             (db.now(), lid))
        _log_lead(conn, lid, "auto_reply" if auto else "reply_sent",
                  (f"AI 自动回复客户 {to}：{subj[:60]}" if auto else f"人工回复客户 {to}（已接管会话）：{subj[:60]}"))
        if lid:
            intent = (r["intent"] or "").strip().lower()
            db.touch_lead(conn, lid, "qualified" if intent in ("hot", "warm") else "replied")
        conn.commit()
    conn.close()
    return {**result, "sent_id": sid, "handled": 1, "subject": subj}


@router.post("/api/replies/{rid}/send-reply")
def send_reply(rid: int, request: Request, payload: Optional[ReplySendIn] = None):
    """人工把回复草稿（或修改后的正文）发送给客户；人工发出即视为接管该客户，AI 自动回复随之中止。"""
    _check_send_quota(request)
    return _deliver_reply(rid, (payload.body if payload else "") or "", (payload.subject if payload else "") or "", auto=False)


# ---------- AI 自动接待 + 人工接管 ----------
_AUTO_OOO_RE = re.compile(
    r"(out of (the )?office|automatic reply|auto[- ]?reply|on (annual )?leave|on vacation|away from (the )?office|"
    r"maternity leave|will be back|undeliverable|delivery status notification|mail delivery (failed|subsystem)|"
    r"自动回复|自动答复|休假|不在办公室|外出|退信|系统退信)", re.I)
_AUTO_HUMAN_RE = re.compile(
    r"(\bhuman\b|real person|speak (to|with) (someone|a person|your manager|the manager)|talk to (someone|a person|your manager)|"
    r"your (sales )?manager|call me|phone me|give me a call|whatsapp call|video call|zoom|teams meeting|schedule a (call|meeting)|"
    r"人工|真人|负责人|找你们经理|打电话|电话联系|视频会议|面谈)", re.I)
_AUTO_RISK_RE = re.compile(
    r"(complain|complaint|refund|chargeback|lawyer|attorney|legal action|sue\b|court|"
    r"quality (issue|problem)|defective|damaged|broken|faulty|poor quality|not as described|"
    r"cancel (the |my )?order|dispute|fraud|scam|police|"
    r"投诉|退款|质量问题|瑕疵|破损|律师|起诉|取消订单|纠纷|诈骗)", re.I)
_AUTO_TERMS_RE = re.compile(
    r"(discount|best price|target price|last price|lowest price|lower (the )?price|cheaper|too expensive|too high|"
    r"competitor'?s? (price|offer|quote)|price match|payment term|credit term|\bl/c\b|letter of credit|"
    r"proforma|\bpi\b|contract|agreement|deposit|sample fee|samples? (are|is) free|free sample|shipping cost|freight cost|"
    r"commission|exclusive|sole agent|distributor agreement|"
    r"折扣|底价|最低价|太贵|便宜|付款方式|账期|信用证|合同|定金|样品费|包邮|运费|佣金|独家|代理协议)", re.I)


def _handoff_reason(subject, body):
    """规则判定这条回复是否必须转人工（不自动回复）。返回中文原因，空串表示可交给 AI 自动接待。"""
    text = f"{subject or ''} {body or ''}"
    if _AUTO_HUMAN_RE.search(text):
        return "客户明确要求人工 / 电话沟通"
    if _AUTO_RISK_RE.search(text):
        return "涉及投诉、质量或法律风险，必须人工处理"
    if _AUTO_TERMS_RE.search(text):
        return "涉及议价、付款条款或合同，需人工决策"
    return ""


def _is_ooo(subject, body):
    """系统自动回复 / 退信识别：不当作客户回复，不自动回应。"""
    text = f"{subject or ''} {body or ''}"
    if len((body or "").strip()) > 1500:
        return False
    return bool(_AUTO_OOO_RE.search(text))


def _auto_draft_risky(draft, inbound=""):
    """AI 草稿安全闸：草稿里出现客户原文没有的具体金额 / 数量 / 折扣 / 交期等数字时禁止自动发出，转人工核对。"""
    t = str(draft or "")
    def _nums(x):
        return {n.replace(",", "").strip(".") for n in re.findall(r"\d[\d,.]*", x) if n.strip(".,")}
    inbound_nums = _nums(inbound or "")
    risky = set()
    for pat in (r"[$€£¥]\s*\d[\d,.]*",
                r"\b(?:usd|eur|rmb|cny|gbp|jpy|krw)\s*\d[\d,.]*",
                r"\b\d[\d,.]*\s*(?:%|percent|pcs|pieces|units|sets|cartons|days?|weeks?|usd|dollars|eur|stück|stk|tage|wochen|pièces|jours|semaines|piezas|días|unidades|peças|dias|pezzi|giorni|sztuk|dni|円|個|日|週間|원|개|일|ريال|دولار|руб|дней|шт|đồng|ngày|บาท|ชิ้น|hari|rupiah)\b",
                r"\b(?:moq|discount|deposit|sample fee|shipping cost|freight|unit price|rabatt|remise|descuento|desconto|sconto|sconto|korting|rabat|indirim|giảm giá|diskon|скидк|ราคา|خصم|割引|할인|折扣)\b[^.\n]{0,24}\d[\d,.]*"):
        for m in re.finditer(pat, t, re.I):
            risky |= _nums(m.group(0))
    new = sorted(n for n in risky if n and n not in inbound_nums)
    if new:
        return "AI 草稿出现客户原文没有的具体数字（" + "、".join(new[:3]) + "），需人工核对"
    return ""


def _autopilot_cfg(conn):
    row = conn.execute("SELECT enabled FROM autopilot_config WHERE id=1").fetchone()
    return bool(row and row["enabled"])


def _autopilot_set(conn, enabled):
    conn.execute("INSERT OR REPLACE INTO autopilot_config(id, enabled, updated_at) VALUES(1, ?, ?)",
                 (1 if enabled else 0, db.now()))


class AutopilotIn(BaseModel):
    enabled: bool = False


class AiModeIn(BaseModel):
    mode: str = "human"


@router.get("/api/deal/autopilot")
def get_autopilot():
    """AI 自动接待开关与统计。默认关闭；开启后新回复由 AI 判断，安全回复自动发出，其余转人工。"""
    conn = db.connect()
    enabled = _autopilot_cfg(conn)
    auto_sent = conn.execute("SELECT COUNT(*) c FROM replies WHERE auto_status='auto_sent'").fetchone()["c"]
    needs_human = conn.execute(
        "SELECT COUNT(*) c FROM replies WHERE auto_status='needs_human' AND COALESCE(handled,0)=0").fetchone()["c"]
    conn.close()
    return {"enabled": enabled, "auto_sent": auto_sent, "needs_human": needs_human}


@router.put("/api/deal/autopilot")
def set_autopilot(payload: AutopilotIn):
    conn = db.connect()
    _autopilot_set(conn, bool(payload.enabled))
    _log_lead(conn, None, "autopilot", "开启 AI 自动接待（安全回复自动发出，其余转人工）" if payload.enabled
              else "暂停 AI 自动接待（新回复只判断意向、起草草稿，不自动发出）")
    conn.commit()
    conn.close()
    return {"ok": True, "enabled": bool(payload.enabled)}


def _resolve_reply_lead(conn, r):
    lid = r["lead_id"]
    if not lid:
        em = (r["from_email"] or "").strip().lower()
        lid = db.resolve_lead_id(conn, email=em, domain=em)
        if lid:
            conn.execute("UPDATE replies SET lead_id=? WHERE id=?", (lid, r["id"]))
            conn.commit()
    return lid


def _set_ai_mode(lead_id, mode, operator="人工"):
    mode = "human" if mode == "human" else "ai"
    conn = db.connect()
    lead = conn.execute("SELECT id, company FROM leads WHERE id=?", (lead_id,)).fetchone()
    if not lead:
        conn.close()
        raise HTTPException(404, "线索不存在")
    conn.execute("UPDATE leads SET ai_mode=?, updated_at=? WHERE id=?", (mode, db.now(), lead_id))
    label = "人工接管（AI 暂停自动回复）" if mode == "human" else "交还 AI（恢复自动接待）"
    _log_lead(conn, lead_id, "takeover" if mode == "human" else "release_ai",
              f"{operator}：{lead['company'] or '客户'} {label}")
    conn.commit()
    conn.close()
    return {"ok": True, "lead_id": lead_id, "ai_mode": mode}


@router.post("/api/leads/{lid}/ai-mode")
def set_lead_ai_mode(lid: int, payload: AiModeIn):
    """人工接管 / 交还 AI：按客户维度切换，随时可恢复。"""
    return _set_ai_mode(lid, payload.mode)


@router.post("/api/replies/{rid}/takeover")
def takeover_reply(rid: int):
    """人工接管这条回复所属客户：AI 立即停止自动回复，后续由人处理。"""
    conn = db.connect()
    r = conn.execute("SELECT id, lead_id, from_email FROM replies WHERE id=?", (rid,)).fetchone()
    if not r:
        conn.close()
        raise HTTPException(404, "回复不存在")
    lid = _resolve_reply_lead(conn, r)
    conn.close()
    if not lid:
        raise HTTPException(400, "这条回复还没有归属到线索：请先在「线索库」按邮箱匹配/补充客户后再接管")
    return _set_ai_mode(lid, "human")


@router.post("/api/replies/{rid}/release-ai")
def release_reply_to_ai(rid: int):
    """交还 AI：该客户后续来信恢复由 AI 自动接待（安全回复自动发，风险场景仍会转人工）。"""
    conn = db.connect()
    r = conn.execute("SELECT id, lead_id, from_email FROM replies WHERE id=?", (rid,)).fetchone()
    if not r:
        conn.close()
        raise HTTPException(404, "回复不存在")
    lid = _resolve_reply_lead(conn, r)
    conn.close()
    if not lid:
        raise HTTPException(400, "这条回复还没有归属到线索，无法交还 AI")
    return _set_ai_mode(lid, "ai")


def _mark_reply(conn, rid, status, reason="", summary=None, handled=None, auto_at=False):
    sets, args = ["auto_status=?", "handoff_reason=?"], [status, str(reason or "")[:200]]
    if summary is not None:
        sets.append("summary=?"); args.append(str(summary)[:240])
    if handled is not None:
        sets.append("handled=?"); args.append(1 if handled else 0)
    if auto_at:
        sets.append("auto_at=?"); args.append(db.now())
    args.append(rid)
    conn.execute(f"UPDATE replies SET {', '.join(sets)} WHERE id=?", args)
    conn.commit()


def autopilot_process(limit: int = 5):
    """AI 自动接待：对开启开关的企业，处理尚未处理且未被人工接管的新回复。
    只自动发「安全回复」（确认收到 / 询问规格 / 告知稍后报价，且草稿无新增具体数字）；
    明确要求人工、投诉质量法律、议价付款合同、AI 不可用或额度用完、AI 回复后客户再次来信、未归属线索 —— 一律转人工，不自动发。
    自动发送同样计入已发信、受每日发信配额约束，客户回复页可见。"""
    summary = {"enabled": False, "auto_sent": 0, "needs_human": 0, "closed": 0, "skipped": 0, "items": []}
    conn = db.connect()
    enabled = _autopilot_cfg(conn)
    if not enabled:
        conn.close()
        return summary
    summary["enabled"] = True
    rows = conn.execute(
        "SELECT id FROM replies WHERE COALESCE(handled,0)=0 AND COALESCE(auto_status,'')='' "
        "ORDER BY COALESCE(received_at, created_at) ASC, id ASC LIMIT ?", (max(1, int(limit or 5)),)).fetchall()
    conn.close()
    if not rows:
        return summary
    llm_ready = not isinstance(services.get_llm(), services.MockLLM)
    for row in rows:
        rid = row["id"]
        conn = db.connect()
        r = conn.execute("SELECT * FROM replies WHERE id=?", (rid,)).fetchone()
        if not r or r["handled"] or (r["auto_status"] or ""):
            conn.close(); continue
        subject, body = r["subject"] or "", r["body"] or ""
        who = (r["from_name"] or r["from_email"] or "客户").strip()
        # 1) 系统自动回复 / 退信：忽略，不打扰人、不自动回复
        if _is_ooo(subject, body):
            _mark_reply(conn, rid, "skipped", "", summary="系统自动回复 / 退信，无需跟进", handled=1)
            conn.close(); summary["skipped"] += 1
            summary["items"].append({"reply_id": rid, "action": "skipped", "who": who}); continue
        # 2) 归属线索
        lid = _resolve_reply_lead(conn, r)
        if not lid:
            _mark_reply(conn, rid, "needs_human", "未匹配到线索，需人工归属")
            conn.close(); summary["needs_human"] += 1
            summary["items"].append({"reply_id": rid, "action": "needs_human", "who": who, "reason": "未匹配到线索"}); continue
        lead = conn.execute("SELECT id, company, stage, ai_mode FROM leads WHERE id=?", (lid,)).fetchone()
        # 3) 人工接管中：AI 不自动发送，也不占自动处理状态，留给人工
        if (lead["ai_mode"] or "ai") == "human":
            conn.close(); continue
        # 4) 已成交 / 已流失客户：转人工
        if (lead["stage"] or "") in ("won", "lost"):
            _mark_reply(conn, rid, "needs_human", "客户已成交 / 已流失，转人工处理")
            conn.close(); summary["needs_human"] += 1
            summary["items"].append({"reply_id": rid, "action": "needs_human", "who": who, "reason": "客户已成交/流失"}); continue
        # 5) AI 未配置：不自动回复，转人工
        if not llm_ready:
            _mark_reply(conn, rid, "needs_human", "AI 未配置或暂不可用，转人工处理")
            conn.close(); summary["needs_human"] += 1
            summary["items"].append({"reply_id": rid, "action": "needs_human", "who": who, "reason": "AI 未配置"}); continue
        # 6) 规则前置：明显需要人决策的场景
        reason = _handoff_reason(subject, body)
        # 7) 上一封已是 AI 自动回复、客户又来信：转人工，避免机器人式来回
        prev = conn.execute(
            "SELECT auto_status FROM replies WHERE lead_id=? AND id<>? "
            "ORDER BY COALESCE(received_at, created_at) DESC, id DESC LIMIT 1", (lid, rid)).fetchone()
        if not reason and prev and prev["auto_status"] == "auto_sent":
            reason = "客户在 AI 自动回复后再次来信，转人工跟进"
        conn.close()
        # 8) 意向判断（AI 优先，本地规则兜底）
        try:
            analyze_reply(rid)
        except Exception as e:
            log.warning(f"自动接待：意向判断失败 reply={rid}: {e}")
        conn = db.connect()
        r2 = conn.execute("SELECT intent, summary, draft FROM replies WHERE id=?", (rid,)).fetchone()
        intent = ((r2["intent"] if r2 else "") or "").strip().lower()
        ai_judged = not str((r2["summary"] if r2 else "") or "").startswith("本地规则判断")
        conn.close()
        if not ai_judged:
            reason = reason or "AI 额度已用完或暂不可用，转人工处理"
        # 9) 低意向：AI 自动归档，不回复也不打扰人
        if not reason and intent == "cold":
            conn = db.connect()
            _mark_reply(conn, rid, "auto_closed", "", summary="AI 自动归档：低意向 / 无需跟进", handled=1, auto_at=True)
            _log_lead(conn, lid, "auto_close", f"AI 自动归档低意向回复：{who}")
            conn.commit(); conn.close()
            summary["closed"] += 1
            summary["items"].append({"reply_id": rid, "action": "auto_closed", "who": who}); continue
        # 10) 转人工：保留/补齐 AI 草稿方便一键发出，但绝不自动发
        if reason:
            if intent in ("hot", "warm"):
                try:
                    draft_reply(rid)
                except Exception as e:
                    log.warning(f"自动接待：转人工前起草失败 reply={rid}: {e}")
            conn = db.connect()
            _mark_reply(conn, rid, "needs_human", reason)
            conn.close()
            summary["needs_human"] += 1
            summary["items"].append({"reply_id": rid, "action": "needs_human", "who": who, "reason": reason}); continue
        # 11) 安全回复：起草 → 数字安全闸 → 自动发送（计入已发信与发信配额）
        try:
            if intent in ("hot", "warm"):
                draft_reply(rid)
            conn = db.connect()
            draft = (conn.execute("SELECT draft FROM replies WHERE id=?", (rid,)).fetchone()["draft"] or "").strip()
            conn.close()
            risk = _auto_draft_risky(draft, body)
            if risk:
                conn = db.connect()
                _mark_reply(conn, rid, "needs_human", risk)
                conn.close(); summary["needs_human"] += 1
                summary["items"].append({"reply_id": rid, "action": "needs_human", "who": who, "reason": risk}); continue
            _send_quota_blocked(db.current_tenant_id())
            res = _deliver_reply(rid, auto=True)
            summary["auto_sent"] += 1
            summary["items"].append({"reply_id": rid, "action": "auto_sent", "who": who, "intent": intent,
                                     "provider": res.get("provider", "")})
        except Exception as e:
            msg = getattr(e, "detail", None) or str(e)
            conn = db.connect()
            _mark_reply(conn, rid, "needs_human", f"AI 自动回复未发出：{str(msg)[:80]}")
            conn.close(); summary["needs_human"] += 1
            summary["items"].append({"reply_id": rid, "action": "needs_human", "who": who, "reason": str(msg)[:80]})
    return summary


_autopilot_thread_lock = threading.Lock()
_autopilot_thread_started = False


def run_autopilot_cycle():
    """后台巡检：对开启「AI 自动接待」的企业同步收件箱并自动处理新回复；未开启的企业直接跳过。"""
    m = db.master_connect()
    rows = m.execute("SELECT id FROM tenants WHERE status='active'").fetchall()
    m.close()
    out = []
    for r in rows:
        tid = r["id"]
        token = db.set_current_tenant(tid)
        try:
            conn = db.connect()
            on = _autopilot_cfg(conn)
            conn.close()
            if not on:
                continue
            res = inbox_sync(limit=25)
            out.append({"tenant_id": tid, "auto": res.get("auto")})
        except Exception as e:
            log.warning(f"AI 自动接待巡检失败 tenant={tid}: {getattr(e, 'detail', e)}")
        finally:
            db.reset_current_tenant(token)
    return out


def start_autopilot_thread(interval_seconds: int = 180, first_delay: int = 30):
    """后台守护线程（默认关闭自动接待的企业不做任何事；可用 AL_DISABLE_AUTOPILOT_THREAD=1 或 AL_DISABLE_REMINDER_THREAD=1 关闭）。"""
    if any((os.getenv(k) or "").strip().lower() in ("1", "true", "yes")
           for k in ("AL_DISABLE_AUTOPILOT_THREAD", "AL_DISABLE_REMINDER_THREAD")):
        return False
    global _autopilot_thread_started
    with _autopilot_thread_lock:
        if _autopilot_thread_started:
            return False
        _autopilot_thread_started = True

    def _loop():
        time.sleep(max(1, first_delay))
        while True:
            try:
                run_autopilot_cycle()
            except Exception as e:
                log.warning(f"AI 自动接待后台任务异常：{e}")
            time.sleep(max(30, interval_seconds))

    threading.Thread(target=_loop, daemon=True, name="al-ai-autopilot").start()
    return True


# ---------- AI 报价单草稿（只引用产品库真实价格，不编造） ----------
_QTY_RE = re.compile(r"(\d[\d,\.]*)\s*(k\s*)?(pcs|pc|pieces|units|sets|pairs|cartons|ctns|件|套|个|只)", re.I)


def _parse_qty_from_text(text):
    m = _QTY_RE.search(str(text or ""))
    if not m:
        return 0
    try:
        n = float(m.group(1).replace(",", ""))
        if m.group(2):
            n *= 1000
        return int(n) if float(n).is_integer() else n
    except Exception:
        return 0


def _new_order_no(conn):
    today = datetime.now().strftime("%Y%m%d")
    cnt = conn.execute("SELECT COUNT(*) c FROM orders WHERE order_no LIKE ?", (f"PI-{today}-%",)).fetchone()["c"]
    return f"PI-{today}-{cnt + 1:03d}"


@router.post("/api/leads/{lid}/quote-draft")
def quote_draft(lid: int):
    """根据线索 + 最新客户回复 + 产品库价格参数生成报价单草稿（PI 草稿，待人工确认单价后发送）。"""
    conn = db.connect()
    lead = conn.execute("SELECT * FROM leads WHERE id=?", (lid,)).fetchone()
    if not lead:
        conn.close()
        raise HTTPException(404, "线索不存在")
    ex = conn.execute(
        "SELECT * FROM orders WHERE lead_id=? AND status IN ('draft','quoted','negotiating') ORDER BY id DESC LIMIT 1",
        (lid,)).fetchone()
    if ex:
        conn.close()
        return {"ok": True, "existing": True, "order": dict(ex), "missing": []}
    products = db.rows_to_dicts(conn.execute("SELECT * FROM products ORDER BY id").fetchall())
    rep = conn.execute(
        "SELECT * FROM replies WHERE lead_id=? ORDER BY received_at DESC, id DESC LIMIT 1", (lid,)).fetchone()
    ctx = " ".join([str(lead["match_products"] or ""), str(rep["body"] if rep else ""), str(lead["company"] or "")])
    low = ctx.lower()
    rep_low = str(rep["body"] if rep else "").lower()
    match_low = str(lead["match_products"] or "").lower()
    # 选品优先级：客户回复原文里提到的产品 > 线索匹配产品字段 > 词元重叠 > 产品库第一个
    prod = next((p for p in products if p.get("name") and p["name"].lower() in rep_low), None)
    if not prod:
        prod = next((p for p in products if p.get("name") and p["name"].lower() in match_low), None)
    if not prod:
        best, best_score = None, 0
        for p in products:
            toks = [t for t in re.split(r"[^a-zA-Z]+", (p.get("name") or "").lower()) if len(t) > 2]
            sc = sum(1 for t in toks if t in low)
            if sc > best_score:
                best, best_score = p, sc
        prod = best or (products[0] if products else None)
    qty = _parse_qty_from_text(rep["body"] if rep else "")
    moq = int(prod.get("moq") or 0) if prod else 0
    if not qty and moq:
        qty = moq
    price = float(prod.get("price") or 0) if prod else 0.0
    currency = (prod.get("currency") or "USD") if prod else "USD"
    lead_time = (prod.get("lead_time") or "") if prod else ""
    notes_bits = ["由「AI 成单」按客户回复与产品库预填"]
    if not qty:
        notes_bits.append("数量待确认")
    if not price:
        notes_bits.append("单价待补充（产品库未填价格，AI 不会编造价格）")
    if prod and price:
        notes_bits.append("单价取自产品库")
    order_no = _new_order_no(conn)
    amount = round((qty or 0) * (price or 0), 2)
    now = db.now()
    cur = conn.execute(
        "INSERT INTO orders(order_no,company,contact,email,country,product,qty,unit_price,currency,amount,"
        "incoterm,payment_term,lead_time,status,notes,created_at,updated_at,lead_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (order_no, lead["company"] or "", lead["contact_name"] or "", lead["email"] or "", lead["country"] or "",
         (prod.get("name") if prod else ""), qty, price, currency, amount, "FOB",
         "T/T 30% deposit, 70% before shipment", lead_time or "25-30 working days", "draft",
         "；".join(notes_bits), now, now, lid))
    oid = cur.lastrowid
    db.touch_lead(conn, lid, "quoting")
    conn.commit()
    row = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
    conn.close()
    missing = []
    if not prod:
        missing.append("product")
    if not qty:
        missing.append("qty")
    if not price:
        missing.append("unit_price")
    return {"ok": True, "existing": False, "order": dict(row), "missing": missing}


# ---------- 成交驾驶舱：每个商机只给一个「当前最佳下一步」 ----------
@router.get("/api/deal/board")
def deal_board():
    conn = db.connect()
    leads = db.rows_to_dicts(conn.execute(
        "SELECT id,company,contact_name,email,email_source,country,website,stage,status,match_products,"
        "updated_at,created_at,COALESCE(ai_mode,'ai') AS ai_mode FROM leads").fetchall())
    reply_rows = db.rows_to_dicts(conn.execute(
        "SELECT id,from_email,from_name,subject,body,intent,summary,draft,handled,received_at,lead_id,"
        "COALESCE(auto_status,'') AS auto_status,COALESCE(handoff_reason,'') AS handoff_reason "
        "FROM replies ORDER BY COALESCE(received_at, created_at) ASC, id ASC").fetchall())
    email_rows = db.rows_to_dicts(conn.execute(
        "SELECT id,lead_id,subject,versions,sent,approved,created_at FROM emails ORDER BY id ASC").fetchall())
    order_rows = db.rows_to_dicts(conn.execute("SELECT * FROM orders ORDER BY id ASC").fetchall())
    sent_rows = db.rows_to_dicts(conn.execute(
        "SELECT lead_id,to_addr,created_at FROM sent_emails ORDER BY id ASC").fetchall())
    autopilot_on = _autopilot_cfg(conn)
    conn.close()

    email_by_addr = {(l["email"] or "").strip().lower(): l["id"] for l in leads if (l.get("email") or "").strip()}
    replies_by_lead, orphan_replies = {}, 0
    for r in reply_rows:
        lid = r.get("lead_id") or email_by_addr.get((r.get("from_email") or "").strip().lower())
        if lid:
            replies_by_lead.setdefault(lid, []).append(r)
        else:
            orphan_replies += 1
    emails_by_lead, orders_by_lead, sent_by_lead = {}, {}, {}
    for e in email_rows:
        emails_by_lead.setdefault(e.get("lead_id"), []).append(e)
    for o in order_rows:
        if o.get("lead_id"):
            orders_by_lead.setdefault(o["lead_id"], []).append(o)
    for s in sent_rows:
        lid = s.get("lead_id") or email_by_addr.get((s.get("to_addr") or "").strip().lower())
        if lid:
            sent_by_lead.setdefault(lid, []).append(s)

    def _valid_email(l):
        em = (l.get("email") or "").strip()
        return bool(em and services.valid_email(em) and not services.is_predicted_email_source(l.get("email_source") or ""))

    items = []
    for l in leads:
        st = (l.get("stage") or "new").lower()
        if st in ("won", "lost"):
            continue
        lid = l["id"]
        reps = replies_by_lead.get(lid, [])
        last_rep = reps[-1] if reps else None
        unhandled_rep = None
        for r in reversed(reps):
            if not r.get("handled"):
                unhandled_rep = r
                break
        els = emails_by_lead.get(lid, [])
        sents = sent_by_lead.get(lid, [])
        pending_mail = next((e for e in els if not e.get("sent")), None)
        follow_n = sum(1 for e in els if _is_followup_row(e))
        last_sent_at = ""
        for x in sents:
            last_sent_at = max(last_sent_at, str(x.get("created_at") or ""))
        for e in els:
            if e.get("sent"):
                last_sent_at = max(last_sent_at, str(e.get("created_at") or ""))
        days_sent = _days_since(last_sent_at) if last_sent_at else None
        ords = orders_by_lead.get(lid, [])
        open_ord = next((o for o in reversed(ords) if (o.get("status") or "") in ("draft", "quoted", "negotiating")), None)
        any_ord = ords[-1] if ords else None
        base = {"lead_id": lid, "company": l.get("company") or "", "contact_name": l.get("contact_name") or "",
                "email": l.get("email") or "", "country": l.get("country") or "", "stage": st,
                "stage_label": db._STAGE_LABEL_ZH.get(st, st), "ai_mode": (l.get("ai_mode") or "ai")}

        def push(kind, title=None, reason="", **extra):
            t_label, a_label, prio = _KIND_META[kind]
            it = dict(base)
            it.update({"kind": kind, "title": title or t_label, "action_label": a_label,
                       "priority": prio, "reason": reason})
            it.update(extra)
            items.append(it)

        if unhandled_rep is not None:
            r = unhandled_rep
            intent = (r.get("intent") or "").strip().lower()
            rinfo = {"reply_id": r["id"], "reply_intent": intent,
                     "reply_summary": (r.get("summary") or "").strip()[:160],
                     "reply_from": (r.get("from_name") or r.get("from_email") or "").strip(),
                     "draft_ready": bool((r.get("draft") or "").strip()),
                     "reply_days": _days_since(r.get("received_at")) or 0,
                     "auto_status": (r.get("auto_status") or "").strip(),
                     "handoff_reason": (r.get("handoff_reason") or "").strip()[:160]}
            if rinfo["auto_status"] == "needs_human":
                push("takeover", title="需人工接管客户回复",
                     reason=(rinfo["handoff_reason"] or "AI 已起草回复，等待人工确认"), **rinfo)
            elif not intent:
                push("analyze_reply", reason=f"收到 {rinfo['reply_from'] or '客户'} 的回复，尚未判断意向", **rinfo)
            elif intent in ("hot", "warm"):
                if not rinfo["draft_ready"]:
                    push("draft_reply", title=("高意向客户待回复" if intent == "hot" else "中意向客户待回复"),
                         reason=(r.get("summary") or "客户有回复，尚未起草回复")[:120], **rinfo)
                else:
                    push("send_reply", reason=(r.get("summary") or "AI 回复草稿已就绪，核对后即可发出")[:120], **rinfo)
            else:
                push("close_cold", reason=(r.get("summary") or "低意向回复，标记已处理即可")[:120], **rinfo)
        elif open_ord is not None:
            o = open_ord
            ost = (o.get("status") or "draft").strip().lower()
            odays = _days_since(o.get("updated_at") or o.get("created_at")) or 0
            oinfo = {"order_id": o["id"], "order_no": o.get("order_no") or "", "order_status": ost,
                     "order_amount": o.get("amount") or 0, "order_currency": o.get("currency") or "USD",
                     "order_product": o.get("product") or "", "order_days": odays}
            if ost == "draft":
                push("send_quote", reason=f"报价单 {o.get('order_no') or ''} 待发送给客户（{o.get('product') or '产品待确认'}）", **oinfo)
            elif odays >= _QUOTE_GAP_DAYS and not pending_mail and follow_n < _MAX_FOLLOWUPS:
                push("quote_followup", title=f"报价已发 {odays} 天，待跟进",
                     reason=f"{o.get('order_no') or ''}（{o.get('currency') or 'USD'} {o.get('amount') or 0}）发出 {odays} 天，建议发跟进信推动确认",
                     **oinfo)
        elif pending_mail is not None:
            tagtxt = "跟进信" if _is_followup_row(pending_mail) else "开发信"
            push("pending_email", title=f"{tagtxt}待审核发送",
                 reason=f"主题：{(pending_mail.get('subject') or '')[:60]}（到「开发信」审核后发送）",
                 email_id=pending_mail["id"], email_approved=bool(pending_mail.get("approved")))
        elif last_rep is not None:
            intent = (last_rep.get("intent") or "").strip().lower()
            if intent in ("hot", "warm") and any_ord is None:
                push("quote", reason=((last_rep.get("summary") or "客户表达了采购意向，尚未报价")[:120]),
                     reply_id=last_rep["id"], reply_intent=intent)
        elif last_sent_at and days_sent is not None and days_sent >= _FOLLOWUP_GAP_DAYS and follow_n < _MAX_FOLLOWUPS:
            push("followup", title=f"已发信 {days_sent} 天未回复，建议跟进",
                 reason="发一封简短跟进信换角度提问（AI 生成草稿后先进入「开发信」待你审核）", days=days_sent)
        elif _valid_email(l) and not els and not sents and not reps:
            push("first_email", reason="线索库已有真实邮箱，还没生成开发信")

    items.sort(key=lambda x: (-x["priority"], -(x.get("reply_days") or x.get("order_days") or x.get("days") or 0),
                              str(x.get("company") or "")))
    pending_total = len(items)
    items = items[:50]

    total_leads = len(leads)
    # 已触达：有发信记录，或已经回过我们信（说明此前触达过）；避免手工/外部邮箱带来的回复让回复率虚高
    contacted = sum(1 for l in leads if sent_by_lead.get(l["id"]) or replies_by_lead.get(l["id"])
                    or any(e.get("sent") for e in emails_by_lead.get(l["id"], [])))
    replied = len(replies_by_lead)
    hot_open = sum(1 for r in reply_rows if (r.get("intent") or "").strip().lower() == "hot" and not r.get("handled"))
    open_orders = [o for o in order_rows if (o.get("status") or "") in ("draft", "quoted", "negotiating")]
    won_orders = [o for o in order_rows if (o.get("status") or "") == "won"]
    lost_orders = [o for o in order_rows if (o.get("status") or "") in ("lost", "cancelled")]
    won_amt = round(sum(float(o.get("amount") or 0) for o in won_orders), 2)
    win_denom = len(won_orders) + len(lost_orders)
    kpis = {
        "total_leads": total_leads, "contacted": contacted, "replied": replied,
        "reply_rate": round(replied / contacted * 100) if contacted else 0,
        "hot_open": hot_open, "pending": pending_total,
        "quoting": len(open_orders), "won_count": len(won_orders), "won_amount": won_amt,
        "win_rate": round(len(won_orders) / win_denom * 100) if win_denom else 0,
        "lost_count": len(lost_orders), "unassigned_replies": orphan_replies,
        "needs_human": sum(1 for r in reply_rows if (r.get("auto_status") or "") == "needs_human"
                           and not r.get("handled")),
        "auto_sent": sum(1 for r in reply_rows if (r.get("auto_status") or "") == "auto_sent"),
        "autopilot": autopilot_on,
    }
    funnel = [
        {"label": "线索库", "value": total_leads},
        {"label": "已触达", "value": contacted},
        {"label": "已回复", "value": replied},
        {"label": "报价中", "value": len(open_orders)},
        {"label": "已成交", "value": len(won_orders)},
    ]
    return {"kpis": kpis, "funnel": funnel, "items": items, "autopilot": autopilot_on, "generated_at": db.now()}


class AutoRunIn(BaseModel):
    sync_inbox: bool = True
    limit: int = 5


@router.post("/api/deal/auto-run")
def deal_auto_run(payload: Optional[AutoRunIn] = None):
    """一键推进：同步收件箱 → 判断新回复意向 → 给高/中意向回复起草回复 → 给到期未回客户生成跟进信草稿。
    只生成草稿与判断，不代替人发送任何邮件；报价单也不自动创建（价格必须人工确认）。"""
    payload = payload or AutoRunIn()
    limit = max(1, min(int(payload.limit or 5), 20))
    summary = {"synced": None, "sync_error": "", "analyzed": 0, "drafted": 0, "emails": [], "notes": []}
    if payload.sync_inbox:
        try:
            summary["synced"] = inbox_sync(limit=25)
        except Exception as e:
            msg = getattr(e, "detail", None) or str(e)
            summary["sync_error"] = str(msg)
            summary["notes"].append("收件箱未同步：" + str(msg)[:120])
    conn = db.connect()
    todo_analyze = [r["id"] for r in conn.execute(
        "SELECT id FROM replies WHERE COALESCE(intent,'')='' ORDER BY received_at DESC, id DESC LIMIT ?", (limit,)).fetchall()]
    conn.close()
    for rid in todo_analyze:
        try:
            analyze_reply(rid)
            summary["analyzed"] += 1
        except Exception as e:
            summary["notes"].append(f"回复 #{rid} 意向分析失败：" + str(getattr(e, "detail", str(e)))[:100])
    conn = db.connect()
    todo_draft = [r["id"] for r in conn.execute(
        "SELECT id FROM replies WHERE intent IN ('hot','warm') AND COALESCE(draft,'')='' AND COALESCE(handled,0)=0 "
        "ORDER BY received_at DESC, id DESC LIMIT ?", (limit,)).fetchall()]
    conn.close()
    for rid in todo_draft:
        try:
            draft_reply(rid)
            summary["drafted"] += 1
        except Exception as e:
            summary["notes"].append(f"回复 #{rid} 起草失败：" + str(getattr(e, "detail", str(e)))[:100])
    board = deal_board()
    made = 0
    for it in board.get("items", []):
        if made >= limit:
            break
        if it.get("kind") not in ("followup", "quote_followup"):
            continue
        conn = db.connect()
        try:
            lead = conn.execute("SELECT * FROM leads WHERE id=?", (it["lead_id"],)).fetchone()
            order = None
            if it.get("order_id"):
                order = conn.execute("SELECT * FROM orders WHERE id=?", (it["order_id"],)).fetchone()
            r = _create_followup_email(conn, lead, order)
            conn.commit()
            summary["emails"].append({"lead_id": it["lead_id"], "company": it.get("company") or "",
                                      "email_id": r["email_id"], "subject": r["subject"], "tag": r["tag"]})
            made += 1
        except Exception as e:
            summary["notes"].append(f"{it.get('company') or '客户'} 跟进信未生成：" + str(getattr(e, "detail", str(e)))[:100])
        finally:
            conn.close()
    # 若开启「AI 自动接待」，把尚未处理的新回复按安全策略自动处理（同步阶段已处理过则此处为空操作）
    try:
        summary["auto"] = autopilot_process(limit=limit)
    except Exception as e:
        summary["auto"] = {"enabled": False, "error": str(e)[:100]}
    return {"ok": True, **summary}
