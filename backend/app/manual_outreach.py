# -*- coding: utf-8 -*-
"""人工触达（非邮箱线索）：把只留有公开电话 / WhatsApp / LinkedIn / 联系表单的公司变成可执行的触达任务。

系统对非邮箱线索「不自动写信、不自动发信、不自动提交表单」——本模块只做三件事：
  1) 判断一条线索有哪些可用公开渠道（lead_channels）
  2) 按渠道生成给业务员人工发送的话术（AI 优先，未配置模型 / 额度用完时用本地模板兜底）
  3) 话术口径与主流程一致：只引用给定资料，不编造价格 / MOQ / 交期 / 资质 / 客户案例，不出现报价、目录、折扣、促销、催单字样

纯逻辑模块（无数据库 / 无网络），便于单测。
"""
from . import localization

# 渠道 → 中文名（顺序与前端线索库 chips 一致）
CHANNELS = {
    "phone": "电话",
    "whatsapp": "WhatsApp",
    "linkedin": "LinkedIn",
    "contact_form": "联系表单",
}
# 渠道 → 线索表字段
CHANNEL_FIELD = {
    "phone": "phone",
    "whatsapp": "whatsapp",
    "linkedin": "linkedin",
    "contact_form": "contact_form",
}
# 渠道 → 跟进时间线 lead_activities.type
ACT_TYPE = {
    "phone": "call",
    "whatsapp": "whatsapp",
    "linkedin": "linkedin",
    "contact_form": "form",
}
ACT_LABEL = {
    "call": "电话",
    "whatsapp": "WhatsApp",
    "linkedin": "LinkedIn",
    "form": "联系表单",
}

# 各渠道的写作硬约束（给大模型 + 用于本地模板的定位说明）
CHANNEL_RULES = {
    "whatsapp": "像熟人之间的短消息：不超过 55 个英文词等量；不要主题行、不要长签名落款；第一句说明你是谁、来自哪家公司；"
                "只问一个对方能用一句话回答的问题；不用营销腔、不群发语气。",
    "linkedin": "专业、克制、不推销：不超过 60 个英文词等量；先说明共同关注点（品类 / 市场），再问一个具体问题；"
                "适合连接请求附言或首次私信；不要放链接堆砌或促销话术。",
    "phone": "写成 30 秒电话开场口播脚本，分四段、每段一行：[开场] 自报家门并询问现在是否方便；[来意] 一句话说明为什么打给这家公司；"
             "[一个问题] 一个具体、好回答的采购问题；[收尾] 给对方更轻松的选择（改约时间 / 发一封简短资料到邮箱）并询问邮箱。"
             "口语化、短句、易读。",
    "contact_form": "官网留言表单：不超过 70 个英文词等量；说明来意，请对方转给负责该品类采购的人，并问一个具体问题；"
                    "留出对方回复邮箱的余地；语气客气、简短。",
}


def lead_channels(lead):
    """返回该线索可用的公开渠道 key 列表（只认页面上真实出现、已入库的渠道）。"""
    d = lead or {}
    out = []
    for k in ("phone", "whatsapp", "linkedin", "contact_form"):
        if str(d.get(CHANNEL_FIELD[k]) or "").strip():
            out.append(k)
    return out


def is_manual_lead(lead):
    """非邮箱线索：没有真实邮箱，但有至少一个公开渠道（人工触达工作台只处理这类线索）。"""
    d = lead or {}
    if str(d.get("email") or "").strip():
        return False
    return bool(lead_channels(d))


def _product_name(pnames, flagship):
    name = str((flagship or {}).get("name") or "").strip()
    if name:
        return name
    for n in (pnames or []):
        n = str(n or "").strip()
        if n:
            return n
    return "our products"


