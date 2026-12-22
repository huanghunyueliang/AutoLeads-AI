"""平台共享大模型配置：注册企业默认使用管理端配置的系统 Key（服务商不限 DeepSeek）。

支持任意 OpenAI 兼容接口：DeepSeek / OpenAI / 通义千问 / 豆包 / Kimi / 智谱 GLM / 自定义网关。
对外通道标识保持 platform_deepseek（兼容既有 API 与租户配置），实际服务商由 provider 字段区分；
企业端统一显示为「平台默认模型」，不暴露具体 Key，也不限定某一家服务商。

配置优先级：
1. 主库 platform_settings 表 key=platform_llm（JSON，平台控制台保存）
2. 环境变量 PLATFORM_LLM_API_KEY / PLATFORM_LLM_BASE_URL / PLATFORM_LLM_MODEL / PLATFORM_LLM_PROVIDER
   兼容旧变量 PLATFORM_DEEPSEEK_API_KEY / PLATFORM_DEEPSEEK_BASE_URL / PLATFORM_DEEPSEEK_MODEL

健康状态：调用失败会进入短暂冷却（默认 5 分钟，期间由调用方降级本地规则，避免反复等待失效 Key），
并记录最近一次失败原因供平台控制台查看；平台重新保存配置或测试连接成功后立即恢复。

Key 只保存在服务端，任何接口只返回尾号 4 位；平台共享通道计入企业 AI 额度。
"""
import hashlib
import json
import os
import threading
import time

from . import db

SETTINGS_KEY = "platform_llm"
HEALTH_KEY = "platform_llm_health"

# 服务商预设：全部为 OpenAI 兼容接口，便于统一用一个客户端接入不同厂商
PROVIDERS = {
    "deepseek": {"label": "DeepSeek", "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat"},
    "openai": {"label": "OpenAI", "base_url": "https://api.openai.com/v1", "model": "gpt-4o-mini"},
    "qwen": {"label": "通义千问", "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1", "model": "qwen-plus"},
    "doubao": {"label": "豆包", "base_url": "https://ark.cn-beijing.volces.com/api/v3", "model": "doubao-pro-32k"},
    "kimi": {"label": "Kimi", "base_url": "https://api.moonshot.cn/v1", "model": "moonshot-v1-8k"},
    "glm": {"label": "智谱 GLM", "base_url": "https://open.bigmodel.cn/api/paas/v4", "model": "glm-4"},
    "custom": {"label": "自定义兼容接口", "base_url": "", "model": ""},
}
DEFAULT_PROVIDER = "deepseek"
DEFAULT_BASE_URL = PROVIDERS[DEFAULT_PROVIDER]["base_url"]
DEFAULT_MODEL = PROVIDERS[DEFAULT_PROVIDER]["model"]
FAIL_COOLDOWN = int(os.getenv("PLATFORM_LLM_FAIL_COOLDOWN", "300") or 300)


def provider_list() -> list:
    """可供平台控制台选择的服务商清单（含默认地址与模型）。"""
    return [{"key": k, "label": v["label"], "base_url": v["base_url"], "model": v["model"]}
            for k, v in PROVIDERS.items()]


def _infer_provider(base_url: str) -> str:
    """旧配置没有 provider 字段时，按接口地址推断服务商，保证平滑升级。"""
    u = (base_url or "").lower()
    if not u:
        return DEFAULT_PROVIDER
    if "deepseek" in u:
        return "deepseek"
    if "dashscope" in u or "qwen" in u or "aliyun" in u:
        return "qwen"
    if "volces" in u or "doubao" in u or "ark.cn" in u:
        return "doubao"
    if "moonshot" in u or "kimi" in u:
        return "kimi"
    if "bigmodel" in u or "zhipu" in u or "glm" in u:
        return "glm"
    if "openai.com" in u:
        return "openai"
    return "custom"


def provider_label(provider: str, base_url: str = "") -> str:
    """返回服务商中文名；未知服务商按接口地址推断。"""
    p = (provider or "").strip().lower() or _infer_provider(base_url)
    return PROVIDERS.get(p, {}).get("label") or ("自定义兼容接口" if p == "custom" else p)

_lock = threading.Lock()
_health_loaded = False
_health = {"fail_until": 0.0, "last_error": "", "last_error_at": "", "last_ok_at": ""}


