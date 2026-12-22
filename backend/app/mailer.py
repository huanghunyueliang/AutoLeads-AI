"""平台系统邮件发送（注册验证 / 找回密码 / 后台发送改密链接）。

配置来源优先级：
1. 平台控制台保存的系统邮件配置（主库 platform_settings 表 key=platform_smtp，JSON）
2. 环境变量 PLATFORM_SMTP_HOST / PLATFORM_SMTP_PORT / PLATFORM_SMTP_USER / PLATFORM_SMTP_PASS /
   PLATFORM_SMTP_FROM / PLATFORM_SMTP_FROM_NAME（兼容复用 SMTP_HOST 等）
未配置时进入「开发模式」：不真实发信，返回 ok=False, configured=False，由调用方把链接直接回传给页面，
方便本地与未配置邮件服务的环境完成验证/改密流程。
"""
import json
import logging
import os
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr

from . import db

log = logging.getLogger("autoleads.mailer")

SETTINGS_KEY = "platform_smtp"


def get_config() -> dict:
    """读取系统邮件配置；未配置返回空 dict。"""
    cfg = {}
    try:
        m = db.master_connect()
        row = m.execute("SELECT value FROM platform_settings WHERE key=?", (SETTINGS_KEY,)).fetchone()
        m.close()
        if row and row["value"]:
            data = json.loads(row["value"] or "{}")
            if isinstance(data, dict):
                cfg = data
    except Exception as e:
        log.warning(f"读取平台邮件配置失败：{e}")
    host = (cfg.get("host") or os.getenv("PLATFORM_SMTP_HOST") or os.getenv("SMTP_HOST") or "").strip()
    user = (cfg.get("user") or os.getenv("PLATFORM_SMTP_USER") or os.getenv("SMTP_USER") or "").strip()
    pwd = cfg.get("password")
    if pwd is None or pwd == "":
        pwd = os.getenv("PLATFORM_SMTP_PASS") or os.getenv("SMTP_PASS") or ""
    port = cfg.get("port") or os.getenv("PLATFORM_SMTP_PORT") or os.getenv("SMTP_PORT") or 587
    try:
        port = int(port)
    except (TypeError, ValueError):
        port = 587
    from_addr = (cfg.get("from_addr") or os.getenv("PLATFORM_SMTP_FROM") or user or "").strip()
    from_name = (cfg.get("from_name") or os.getenv("PLATFORM_SMTP_FROM_NAME")
                 or os.getenv("SMTP_FROM_NAME") or "AutoLeads AI").strip()
    if not host or not user or not pwd:
        return {}
    return {"host": host, "port": port, "user": user, "password": pwd,
            "from_addr": from_addr or user, "from_name": from_name}


def save_config(host: str, port: int, user: str, password: str, from_addr: str = "", from_name: str = ""):
    """保存平台系统邮件配置（仅平台超管可调用）。密码留空表示保留原密码。"""
    old = {}
    try:
        m = db.master_connect()
        row = m.execute("SELECT value FROM platform_settings WHERE key=?", (SETTINGS_KEY,)).fetchone()
        if row and row["value"]:
            old = json.loads(row["value"] or "{}")
    except Exception:
        old = {}
    finally:
        try:
            m.close()
        except Exception:
            pass
    if not password or password.startswith("****"):
        password = old.get("password") or ""
    data = {"host": (host or "").strip(), "port": int(port or 587), "user": (user or "").strip(),
            "password": password, "from_addr": (from_addr or "").strip(),
            "from_name": (from_name or "AutoLeads AI").strip()}
    m = db.master_connect()
    m.execute("INSERT INTO platform_settings(key,value) VALUES(?,?) "
              "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
              (SETTINGS_KEY, json.dumps(data, ensure_ascii=False)))
    m.commit()
    m.close()
    return data


def configured() -> bool:
    """系统发信邮箱是否已完整配置（host + user + password）。"""
    return bool(get_config())


def public_config() -> dict:
    """脱敏后的配置状态（供平台控制台展示）。"""
    cfg = get_config()
    return {
        "configured": bool(cfg),
        "host": cfg.get("host", ""),
        "port": cfg.get("port", 587),
        "user": cfg.get("user", ""),
        "from_addr": cfg.get("from_addr", ""),
        "from_name": cfg.get("from_name", ""),
        "password_set": bool(cfg.get("password")),
        "password_masked": ("****" + (cfg.get("password") or "")[-4:]) if cfg.get("password") else "",
    }


