"""外部服务适配层：LLM / Apollo 数据源 / 邮件发送。

默认使用 Mock 实现，保证本地零配置跑通全流程。
设置环境变量即可切换为真实服务：
  LLM_PROVIDER=openai   OPENAI_API_KEY=...   OPENAI_MODEL=gpt-4o-mini
  APOLLO_PROVIDER=apollo APOLLO_API_KEY=...
  EMAIL_PROVIDER=smtp    SMTP_HOST/SMTP_PORT/SMTP_USER/SMTP_PASS
"""
import os
import ipaddress
import json
import re
import time
import logging

from . import platform_llm

log = logging.getLogger("autoleads.services")


# ---------------- 运行环境（本地 / 线上） ----------------
def runtime_mode() -> str:
    """运行环境标记；仅用于网络访问安全策略，不决定大模型通道。"""
    return (os.getenv("AL_RUNTIME") or "local").strip().lower()


def is_cloud_runtime() -> bool:
    return runtime_mode() == "cloud"


# ---------------- LLM ----------------
class BaseLLM:
    def generate(self, prompt: str, system: str = "") -> str:
        raise NotImplementedError


class MockLLM(BaseLLM):
    def generate(self, prompt: str, system: str = "") -> str:
        # 依据 prompt 关键词给出确定性结构化 mock 输出（不绑定任何具体品牌/行业）
        if "ICP" in prompt or "画像" in prompt:
            return ("理想客户画像（ICP）：与贵司产品线匹配的海外 B2B 批发商、进口商、连锁零售商与自有品牌商，"
                    "重视合规资质、稳定供应与贴牌合作。")
        if "开发信" in prompt or "email" in prompt.lower():
            return ("Hi there,\n\nI am reaching out because your range looks like a good fit for our products. "
                    "We work with B2B buyers and private-label programmes and would be glad to share more details.\n\n"
                    "Which specifications and pack sizes sell best in your market at the moment, and is private label part of your plans?\n\nBest regards")
        if "话术" in prompt:
            return ("Thanks for your reply. Based on your market, I would suggest starting with our core range and "
                    "discussing the specifications that matter most to your customers. Which pack sizes work best for you?")
        return "AI 输出（Mock）：" + prompt[:120]


class OpenAILLM(BaseLLM):
    """OpenAI 兼容接口客户端（OpenAI / DeepSeek / 其它兼容网关通用）。"""
    def __init__(self, api_key: str = None, base_url: str = None, model: str = None):
        from openai import OpenAI
        key = (api_key or os.getenv("OPENAI_API_KEY") or "").strip()
        base = (base_url if base_url is not None else os.getenv("OPENAI_BASE_URL") or "").strip()
        self.client = OpenAI(api_key=key, base_url=base or None, timeout=45, max_retries=1)
        self.model = (model or os.getenv("OPENAI_MODEL") or "gpt-4o-mini").strip()

    def generate(self, prompt: str, system: str = "") -> str:
        msgs = []
        if system:
            msgs.append({"role": "system", "content": system})
        msgs.append({"role": "user", "content": prompt})
        r = self.client.chat.completions.create(model=self.model, messages=msgs, temperature=0.7)
        return r.choices[0].message.content.strip()


# 各模型服务商预设（provider -> 默认接口地址、模型名与展示名）
# 全部为 OpenAI 兼容接口，统一用 OpenAILLM 客户端接入，企业自有 Key 与平台系统 Key 共用同一套。
LLM_PRESETS = {
    "deepseek": {"base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat", "label": "DeepSeek"},
    "openai": {"base_url": "", "model": "gpt-4o-mini", "label": "OpenAI"},
    "qwen": {"base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1", "model": "qwen-plus", "label": "通义千问"},
    "doubao": {"base_url": "https://ark.cn-beijing.volces.com/api/v3", "model": "doubao-pro-32k", "label": "豆包"},
    "kimi": {"base_url": "https://api.moonshot.cn/v1", "model": "moonshot-v1-8k", "label": "Kimi"},
    "glm": {"base_url": "https://open.bigmodel.cn/api/paas/v4", "model": "glm-4", "label": "智谱 GLM"},
    "custom": {"base_url": "", "model": "", "label": "自定义兼容接口"},
    "mock": {"base_url": "", "model": "", "label": "本地规则"},
    "auto": {"base_url": "", "model": "", "label": "自动（平台默认模型）"},
    # 平台通道内部标识保持兼容；实际服务商由平台配置里的 provider 决定
    "platform_deepseek": {"base_url": "", "model": "", "label": "平台默认模型"},
}

# 可作为企业自有 Key 的服务商（不含自动 / 平台通道 / 本地规则）
OWN_KEY_PROVIDERS = ("deepseek", "openai", "qwen", "doubao", "kimi", "glm", "custom")


def llm_provider_choices() -> list:
    """页面可选择的自有 Key 服务商清单。"""
    return [{"key": k, "label": LLM_PRESETS[k]["label"],
             "base_url": LLM_PRESETS[k]["base_url"], "model": LLM_PRESETS[k]["model"]}
            for k in OWN_KEY_PROVIDERS]


def load_llm_config():
    """读取网页「AI 设置」保存的大模型配置（llm_config 表 id=1）；无则返回 None。"""
    try:
        from .db import connect
        conn = connect()
        row = conn.execute("SELECT * FROM llm_config WHERE id=1").fetchone()
        conn.close()
        if row and row["provider"]:
            return {"provider": row["provider"], "api_key": row["api_key"] or "",
                    "base_url": row["base_url"] or "", "model": row["model"] or "",
                    "updated_at": row["updated_at"], "source": "page"}
    except Exception as e:
        log.warning(f"读取运行时大模型配置失败: {e}")
    return None


def _env_llm_config():
    """环境变量 / .env 提供的大模型配置（未配置时为 mock）。"""
    p = (os.getenv("LLM_PROVIDER", "mock") or "mock").strip().lower()
    if p == "mock":
        return {"provider": "mock", "api_key": "", "base_url": "", "model": "", "source": "default"}
    base = (os.getenv("OPENAI_BASE_URL") or "").strip()
    if p == "openai" and "deepseek" in base.lower():
        p = "deepseek"
    if p not in OWN_KEY_PROVIDERS:
        p = "custom" if base else "openai"
    preset = LLM_PRESETS.get(p, LLM_PRESETS["custom"])
    return {"provider": p,
            "api_key": os.getenv("OPENAI_API_KEY", ""),
            "base_url": base or preset["base_url"],
            "model": os.getenv("OPENAI_MODEL") or preset["model"],
            "source": "env"}


def _platform_cfg():
    """平台系统 Key 配置（Key 存主库，仅服务端内部使用）；失效冷却期返回 None。

    对外通道标识固定为 platform_deepseek 以保持兼容；实际服务商放在 vendor 字段。
    """
    try:
        if not platform_llm.usable():
            return None
        pc = platform_llm.get_config()
    except Exception:
        return None
    if not (pc.get("enabled") and pc.get("api_key")):
        return None
    return {"provider": "platform_deepseek", "api_key": pc["api_key"],
            "base_url": pc["base_url"], "model": pc["model"], "source": "platform",
            "vendor": pc.get("provider") or "deepseek",
            "provider_label": pc.get("provider_label") or "平台默认模型"}


def llm_chain() -> list:
    """当前租户生效的大模型通道：企业自有 Key，或平台系统 Key（服务商不限 DeepSeek）。

    只使用一个明确配置的模型通道，不再自动切换 WorkBuddy 云 AI。
    调用失败由上层降级本地规则；已保存的旧 cloud 配置视为失效并提示重新选择。
    """
    saved = load_llm_config()
    prov = (saved.get("provider") or "").strip().lower() if saved else ""
    from . import ai_quota
    if saved and ai_quota.own_key_allowed():
        if prov in OWN_KEY_PROVIDERS and saved.get("api_key"):
            return [dict(saved, source="page")]
        if prov in ("mock", "cloud"):
            return []
    platform = _platform_cfg()
    if platform:
        return [platform]
    try:
        from .db import current_tenant_id
        tid = current_tenant_id()
    except Exception:
        tid = None
    if tid in (None, 1):
        env_cfg = _env_llm_config()
        if env_cfg.get("provider") != "mock" and env_cfg.get("api_key"):
            return [env_cfg]
    return []


def llm_config() -> dict:
    """当前租户生效的主大模型配置（链首通道；链为空时为本地规则 mock）。"""
    chain = llm_chain()
    if chain:
        return chain[0]
    return {"provider": "mock", "api_key": "", "base_url": "", "model": "", "source": "default"}


def llm_public_status() -> dict:
    """脱敏后的当前模型配置；不暴露 WorkBuddy 云 AI 或自动降级通道。"""
    saved = load_llm_config()
    saved_prov = (saved.get("provider") or "").strip().lower() if saved else ""
    chain = llm_chain()
    plat_pub = platform_llm.public_config()
    preferred = saved_prov if saved_prov in OWN_KEY_PROVIDERS + ("mock", "platform_deepseek") else "auto"
    cfg = chain[0] if chain else {"provider": "mock", "api_key": "", "base_url": "", "model": "", "source": "default"}
    key = cfg.get("api_key") or ""
    provider = cfg.get("provider") or "mock"
    out = {
        "provider": provider, "preferred": preferred, "runtime": runtime_mode(),
        "base_url": cfg.get("base_url") or "", "model": cfg.get("model") or "",
        "api_key_set": bool(key), "api_key_masked": ("****" + key[-4:]) if key else "",
        "configured": provider in OWN_KEY_PROVIDERS + ("platform_deepseek",) and bool(chain),
        "source": cfg.get("source", "default"),
        "platform_deepseek_available": platform_llm.available(),
        "platform_deepseek_usable": bool(platform_llm.usable()),
        "platform_provider": plat_pub.get("provider") or "deepseek",
        "platform_provider_label": plat_pub.get("provider_label") or "平台默认模型",
        "platform_model": plat_pub.get("model") or "",
        "platform_cooling_down": bool(plat_pub.get("cooling_down")),
        "platform_last_error": plat_pub.get("last_error") or "",
        "platform_last_error_at": plat_pub.get("last_error_at") or "",
        "platform_last_ok_at": plat_pub.get("last_ok_at") or "",
        "chain": [{"provider": x.get("provider"), "model": x.get("model") or ""} for x in chain],
        "using_own_key": bool(key) and provider in OWN_KEY_PROVIDERS,
        "provider_choices": llm_provider_choices(),
        "cloud_available": False, "auto_fallback": False,
        "fallback_provider": "", "fallback_active": False,
    }
    if provider == "platform_deepseek":
        out.update({"base_url": "", "api_key_set": False, "api_key_masked": "",
                    "configured": True, "source": "platform", "using_own_key": False,
                    "model": plat_pub.get("model") or cfg.get("model") or ""})
    if saved_prov == "cloud":
        out["legacy_cloud_config"] = True
        out["configuration_warning"] = "已停用 WorkBuddy 云 AI，请选择平台默认模型或填写企业自己的 API Key"
    from . import ai_quota
    can_own = ai_quota.own_key_allowed()
    out["can_configure_own_key"] = can_own
    out["usage_mode"] = "own_key" if out.get("using_own_key") else "subscription_quota"
    if not can_own:
        out["usage_mode"] = "trial_quota"
        out["configuration_warning"] = "试用账户默认使用系统管理端配置的 API Key；正式订阅后可由企业管理员选择订阅额度或自有 API Key。"
    return out


