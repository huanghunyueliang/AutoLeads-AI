"""AI 使用额度：试用账户每项功能至少可体验一次，订阅账户按订阅配额使用。

规则（针对配置了 ai_trial_limit > 0 的企业）：
- 每次成功的大模型调用记 1 次用量（usage_log kind=ai_call，detail=feat:<key>）；
- AI 自动搜索发现客户（discovery）与 ICP 画像（icp）分开计项，各占一次额度，试用保底按 8 项功能计算；
- 用量按「当前订阅周期」统计：租户 tenants.ai_period_start 之后（兑换授权码 / 平台重置用量后重新开始）；
- 试用账户（从未正式开通）：有效额度至少为 AI 功能总数，保证每个功能都能至少用一次；
- 订阅账户（含已到期）：严格按授权码 / 管理端分配的周期额度使用，不再套用试用保底；
- 调用前检查（仅试用账户）：扣除本次后，剩余次数必须 >= 尚未体验过的其它功能数量，避免提前用完试用机会；
- 某个功能已经体验过后仍可继续使用，但试用账户始终为尚未体验的功能预留次数；
- 订阅账户（含已到期 / 已分配小额额度）：不套用上述预留，只要本周期还有剩余次数即可用于任意 AI 功能；
- 额度用完后，明确需要 AI 的入口会提示；流水线/开发信/回复分析等会自动降级到本地规则，不阻断主流程；
- 企业配置自己的 API Key 后不限次数（且不受订阅额度约束）；
  平台系统 Key（服务商不限 DeepSeek）计入企业 AI 次数；平台后台把上限设为 0 时也视为不限次数。

平台管理端通过 snapshot(tenant_id) 在不切换租户上下文的情况下核算某企业用量。
"""
from . import db

# 需要调用大模型的功能清单（key, 页面展示名称）
FEATURES = [
    ("profile", "AI 生成企业基础信息"),
    ("icp", "AI 拆解客户画像 / ICP"),
    ("discovery", "AI 自动搜索发现客户"),
    ("prospect_research", "AI 找客户与官网证据核验"),
    ("lead_analysis", "AI 客户深度分析"),
    ("outreach", "AI 撰写首封开发信"),
    ("prospect_mail", "AI 编排图文开发信"),
    ("reply_intent", "AI 判断客户回复意向"),
    ("reply_draft", "AI 起草回复邮件"),
    ("followup", "AI 生成跟进话术"),
]
KEYS = [k for k, _ in FEATURES]
LABELS = dict(FEATURES)
DEFAULT_LIMIT = 10

# 兼容旧版用量明细（之前 track_usage 写入的 detail）
_LEGACY = {
    "profile/ai-generate": "profile",
    "pipeline/icp": "icp",
    "outreach_body": "outreach",
    "reply/intent": "reply_intent",
    "reply/draft": "reply_draft",
    "crm/script": "followup",
}


def _feature_from_detail(detail: str) -> str:
    d = (detail or "").strip()
    if d.startswith("feat:"):
        key = d[5:].strip()
        return key if key in LABELS else ""
    if d in _LEGACY:
        return _LEGACY[d]
    if d in LABELS:
        return d
    return ""


def _tenant_row(tid=None):
    """读取租户在主库的关键额度字段；失败返回 None。"""
    if tid is None:
        try:
            tid = db.current_tenant_id()
        except Exception:
            tid = None
    if not tid:
        return None
    try:
        m = db.master_connect()
        row = m.execute("SELECT id,code,name,plan,status,ai_trial_limit,ai_period_start,"
                        "subscription_started_at,subscription_expires_at,last_reminder_at "
                        "FROM tenants WHERE id=?", (int(tid),)).fetchone()
        m.close()
        return dict(row) if row else None
    except Exception:
        return None