def send(to: str, subject: str, text: str, html: str = "") -> dict:
    """发送系统邮件。返回 {ok, configured, message}。任何异常都不抛出，由调用方决定提示。"""
    to = (to or "").strip()
    if not to:
        return {"ok": False, "configured": bool(get_config()), "message": "收件邮箱为空"}
    cfg = get_config()
    if not cfg:
        log.info(f"[开发模式] 未配置系统发信邮箱，跳过真实投递：{subject} -> {to}")
        return {"ok": False, "configured": False, "message": "系统发信邮箱未配置（开发模式：请使用返回的链接完成操作）"}
    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = formataddr((cfg.get("from_name") or "AutoLeads AI", cfg.get("from_addr") or cfg["user"]))
        msg["To"] = to
        msg.attach(MIMEText(text or "", "plain", "utf-8"))
        if html:
            msg.attach(MIMEText(html, "html", "utf-8"))
        host, port = cfg["host"], int(cfg["port"])
        last_err = None
        attempts = [port] + ([465 if port == 587 else 587] if port in (465, 587) else [])
        for p in attempts:
            try:
                if p == 465:
                    s = smtplib.SMTP_SSL(host, p, timeout=12)
                else:
                    s = smtplib.SMTP(host, p, timeout=12)
                    s.starttls()
                with s:
                    s.login(cfg["user"], cfg["password"])
                    s.send_message(msg)
                return {"ok": True, "configured": True, "message": "已发送"}
            except Exception as e:
                last_err = e
        log.warning(f"系统邮件发送失败：{last_err}")
        return {"ok": False, "configured": True, "message": f"发送失败：{str(last_err)[:160]}"}
    except Exception as e:
        log.warning(f"系统邮件发送异常：{e}")
        return {"ok": False, "configured": True, "message": f"发送失败：{str(e)[:160]}"}