def redact_error(text) -> str:
    """去掉错误信息里可能被上游回显的 Key 片段（sk-... / api key: xxxx）。"""
    s = str(text or "")
    s = re.sub(r"sk-[A-Za-z0-9_\-]{6,}", "sk-***", s)
    s = re.sub(r"(?i)(api[ _]?key)[:=]?\s*\*{0,4}[A-Za-z0-9_\-]{4,}", r"\1: ***", s)
    return s


def llm_error_hint(exc) -> str:
    """把大模型客户端抛出的异常转成可读的中文原因。"""
    raw = str(exc)
    low = raw.lower()
    if "insufficient balance" in low or "402" in raw:
        return "模型账户余额不足：使用平台系统 Key 请联系平台管理员；使用自有 Key 请到对应服务商控制台充值"
    if "401" in raw or "authentication" in low or ("invalid" in low and "api key" in low):
        return "API Key 无效或已失效：请核对是否复制完整、是否已被删除"
    if "timeout" in low or "timed out" in low or "connection" in low:
        return "网络连接失败或超时：请检查服务器能否访问该接口地址"
    if "404" in raw or ("model" in low and "not" in low):
        return "模型名称或接口地址不正确：请核对模型名与 Base URL"
    if "429" in raw or "rate limit" in low:
        return "调用过于频繁或额度受限，请稍后重试"
    return "调用失败"


class FallbackLLM(BaseLLM):
    """兼容多通道封装；当前生产配置只生成一个通道，失败直接返回错误。"""

    def __init__(self, items):
        self.items = items  # [(cfg, llm), ...]
        self.last_provider = ""
        self.last_model = ""
        self.last_fallback = False
        self.last_errors = []
        self.last_exc = None

    @property
    def model(self):
        if self.last_model:
            return self.last_model
        return (self.items[0][0].get("model") if self.items else "") or ""

    def generate(self, prompt: str, system: str = "") -> str:
        errors = []
        self.last_exc = None
        for i, (cfg, llm) in enumerate(self.items):
            prov = cfg.get("provider") or ""
            try:
                text = llm.generate(prompt, system)
                if prov == "platform_deepseek":
                    platform_llm.mark_success()
                self.last_provider = prov
                self.last_model = cfg.get("model") or getattr(llm, "model", "") or ""
                self.last_fallback = i > 0
                self.last_errors = errors
                if i > 0:
                    log.warning(f"平台默认模型不可用，已自动切换 {prov} 完成本次 AI 调用（原因：{'；'.join(errors)}）")
                return text
            except Exception as e:
                self.last_exc = e
                hint = llm_error_hint(e)
                errors.append(f"{prov}: {hint}")
                if prov == "platform_deepseek":
                    platform_llm.mark_failure(f"{hint}（{redact_error(e)[:100]}）")
                log.warning(f"大模型通道 {prov} 调用失败，尝试下一通道：{hint} | {str(e)[:160]}")
        if len(self.items) == 1 and self.last_exc is not None:
            raise self.last_exc
        raise RuntimeError("所有大模型通道均不可用：" + "；".join(errors))


def get_llm() -> BaseLLM:
    """按当前租户的模型通道链构造客户端；没有任何可用通道时返回本地规则 MockLLM。"""
    chain = llm_chain()
    items = []
    for cfg in chain:
        prov = cfg.get("provider")
        try:
            if prov in OWN_KEY_PROVIDERS + ("platform_deepseek",):
                preset = LLM_PRESETS.get(prov, LLM_PRESETS["custom"])
                llm = OpenAILLM(api_key=cfg.get("api_key") or None,
                                base_url=(cfg.get("base_url") or preset["base_url"] or None),
                                model=(cfg.get("model") or preset["model"] or None))
            else:
                continue
            items.append((cfg, llm))
        except Exception as e:
            log.warning(f"大模型通道 {prov} 初始化失败，跳过: {e}")
            if prov == "platform_deepseek":
                platform_llm.mark_failure(f"初始化失败：{redact_error(e)[:100]}")
    if not items:
        return MockLLM()
    if len(items) == 1 and items[0][0].get("provider") != "platform_deepseek":
        return items[0][1]
    return FallbackLLM(items)


def probe_llm() -> dict:
    """按当前通道链依次做一次真实调用测试，返回结构化结果（供「保存并测试连接」/ 平台测试使用）。"""
    chain = llm_chain()
    attempts = []
    if not chain:
        return {"ok": False, "error": "当前未启用大模型或未填写 API Key，请先选择服务商并填写 Key 后保存",
                "attempts": attempts}
    for cfg in chain:
        prov = cfg.get("provider") or ""
        t0 = time.time()
        try:
            if prov in OWN_KEY_PROVIDERS + ("platform_deepseek",):
                preset = LLM_PRESETS.get(prov, LLM_PRESETS["custom"])
                llm = OpenAILLM(api_key=cfg.get("api_key") or None,
                                base_url=(cfg.get("base_url") or preset["base_url"] or None),
                                model=(cfg.get("model") or preset["model"] or None))
            reply = llm.generate("请只回复四个字：连接成功", system="你是一个 API 连通性测试助手，严格按用户要求回复。")
            model = cfg.get("model") or getattr(llm, "model", "") or ""
            if prov == "platform_deepseek":
                platform_llm.mark_success()
            attempts.append({"provider": prov, "model": model, "ok": True,
                             "latency_ms": int((time.time() - t0) * 1000)})
            return {"ok": True, "provider": prov, "model": model, "reply": (reply or "").strip()[:80],
                    "latency_ms": attempts[-1]["latency_ms"], "fallback_used": len(attempts) > 1,
                    "attempts": attempts, "requested_provider": chain[0].get("provider")}
        except Exception as e:
            hint = llm_error_hint(e)
            detail = f"{hint}（{redact_error(e)[:140]}）"
            if prov == "platform_deepseek":
                platform_llm.mark_failure(detail)
            attempts.append({"provider": prov, "ok": False, "error": detail,
                             "latency_ms": int((time.time() - t0) * 1000)})
            log.warning(f"大模型连接测试失败（{prov}）：{str(e)[:200]}")
    return {"ok": False, "error": attempts[-1].get("error") or "调用失败", "attempts": attempts}


# ---------------- 高质量开发信（首封 · 一户一信） ----------------
# 规则：每个客户只写 1 封；以旗舰主打「引火卷」切入；首封不谈价格/目录/折扣，只问一个具体需求问题。
_COUNTRY_EN = {
    "英国": "the UK", "德国": "Germany", "美国": "the US", "芬兰": "Finland", "瑞典": "Sweden",
    "澳大利亚": "Australia", "加拿大": "Canada", "法国": "France", "意大利": "Italy",
    "西班牙": "Spain", "荷兰": "the Netherlands", "波兰": "Poland", "丹麦": "Denmark",
    "挪威": "Norway", "比利时": "Belgium", "奥地利": "Austria", "日本": "Japan", "韩国": "South Korea",
}

_SEGMENT_OPEN = {
    "hearth": "I am reaching out because {company} sits right at the heart of {country}'s hearth market, and a cleaner, faster way to light a fire is something your customers notice every day.",
    "bbq": "With grilling season stretching across most of the year in {country}, a fire starter that lights first time — cleanly, with no chimney starter — is one of the easiest add-ons to sell alongside a new grill or a bag of charcoal.",
    "outdoor": "Campers and outdoor customers in {country} need a fire starter they can rely on in wind and damp: one that lights first time, burns long enough to get the kindling going, and packs light.",
    "pit": "Fire pits and long patio evenings are a growing part of {country}'s outdoor season, and the fire starter is often what decides whether the evening starts quickly or not at all.",
    "general": "I came across {company} while mapping fire-starter buyers in {country}, and our range looked like a natural fit for the way you sell.",
}

_SEGMENT_ASK = {
    "hearth": "Which fire-starter formats and box sizes sell best alongside your stoves at the moment — and is private label part of your plans?",
    "bbq": "Which fire-starter formats sell best alongside your grills right now — and would a private-label version for next season be of interest?",
    "outdoor": "Which pack sizes work best for your camping customers — and is private label something you are exploring?",
    "pit": "Which fire-starter formats sell best alongside your fire pits — and would a private-label range for next season be of interest?",
    "general": "Which fire-starter formats and pack sizes sell best in your range — and is private label part of your plans?",
}

