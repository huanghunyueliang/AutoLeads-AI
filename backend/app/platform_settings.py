"""平台全局运营设置（主库 platform_settings 表 key=platform_config）。

包含：站点名称、支持邮箱、登录页公告、自助注册开关、新注册 / 新开通企业默认配额，
以及平台共享 Apollo / Hunter 数据源 Key（只存主库，企业端绝不回显 Key 与掩码）。
供平台控制台「系统设置」维护，注册与开通企业时读取。
"""
import json
import re

from . import db

SETTINGS_KEY = "platform_config"
DEFAULTS = {
    "site_name": "AutoLeads AI",
    "support_email": "",
    "announcement": "",
    "registration_enabled": True,
    "default_plan": "trial",
    "default_ai_limit": 10,
    "default_max_users": 10,
    "default_daily_send_limit": 0,
    "hunter_enabled": False,
    "hunter_api_key": "",
    "hunter_trial_limit": 1,
    "apollo_enabled": False,
    "apollo_api_key": "",
    "apollo_trial_limit": 1,
}
PLANS = ("trial", "standard", "pro")

# 套餐默认权益定义（可在管理端「订阅与授权 → 套餐设置」覆盖）。
# key 必须属于 PLANS（内置 3 档），权益参数可被配置；自定义显示名/价格/说明/排序用于展示。
PLAN_DEFS_DEFAULT = {
    "trial": {"name": "体验版", "ai_quota": 10, "max_users": 10, "daily_send_limit": 0,
              "price": "免费", "desc": "新企业默认试用，可体验核心 AI 能力", "enabled": True, "sort": 1},
    "standard": {"name": "标准版", "ai_quota": 300, "max_users": 30, "daily_send_limit": 0,
                 "price": "", "desc": "适合中小团队日常获客", "enabled": True, "sort": 2},
    "pro": {"name": "专业版", "ai_quota": 2000, "max_users": 100, "daily_send_limit": 0,
            "price": "", "desc": "适合规模化外贸团队", "enabled": True, "sort": 3},
}
PLAN_DEFS_KEY = "plan_defs"