def verify_email_html(link: str, minutes: int = 24 * 60) -> tuple:
    hours = max(1, minutes // 60)
    subject = "【AutoLeads AI】请验证您的注册邮箱"
    text = (f"您好，\n\n感谢注册 AutoLeads AI。请在 {hours} 小时内打开下面的链接完成邮箱验证：\n\n{link}\n\n"
            f"验证完成后即可使用注册邮箱与密码登录工作台。\n如果这不是您本人的操作，请忽略本邮件。\n")
    html = (f"<div style='font-family:Arial,sans-serif;font-size:14px;line-height:1.8;color:#1f2937'>"
            f"<p>您好，</p><p>感谢注册 <b>AutoLeads AI</b>。请在 <b>{hours} 小时</b>内点击下方按钮完成邮箱验证：</p>"
            f"<p><a href='{link}' style='display:inline-block;padding:10px 20px;background:#2563eb;color:#fff;"
            f"border-radius:8px;text-decoration:none'>验证邮箱</a></p>"
            f"<p style='color:#6b7280;word-break:break-all'>若按钮无法点击，请复制链接到浏览器打开：<br>{link}</p>"
            f"<p style='color:#6b7280'>验证完成后即可使用注册邮箱与密码登录工作台。如非本人操作请忽略本邮件。</p></div>")
    return subject, text, html


def reset_password_html(link: str, minutes: int = 60) -> tuple:
    subject = "【AutoLeads AI】重置您的登录密码"
    text = (f"您好，\n\n我们收到了重置 AutoLeads AI 登录密码的请求。请在 {minutes} 分钟内打开下面的链接设置新密码：\n\n{link}\n\n"
            f"如果这不是您本人的操作，请忽略本邮件，您的密码不会被修改。\n")
    html = (f"<div style='font-family:Arial,sans-serif;font-size:14px;line-height:1.8;color:#1f2937'>"
            f"<p>您好，</p><p>我们收到了重置 <b>AutoLeads AI</b> 登录密码的请求。请在 <b>{minutes} 分钟</b>内点击下方按钮设置新密码：</p>"
            f"<p><a href='{link}' style='display:inline-block;padding:10px 20px;background:#2563eb;color:#fff;"
            f"border-radius:8px;text-decoration:none'>重新设置密码</a></p>"
            f"<p style='color:#6b7280;word-break:break-all'>若按钮无法点击，请复制链接到浏览器打开：<br>{link}</p>"
            f"<p style='color:#6b7280'>如果这不是您本人的操作，请忽略本邮件，您的密码不会被修改。</p></div>")
    return subject, text, html


# ---------------- 邮件发送记录（平台管理员据此确认邮件是否真的发出） ----------------
PURPOSE_LABELS = {
    "verify": "注册邮箱验证",
    "reset": "找回密码改密链接",
    "reset_admin": "平台发送改密链接",
    "subscription_reminder": "订阅到期提醒",
    "test": "系统发信测试",
}


def log_mail(tenant_id: int, user_id: int, email: str, purpose: str, result: dict,
             operator: str = "", detail: str = ""):
    """写入一封系统邮件的发送记录（成功 / 失败 / 开发模式未真实发送）。失败不影响主流程。"""
    try:
        res = result or {}
        if res.get("ok"):
            status = "sent"
        elif not res.get("configured"):
            status = "skipped"
        else:
            status = "failed"
        msg = (detail or res.get("message") or "")[:300]
        m = db.master_connect()
        m.execute("INSERT INTO mail_log(tenant_id,user_id,email,purpose,status,detail,operator,created_at) "
                  "VALUES(?,?,?,?,?,?,?,?)",
                  (int(tenant_id or 0), int(user_id or 0), (email or "").strip().lower(), purpose or "",
                   status, msg, (operator or "")[:60], db.now()))
        m.commit()
        m.close()
    except Exception as e:
        log.warning(f"写入邮件发送记录失败：{e}")


def list_logs(limit: int = 50, tenant_id: int = 0) -> list:
    """最近的系统邮件发送记录（平台控制台展示）。"""
    try:
        limit = max(1, min(int(limit or 50), 200))
    except (TypeError, ValueError):
        limit = 50
    out = []
    try:
        m = db.master_connect()
        if tenant_id:
            rows = m.execute("SELECT * FROM mail_log WHERE tenant_id=? ORDER BY id DESC LIMIT ?",
                             (int(tenant_id), limit)).fetchall()
        else:
            rows = m.execute("SELECT * FROM mail_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        names = {r["id"]: (r["name"], r["code"]) for r in m.execute("SELECT id,name,code FROM tenants").fetchall()}
        m.close()
        for r in rows:
            d = dict(r)
            tn = names.get(int(d.get("tenant_id") or 0))
            d["tenant_name"] = tn[0] if tn else ""
            d["tenant_code"] = tn[1] if tn else ""
            d["purpose_label"] = PURPOSE_LABELS.get(d.get("purpose") or "", d.get("purpose") or "系统邮件")
            out.append(d)
    except Exception as e:
        log.warning(f"读取邮件发送记录失败：{e}")
    return out


def subscription_reminder_html(company: str, plan: str, expires_at: str, days_left: int,
                               expired: bool, link: str, ai_text: str = "") -> tuple:
    """订阅临期 / 到期续费提醒邮件。"""
    name = (company or "贵企业").strip()
    if expired:
        subject = f"【AutoLeads AI】企业订阅已到期，请及时续费（{name}）"
        head = f"贵企业「{name}」的 AutoLeads AI 订阅已于 {expires_at} 到期。"
        tip = "到期后企业成员将无法继续使用工作台，请联系平台管理员直接续费；授权完成后刷新页面即可继续使用，无需输入授权码。"
    else:
        subject = f"【AutoLeads AI】企业订阅即将到期（剩余 {days_left} 天）"
        head = f"贵企业「{name}」的 AutoLeads AI 订阅将于 {expires_at} 到期（剩余 {days_left} 天）。"
        tip = "为避免影响使用，请联系平台管理员直接续费；授权完成后刷新页面即可继续使用，无需输入授权码。"
    extra = f"\n当前 AI 使用情况：{ai_text}" if ai_text else ""
    text = (f"您好，\n\n{head}\n套餐：{plan or 'standard'}。{extra}\n\n{tip}\n\n登录地址：{link}\n\n"
            f"如已完成续费请忽略本邮件。\n")
    html = (f"<div style='font-family:Arial,sans-serif;font-size:14px;line-height:1.8;color:#1f2937'>"
            f"<p>您好，</p><p>{head}</p>"
            f"<p>套餐：<b>{plan or 'standard'}</b>{('<br>当前 AI 使用情况：' + ai_text) if ai_text else ''}</p>"
            f"<p>{tip}</p>"
            f"<p><a href='{link}' style='display:inline-block;padding:10px 20px;background:#2563eb;color:#fff;"
            f"border-radius:8px;text-decoration:none'>打开工作台续费</a></p>"
            f"<p style='color:#6b7280;word-break:break-all'>若按钮无法点击，请复制链接到浏览器打开：<br>{link}</p>"
            f"<p style='color:#6b7280'>如已完成续费请忽略本邮件。</p></div>")
    return subject, text, html
