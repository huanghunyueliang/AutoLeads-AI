# -*- coding: utf-8 -*-
"""线索质量分（Lead Quality Score）——把「这条线索值不值得现在投入人力跟进」拆成可解释的因子。

满分 100，由 5 个正向因子相加，再扣除已知风险分：
  对口度  30  流水线匹配分 score（status=excluded 直接 0 分）
  可触达  25  邮箱来源可核验（官网公开抓取 / 数据源提供 / Hunter / Apollo / 人工）> 仅公开电话等渠道 > 无
  可核验  15  邮箱或渠道是否带来源页 URL（可点开核验）
  联系人  20  是否有具体联系人（姓名 + 职位 > 仅姓名 > 无）
  多渠道  10  除邮箱外还有公开电话 / WhatsApp / LinkedIn / 联系表单，可多触点跟进
风险扣分（只扣分，不改变「是否可收录」——收录规则仍由 main 的不预测邮箱硬规则把关）：
  同行 / 竞品（标签、行业、公司名命中）           -30
  聚合目录来源（域名或来源文案命中）              -12
  通用邮箱（info@ / sales@ / contact@ 等）        -8
  邮箱域名与官网域名不一致                        -6
  免费邮箱（gmail / qq / 163 等）                 -4
  历史退信（回复记录里有退信 / MAILER-DAEMON）    -25
等级：A ≥ 75 优先跟进 ｜ B ≥ 60 可跟进 ｜ C ≥ 40 培育池 ｜ D < 40 不建议主动开发

本模块是纯函数（无数据库 / 无网络），便于单测与在任意入口复用。
"""
import re

FIT_MAX, REACH_MAX, EVIDENCE_MAX, CONTACT_MAX, MULTI_MAX = 30, 25, 15, 20, 10

GRADE_LABEL = {
    "A": "优先跟进",
    "B": "可跟进",
    "C": "培育池",
    "D": "不建议主动开发",
}

# 常见二级后缀（用于比较「邮箱域名 vs 官网域名」时不把 co.uk / com.cn 当成主域）
_2LD = {
    "co.uk", "org.uk", "ac.uk", "gov.uk", "me.uk", "ltd.uk", "plc.uk",
    "com.au", "net.au", "org.au", "co.nz", "co.jp", "ne.jp", "or.jp",
    "com.cn", "net.cn", "org.cn", "com.hk", "com.tw", "com.sg", "com.my",
    "co.kr", "co.in", "co.za", "com.br", "com.mx", "com.ar", "com.tr",
    "co.il", "com.pl", "com.ua", "co.id", "com.ph", "com.vn", "co.th",
    "com.co", "com.pe", "com.eg", "com.sa", "com.ng", "co.ke", "com.pk",
}

# 通用 / 部门邮箱：不指向具体的人，进入采购决策链的概率低
_GENERIC_LOCAL_RE = re.compile(
    r"^(info|sales|contact|contacts|office|admin|administration|hello|hi|service|services|support|help|"
    r"enquiry|enquiries|inquiry|inquiries|mail|email|e-mail|team|marketing|export|import|general|"
    r"reception|orders?|business|trade|sales?[._-]?[a-z]{0,4}\d{0,3}|info[._-]?[a-z]{0,4}\d{0,3}|"
    r"contact[._-]?[a-z]{0,4}\d{0,3})([._-][a-z]{1,6})?$"
)

# 免费邮箱域名（可能是个人 / 小卖家，也可能是真实采购，给出提示而非否决）
FREE_MAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "qq.com", "163.com", "126.com", "yeah.net", "sina.com",
    "sohu.com", "foxmail.com", "aliyun.com", "outlook.com", "hotmail.com", "hotmail.co.uk",
    "live.com", "msn.com", "yahoo.com", "yahoo.co.uk", "yahoo.de", "yahoo.fr", "ymail.com",
    "icloud.com", "me.com", "aol.com", "mail.ru", "yandex.ru", "yandex.com", "gmx.de",
    "gmx.net", "web.de", "t-online.de", "wp.pl", "onet.pl", "seznam.cz", "abv.bg",
    "protonmail.com", "proton.me", "zoho.com", "fastmail.com",
}