def fallback_script(channel, company="", my_name="", product="", lead_company="", contact=""):
    """未配置可用大模型时的话术兜底：英文通用模板（不含价格 / MOQ / 交期 / 折扣 / 资质，不承诺）。"""
    ch = str(channel or "").strip().lower()
    co = str(company or "").strip() or "[Your company]"
    me = str(my_name or "").strip() or "[Your name]"
    prod = str(product or "").strip() or "our products"
    target = str(lead_company or "").strip() or "your team"
    hi = str(contact or "").strip()
    greet = f"Hi {hi}" if hi and hi.lower() not in ("待核实", "n/a", "unknown") else "Hi there"
    if ch == "whatsapp":
        return (f"{greet}, this is {me} from {co}. I came across {target}'s website and thought our {prod} might fit "
                f"your range. Quick question — which specifications sell best for you at the moment?")
    if ch == "linkedin":
        return (f"Hi {hi or 'there'}, I'm {me} at {co}. We supply {prod} to wholesale and private-label buyers, and "
                f"{target} looks like a good fit for our range. May I ask which specifications you currently source?")
    if ch == "phone":
        return (f"[Open] Hello, this is {me} from {co}. Is now a good moment for 30 seconds?\n"
                f"[Why I'm calling] We supply {prod} to wholesale and private-label buyers — I'm calling because "
                f"{target} looks like a good fit for our range.\n"
                f"[One question] Which specifications sell best for you at the moment, and is private label part of your plans?\n"
                f"[Wrap-up] If it's easier, I can send a short one-page summary to your email — what's the best address?")
    return (f"Hello {target} team, this is {me} from {co}. We supply {prod} to wholesale and private-label buyers. "
            f"Could you point me to the person who handles purchasing for this category, and which specifications work "
            f"best for your market at the moment? Happy to send a short summary to the right address.")


def build_prompt(channel, lead, market, lang, facts, brief="", contact_name=""):
    """构造大模型提示词，返回 (prompt, system)。facts 为 (company, pnames, flagship, signature)。"""
    ch = str(channel or "").strip().lower()
    if ch not in CHANNELS:
        ch = "whatsapp"
    company, pnames, flagship, signature = facts
    d = lead or {}
    prod = _product_name(pnames, flagship)
    my_name = str(contact_name or "").strip() or "[Your name]"
    lzh = localization.lang_zh(lang)
    target = str(d.get("company") or d.get("website") or "客户").strip()
    lc = str(d.get("contact_name") or "").strip()
    lc = "" if lc.lower() in ("待核实", "未找到", "未知", "n/a", "unknown") else lc
    ctx = [
        f"客户：{target}（市场：{market.get('country_zh') or '未标注'}；行业：{d.get('industry') or '未标注'}；官网：{d.get('website') or '未标注'}）"
        + (f"；已知联系人：{lc}" if lc else "；未找到具体联系人，用通用的专业称呼"),
        f"我方公司：{company}；业务员署名：{my_name}；主推产品：{prod}；产品线：{'、'.join([str(x) for x in (pnames or []) if x]) or '未提供'}。",
        f"请用{lzh}写一条「{CHANNELS[ch]}」人工触达话术，给业务员复制后由人工发送（系统不自动发送）。",
        f"渠道要求：{CHANNEL_RULES[ch]}",
        "铁律：你没有价格表、MOQ、交期、折扣与资质数据，不得编造任何具体价格、MOQ 数量、交期、折扣、认证或客户案例；"
        "不要出现报价、价目表、目录、折扣、促销、催单字样；不要承诺；不要写群发营销腔；只输出话术正文，不要解释或标题。",
        "落款：如需落款只用业务员署名与公司名，不要编造职位或电话。" + (f"\n参考签名：{signature}" if signature else ""),
    ]
    if brief:
        ctx.append(brief)
    sys_prompt = (f"你是 {company} 的资深外贸业务员，正在为人工触达（WhatsApp / LinkedIn / 电话 / 官网表单）写一条简短、"
                  f"具体、克制、以客户为中心的话术。只可引用给定资料，不得编造任何事实。")
    return "\n".join(ctx), sys_prompt