def _has_own_page_key(tid: int) -> bool:
    """正式订阅企业是否配置了自有 Key；试用账户的历史自有配置不生效。"""
    if not own_key_allowed(_tenant_row(tid)):
        return False
    try:
        conn = db.tenant_connect(int(tid))
        row = conn.execute("SELECT provider,api_key FROM llm_config WHERE id=1").fetchone()
        conn.close()
        if not row:
            return False
        prov = (row["provider"] or "").strip().lower()
        key = (row["api_key"] or "").strip()
        # 与 services.OWN_KEY_PROVIDERS 保持一致（此处内联避免循环导入）
        own_providers = ("deepseek", "openai", "qwen", "doubao", "kimi", "glm", "custom")
        return prov in own_providers and bool(key)
    except Exception:
        return False


def account_type(row) -> str:
    """试用与订阅的配额边界：没有正式开通记录才算试用，已到期订阅也不回退试用。"""
    if not row:
        return "subscription"
    return "trial" if not str(row.get("subscription_started_at") or "").strip() and not str(row.get("subscription_expires_at") or "").strip() else "subscription"


def own_key_allowed(row=None) -> bool:
    """仅正式订阅企业可配置自有模型 Key；试用默认使用平台提供的系统 Key。"""
    row = row if row is not None else _tenant_row()
    return account_type(row) == "subscription"


def _limit_of(tid: int, row=None) -> int:
    """有效额度：试用至少覆盖全部 AI 功能；订阅严格按分配值；0 / 自有 Key 不限。"""
    row = row if row is not None else _tenant_row(tid)
    if not row:
        return 0
    try:
        n = int(row.get("ai_trial_limit") or 0)
    except (TypeError, ValueError):
        n = 0
    if n <= 0:
        return 0
    if _has_own_page_key(tid):
        return 0
    return max(n, len(KEYS)) if account_type(row) == "trial" else n


def tenant_limit():
    """当前租户的 AI 使用总次数上限；None 表示不限。"""
    tid = None
    try:
        tid = db.current_tenant_id()
    except Exception:
        tid = None
    if not tid:
        return None
    try:
        row = _tenant_row(tid)
        if not row:
            return None
        n = _limit_of(int(tid), row)
        return n if n > 0 else None
    except Exception:
        return None


def _usage_detail(tid=None, since: str = ""):
    """返回 (总次数, 已体验过的功能集合, 各功能次数明细)。since 非空时只统计该时间之后的用量。"""
    total, used, breakdown = 0, set(), {}
    if tid is None:
        try:
            tid = db.current_tenant_id()
        except Exception:
            tid = None
    if not tid:
        return 0, set(), breakdown
    try:
        conn = db.tenant_connect(int(tid))
        if since:
            rows = conn.execute("SELECT amount, detail FROM usage_log WHERE kind='ai_call' AND created_at>=?",
                                (since,)).fetchall()
        else:
            rows = conn.execute("SELECT amount, detail FROM usage_log WHERE kind='ai_call'").fetchall()
        conn.close()
    except Exception:
        return 0, set(), breakdown
    for r in rows:
        amt = max(0, int(r["amount"] or 0))
        total += amt
        k = _feature_from_detail(r["detail"])
        if k:
            used.add(k)
            breakdown[k] = breakdown.get(k, 0) + amt
    return total, used, breakdown


def _usage(tid=None, since: str = ""):
    total, used, _ = _usage_detail(tid, since)
    return total, used