def get_config() -> dict:
    """读取平台共享模型完整配置（含明文 Key，仅服务端内部使用）。"""
    cfg = {}
    try:
        m = db.master_connect()
        row = m.execute("SELECT value FROM platform_settings WHERE key=?", (SETTINGS_KEY,)).fetchone()
        m.close()
        if row and row["value"]:
            data = json.loads(row["value"] or "{}")
            if isinstance(data, dict):
                cfg = data
    except Exception:
        cfg = {}

    # 环境变量：通用名优先，兼容旧 DeepSeek 专用变量
    env_key = (os.getenv("PLATFORM_LLM_API_KEY") or os.getenv("PLATFORM_DEEPSEEK_API_KEY") or "").strip()
    env_base = (os.getenv("PLATFORM_LLM_BASE_URL") or os.getenv("PLATFORM_DEEPSEEK_BASE_URL") or "").strip()
    env_model = (os.getenv("PLATFORM_LLM_MODEL") or os.getenv("PLATFORM_DEEPSEEK_MODEL") or "").strip()
    env_provider = (os.getenv("PLATFORM_LLM_PROVIDER") or "").strip().lower()

    raw_base = (cfg.get("base_url") or env_base or "").strip().rstrip("/")
    prov = (cfg.get("provider") or env_provider or "").strip().lower()
    if not prov:
        prov = _infer_provider(raw_base)
    preset = PROVIDERS.get(prov, PROVIDERS["custom"])
    base_url = raw_base or preset["base_url"] or DEFAULT_BASE_URL
    model = (cfg.get("model") or env_model or "").strip() or preset["model"] or DEFAULT_MODEL
    api_key = (cfg.get("api_key") or env_key or "").strip()
    # 未配置 Key 时默认不启用，避免控制台显示“启用”但保存即报错
    enabled = cfg.get("enabled", bool(api_key))
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() not in ("0", "false", "no", "off")
    return {"provider": prov, "provider_label": provider_label(prov, base_url),
            "api_key": api_key, "base_url": base_url, "model": model, "enabled": bool(enabled),
            "updated_at": cfg.get("updated_at") or "", "updated_by": cfg.get("updated_by") or ""}


def _key_fp(key: str) -> str:
    return hashlib.sha256((key or "").encode("utf-8")).hexdigest()[:16]


def _config_fp(cfg: dict) -> str:
    """配置指纹：Key / 服务商 / 接口地址任一变化都视为新配置，立即解除冷却。"""
    raw = "|".join([str(cfg.get("provider") or ""), str(cfg.get("base_url") or ""), str(cfg.get("api_key") or "")])
    return _key_fp(raw)


def _load_health():
    global _health_loaded
    if _health_loaded:
        return
    _health_loaded = True
    try:
        m = db.master_connect()
        row = m.execute("SELECT value FROM platform_settings WHERE key=?", (HEALTH_KEY,)).fetchone()
        m.close()
        if row and row["value"]:
            data = json.loads(row["value"] or "{}")
            if isinstance(data, dict):
                _health.update({
                    "fail_until": float(data.get("fail_until") or 0),
                    "last_error": str(data.get("last_error") or ""),
                    "last_error_at": str(data.get("last_error_at") or ""),
                    "last_ok_at": str(data.get("last_ok_at") or ""),
                    "key_fp": str(data.get("key_fp") or ""),
                })
    except Exception:
        pass