# 首封开发信禁用词：出现任何一个都判定为“不合规”，需重写（含主要目标语言，避免本地化后首封谈价/发目录）
_OUTREACH_BANNED = re.compile(
    r"\b(quote|quotation|price|prices|pricing|price\s*list|catalog|catalogue|brochure|discount|special\s+offer|order\s+now|place\s+an\s+order|moq\s+price)\b"
    r"|\b(preis|preise|preisliste|angebot|rabatt|katalog|sonderangebot)\b"
    r"|\b(prix|devis|tarif|tarifs|remise|réduction|reduction|catalogue|offre\s+spéciale)\b"
    r"|\b(precio|precios|presupuesto|cotización|cotizacion|descuento|catálogo|catalogo|oferta\s+especial)\b"
    r"|\b(preço|precos|preços|orçamento|orcamento|desconto|catálogo|catalogo|oferta\s+especial)\b"
    r"|\b(prezzo|prezzi|preventivo|sconto|catalogo|offerta\s+speciale)\b"
    r"|\b(prijs|prijzen|korting|catalogus|offerte)\b"
    r"|\b(cena|ceny|rabat|katalog|ofert[ay]?)\b"
    r"|\b(fiyat|fiyatlar|indirim|teklif|katalog|kampanya)\b"
    r"|\b(giá|báo\s*giá|giảm\s*giá|danh\s*mục|bảng\s*giá)\b"
    r"|\b(harga|diskon|katalog|penawaran|daftar\s*harga)\b"
    r"|(価格|値段|見積|見積書|割引|カタログ|価格表|キャンペーン)"
    r"|(가격|견적|견적서|할인|카탈로그|단가|프로모션)"
    r"|(سعر|أسعار|عرض\s*سعر|خصم|كتالوج|قائمة\s*الأسعار|عرض\s*خاص)"
    r"|(цена|цены|прайс|скидк|каталог|коммерческое\s+предложение)"
    r"|(ราคา|ส่วนลด|แคตตาล็อก|โปรโมชัน)"
    r"|(价格|报价|价目表|目录|折扣|促销|优惠)",
    re.I,
)

_GREETING_OK = re.compile(
    r"^(hi|hello|dear|good\s+(morning|afternoon|day|evening))\b"
    r"|^(hallo|guten\s+tag|sehr\s+geehrte|sehr\s+geehrter)\b"
    r"|^(bonjour|madame|monsieur|chère|cher)\b"
    r"|^(hola|estimad[oa]|buenos\s+d[ií]as|buenas)\b"
    r"|^(olá|ola|prezad[oa]|bom\s+dia)\b"
    r"|^(buongiorno|gentile|egregio|spett\.le)\b"
    r"|^(geachte|beste|goedendag|beste)\b"
    r"|^(dzień\s+dobry|szanowni|szanowny)\b"
    r"|^(merhaba|sayın|sayin)\b"
    r"|^(xin\s+chào|xin\s+chao|kính\s+gửi|kinh\s+gui)\b"
    r"|^(halo|yth\.?|kepada)\b"
    r"|^(こんにちは|拝啓|お世話になっております|ご担当者様|.*様)"
    r"|^(안녕하세요|안녕하십니까|.*담당자님)"
    r"|^(مرحب|السلام\s+عليكم|حضرة|السيد|السيدة)"
    r"|^(здравствуйте|уважаем|добрый\s+день)"
    r"|^(เรียน|สวัสดี)"
    r"|^(您好|尊敬的|你好|贵司|.*团队)",
    re.I,
)


def outreach_lang_min_chars(lang: str) -> int:
    """按语言给正文最小信息量下限：拉丁语系同英文，中日韩/阿语等字符密度高，按较短字符数校验。"""
    return 220 if (lang or "en") in ("en", "de", "fr", "es", "pt", "it", "nl", "pl", "tr", "vi", "id") else 120


def outreach_segment(company: str, industry: str, match_products: str = "") -> str:
    """按客户主营归到 5 个场景，决定开发信开场白。壁炉/柴火炉/木柴类优先归 hearth（即使匹配品类里带 charcoal）。"""
    kw_all = f"{company} {industry} {match_products}".lower()
    kw_ind = f"{company} {industry}".lower()

    def _any(words, text):
        return any(k in text for k in words)

    _PIT = ("fire pit", "firepit", "fire-pit", "火坑", "火盆")
    _HEARTH = ("壁炉", "hearth", "fireplace", "stove", "chimney", "log burner", "firewood", "木柴", "燃料")
    _BBQ = ("bbq", "grill", "barbecue", "烧烤", "charcoal", "smoker")
    _OUT = ("camp", "露营", "outdoor", "户外", "garden", "花园")
    if _any(_PIT, kw_all):
        return "pit"
    if _any(_HEARTH, kw_ind):
        return "hearth"
    if _any(_BBQ, kw_all):
        return "bbq"
    if _any(_OUT, kw_all):
        return "outdoor"
    if _any(_HEARTH, kw_all):
        return "hearth"
    return "general"


def outreach_subject(company: str, profile: dict = None, lang: str = "en") -> str:
    """首封开发信主题：英文沿用原格式，其它目标语言由 localization 给出当地语言模板。"""
    from . import localization
    name = (company or "").strip() or "your range"
    profile = profile or {}
    products = profile.get("_products") or []
    flagship = (products[0].get("name") if products and products[0].get("name") else "")
    myco = (profile.get("company") or "").strip()
    return localization.subject_for(name, flagship, myco, lang or "en")


_LEGAL_SUFFIX = re.compile(
    r"[\s,]+(Ltd\.?|Limited|GmbH|Inc\.?|Co\.?|Corp\.?|LLC|L\.L\.C\.?|AB|Oy|ApS|A/S|Pty\.?\s*Ltd\.?|S\.A\.?|S\.L\.?|B\.V\.?|NV|PLC|Pte\.?\s*Ltd\.?)[\s,.]*$",
    re.I,
)


def short_company_name(company: str) -> str:
    """去掉 Ltd / GmbH / Inc 等法律后缀，用于称呼（Hi Fireplace World team,）。"""
    s = (company or "").strip()
    for _ in range(3):
        n = _LEGAL_SUFFIX.sub("", s).strip(" ,.")
        if n == s:
            break
        s = n
    return s or (company or "").strip()


def _ascii_enough(txt: str) -> bool:
    s = (txt or "").strip()
    if not s:
        return False
    return len(re.findall(r"[\u4e00-\u9fff]", s)) * 3 <= len(s)


def compose_outreach_email(company: str, country: str = "", industry: str = "",
                           match_products: str = "", profile: dict = None) -> str:
    """本地确定性写手（首封开发信）：完全基于当前租户的企业画像与产品库生成，不套用其它客户品牌。
    规则：不谈报价/目录/折扣；以一个具体、好回答的需求问题收尾；只使用画像里提供的事实。"""
    profile = profile or {}
    company = (company or "there").strip()
    short = short_company_name(company)
    c_en = _COUNTRY_EN.get((country or "").strip(), (country or "").strip() or "your market")
    myco = (profile.get("company") or "").strip() or "our company"
    products = profile.get("_products") or []
    names = [str(x.get("name") or "").strip() for x in products if x.get("name")]
    flagship = products[0] if products else {}
    fs_name = str(flagship.get("name") or (names[0] if names else "")).strip() or "our core range"
    fs_desc = str(flagship.get("description") or "").strip()
    intro = str(profile.get("intro") or "").strip()
    certs = str(profile.get("certifications") or "").strip()
    factory = str(profile.get("factory") or "").strip()
    business = str(profile.get("business_model") or "").strip()
    website = str(profile.get("website") or "").strip()
    from . import localization
    _mkt = localization.market_of(country or "")
    _formal = _mkt.get("formality") in ("formal",)
    _close_word = "Kind regards," if _formal else "Best regards,"
    signature = (profile.get("signature") or "").strip()
    if not signature:
        who = (profile.get("contact_name") or "").strip()
        sig_lines = [_close_word]
        if who:
            sig_lines.append(who + ((" | " + profile.get("contact_role")) if profile.get("contact_role") else ""))
        sig_lines.append(myco)
        if website:
            sig_lines.append(re.sub(r"^https?://", "", website).strip("/"))
        signature = "\n".join(sig_lines)

    industry_en = industry if _ascii_enough(industry) else "your sector"
    match_en = match_products if _ascii_enough(match_products) else ""
    opening = (f"I am reaching out because {short} works in {industry_en} in {c_en}, and our range at {myco} "
               f"looks like a practical fit for what you offer" + (f" — especially around {match_en}" if match_en else "") + ".")
    if _ascii_enough(intro):
        about = intro if intro.endswith(".") else intro + "."
    else:
        about = (f"{myco} supplies {fs_name} to B2B buyers, wholesalers and private-label programmes, "
                 f"with a focus on consistent quality and reliable delivery.")
    if _ascii_enough(fs_desc):
        b1 = f"- {fs_name}: {fs_desc}"
    else:
        b1 = f"- {fs_name}: our core product line, supplied to B2B buyers and private-label programmes"
    if certs and _ascii_enough(certs):
        b2 = f"- Quality & compliance: {certs}"
    elif factory and _ascii_enough(factory):
        b2 = f"- Supply capability: {factory}"
    else:
        b2 = "- Consistent factory quality and export-ready packaging for wholesale buyers"
    if business and _ascii_enough(business):
        b3 = f"- Cooperation: {business} — flexible packaging and labelling options"
    else:
        b3 = "- Flexible cooperation: wholesale, OEM/ODM and private-label options"
    other = [n for n in names[1:4] if _ascii_enough(n)]
    if other:
        b3 += "; also available: " + ", ".join(other)
    ask = ("Which specifications and pack sizes sell best in your range at the moment — "
           "and is private label part of your plans?")
    lines = [
        (f"Dear {short} team," if _formal else f"Hi {short} team,"),
        "",
        opening,
        "",
        about,
        "",
        b1,
        b2,
        b3,
        "",
        ask,
        "",
        signature,
    ]
    if len("\n".join(lines)) < 360:
        # 画像资料较少时补充一句通用说明，保证信息量（仍不编造任何资质/数字）
        lines.insert(4, "We work closely with B2B buyers to match specifications, packaging and labelling to their market.")
    return "\n".join(lines)


def outreach_problem(body: str, lang: str = "en") -> str:
    """检查首封开发信是否达标（支持多语言称呼/标点与本地化禁用词）；返回空字符串表示通过，否则返回原因。"""
    s = (body or "").strip()
    if not _GREETING_OK.match(s):
        return "缺少称呼"
    if len(s) < outreach_lang_min_chars(lang):
        return "正文过短，信息量不足"
    if len(s) > 3000:
        return "正文过长，客户不会读完"
    if not any(ch in s for ch in ("?", "？", "؟")):
        return "结尾缺少需求提问"
    m = _OUTREACH_BANNED.search(s)
    if m:
        return f"首封出现报价/促销话术：{m.group(0)}"
    return ""