def check(feature: str):
    """判断当前租户是否还能为 feature 调用一次大模型。返回 (allowed, reason)。"""
    key = feature if feature in LABELS else "prospect_mail"
    limit = tenant_limit()
    if limit is None:
        return True, ""
    tid = db.current_tenant_id()
    row = _tenant_row(tid)
    since = (row or {}).get("ai_period_start") or ""
    total, used = _usage(tid, since)
    remaining = max(0, limit - total)
    if remaining <= 0:
        kind = account_type(row)
        scope = "试用额度" if kind == "trial" else "本订阅周期额度"
        return False, (f"AI {scope}已用完（共 {limit} 次）。"
                       "试用账户可联系平台管理端增额或直接授权正式开通；"
                       "订阅账户请续费 / 申请管理端增额，也可在「AI 设置」填写企业自己的 API Key 继续使用。")
    # 只有试用账户（从未正式开通）才为尚未体验的功能预留次数；
    # 订阅账户按分配额度自主使用（小额额度时也允许反复使用同一功能），不再套用试用保底逻辑。
    if account_type(row) == "trial":
        unused_after = [k for k in KEYS if k not in used and k != key]
        if remaining - 1 < len(unused_after):
            return False, ("本次 AI 机会已为其它尚未体验的 AI 功能保留，"
                           "请先使用还未体验过的 AI 功能；也可联系平台管理端增额，"
                           "或在「AI 设置」填写企业自己的 API Key 继续使用。")
    return True, ""


def record(feature: str, amount: int = 1):
    """记录一次成功的 AI 调用（写入当前租户 usage_log）。失败不影响主流程。"""
    key = feature if feature in LABELS else "prospect_mail"
    try:
        conn = db.connect()
        conn.execute("INSERT INTO usage_log(kind,amount,detail,created_at) VALUES(?,?,?,?)",
                     ("ai_call", max(1, int(amount or 1)), f"feat:{key}", db.now_us()))
        conn.commit()
        conn.close()
    except Exception:
        pass


def _build_status(tid: int, row: dict) -> dict:
    limit = _limit_of(tid, row)
    since = (row or {}).get("ai_period_start") or ""
    total, used, breakdown = _usage_detail(tid, since)
    feats = []
    if limit <= 0:
        for k in KEYS:
            feats.append({"key": k, "label": LABELS[k], "used": k in used,
                          "count": breakdown.get(k, 0), "available": True})
        return {"unlimited": True, "limit": 0, "used": total, "remaining": None,
                "account_type": account_type(row), "period_start": since,
                "breakdown": breakdown, "features": feats}
    remaining = max(0, limit - total)
    is_trial = account_type(row) == "trial"
    for k in KEYS:
        if is_trial:
            unused_after = [x for x in KEYS if x not in used and x != k]
            available = remaining > 0 and (remaining - 1 >= len(unused_after))
        else:
            # 订阅账户：只要本周期还有剩余次数即可用于任意功能
            available = remaining > 0
        feats.append({"key": k, "label": LABELS[k], "used": k in used,
                      "count": breakdown.get(k, 0), "available": available})
    return {"unlimited": False, "limit": limit, "used": total, "remaining": remaining,
            "account_type": account_type(row), "period_start": since,
            "breakdown": breakdown, "features": feats}


def status() -> dict:
    """当前租户的 AI 使用额度状态（供页面展示 / 接口返回）。"""
    tid = None
    try:
        tid = db.current_tenant_id()
    except Exception:
        tid = None
    if not tid:
        return {"unlimited": True, "limit": 0, "used": 0, "remaining": None,
                "period_start": "", "breakdown": {}, "features": []}
    row = _tenant_row(tid)
    if not row:
        return {"unlimited": True, "limit": 0, "used": 0, "remaining": None,
                "period_start": "", "breakdown": {}, "features": []}
    return _build_status(int(tid), row)


def snapshot(tid: int) -> dict:
    """平台管理端核算指定企业的 AI 用量（不受当前请求租户上下文影响）。"""
    row = _tenant_row(tid)
    if not row:
        return {"unlimited": True, "limit": 0, "used": 0, "remaining": None,
                "period_start": "", "breakdown": {}, "own_key": False,
                "trial_limit": 0, "features": []}
    st = _build_status(int(tid), row)
    st["own_key"] = _has_own_page_key(int(tid))
    st["configured_limit"] = int(row.get("ai_trial_limit") or 0)
    st["trial_limit"] = st["configured_limit"]  # 兼容旧页面字段
    return st