def _save_health():
    try:
        m = db.master_connect()
        m.execute("INSERT INTO platform_settings(key,value) VALUES(?,?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (HEALTH_KEY, json.dumps(_health, ensure_ascii=False)))
        m.commit()
        m.close()
    except Exception:
        pass


def available() -> bool:
    """平台共享模型是否已启用并配置了 Key（配置层面，不限服务商）。"""
    c = get_config()
    return bool(c.get("enabled") and c.get("api_key"))


def cooling_down() -> bool:
    """最近调用失败是否仍在冷却期内（冷却期内不重复调用失效 Key）。"""
    c = get_config()
    with _lock:
        _load_health()
        if _health.get("fail_until", 0) and _health.get("key_fp") and _health.get("key_fp") != _config_fp(c):
            return False
        return bool(_health.get("fail_until", 0) and time.time() < _health["fail_until"])


def usable() -> bool:
    """当前是否可以尝试调用平台共享模型（已配置且不在失败冷却期）。"""
    return available() and not cooling_down()


def mark_failure(reason: str = ""):
    """记录一次平台共享模型调用失败，进入冷却期并持久化最近失败原因。"""
    c = get_config()
    now = time.time()
    with _lock:
        _load_health()
        _health.update({
            "fail_until": now + max(1, FAIL_COOLDOWN),
            "last_error": (reason or "调用失败")[:240],
            "last_error_at": db.now(),
            "key_fp": _config_fp(c),
        })
        _save_health()


def mark_success():
    """记录一次平台共享模型调用成功，清除冷却与最近失败。"""
    c = get_config()
    with _lock:
        _load_health()
        changed = bool(_health.get("fail_until") or _health.get("last_error"))
        _health.update({"fail_until": 0.0, "last_error": "", "last_error_at": "", "last_ok_at": db.now(),
                        "key_fp": _config_fp(c)})
        if changed or True:
            _save_health()


def reset_health():
    """平台修改了共享模型配置后重置健康状态（新 Key 立即生效，不再处于冷却期）。"""
    with _lock:
        _load_health()
        _health.update({"fail_until": 0.0, "last_error": "", "last_error_at": ""})
        _save_health()


def public_config() -> dict:
    """脱敏后的平台共享模型状态（供平台控制台展示，不暴露 Key）。"""
    c = get_config()
    key = c.get("api_key") or ""
    with _lock:
        _load_health()
        cool = bool(_health.get("fail_until", 0) and time.time() < _health["fail_until"]
                    and (not _health.get("key_fp") or _health.get("key_fp") == _config_fp(c)))
        last_error = _health.get("last_error") or "" if cool else ""
        last_error_at = _health.get("last_error_at") or "" if cool else ""
        last_ok_at = _health.get("last_ok_at") or ""
        fail_until = _health.get("fail_until", 0) if cool else 0
    return {"configured": bool(key), "available": bool(c.get("enabled") and key),
            "enabled": bool(c.get("enabled")), "api_key_set": bool(key),
            "api_key_masked": ("****" + key[-4:]) if key else "",
            "provider": c.get("provider") or DEFAULT_PROVIDER,
            "provider_label": c.get("provider_label") or provider_label(c.get("provider") or ""),
            "providers": provider_list(),
            "base_url": c.get("base_url") or DEFAULT_BASE_URL,
            "model": c.get("model") or DEFAULT_MODEL,
            "updated_at": c.get("updated_at") or "",
            "cooling_down": cool, "last_error": last_error, "last_error_at": last_error_at,
            "last_ok_at": last_ok_at,
            "cooldown_left_seconds": max(0, int(fail_until - time.time())) if cool else 0}


def save_config(api_key: str = "", base_url: str = "", model: str = "", enabled: bool = True,
                updated_by: str = "", provider: str = "") -> dict:
    """保存平台共享模型配置（服务商不限）。Key 留空 / 脱敏回传表示保留原 Key。

    provider 为空时按 base_url 推断；只换服务商不填地址 / 模型时自动套用该服务商预设。
    """
    old = get_config()
    key = (api_key or "").strip()
    if not key or key.startswith("****"):
        key = old.get("api_key") or ""
    prov = (provider or "").strip().lower()
    if not prov:
        prov = _infer_provider(base_url) if (base_url or "").strip() else (old.get("provider") or DEFAULT_PROVIDER)
    preset = PROVIDERS.get(prov, PROVIDERS["custom"])
    base = (base_url or "").strip().rstrip("/") or preset["base_url"] or DEFAULT_BASE_URL
    mdl = (model or "").strip() or preset["model"] or DEFAULT_MODEL
    data = {"provider": prov, "api_key": key, "base_url": base, "model": mdl, "enabled": bool(enabled),
            "updated_at": db.now(), "updated_by": updated_by or old.get("updated_by") or ""}
    m = db.master_connect()
    m.execute("INSERT INTO platform_settings(key,value) VALUES(?,?) "
              "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
              (SETTINGS_KEY, json.dumps(data, ensure_ascii=False)))
    m.commit()
    m.close()
    reset_health()
    return public_config()