# ---------------- Apollo ----------------
class BaseApollo:
    def search(self, icp: dict, limit: int = 50, page: int = 1) -> list:
        raise NotImplementedError


class MockApollo(BaseApollo):
    """离线候选池（未接入实时 Apollo 时使用）：只含真实存在的海外买家。

    来源：① 已逐站核验的真实买家（real_buyers.py，「AI搜索」）；② 你在线索库手动录入的客户。
    不包含任何虚构的演示公司，避免清库后流水线又生成假客户。
    返回字段：company / website / flag / country / industry / match_products / score / status / source / email / email_source
    """
    def search(self, icp: dict, limit: int = 50, page: int = 1) -> list:
        from .real_buyers import REAL_BUYERS
        out, seen = [], set()

        def _dom(w):
            return str(w or "").strip().lower().replace("https://", "").replace("http://", "").strip("/").split("/")[0]

        # 内置真实买家池只适用于「火源/壁炉/烧烤/户外」行业；其它行业租户不做行业错配推送，仅从自己的线索库取候选
        fire_vertical = False
        try:
            from .db import connect, current_tenant_id
            if current_tenant_id():
                _c = connect()
                _pr = _c.execute("SELECT data FROM profile WHERE id=1").fetchone()
                _pp = _c.execute("SELECT name,description,category FROM products").fetchall()
                _c.close()
                _blob = ((_pr["data"] if _pr else "") + " " + " ".join(
                    f"{x['name'] or ''} {x['description'] or ''} {x['category'] or ''}" for x in _pp)).lower()
                fire_vertical = any(k in _blob for k in (
                    "fire starter", "firestarter", "firelighter", "fire starter", "firewood", "fire pit",
                    "fireplace", "hearth", "stove", "chimney", "bbq", "grill", "charcoal", "引火", "壁炉", "烧烤", "篝火", "木柴"))
        except Exception:
            fire_vertical = False
        for b in (REAL_BUYERS if fire_vertical else []):
            d = _dom(b.get("website"))
            if not d or d in seen:
                continue
            seen.add(d)
            out.append({"company": b["company"], "website": d, "flag": b.get("flag", "🌐"),
                        "country": b.get("country", ""), "industry": b.get("industry", ""),
                        "match_products": b.get("match", ""), "score": b.get("score", 0),
                        "status": b.get("status", "potential"), "source": "AI搜索",
                        "email": (b.get("email") or "").strip().lower(),
                        "email_source": b.get("email_source") or "",
                        "email_source_url": b.get("email_source_url") or ""})
        # 线索库中已有的真实客户（手动录入 / AI 搜索 / Apollo 导入）也纳入候选池
        try:
            from .db import connect
            conn = connect()
            rows = conn.execute(
                "SELECT company,website,flag,country,industry,match_products,score,status,source,email,email_source,email_source_url "
                "FROM leads WHERE website IS NOT NULL AND website<>'' ORDER BY id").fetchall()
            conn.close()
            for r in rows:
                d = _dom(r["website"])
                if not d or d in seen:
                    continue
                src = r["source"] if r["source"] in ("AI搜索", "Apollo", "manual") else "manual"
                # 手动录入的客户没有语义打分，按「强相关」默认 80 分参与比对；其余沿用库内分数
                sc = r["score"] if r["score"] is not None and int(r["score"] or 0) > 0 else (80 if src == "manual" else 60)
                seen.add(d)
                out.append({"company": r["company"], "website": d, "flag": r["flag"] or "🌐",
                            "country": r["country"] or "", "industry": r["industry"] or "",
                            "match_products": r["match_products"] or "", "score": int(sc),
                            "status": r["status"] or "potential", "source": src,
                            "email": (r["email"] or "").strip().lower(),
                            "email_source": r["email_source"] or "",
                            "email_source_url": r["email_source_url"] or ""})
        except Exception as e:
            log.warning(f"读取线索库候选池失败（仅使用内置真实买家池）：{e}")
        out.sort(key=lambda c: -(c.get("score") or 0))
        return out[:max(1, int(limit or 50))]


_APOLLO_REGION_ZH = {
    "北美": "North America", "美国": "United States", "加拿大": "Canada", "墨西哥": "Mexico",
    "欧洲": "Europe", "英国": "United Kingdom", "德国": "Germany", "法国": "France",
    "意大利": "Italy", "西班牙": "Spain", "荷兰": "Netherlands", "波兰": "Poland",
    "比利时": "Belgium", "瑞典": "Sweden", "澳大利亚": "Australia", "新西兰": "New Zealand",
    "日本": "Japan", "韩国": "South Korea", "新加坡": "Singapore", "东南亚": "Southeast Asia",
    "中东": "Middle East", "阿联酋": "United Arab Emirates", "沙特": "Saudi Arabia",
    "南美": "South America", "巴西": "Brazil",
}
_APOLLO_TERM_ZH = {
    "壁炉": "fireplace", "烧烤": "bbq", "户外": "outdoor", "引火": "fire starter",
    "火源": "fire starter", "木柴": "firewood", "木炭": "charcoal", "炉": "stove",
    "家居": "home", "五金": "hardware", "工具": "tools", "礼品": "gifts",
    "照明": "lighting", "厨具": "kitchenware", "园艺": "garden", "宠物": "pet",
    "服装": "apparel", "电子": "electronics", "包装": "packaging", "机械": "machinery",
}


def apollo_region_locations(region: str) -> list:
    """把企业画像里的中文地区描述转成 Apollo 可识别的英文地区名，避免原样传中文导致空结果。"""
    text = str(region or "").strip()
    if not text:
        return []
    out = []
    for part in re.split(r"[,，、;；/|+\n]+", text):
        part = part.strip()
        if not part:
            continue
        matched = False
        for zh, en in sorted(_APOLLO_REGION_ZH.items(), key=lambda x: -len(x[0])):
            if zh in part:
                matched = True
                if en and en not in out:
                    out.append(en)
        # 已经是英文或其它拉丁字母的地区名（如 US / Germany / EU）原样保留
        if not matched and not re.search(r"[\u4e00-\u9fff]", part):
            if part not in out:
                out.append(part)
    return out[:6]


def apollo_search_keyword(text: str) -> str:
    """把常见中文行业词映射为英文检索词；无法映射时保留原文交由 Apollo 判断，不编造关键词。"""
    raw = str(text or "").strip()
    if not raw:
        return ""
    if not re.search(r"[\u4e00-\u9fff]", raw):
        return raw[:120]
    hits = []
    for zh, en in _APOLLO_TERM_ZH.items():
        if zh in raw and en not in hits:
            hits.append(en)
    return (" ".join(hits) if hits else raw)[:120]


class RealApollo(BaseApollo):
    """企业填入自己的 Apollo API Key 后接入真实 Apollo 数据；Key 从租户配置读取，不落前端。"""
    def __init__(self, api_key: str = ""):
        self.api_key = (api_key or "").strip()

    def search(self, icp: dict, limit: int = 50, page: int = 1) -> list:
        import httpx
        key = self.api_key or os.getenv("APOLLO_API_KEY", "")
        if not key:
            # 闭环：RealApollo 绝不在无 Key 时静默降级到内置买家池（那会让用户误以为在用真实 Apollo）。
            # 需要买家池时由 get_apollo() 明确返回 MockApollo，并标 source=AI搜索/线索库。
            raise RuntimeError("Apollo 企业 API 未配置有效 Key，无法执行真实检索；请先在「邮箱搜索来源」配置并验证 Key")
        body = {"page": max(1, int(page or 1)), "per_page": max(1, min(100, int(limit or 50)))}
        keyword = apollo_search_keyword((icp or {}).get("industry") or "")
        if keyword:
            body["q_organization_keyword_tags"] = keyword[:120]
        else:
            # 没有行业画像时不能用空关键词拉全库；种子客户/企业简介至少提供一个检索锚点
            anchor = str((icp or {}).get("text") or "").strip()
            if not anchor:
                raise ValueError("请先在「基础信息」填写行业、产品或种子客户，再运行 Apollo 获客")
            body["q_organization_keyword_tags"] = anchor[:120]
        locations = apollo_region_locations((icp or {}).get("region") or "")
        if locations:
            body["organization_locations"] = locations
        resp = httpx.post("https://api.apollo.io/v1/mixed_people/search",
                          headers={"Content-Type": "application/json", "X-Api-Key": key},
                          json=body, timeout=30)
        resp.raise_for_status()
        data = resp.json() or {}
        # mixed_people/search 的企业结果在 accounts；people[].organization 也会带回企业资料。
        orgs = list(data.get("accounts") or data.get("organizations") or [])
        orgs += [p.get("organization") for p in (data.get("people") or []) if isinstance(p.get("organization"), dict)]
        out, seen = [], set()
        for o in orgs:
            domain = str(o.get("domain") or o.get("primary_domain") or "").strip().lower()
            domain = re.sub(r"^https?://", "", domain).split("/")[0].removeprefix("www.")
            company = str(o.get("name") or "").strip()
            if not domain or not company or domain in seen:
                continue
            seen.add(domain)
            # 行业字段缺失时保持为空，绝不把查询关键词回填成企业真实行业
            org_industry = str(o.get("industry") or o.get("industry_tag") or "").strip()
            blob = " ".join(str(o.get(k) or "") for k in (
                "name", "industry", "industry_tag", "keywords", "short_description", "seo_description", "description")).lower()
            terms = [t for t in re.split(r"[\s,/，、;；]+", keyword.lower()) if len(t) >= 2] or ([keyword.lower()] if keyword else [])
            industry_match = bool(keyword and (keyword.lower() in blob or any(t in blob for t in terms)))
            # 来源匹配分可解释：企业资料明确命中画像为强候选；字段缺失/未命中只作为潜在候选，需人工复核。
            score = 88 if industry_match else 70
            out.append({"company": company, "website": domain,
                        "flag": "🌐", "country": o.get("country") or o.get("country_code") or "",
                        "industry": org_industry,
                        "match_products": "", "score": score, "status": "potential" if score < 80 else "strong",
                        "source": "Apollo（企业 API）", "email": "",
                        "email_source": "", "email_source_url": ""})
        try:
            from .db import track_usage
            track_usage("apollo_search", len(out), "企业 Apollo API Key 搜索")
        except Exception:
            pass
        return out