# 聚合目录 / 榜单站：一个域名反复出现大量「公司」，是伪线索信号
DIRECTORY_DOMAINS = {
    "survfire.com", "company-listing.org", "fobsourcify.com", "campfirehq.org",
    "pmarketresearch.com", "byhoutdoor.com", "zoominfo.com", "apollo.io",
    "dnb.com", "kompass.com", "europages.com", "yellowpages.com",
}
_DIRECTORY_PATTERNS = (
    "行业指南", "公开企业目录", "行业榜单", "行业公开资料", "企业目录", "黄页",
    "名录站", "yellow pages", "yellowpages", "company listing", "directory",
)

# 同行 / 竞品信号词（出现在标签、行业、公司名中）
COMPETITOR_WORDS = ("同行", "竞品", "竞争对手", "同行业", "竞争品牌")

_BOUNCE_RE = re.compile(
    r"(postmaster|mailer-?daemon|mail delivery (failed|subsystem|system)|undeliverable|"
    r"delivery status notification|delivery has failed|failure notice|returned mail|退信|系统退信)",
    re.I,
)

_PLACEHOLDER_NAMES = {"", "-", "—", "--", "无", "未知", "待核实", "待确认", "未找到", "n/a", "na", "unknown", "none", "null"}

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", re.I)


def base_domain(raw):
    """把官网 / 域名 / 邮箱域名归一化到可比较的主域：'https://www.Example.co.uk/x' → 'example.co.uk'。"""
    s = str(raw or "").strip().lower()
    if not s:
        return ""
    s = re.sub(r"^[a-z][a-z0-9+.-]*://", "", s)
    s = re.split(r"[/?#]", s, 1)[0]
    s = s.split("@")[-1] if "@" in s else s
    s = s.split(":")[0].strip(".")
    if s.startswith("www."):
        s = s[4:]
    parts = [p for p in s.split(".") if p]
    if len(parts) >= 3 and ".".join(parts[-2:]) in _2LD:
        return ".".join(parts[-3:])
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return s


def _txt(v):
    return str(v or "").strip()


def _is_person_name(v):
    s = _txt(v)
    if s.lower() in _PLACEHOLDER_NAMES:
        return False
    if "@" in s or "http" in s.lower():
        return False
    if any(k in s for k in ("待核实", "待确认", "未找到", "未知")):
        return False
    return len(s) >= 2


def _is_position(v):
    s = _txt(v)
    if not s or s.lower() in _PLACEHOLDER_NAMES:
        return False
    return not any(k in s for k in ("待核实", "待确认", "未找到", "未知"))


def is_generic_email(email):
    em = _txt(email).lower()
    if "@" not in em:
        return False
    local = em.split("@", 1)[0]
    return bool(_GENERIC_LOCAL_RE.match(local))


def email_kind(email):
    """'generic' 通用邮箱 ｜ 'free' 免费邮箱 ｜ 'personal' 具名/企业邮箱 ｜ '' 无邮箱"""
    em = _txt(email).lower()
    if not em or "@" not in em:
        return ""
    dom = em.split("@", 1)[1]
    if is_generic_email(em):
        return "generic"
    if dom in FREE_MAIL_DOMAINS:
        return "free"
    return "personal"


def looks_like_bounce(subject="", from_email="", body=""):
    """判断一条回复记录是否其实是退信 / 系统退信（只看主题与发件人，避免正文误伤客户邮件）。"""
    return bool(_BOUNCE_RE.search(f"{subject or ''} {from_email or ''}"))