def _to_int(v, default, lo, hi):
    try:
        n = int(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def get_plan_defs() -> dict:
    """返回套餐定义字典：内置 3 档打底，管理端配置覆盖同名档位的权益与展示信息。"""
    out = {k: dict(v) for k, v in PLAN_DEFS_DEFAULT.items()}
    try:
        m = db.master_connect()
        row = m.execute("SELECT value FROM platform_settings WHERE key=?", (SETTINGS_KEY,)).fetchone()
        m.close()
        if row and row["value"]:
            data = json.loads(row["value"] or "{}")
            defs = (data or {}).get(PLAN_DEFS_KEY)
            if isinstance(defs, dict):
                for k, v in defs.items():
                    if k in out and isinstance(v, dict):
                        out[k].update(v)
    except Exception:
        pass
    for k, d in out.items():
        d["key"] = k
        d["ai_quota"] = _to_int(d.get("ai_quota"), PLAN_DEFS_DEFAULT[k]["ai_quota"], 0, 100000000)
        d["max_users"] = _to_int(d.get("max_users"), PLAN_DEFS_DEFAULT[k]["max_users"], 0, 1000)
        d["daily_send_limit"] = _to_int(d.get("daily_send_limit"), 0, 0, 100000)
        d["enabled"] = bool(d.get("enabled", True))
        sort = _to_int(d.get("sort"), PLAN_DEFS_DEFAULT[k]["sort"], 0, 999)
        d["sort"] = sort
        d["name"] = str(d.get("name") or k)[:40]
        d["price"] = str(d.get("price") or "")[:40]
        d["desc"] = str(d.get("desc") or "")[:300]
    return out


def plan_keys() -> tuple:
    """当前可用于授权的套餐 key（内置 3 档，不受 enabled 影响以保证历史数据合法）。"""
    return PLANS


def plan_label(key: str) -> str:
    d = get_plan_defs().get(key or "") or {}
    return d.get("name") or (key or "")


def save_plan_defs(defs: dict) -> dict:
    """校验并持久化套餐定义；只允许覆盖内置 key 的权益字段。"""
    if not isinstance(defs, dict):
        raise ValueError("套餐配置格式不正确")
    clean = {}
    for k, v in defs.items():
        if k not in PLANS or not isinstance(v, dict):
            continue
        clean[k] = {
            "name": str(v.get("name") or k).strip()[:40] or k,
            "ai_quota": _to_int(v.get("ai_quota"), PLAN_DEFS_DEFAULT[k]["ai_quota"], 0, 100000000),
            "max_users": _to_int(v.get("max_users"), PLAN_DEFS_DEFAULT[k]["max_users"], 0, 1000),
            "daily_send_limit": _to_int(v.get("daily_send_limit"), 0, 0, 100000),
            "price": str(v.get("price") or "").strip()[:40],
            "desc": str(v.get("desc") or "").strip()[:300],
            "enabled": bool(v.get("enabled", True)),
            "sort": _to_int(v.get("sort"), PLAN_DEFS_DEFAULT[k]["sort"], 0, 999),
        }
    if not clean:
        raise ValueError("至少要配置一个套餐")
    m = db.master_connect()
    try:
        row = m.execute("SELECT value FROM platform_settings WHERE key=?", (SETTINGS_KEY,)).fetchone()
        cfg = {}
        if row and row["value"]:
            try:
                cfg = json.loads(row["value"] or "{}") or {}
            except Exception:
                cfg = {}
        if not isinstance(cfg, dict):
            cfg = {}
        cfg[PLAN_DEFS_KEY] = clean
        m.execute("INSERT INTO platform_settings(key,value) VALUES(?,?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (SETTINGS_KEY, json.dumps(cfg, ensure_ascii=False)))
        m.commit()
    finally:
        m.close()
    return get_plan_defs()


def get_config() -> dict:
    cfg = dict(DEFAULTS)
    try:
        m = db.master_connect()
        row = m.execute("SELECT value FROM platform_settings WHERE key=?", (SETTINGS_KEY,)).fetchone()
        m.close()
        if row and row["value"]:
            data = json.loads(row["value"] or "{}")
            if isinstance(data, dict):
                cfg.update(data)
    except Exception:
        pass
    cfg["registration_enabled"] = bool(cfg.get("registration_enabled", True))
    cfg["site_name"] = str(cfg.get("site_name") or DEFAULTS["site_name"])[:60]
    cfg["support_email"] = str(cfg.get("support_email") or "")[:120]
    cfg["announcement"] = str(cfg.get("announcement") or "")[:500]
    cfg["default_plan"] = cfg.get("default_plan") if cfg.get("default_plan") in PLANS else "trial"
    cfg["default_ai_limit"] = _to_int(cfg.get("default_ai_limit"), 10, 0, 100000)
    cfg["default_max_users"] = _to_int(cfg.get("default_max_users"), 10, 1, 1000)
    cfg["default_daily_send_limit"] = _to_int(cfg.get("default_daily_send_limit"), 0, 0, 100000)
    cfg["hunter_enabled"] = bool(cfg.get("hunter_enabled", False))
    cfg["hunter_api_key"] = str(cfg.get("hunter_api_key") or "").strip()
    cfg["hunter_trial_limit"] = _to_int(cfg.get("hunter_trial_limit"), 1, 0, 1000)
    cfg["apollo_enabled"] = bool(cfg.get("apollo_enabled", False))
    cfg["apollo_api_key"] = str(cfg.get("apollo_api_key") or "").strip()
    cfg["apollo_trial_limit"] = _to_int(cfg.get("apollo_trial_limit"), 1, 0, 1000)
    return cfg


def save_config(data: dict, operator: str = "") -> dict:
    cur = get_config()
    cfg = dict(cur)
    for k in ("site_name", "support_email", "announcement"):
        if k in data and data[k] is not None:
            cfg[k] = str(data[k]).strip()
    if "registration_enabled" in data and data["registration_enabled"] is not None:
        cfg["registration_enabled"] = bool(data["registration_enabled"])
    if "default_plan" in data and data["default_plan"]:
        if data["default_plan"] in PLANS:
            cfg["default_plan"] = data["default_plan"]
    for k, lo, hi in (("default_ai_limit", 0, 100000), ("default_max_users", 1, 1000),
                      ("default_daily_send_limit", 0, 100000), ("hunter_trial_limit", 0, 1000),
                      ("apollo_trial_limit", 0, 1000)):
        if k in data and data[k] is not None:
            cfg[k] = _to_int(data[k], cur[k], lo, hi)
    if "hunter_enabled" in data and data["hunter_enabled"] is not None:
        cfg["hunter_enabled"] = bool(data["hunter_enabled"])
    if "hunter_api_key" in data and data["hunter_api_key"] is not None:
        key = str(data["hunter_api_key"] or "").strip()
        if key and not key.startswith("****"):
            cfg["hunter_api_key"] = key
    if "apollo_enabled" in data and data["apollo_enabled"] is not None:
        cfg["apollo_enabled"] = bool(data["apollo_enabled"])
    if "apollo_api_key" in data and data["apollo_api_key"] is not None:
        key = str(data["apollo_api_key"] or "").strip()
        if key and not key.startswith("****"):
            cfg["apollo_api_key"] = key
    cfg["site_name"] = (cfg.get("site_name") or DEFAULTS["site_name"])[:60]
    cfg["support_email"] = (cfg.get("support_email") or "")[:120]
    cfg["announcement"] = (cfg.get("announcement") or "")[:500]
    m = db.master_connect()
    m.execute("INSERT INTO platform_settings(key,value) VALUES(?,?) "
              "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
              (SETTINGS_KEY, json.dumps(cfg, ensure_ascii=False)))
    m.commit()
    m.close()
    return cfg


def public_config() -> dict:
    """控制台展示用配置（平台共享 Key 仅返回尾号，绝不回显完整密钥）。

    仅平台管理端 `/api/platform/settings` 调用；企业端接口一律不返回平台共享 Key 的任何信息（含掩码）。
    """
    cfg = get_config()
    hkey = cfg.pop("hunter_api_key", "")
    cfg["hunter_key_hint"] = ("****" + hkey[-4:]) if hkey else ""
    cfg["hunter_key_set"] = bool(hkey)
    akey = cfg.pop("apollo_api_key", "")
    cfg["apollo_key_hint"] = ("****" + akey[-4:]) if akey else ""
    cfg["apollo_key_set"] = bool(akey)
    cfg["updated_by"] = ""
    cfg["plans"] = list(PLANS)
    cfg["plan_defs"] = get_plan_defs()
    return cfg


def site_config() -> dict:
    """登录页 / 公开接口可见的站点信息。"""
    cfg = get_config()
    return {
        "site_name": cfg["site_name"],
        "support_email": cfg["support_email"],
        "announcement": cfg["announcement"],
        "registration_enabled": cfg["registration_enabled"],
        "default_ai_limit": cfg["default_ai_limit"],
    }