def get_apollo() -> BaseApollo:
    """默认使用内置真实买家池；企业自有 Key 或平台共享 Key 即接入真实接口。"""
    key = apollo_server_key()
    if key:
        return RealApollo(key)
    provider = os.getenv("APOLLO_PROVIDER", "mock").lower()
    if provider == "apollo" and os.getenv("APOLLO_API_KEY"):
        return RealApollo(os.getenv("APOLLO_API_KEY", ""))
    return MockApollo()


def apollo_access_status() -> dict:
    """企业端可见的 Apollo 状态：只给布尔状态与企业自有 Key 掩码，平台共享 Key 一律不回显（含掩码）。"""
    cfg = apollo_config()
    env_ready = os.getenv("APOLLO_PROVIDER", "mock").lower() == "apollo" and bool(os.getenv("APOLLO_API_KEY"))
    platform_ready = False
    try:
        from . import platform_settings
        pcfg = platform_settings.get_config()
        platform_ready = bool(pcfg.get("apollo_enabled") and pcfg.get("apollo_api_key"))
    except Exception:
        pass
    configured = bool((cfg["enabled"] and cfg["api_key"]) or env_ready or platform_ready)
    reason = "" if configured else "未配置企业 Apollo API Key，且平台共享 Apollo 未启用"
    return {"configured": configured, "enabled": bool(cfg["enabled"]),
            "own_key": bool(cfg["api_key"]), "key_hint": cfg["key_hint"],
            "platform_available": platform_ready, "reason": reason}


class SourceVerifyError(RuntimeError):
    """数据源 Key 连通性验证失败（明确无效 / 额度耗尽 / 网络不可达）。"""

    def __init__(self, message: str, kind: str = "unknown"):
        super().__init__(message)
        self.kind = kind  # invalid | exhausted | network | unknown


def verify_email_source(source: str, api_key: str, timeout: float = 12.0) -> dict:
    """真实探测数据源 Key 是否可用；绝不凭字符串非空就判 configured。

    - Apollo: POST mixed_people/search（per_page=1），401/403=无效 Key，429=额度耗尽。
    - Hunter: GET /v2/account?api_key=，401/403=无效 Key。
    - 网络不可达/超时归类 network，由调用方决定"放行保存但提示"还是"拦截"。
    返回 {"ok": bool, "kind": str, "message": str, "latency_ms": int}。
    """
    import httpx
    source = str(source or "").strip().lower()
    key = (api_key or "").strip()
    if not key:
        raise SourceVerifyError("请先填写 API Key", "invalid")
    t0 = time.time()
    if source in ("snov", "zerobounce"):
        try:
            if source == "snov":
                from . import snov
                result = snov.verify_credentials(key, timeout=timeout)
            else:
                from . import email_verify
                result = email_verify.verify_credentials(key, timeout=timeout)
            return {"ok": True, "kind": "ok", "message": result["message"],
                    "latency_ms": int((time.time() - t0) * 1000)}
        except Exception as e:
            status = getattr(e, "status", 0)
            kind = "invalid" if status in (400, 401, 403) else ("exhausted" if status == 429 else "network")
            raise SourceVerifyError(str(e), kind)
    try:
        if source == "apollo":
            resp = httpx.post(
                "https://api.apollo.io/v1/mixed_people/search",
                headers={"Content-Type": "application/json", "X-Api-Key": key},
                json={"page": 1, "per_page": 1},
                timeout=httpx.Timeout(timeout, connect=min(6.0, timeout)),
            )
        elif source == "hunter":
            resp = httpx.get(
                "https://api.hunter.io/v2/account",
                params={"api_key": key},
                timeout=httpx.Timeout(timeout, connect=min(6.0, timeout)),
            )
        else:
            raise SourceVerifyError("该数据源不支持连通性测试", "unknown")
    except httpx.TimeoutException:
        raise SourceVerifyError("连接超时，未能验证 Key（网络问题）", "network")
    except SourceVerifyError:
        raise
    except Exception as e:
        raise SourceVerifyError("无法连接数据源：" + redact_error(e)[:120], "network")

    latency = int((time.time() - t0) * 1000)
    if resp.status_code in (401, 403):
        raise SourceVerifyError("API Key 无效或已过期（数据源返回 " + str(resp.status_code) + "）", "invalid")
    if resp.status_code == 429:
        raise SourceVerifyError("API Key 有效但额度已耗尽（数据源返回 429）", "exhausted")
    if resp.status_code < 200 or resp.status_code >= 300:
        raise SourceVerifyError("数据源返回异常状态 " + str(resp.status_code), "unknown")
    # Hunter 用 200 + errors 数组表达无效 Key
    if source == "hunter":
        try:
            payload = resp.json() or {}
            if payload.get("errors"):
                raise SourceVerifyError("API Key 无效：" + str(payload["errors"])[:120], "invalid")
        except SourceVerifyError:
            raise
        except Exception:
            pass
    return {"ok": True, "kind": "ok", "message": "连接成功，Key 有效", "latency_ms": latency}


def discover_with_llm(icp: dict, limit: int = 20, llm=None) -> list:
    """用企业当前配置的大模型发现潜在客户官网，返回待官网核验的候选。

    大模型只提供公司、官网和公开证据页，不生成邮箱；所有候选仍须经过官网公开邮箱抓取或 Hunter 核验。
    """
    from urllib.parse import urlparse
    llm = llm or get_llm()
    if isinstance(llm, MockLLM):
        raise RuntimeError("未配置可用的大模型通道")
    # 线索库已有域名不再向大模型重复索要，避免每次运行反复给同一批客户消耗额度
    excl_raw = (icp or {}).get("exclude_domains") if isinstance(icp, dict) else None
    exclude = set()
    for d in (excl_raw or []):
        d = str(d or "").strip().lower()
        d = re.sub(r"^https?://", "", d).split("/")[0].removeprefix("www.")
        if d:
            exclude.add(d)
    icp_view = {k: v for k, v in (icp or {}).items() if k != "exclude_domains"} if isinstance(icp, dict) else {}
    excl_line = ("\n已收录域名（不要重复推荐）：" + ", ".join(sorted(exclude)[:80])) if exclude else ""
    prompt = (
        f"你是 B2B 客户发现助手。根据下面的理想客户画像，找出最多 {max(1, min(50, int(limit or 20)))} 家真实存在的潜在客户企业。"
        "只输出严格 JSON 数组，不要 markdown。每项字段：company, website, country, industry, evidence_url, score。"
        "website 只写官网域名；evidence_url 写可公开访问的企业官网或公开企业信息页；score 为 0-100 的匹配分。"
        "不确定的字段填空，不要编造公司、网址或联系方式，尤其不要输出邮箱。\n\nICP：\n"
        + json.dumps(icp_view, ensure_ascii=False) + excl_line
    )
    raw = llm.generate(prompt, system="只输出合法 JSON 数组；只收录真实企业，不生成邮箱。")
    match = re.search(r"\[[\s\S]*\]", raw or "")
    if not match:
        raise ValueError("大模型未返回 JSON 数组")
    items = json.loads(match.group(0))
    if not isinstance(items, list):
        raise ValueError("大模型返回格式不正确")
    out, seen = [], set()
    for item in items:
        if not isinstance(item, dict):
            continue
        company = str(item.get("company") or "").strip()[:160]
        website = str(item.get("website") or "").strip().lower()
        website = re.sub(r"^https?://", "", website).split("/")[0].removeprefix("www.")
        evidence = str(item.get("evidence_url") or "").strip()
        try:
            host = (urlparse(website if "://" in website else "https://" + website).hostname or "").lower()
            ev_host = (urlparse(evidence).hostname or "").lower()
        except Exception:
            continue
        if not company or not re.match(r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$", host or "", re.I):
            continue
        if host in exclude:
            continue
        if _is_private_host(host) or host in seen or not evidence.startswith(("https://", "http://")) or not ev_host or _is_private_host(ev_host):
            continue
        seen.add(host)
        try:
            score = max(0, min(100, int(item.get("score") or 60)))
        except (TypeError, ValueError):
            score = 60
        out.append({"company": company, "website": host, "flag": "🌐",
                    "country": str(item.get("country") or "").strip()[:80],
                    "industry": str(item.get("industry") or icp.get("industry") or "").strip()[:120],
                    "match_products": "", "score": score, "status": "raw",
                    "source": "AI搜索（大模型）", "email": "", "email_source": "",
                    "email_source_url": "", "discovery_evidence_url": evidence})
        if len(out) >= max(1, min(50, int(limit or 20))):
            break
    return out


# ---------------- Email ----------------
def load_smtp_config() -> dict:
    """优先读取运行时在网页上填写并存入数据库的配置；无则回退环境变量。"""
    try:
        from .db import connect
        conn = connect()
        row = conn.execute("SELECT * FROM smtp_config WHERE id=1").fetchone()
        conn.close()
        if row and row["host"] and row["user_email"] and row["app_password"]:
            return {"host": row["host"], "port": int(row["port"] or 587),
                    "user": row["user_email"], "pwd": row["app_password"],
                    "from_name": row["from_name"] or "", "use_tls": bool(row["use_tls"]),
                    "provider": row["provider"] or "custom", "source": "runtime"}
    except Exception as e:
        log.warning(f"读取运行时 SMTP 配置失败: {e}")
    # 环境变量兜底：仅 1 号默认租户 & 非线上环境（防止平台/其它租户的发信邮箱被新租户误用）
    try:
        from .db import current_tenant_id
        _tid = current_tenant_id()
    except Exception:
        _tid = None
    if not is_cloud_runtime() and _tid in (None, 1) and os.getenv("SMTP_HOST") and os.getenv("SMTP_USER"):
        return {"host": os.getenv("SMTP_HOST"), "port": int(os.getenv("SMTP_PORT", "587")),
                "user": os.getenv("SMTP_USER"), "pwd": os.getenv("SMTP_PASS", ""),
                "from_name": os.getenv("SMTP_FROM_NAME", ""),
                "use_tls": os.getenv("SMTP_TLS", "1") != "0",
                "provider": "env", "source": "env"}
    return {}


_EMAIL_OK = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


def valid_email(s: str) -> bool:
    """基础邮箱格式校验（用于线索准入：没有合法邮箱的线索不收录）。"""
    s = (s or "").strip()
    if not s or len(s) > 120 or ".." in s:
        return False
    return bool(_EMAIL_OK.match(s))


# ---------------- 真实邮箱发现（只从公开页面抓取，绝不按域名猜测） ----------------
# 规则：收件邮箱必须来自客户官网真实公开页面（mailto / 页面正文 / 表单说明）或可靠来源
# （数据源提供、人工核实录入）。禁止按域名拼接 sales@ / info@ 等预测邮箱。
_EMAIL_FIND = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?)+")
_EMAIL_IMG_EXT = re.compile(r"\.(?:png|jpe?g|gif|webp|svg|css|js|json|ico|bmp|woff2?|ttf|eot)$", re.I)
_EMAIL_BAD_DOMAIN = re.compile(
    r"(?:^|\.)(?:example\.(?:com|org|net)|sentry\.io|sentry-next\.wixpress\.com|wixpress\.com|"
    r"domain\.com|yourdomain\.com|email\.com|youremail\.com|test\.com|localhost|invalid)$", re.I)