def score_lead(lead, contacts=None, bounced=False):
    """计算单条线索的质量分与解释。

    lead: dict 或 sqlite3.Row（leads 表一行）
    contacts: 该线索在 lead_contacts 的行列表（可空），用于从多邮箱资源里找联系人姓名 / 职位
    bounced: 是否有历史退信（由调用方查 replies 得出；也可传 None 表示未知）
    返回：{score, grade, label, next, email_kind, factors:[{key,label,points,max,detail}], risks:[{key,label,delta,detail}]}
    """
    lead = dict(lead or {})
    contacts = list(contacts or [])
    factors, risks = [], []

    # 1) 对口度 30 —— 流水线匹配分
    try:
        sc = int(float(lead.get("score") or 0))
    except Exception:
        sc = 0
    sc = max(0, min(100, sc))
    status = _txt(lead.get("status")).lower()
    if status == "excluded":
        factors.append({"key": "fit", "label": "对口度", "points": 0, "max": FIT_MAX,
                        "detail": "已被规则排除（行业 / 地区排除词）"})
    else:
        pts = round(sc * FIT_MAX / 100.0, 1)
        note = "强相关" if status == "strong" else ("潜在" if status == "potential" else "未分级")
        factors.append({"key": "fit", "label": "对口度", "points": pts, "max": FIT_MAX,
                        "detail": f"匹配分 {sc}（{note}）"})

    # 2) 可触达 25 —— 收件邮箱的真实来源质量
    em = _txt(lead.get("email")).lower()
    em_ok = bool(_EMAIL_RE.match(em))
    em_src = _txt(lead.get("email_source"))
    em_src_url = _txt(lead.get("email_source_url"))
    channel_keys = ("phone", "whatsapp", "linkedin", "contact_form")
    channels_on = [k for k in channel_keys if _txt(lead.get(k))]
    channel_src_url = _txt(lead.get("channel_source_url"))

    if em_ok:
        if any(k in em_src for k in ("官网", "数据源", "Hunter", "Apollo", "API")):
            pts, detail = 25, f"真实邮箱（{em_src}）"
        elif em_src:
            pts, detail = 23, f"真实邮箱（来源：{em_src}）"
        else:
            pts, detail = 17, "有邮箱，但未标注来源"
        factors.append({"key": "reach", "label": "可触达", "points": pts, "max": REACH_MAX, "detail": detail})
    elif channels_on:
        factors.append({"key": "reach", "label": "可触达", "points": 12, "max": REACH_MAX,
                        "detail": "无公开邮箱，但有官网公开渠道（仅人工触达）"})
    else:
        factors.append({"key": "reach", "label": "可触达", "points": 0, "max": REACH_MAX,
                        "detail": "没有任何公开联系方式"})

    # 3) 可核验 15 —— 是否带来源页 URL（可点开核对）
    if em_ok:
        if em_src_url:
            pts, detail = 15, "邮箱附来源页，可点开核验"
        elif em_src:
            pts, detail = 9, f"标注了来源（{em_src}），但无来源页 URL"
        else:
            pts, detail = 3, "邮箱未标注来源，无法核验"
    else:
        if channels_on and channel_src_url:
            pts, detail = 12, "公开渠道附来源页，可点开核验"
        elif channels_on:
            pts, detail = 6, "公开渠道未标注来源页"
        elif _txt(lead.get("source_url")):
            pts, detail = 4, "公司信息附证据页"
        else:
            pts, detail = 0, "无来源页可核验"
    factors.append({"key": "evidence", "label": "可核验", "points": pts, "max": EVIDENCE_MAX, "detail": detail})

    # 4) 联系人 20 —— 是否落到具体的人
    cname = _txt(lead.get("contact_name"))
    cpos = _txt(lead.get("contact_position"))
    if not _is_position(cpos):
        cpos = ""
    if not _is_person_name(cname):
        cname = ""
        for c in contacts:
            cd = dict(c) if not isinstance(c, dict) else c
            if _is_person_name(cd.get("name")):
                cname = _txt(cd.get("name"))
                if not cpos:
                    cpos = _txt(cd.get("position"))
                    if not _is_position(cpos):
                        cpos = ""
                break
    if cname and cpos:
        factors.append({"key": "contact", "label": "联系人", "points": 20, "max": CONTACT_MAX,
                        "detail": f"{cname} · {cpos}"})
    elif cname:
        factors.append({"key": "contact", "label": "联系人", "points": 13, "max": CONTACT_MAX,
                        "detail": f"{cname}（缺职位，未确认是否决策人）"})
    else:
        factors.append({"key": "contact", "label": "联系人", "points": 0, "max": CONTACT_MAX,
                        "detail": "未找到具体联系人（通用邮箱或待核实）"})

    # 5) 多渠道 10 —— 邮箱之外还能不能多触点跟进
    nch = len(channels_on)
    if em_ok and nch >= 1:
        pts, detail = 10, f"邮箱 + {nch} 种公开渠道，可多触点跟进"
    elif em_ok:
        pts, detail = 5, "仅邮箱单通道"
    elif nch >= 2:
        pts, detail = 8, f"{nch} 种公开渠道"
    elif nch == 1:
        pts, detail = 5, "1 种公开渠道"
    else:
        pts, detail = 0, "无其他渠道"
    factors.append({"key": "multi", "label": "多渠道", "points": pts, "max": MULTI_MAX, "detail": detail})

    # ---------- 风险扣分 ----------
    tags = _txt(lead.get("tags"))
    industry = _txt(lead.get("industry"))
    company = _txt(lead.get("company"))
    hit = [w for w in COMPETITOR_WORDS if w in tags or w in industry or w in company]
    if hit:
        risks.append({"key": "competitor", "label": "同行 / 竞品", "delta": -30,
                      "detail": f"命中「{hit[0]}」：同行或竞品不是目标买家，确认后移出主动开发名单"})

    website = _txt(lead.get("website"))
    wdom = base_domain(website)
    src_blob = " ".join(_txt(lead.get(k)) for k in ("source", "source_detail", "source_url")).lower()
    dir_hit = ""
    if wdom and wdom in DIRECTORY_DOMAINS:
        dir_hit = wdom
    else:
        for d in DIRECTORY_DOMAINS:
            if d in src_blob:
                dir_hit = d
                break
    if not dir_hit:
        for p in _DIRECTORY_PATTERNS:
            if p in src_blob:
                dir_hit = p
                break
    if dir_hit:
        risks.append({"key": "directory", "label": "聚合目录来源", "delta": -12,
                      "detail": f"来源命中「{dir_hit}」：目录站反复收录的公司需回到官网重新核实"})

    if em_ok and is_generic_email(em):
        local = em.split("@", 1)[0]
        risks.append({"key": "generic_email", "label": "通用邮箱", "delta": -8,
                      "detail": f"{local}@ 是通用入口，进入采购决策链概率低，建议补具体联系人"})

    if em_ok and wdom:
        edom = em.split("@", 1)[1] if "@" in em else ""
        if edom not in FREE_MAIL_DOMAINS and edom != wdom:
            risks.append({"key": "domain_mismatch", "label": "邮箱域名与官网不一致", "delta": -6,
                          "detail": f"邮箱域名 {edom} 与官网域名 {wdom} 不同，发送前需核实归属"})

    if em_ok and em.split("@", 1)[1] in FREE_MAIL_DOMAINS:
        risks.append({"key": "free_mail", "label": "免费邮箱", "delta": -4,
                      "detail": "免费邮箱可能是个人 / 小卖家，也可能正是采购本人，建议人工确认"})

    if bounced:
        risks.append({"key": "bounced", "label": "历史退信", "delta": -25,
                      "detail": "该线索出现过退信：先核实新邮箱或改用电话 / WhatsApp 人工触达，避免继续发无效地址"})

    total = sum(f["points"] for f in factors) + sum(r["delta"] for r in risks)
    total = int(max(0, min(100, round(total))))
    grade = "A" if total >= 75 else "B" if total >= 60 else "C" if total >= 40 else "D"

    # ---------- 下一步建议（每客户只给一个动作） ----------
    risk_keys = {r["key"] for r in risks}
    if "bounced" in risk_keys:
        nxt = "该邮箱已退信：先核实新邮箱，或改用公开电话 / WhatsApp / LinkedIn 人工触达"
    elif "competitor" in risk_keys:
        nxt = "疑似同行 / 竞品：先核实，确认后移出主动开发名单，不要发开发信"
    elif "directory" in risk_keys and not em_src_url and not (channels_on and channel_src_url):
        nxt = "来源是聚合目录：先打开官网核实公司与品类，再决定是否跟进"
    elif not em_ok and channels_on:
        nxt = "非邮箱线索：用公开电话 / WhatsApp / LinkedIn 人工触达；核实到真实邮箱后补录"
    elif not em_ok:
        nxt = "无任何公开联系方式：暂停开发，人工打开官网核实"
    elif grade == "A":
        nxt = "优先发个性化首封：引用对方官网真实信息写 1–2 句「为什么找你」，发出后 3 天起按节奏跟进"
    elif grade == "B":
        nxt = "可以发首封，先补具体联系人或来源页；发出后按 3 / 7 / 14 / 30 天序列跟进"
    elif grade == "C":
        nxt = "先补质量再发：优先补决策人、来源页或多渠道，信息补齐前进入培育池"
    else:
        nxt = "不建议主动开发：信息不足或来源不可靠，留作培育 / 人工核实"

    return {
        "score": total,
        "grade": grade,
        "label": GRADE_LABEL[grade],
        "next": nxt,
        "email_kind": email_kind(em),
        "factors": factors,
        "risks": risks,
    }