_EMAIL_BAD_LOCAL = re.compile(
    r"^(?:noreply|no-reply|no_reply|donotreply|do-not-reply|do_not_reply|postmaster|abuse|mailer-daemon|"
    r"webmaster|privacy|legal|dpo|gdpr|datenschutz|press|jobs|careers|unsubscribe)$", re.I)
_FREE_MAIL_DOMAINS = {"gmail.com", "googlemail.com", "yahoo.com", "hotmail.com", "outlook.com", "live.com",
                      "aol.com", "icloud.com", "mail.com", "gmx.de", "web.de", "qq.com", "163.com", "126.com"}
_EMAIL_LOCAL_PREF = ("sales", "info", "contact", "hello", "office", "enquir", "inquir", "service", "support",
                     "order", "einkauf", "bestellung", "kontakt", "vertrieb", "offers", "team", "mail", "admin")


def _decode_cfemail(hexstr: str) -> str:
    """解码 Cloudflare 邮件地址混淆（data-cfemail）。"""
    try:
        key = int(hexstr[:2], 16)
        return "".join(chr(int(hexstr[i:i + 2], 16) ^ key) for i in range(2, len(hexstr), 2))
    except Exception:
        return ""


def _is_good_email(em: str) -> bool:
    em = (em or "").strip().strip(".,;:()[]<>\"'").lower()
    if not em or len(em) > 120 or ".." in em or not valid_email(em):
        return False
    local, _, domain = em.partition("@")
    if _EMAIL_IMG_EXT.search(em) or _EMAIL_IMG_EXT.search(domain):
        return False
    if _EMAIL_BAD_DOMAIN.search(domain) or _EMAIL_BAD_LOCAL.match(local):
        return False
    if any(x in local for x in ("noreply", "no-reply", "donotreply")):
        return False
    return True


def extract_emails_from_html(html: str) -> list:
    """从真实网页 HTML 中提取公开邮箱：data-cfemail / mailto: / 页面正文。"""
    html = html or ""
    found = []
    for m in re.finditer(r'data-cfemail=["\']([0-9a-fA-F]{10,})["\']', html):
        em = _decode_cfemail(m.group(1)).strip().lower()
        if _is_good_email(em):
            found.append(em)
    text = (html.replace("&#64;", "@").replace("&commat;", "@").replace("&#x40;", "@")
                .replace("(at)", "@").replace("[at]", "@"))
    for m in re.finditer(r'mailto:\s*([^"\'\s<>?]+)', text, re.I):
        try:
            from urllib.parse import unquote
            raw = unquote(m.group(1)).split("?")[0].strip()
        except Exception:
            raw = m.group(1)
        for em in _EMAIL_FIND.findall(raw):
            em = em.strip(".,;:()[]<>\"'").lower()
            if _is_good_email(em):
                found.append(em)
    for em in _EMAIL_FIND.findall(text):
        em = em.strip(".,;:()[]<>\"'").lower()
        if _is_good_email(em):
            found.append(em)
    # 去重保序
    out, seen = [], set()
    for em in found:
        if em not in seen:
            seen.add(em)
            out.append(em)
    return out


def _email_rank(em: str, site_domain: str) -> tuple:
    local, _, domain = em.partition("@")
    same = 0 if domain == site_domain else (1 if domain.endswith("." + site_domain) else 2)
    pref = len(_EMAIL_LOCAL_PREF)
    for i, p in enumerate(_EMAIL_LOCAL_PREF):
        if local.startswith(p):
            pref = i
            break
    free = 1 if domain in _FREE_MAIL_DOMAINS else 0
    return (same, free, pref, len(em), em)


def _is_private_host(host: str) -> bool:
    """是否为内网 / 回环 / 链路本地 / 保留地址或本机主机名（用于出站抓取安全校验）。"""
    raw = (host or "").strip().lower()
    if raw.startswith("["):
        raw = raw[1:].split("]")[0]
    elif raw.count(":") == 1:
        raw = raw.split(":")[0]  # 兼容 host:port 写法
    raw = raw.split("%")[0]  # 去掉 IPv6 zone id
    if not raw:
        return True
    if raw in ("localhost", "127.0.0.1", "::1", "0.0.0.0") or raw.endswith((".local", ".localhost", ".internal")):
        return True
    try:
        ip = ipaddress.ip_address(raw)
        if ip.version == 6 and ip.ipv4_mapped is not None:
            return not ip.ipv4_mapped.is_global
        return not ip.is_global
    except ValueError:
        pass
    # 非标准数字写法（十进制整数 2130706433、0177.0.0.1、127.1 等）一律按内网处理
    if re.match(r"^(?:0x[0-9a-f]+|\d+)$", raw) or re.match(r"^[\d.]+$", raw):
        return True
    # 显式私有网段规则（保持可读性）
    if re.match(r"^(10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.|169\.254\.)", raw):
        return True
    return False


def private_fetch_allowed() -> bool:
    """仅本机开发 / 自动化测试显式设置 AL_ALLOW_PRIVATE_FETCH=1 时，才允许抓取内网 / 回环地址。
    默认（含本机经隧道公网暴露的场景）一律禁止访问内网地址，防止 SSRF。"""
    return (os.getenv("AL_ALLOW_PRIVATE_FETCH") or "").strip().lower() in ("1", "true", "yes", "on")


def _host_resolves_private(host: str) -> bool:
    """域名是否解析到内网 / 回环 / 保留地址（防 DNS 指向内网或重绑定）；解析失败返回 False。"""
    try:
        import socket
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except Exception:
        return False
    for info in infos or []:
        try:
            addr = str(info[4][0] or "").split("%")[0]
        except Exception:
            continue
        if addr and _is_private_host(addr):
            return True
    return False


def fetch_host_blocked(host: str) -> bool:
    """出站抓取前的目标地址校验：默认禁止内网 / 回环 / 保留地址及解析到这些地址的域名。"""
    if private_fetch_allowed():
        return False
    h = (host or "").strip().lower()
    if _is_private_host(h):
        return True
    try:
        ipaddress.ip_address(h)
        return False  # 合法公网 IP 字面量，无需再做 DNS 解析
    except ValueError:
        pass
    return _host_resolves_private(h)


def safe_http_get(client, url: str, max_redirects: int = 3):
    """手工逐跳校验并跟随重定向的 GET；任一跳命中内网 / 非法协议 / 循环时返回 None。"""
    from urllib.parse import urljoin, urlparse
    cur = str(url or "")
    for _ in range(max_redirects + 1):
        try:
            pu = urlparse(cur)
            host = (pu.hostname or "").lower()
        except Exception:
            return None
        if pu.scheme not in ("http", "https") or not host or fetch_host_blocked(host):
            return None
        try:
            r = client.get(cur)
        except Exception:
            return None
        if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
            cur = urljoin(str(r.url), r.headers.get("location") or "")
            continue
        return r
    return None


def _site_base(website: str) -> str:
    u = str(website or "").strip()
    if not u:
        return ""
    if not re.match(r"^https?://", u, re.I):
        hostpart = u.split("/")[0].split(":")[0].lower()
        scheme = "http" if _is_private_host(hostpart) else "https"
        u = scheme + "://" + u
    return u


EMAIL_SOURCE_DEFAULTS = {
    "website": {"label": "官网公开抓取", "mode": "system", "enabled": True},
    "manual": {"label": "人工录入", "mode": "system", "enabled": True},
    "apollo": {"label": "Apollo", "mode": "api_key", "enabled": True},
    "hunter": {"label": "Hunter.io", "mode": "api_key", "enabled": True},
    "snov": {"label": "Snov.io", "mode": "api_key", "enabled": True},
    "zerobounce": {"label": "ZeroBounce 邮箱验证", "mode": "api_key", "enabled": True},
}


def email_source_config(source: str) -> dict:
    """读取当前租户某个邮箱搜索来源的配置（Key 只留在服务端）。"""
    source = str(source or "").strip().lower()
    row = None
    try:
        from . import db
        conn = db.connect()
        row = conn.execute("SELECT api_key,enabled FROM email_source_config WHERE source=?", (source,)).fetchone()
        conn.close()
    except Exception:
        row = None
    d = EMAIL_SOURCE_DEFAULTS.get(source, {"label": source or "unknown", "mode": "api_key", "enabled": False})
    api_key = (row["api_key"] if row else "").strip()
    enabled = bool(row["enabled"]) if row else bool(d["enabled"])
    return {"source": source, "label": d["label"], "mode": d["mode"],
            "api_key": api_key, "enabled": enabled,
            "configured": bool(api_key), "key_hint": ("****" + api_key[-4:]) if api_key else ""}


def set_email_source_config(source: str, api_key: str = "", enabled: bool = True):
    """保存企业某来源的 Key/开关。"""
    source = str(source or "").strip().lower()
    if source not in EMAIL_SOURCE_DEFAULTS:
        raise ValueError("未知邮箱搜索来源：" + source)
    from . import db
    conn = db.connect()
    # 系统默认来源（官网公开抓取 / 人工录入）没有 Key 概念，任何传入的 Key 都不落库
    key = (api_key or "").strip() if EMAIL_SOURCE_DEFAULTS[source].get("mode") == "api_key" else ""
    conn.execute(
        "INSERT INTO email_source_config(source,api_key,enabled,updated_at) VALUES(?,?,?,?) "
        "ON CONFLICT(source) DO UPDATE SET api_key=excluded.api_key,enabled=excluded.enabled,updated_at=excluded.updated_at",
        (source, key, 1 if enabled else 0, db.now()))
    conn.commit(); conn.close()


def apollo_config() -> dict:
    """当前租户 Apollo 配置（企业自有 Key，仅服务端使用，不回显）。"""
    return email_source_config("apollo")


def apollo_server_key() -> str:
    """服务端实际用于 Apollo 检索的 Key：企业自有 Key 优先；否则用平台共享 Key。

    注意：此函数仅供服务端调用（get_apollo / find_email_via_apollo），
    返回的字符串绝不进入任何企业端可见的响应；平台共享 Key 的掩码也不回显给企业端。
    """
    cfg = apollo_config()
    if cfg["enabled"] and cfg["api_key"]:
        return cfg["api_key"]
    try:
        from . import platform_settings
        pcfg = platform_settings.get_config()
        if pcfg.get("apollo_enabled") and pcfg.get("apollo_api_key"):
            return pcfg["apollo_api_key"]
    except Exception:
        pass
    return ""


def find_email_via_apollo(website: str, timeout: float = 12.0) -> dict:
    """企业填入 Apollo Key 后按客户域名查询联系人邮箱（可靠数据源）；不预测邮箱。"""
    empty = {"email": "", "source_url": "", "source": "", "pages_tried": []}
    from urllib.parse import urlparse
    key = apollo_server_key()
    if not key:
        return empty
    base = _site_base(website)
    if not base:
        return empty
    try:
        host = (urlparse(base).hostname or "").lower().replace("www.", "")
    except Exception:
        return empty
    if _is_private_host(host) or not re.match(r"^[a-z0-9.-]+\.[a-z]{2,}$", host, re.I):
        return empty
    try:
        from .db import track_usage
        track_usage("apollo_email_search", 1, host)
    except Exception:
        pass
    try:
        import httpx
        resp = httpx.post("https://api.apollo.io/v1/mixed_people/search",
                          headers={"Content-Type": "application/json", "X-Api-Key": key},
                          json={"q_organization_domains": [host], "page": 1, "per_page": 5},
                          timeout=httpx.Timeout(timeout, connect=min(6.0, timeout)))
        if resp.status_code != 200:
            log.warning("Apollo 邮箱查询失败 domain=%s status=%s", host, resp.status_code)
            return empty
        data = resp.json() or {}
    except Exception as e:
        log.warning("Apollo 邮箱查询异常 domain=%s err=%s", host, e)
        return empty
    def _real_source_url(obj: dict) -> str:
        """从 Apollo 返回对象里提取真实可核验来源页；拿不到就返回空，绝不拼接伪装页。"""
        if not isinstance(obj, dict):
            return ""
        # Apollo people 常带 sources:[{url,...}] 或 linkedin_url；organization 可能带 website_url
        for src in (obj.get("sources") or []):
            if isinstance(src, dict):
                u = str(src.get("url") or "").strip()
                if u.startswith(("http://", "https://")):
                    return u[:500]
        for k in ("linkedin_url", "source_url", "website_url", "organization_url"):
            u = str(obj.get(k) or "").strip()
            if u.startswith(("http://", "https://")):
                return u[:500]
        return ""

    cands = []  # (verified, rank, email, real_source_url)
    for person in (data.get("people") or []):
        em = str(person.get("email") or "").strip().lower()
        status = str(person.get("email_status") or "").lower()
        if not _is_good_email(em):
            continue
        domain = em.partition("@")[2]
        if domain != host and not domain.endswith("." + host):
            continue
        verified = 0 if "verified" in status else 1
        cands.append((verified, _email_rank(em, host), em, _real_source_url(person)))
    if not cands:
        for org in (data.get("organizations") or []):
            em = str(org.get("email") or "").strip().lower()
            if _is_good_email(em) and em.partition("@")[2] == host:
                cands.append((1, _email_rank(em, host), em, _real_source_url(org)))
    if not cands:
        return empty
    cands.sort()
    best = cands[0]
    em, real_url = best[2], best[3]
    # 闭环：来源页只用 Apollo 真实返回的链接；没有就留空（下游会据此提示"来源页不可核验"），
    # 不再用拼接的 app.apollo.io 查询页冒充证据页。
    return {"email": em, "source_url": real_url,
            "source": "Apollo（企业 API）" if real_url else "Apollo（企业 API·来源页未返回）",
            "pages_tried": []}


_CHANNEL_KEYS = ("phone", "whatsapp", "linkedin", "contact_form")
_EMPTY_CHANNELS = {"phone": "", "whatsapp": "", "linkedin": "", "contact_form": "", "channel_source_url": ""}


def _norm_phone(raw: str) -> str:
    """只保留公开页面上真实出现的号码格式（+ 或 00 开头），不补全、不猜测区号。"""
    s = str(raw or "").strip()
    if not s:
        return ""
    s = re.sub(r"^tel:", "", s, flags=re.I).strip()
    s = re.sub(r"[^\d+]", "", s)
    if s.startswith("00"):
        s = "+" + s[2:]
    if not s.startswith("+"):
        return ""
    digits = re.sub(r"\D", "", s)
    if not (7 <= len(digits) <= 15):
        return ""
    return "+" + digits


def _extract_channels(html: str, page_url: str) -> dict:
    """从官网公开 HTML 中提取公开的联系方式（电话 / WhatsApp / LinkedIn / 联系表单页）。
    只读取页面上真实出现的链接与公开号码，不做任何推断或拼接。"""
    out = dict(_EMPTY_CHANNELS)
    if not html:
        return out
    # 1) tel: 链接里的公开电话（最可靠）；没有 tel: 链接时再看明确带国际区号格式的公开号码
    for m in re.finditer(r'href=["\']tel:([^"\']+)["\']', html, re.I):
        ph = _norm_phone(m.group(1))
        if ph:
            out["phone"] = ph
            break
    if not out["phone"]:
        for m in re.finditer(r"(?<![\d+])(?:\+|00)\d[\d\s\-().]{6,17}\d", re.sub(r"<[^>]+>", " ", html)):
            ph = _norm_phone(m.group(0))
            if ph:
                out["phone"] = ph
                break
    # 2) 公开 WhatsApp 链接（wa.me / api.whatsapp.com / web.whatsapp.com / whatsapp://）
    m = re.search(r"(?:wa\.me/|api\.whatsapp\.com/send\?phone=|web\.whatsapp\.com/send\?phone=|whatsapp://send\?phone=)(\+?\d[\d\s\-]{6,15})", html, re.I)
    if m:
        raw = re.sub(r"[^\d+]", "", m.group(1))
        digits = re.sub(r"\D", "", raw)
        if 7 <= len(digits) <= 15:
            out["whatsapp"] = "+" + digits
    # 3) LinkedIn 公开主页（优先公司页；只有个人页时保留个人页）
    links = []
    for m in re.finditer(r'href=["\'](https?://(?:[a-z]{2,3}\.)?linkedin\.com/(?:company|in|school|showcase)/[^"\'<> ]+)["\']', html, re.I):
        u = m.group(1).replace("&amp;", "&").split("?")[0].rstrip("/")
        if u and u not in links:
            links.append(u)
    if links:
        links.sort(key=lambda u: 0 if "/company/" in u.lower() else 1)
        out["linkedin"] = links[0][:200]
    # 4) 官网联系表单（页面上有表单，且带邮箱/留言/联系类字段）
    if re.search(r"<form\b", html, re.I) and re.search(
            r'type=["\']email["\']|<textarea\b|name=["\'][^"\']*(?:message|contact|enquir|inquir|email|subject|comment)|id=["\'][^"\']*(?:message|contact|enquir|inquir|email)',
            html, re.I):
        out["contact_form"] = (page_url or "")[:300]
    if any(out[k] for k in _CHANNEL_KEYS):
        out["channel_source_url"] = (page_url or "")[:300]
    return out


def _merge_channels(acc: dict, new: dict, page_url: str):
    """把新页面提取到的联系方式合并进累计结果：先到先得，LinkedIn 公司页优先于个人页。"""
    for k in _CHANNEL_KEYS:
        v = (new or {}).get(k) or ""
        if not v:
            continue
        if not acc.get(k):
            acc[k] = v
            if not acc.get("channel_source_url"):
                acc["channel_source_url"] = (page_url or "")[:300]
        elif k == "linkedin" and "/in/" in acc.get(k, "").lower() and "/company/" in v.lower():
            acc[k] = v
            acc["channel_source_url"] = (page_url or "")[:300]


def find_public_email(website: str, timeout: float = 6.0, max_pages: int = 4) -> dict:
    """默认系统数据获取方式：先抓官网公开页面；官网抓不到时可选地用企业配置的 Apollo 数据源兜底。
    返回 {email, source_url, source, pages_tried, phone, whatsapp, linkedin, contact_form, channel_source_url}；
    找不到邮箱时 email 为空 —— 绝不按域名猜测；非邮箱联系方式同样只来自官网公开页面。"""
    web_cfg = email_source_config("website")
    res = (_find_public_email_on_site(website, timeout=timeout, max_pages=max_pages)
           if web_cfg["enabled"] else
           {"email": "", "source_url": "", "source": "", "pages_tried": [], **_EMPTY_CHANNELS})
    if res.get("email"):
        if res.get("pages_tried"):
            try:
                from .db import track_usage
                track_usage("web_email_search", 1, str(website or "")[:120])
            except Exception:
                pass
        return res
    hit = find_email_via_apollo(website, timeout=timeout + 2)
    if hit.get("email"):
        hit["pages_tried"] = res.get("pages_tried") or []
        for k, v in _EMPTY_CHANNELS.items():
            hit.setdefault(k, res.get(k, v) if k != "channel_source_url" else res.get(k, v))
        return hit
    for k, v in _EMPTY_CHANNELS.items():
        res.setdefault(k, v)
    return res


def _find_public_email_on_site(website: str, timeout: float = 6.0, max_pages: int = 4) -> dict:
    """抓取客户官网真实公开页面（首页 + 联系/关于/Impressum 页），提取页面上公开的邮箱。"""
    from urllib.parse import urljoin, urlparse
    base = _site_base(website)
    if not base:
        return {"email": "", "source_url": "", "source": "", "pages_tried": []}
    try:
        parsed = urlparse(base)
    except Exception:
        return {"email": "", "source_url": "", "source": "", "pages_tried": []}
    host = (parsed.hostname or "").lower()
    is_ip = bool(re.match(r"^\d{1,3}(\.\d{1,3}){3}$", host))
    if parsed.scheme not in ("http", "https") or not (is_ip or re.match(r"^[a-z0-9.-]+\.[a-z]{2,}$", host, re.I)):
        return {"email": "", "source_url": "", "source": "", "pages_tried": []}
    if fetch_host_blocked(host):
        return {"email": "", "source_url": "", "source": "", "pages_tried": []}
    site_domain = host.replace("www.", "")
    root = f"{parsed.scheme}://{parsed.netloc}"
    pages_tried, tried = [], set()
    found = []  # (email, page_url)
    channels = dict(_EMPTY_CHANNELS)
    try:
        import httpx
    except Exception:
        return {"email": "", "source_url": "", "source": "", "pages_tried": [], **channels}
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,de;q=0.8",
    }
    timeout_obj = httpx.Timeout(timeout, connect=min(4.0, timeout))

    def fetch(client, u):
        if u in tried or len(tried) >= max_pages + 2:
            return None
        tried.add(u)
        pages_tried.append(u)
        r = safe_http_get(client, u)
        if r is None or r.status_code >= 400:
            return None
        ct = (r.headers.get("content-type") or "").lower()
        if ct and ("html" not in ct and "text" not in ct and "xml" not in ct):
            return None
        return (str(r.url), r.text[:600000])

    def collect(page_url, html):
        for em in extract_emails_from_html(html):
            found.append((em, page_url))
        try:
            _merge_channels(channels, _extract_channels(html, page_url), page_url)
        except Exception:
            pass

    with httpx.Client(headers=headers, follow_redirects=False, timeout=timeout_obj) as client:
        home = fetch(client, base)
        if not home:
            return {"email": "", "source_url": "", "source": "", "pages_tried": pages_tried, **channels}
        final_url, html = home
        collect(final_url, html)
        # 首页已抓到优先联系邮箱 → 直接返回（省时；公开电话/WhatsApp/LinkedIn/表单已从首页一并提取）
        good = [x for x in found if _email_rank(x[0], site_domain)[0] <= 1 and _email_rank(x[0], site_domain)[2] < 12]
        if good:
            best = sorted(good, key=lambda x: _email_rank(x[0], site_domain))[0]
            return {"email": best[0], "source_url": best[1], "source": "官网公开抓取", "pages_tried": pages_tried, **channels}

        # 从首页找「联系/关于/Impressum」等内页链接
        links = []
        try:
            for m in re.finditer(r'href=["\']([^"\']+)["\']', html, re.I):
                href = m.group(1).strip()
                if not href or href.startswith(("mailto:", "tel:", "javascript:", "#")):
                    continue
                u = urljoin(final_url, href)
                try:
                    pu = urlparse(u)
                except Exception:
                    continue
                p_host = (pu.hostname or "").lower().replace("www.", "")
                if pu.scheme not in ("http", "https") or p_host != site_domain:
                    continue
                path = (pu.path or "").strip("/").lower()
                if not path or re.search(r"\.(?:png|jpe?g|gif|webp|svg|css|js|pdf|zip|mp4|ico)$", path):
                    continue
                if re.search(r"contact|kontakt|impressum|about|ueber-uns|uber-uns|contatti|contacto|contate|nosotros|quienes|company|legal-notice|privacy", path):
                    score = 0 if re.search(r"contact|kontakt|contatti|contacto|contate", path) else (
                        1 if "impressum" in path else (3 if "privacy" in path or "legal" in path else 2))
                    clean = f"{pu.scheme}://{pu.netloc}{pu.path}"
                    if clean.rstrip("/") != final_url.rstrip("/"):
                        links.append((score, clean))
        except Exception:
            pass
        links.sort(key=lambda x: x[0])
        cand = []
        for _, u in links:
            if u not in cand:
                cand.append(u)
            if len(cand) >= max(2, max_pages - 1):
                break
        # 首页没找到可用内页链接时，再尝试行业通用联系页路径（只会访问公开页面，不推测邮箱）
        if not cand:
            for pth in ("/contact", "/contact-us", "/about", "/impressum", "/kontakt", "/pages/contact"):
                cand.append(root + pth)
        for u in cand[:max(1, max_pages - 1)]:
            page = fetch(client, u)
            if page:
                collect(*page)

    if found:
        best = sorted(found, key=lambda x: _email_rank(x[0], site_domain))[0]
        return {"email": best[0], "source_url": best[1], "source": "官网公开抓取", "pages_tried": pages_tried, **channels}
    return {"email": "", "source_url": "", "source": "", "pages_tried": pages_tried, **channels}


def is_predicted_email_source(src: str) -> bool:
    s = str(src or "")
    return ("推测" in s) or ("按域名" in s) or ("猜测" in s)


class BaseEmail:
    def send(self, to: str, subject: str, body: str, html: str = "") -> dict:
        raise NotImplementedError


class MockEmail(BaseEmail):
    def send(self, to: str, subject: str, body: str, html: str = "") -> dict:
        return {"ok": True, "provider": "mock", "to": to,
                "message": "邮件发送已模拟（未真实投递）。配置发信邮箱后即可真实投递。"}


class SMTPEmail(BaseEmail):
    def __init__(self, cfg: dict):
        import smtplib
        self.smtplib = smtplib
        self.cfg = cfg

    def send(self, to: str, subject: str, body: str, html: str = "") -> dict:
        from email.mime.multipart import MIMEMultipart
        from email.mime.text import MIMEText
        from email.utils import formataddr
        cfg = self.cfg
        host, port = cfg["host"], int(cfg["port"])
        user, pwd = cfg["user"], cfg["pwd"]

        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        from_name = cfg.get("from_name") or user.split("@")[0]
        msg["From"] = formataddr((from_name, user))
        msg["To"] = to
        # plain 兜底 + HTML 图文正文
        msg.attach(MIMEText(body or "请查看 HTML 版本。", "plain", "utf-8"))
        if html:
            msg.attach(MIMEText(html, "html", "utf-8"))

        last_err = None
        # 587 -> STARTTLS；465 -> 隐式 SSL；认证类错误不重试其它端口（重试无意义且会拖慢）
        port_attempts = [port]
        alt = 465 if port == 587 else 587
        if alt not in port_attempts:
            port_attempts.append(alt)
        for p in port_attempts:
            try:
                if p == 465:
                    s = self.smtplib.SMTP_SSL(host, p, timeout=12)
                else:
                    s = self.smtplib.SMTP(host, p, timeout=12)
                    s.starttls()
                with s:
                    s.login(user, pwd)
                    s.send_message(msg)
                return {"ok": True, "provider": "smtp", "to": to, "port": p,
                        "config": cfg.get("provider", "custom")}
            except self.smtplib.SMTPAuthenticationError as e:
                raw = ""
                try:
                    raw = e.smtp_error.decode("utf-8", "ignore") if isinstance(e.smtp_error, bytes) else str(e.smtp_error)
                except Exception:
                    raw = str(e)
                low = raw.lower()
                if "basic authentication is disabled" in low or "smtpauth" in low or "5.7.139" in raw or "smtpclientauthentication" in low:
                    hint = ("邮箱服务商已停用「账号密码/授权码」基础认证。outlook.com / Microsoft 365 邮箱现已强制 OAuth2，"
                            "请在「发信设置」使用「连接 Outlook 邮箱（OAuth2 授权）」，或改用 Gmail / QQ 邮箱的应用专用密码。")
                elif "5.7.8" in raw or "authentication unsuccessful" in low:
                    hint = "授权码/应用专用密码不正确或已失效，请重新生成后再试。"
                else:
                    hint = "邮箱认证失败，请核对邮箱地址与授权码。"
                raise RuntimeError(f"SMTP 登录被拒（{raw[:180]}）。{hint}")
            except Exception as e:
                last_err = e
                log.warning(f"SMTP 端口 {p} 发送失败: {e}")
        raise RuntimeError(f"SMTP 发送失败（已尝试 {port_attempts}）：{last_err}")


class OutlookOAuthEmail(BaseEmail):
    """Outlook / Microsoft 账号 OAuth2 发信（Microsoft Graph sendMail，支持 HTML 图文）。"""
    def send(self, to: str, subject: str, body: str, html: str = "") -> dict:
        from . import oauth_outlook
        return oauth_outlook.send_mail(to, subject, body, html)


def get_email() -> BaseEmail:
    # 1) 优先 Outlook OAuth2（微软已停用 outlook.com 的基础认证，OAuth 是唯一长期可用路径）
    try:
        from . import oauth_outlook
        if oauth_outlook.is_connected():
            return OutlookOAuthEmail()
    except Exception as e:
        log.warning(f"Outlook OAuth 检查失败: {e}")
    # 2) 通用 SMTP（Gmail / QQ / 163 / 企业邮箱等仍支持授权码的服务商）
    cfg = load_smtp_config()
    if cfg and cfg.get("host") and cfg.get("user") and cfg.get("pwd"):
        try:
            return SMTPEmail(cfg)
        except Exception as e:
            log.warning(f"SMTP 初始化失败，回退 Mock: {e}")
    return MockEmail()


# ---------------- 站点抓取 ----------------
class SiteCrawler:
    """抓取目标官网，提取产品关键词/价位线索（Mock 优先，可接真实 HTTP）。"""
    def crawl(self, url: str) -> dict:
        # 真实抓取留作扩展点：httpx.get(url) + BeautifulSoup 解析
        return {"url": url, "products_detected": 6, "price_median": "mid",
                "notes": "站点结构完整，含 6 大品类", "provider": "mock"}
