"""企业订阅授权 / 正式开通 / 到期与续费提醒 / AI 次数分配核算。

- 主流程：平台管理端选择企业 → 直接授权（套餐、有效天数、AI 使用次数、成员账号上限、备注），
  保存后立即写入订阅并重置本周期 AI 用量；企业端无需输入任何授权码；
- 备用流程：授权码仍可由平台生成给线下/特殊场景，企业在「AI 设置 → 订阅与授权」兑换后生效；
- 有效期：默认从未到期日顺延（已到期从当前时间起算），也可选择「从今天起算」重新开通；
- 订阅未到期前临期（默认 7 天内）或已到期：企业端顶部横幅 + AI 设置卡片提示，平台端列表高亮并可一键发送续费提醒；
  后台线程每天自动给临期 / 到期企业的管理员邮箱发送一次提醒（需已配置系统发信邮箱）；
- 到期后企业仍可登录，但业务接口会被拦截并提示联系平台管理员直接授权（只能访问订阅状态与备用授权码兑换接口）。

AI 次数分配与用量核算复用 ai_quota.snapshot(tenant_id)，企业端与平台端看到同一套口径。
"""
import logging
import math
import os
import re
import secrets
import sqlite3
import threading
from datetime import date, datetime, timedelta

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from . import ai_quota, auth, db, mailer, platform_settings

log = logging.getLogger("autoleads.license")

REMIND_DAYS = int(os.getenv("AL_REMIND_DAYS", "7") or 7)
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
THRESHOLD_DAYS = max(1, REMIND_DAYS)

router = APIRouter()


# ---------------- 时间与状态 ----------------
def _parse_dt(s):
    s = (s or "").strip()
    if not s:
        return None
    try:
        if len(s) == 10:
            return datetime.fromisoformat(s + "T23:59:59")
        return datetime.fromisoformat(s.replace("Z", ""))
    except Exception:
        return None


def normalize_expiry(text: str) -> str:
    """平台手工设置到期时间：接受 YYYY-MM-DD（按当天 23:59:59）或 ISO 时间；空串表示清空。"""
    s = (text or "").strip()
    if not s:
        return ""
    if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        try:
            datetime.strptime(s, "%Y-%m-%d")
        except ValueError:
            raise ValueError("到期日期格式不正确，应为 YYYY-MM-DD")
        return s + "T23:59:59"
    dt = _parse_dt(s)
    if not dt:
        raise ValueError("到期时间格式不正确，应为 YYYY-MM-DD 或 ISO 时间")
    return dt.isoformat(timespec="seconds")


def subscription_from_fields(plan, started_at, expires_at, now=None) -> dict:
    """根据套餐与到期时间计算订阅状态（trial 未开通 / active / expiring 临期 / expired 已到期）。"""
    now = now or datetime.now()
    exp = _parse_dt(expires_at)
    exp_txt = (expires_at or "").strip()
    base = {"plan": (plan or "standard").strip() or "standard",
            "started_at": (started_at or "").strip(),
            "expires_at": exp_txt, "remind_days": THRESHOLD_DAYS}
    if not exp:
        return {**base, "activated": False, "state": "trial", "days_left": None,
                "expired": False, "expiring": False,
                "message": "尚未正式开通：由平台管理端直接授权即可开通并分配 AI 使用次数（当前为体验版）。"}
    secs = (exp - now).total_seconds()
    exp_date = exp_txt.replace("T", " ")[:10]
    if secs <= 0:
        return {**base, "activated": True, "state": "expired", "days_left": 0,
                "expired": True, "expiring": False,
                "message": f"订阅已于 {exp_date} 到期，请联系平台管理员直接授权续费后继续使用。"}
    days = max(1, int(math.ceil(secs / 86400.0)))
    if secs <= THRESHOLD_DAYS * 86400:
        return {**base, "activated": True, "state": "expiring", "days_left": days,
                "expired": False, "expiring": True,
                "message": f"订阅将于 {exp_date} 到期（剩余 {days} 天），请及时联系平台管理员续费。"}
    return {**base, "activated": True, "state": "active", "days_left": days,
            "expired": False, "expiring": False, "message": ""}


def is_expired(expires_at) -> bool:
    exp = _parse_dt(expires_at)
    return bool(exp and exp <= datetime.now())


def subscription_of_row(row) -> dict:
    d = dict(row) if row is not None else {}
    return subscription_from_fields(d.get("plan"), d.get("subscription_started_at"),
                                    d.get("subscription_expires_at"))


# ---------------- 平台直接授权（主流程） ----------------
def grant_subscription(tid: int, plan: str, days: int, ai_quota: int, max_users: int = 0,
                       note: str = "", operator: str = "", start_mode: str = "extend") -> dict:
    """平台直接给企业开通 / 续费：无需授权码，保存后立即生效。

    start_mode=extend：未到期从原到期日顺延，已到期从当前时间起算；
    start_mode=reset：从当前时间重新起算（适合重新签约 / 重置周期）。
    """
    m = db.master_connect()
    try:
        trow = m.execute("SELECT * FROM tenants WHERE id=?", (tid,)).fetchone()
        if not trow:
            raise HTTPException(404, "企业不存在")
        plan = (plan or "standard").strip()
        if plan not in platform_settings.PLANS:
            raise HTTPException(400, "套餐只能是 trial / standard / pro")
        try:
            days = int(days)
        except (TypeError, ValueError):
            raise HTTPException(400, "有效天数必须是整数")
        if days < 1 or days > 3650:
            raise HTTPException(400, "有效天数需在 1–3650 之间")
        try:
            ai_q = int(ai_quota or 0)
        except (TypeError, ValueError):
            raise HTTPException(400, "AI 使用次数必须是整数")
        if ai_q < 0 or ai_q > 100000000:
            raise HTTPException(400, "AI 使用次数需在 0–100000000 之间（0=不限）")
        try:
            max_users = int(max_users or 0)
        except (TypeError, ValueError):
            raise HTTPException(400, "成员账号上限必须是整数")
        if max_users < 0 or max_users > 1000:
            raise HTTPException(400, "成员账号上限需在 0–1000 之间（0=不调整）")
        if max_users > 0:
            cur_users = m.execute("SELECT COUNT(*) c FROM users WHERE tenant_id=?", (tid,)).fetchone()["c"]
            if max_users < int(cur_users or 0):
                raise HTTPException(400, f"该企业当前已有 {cur_users} 个账号，成员上限不能小于 {cur_users}")
        mode = (start_mode or "extend").strip().lower()
        if mode not in ("extend", "reset"):
            raise HTTPException(400, "起算方式只能是 extend（未到期顺延）或 reset（从今天起算）")

        now_dt = datetime.now()
        ts = db.now()
        period_ts = db.now_us()
        old_exp = _parse_dt(trow["subscription_expires_at"])
        prev_exp = (trow["subscription_expires_at"] or "").strip()
        # 授权前状态快照：供平台管理端在确认框展示「变更前 → 变更后」，避免连续重复授权无提示
        before = subscription_from_fields(
            trow["plan"], trow["subscription_started_at"], trow["subscription_expires_at"], now_dt)
        previous_state = {
            "plan": before.get("plan"), "state": before.get("state"),
            "expires_at": before.get("expires_at"), "days_left": before.get("days_left"),
            "activated": bool(before.get("activated")),
            "label": {"trial": "体验版（未正式开通）", "active": "正式订阅中",
                      "expiring": "订阅临期", "expired": "订阅已到期"}.get(before.get("state"), "未知"),
        }
        if mode == "reset" or not old_exp or old_exp <= now_dt:
            base_dt = now_dt
        else:
            base_dt = old_exp
        new_exp = (base_dt + timedelta(days=days)).isoformat(timespec="seconds")
        started = (trow["subscription_started_at"] or "").strip() or ts
        if mode == "reset":
            started = ts
        sql = ("UPDATE tenants SET plan=?, subscription_started_at=?, subscription_expires_at=?, "
               "ai_trial_limit=?, ai_period_start=?, last_reminder_at='', updated_at=?")
        args = [plan, started, new_exp, ai_q, period_ts, ts]
        if max_users > 0:
            sql += ", max_users=?"; args.append(max_users)
        sql += " WHERE id=?"; args.append(tid)
        m.execute(sql, args)
        m.execute(
            "INSERT INTO subscription_grants(tenant_id,tenant_name,plan,days,ai_quota,max_users,note,operator,"
            "previous_expires_at,expires_at,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (tid, trow["name"], plan, days, ai_q, max_users, (note or "").strip()[:200],
             (operator or "")[:60], prev_exp, new_exp, ts))
        ai_txt = "不限次数" if ai_q <= 0 else f"{ai_q} 次"
        detail = (f"平台管理员 {operator or '未知'} 直接授权企业「{trow['name']}」：套餐 {plan}，"
                  f"{'重置' if mode == 'reset' else '顺延'} {days} 天（到期 {new_exp.replace('T', ' ')[:16]}），"
                  f"AI 次数 {ai_txt}" + (f"，成员上限 {max_users}" if max_users > 0 else "") +
                  (f"，备注：{(note or '').strip()[:60]}" if (note or '').strip() else ""))
        m.execute("INSERT INTO platform_activities(tenant_id,type,detail,created_at) VALUES(?,?,?,?)",
                  (tid, "subscription_granted", detail, ts))
        m.commit()
    finally:
        m.close()
    data = tenant_license(tid)
    grants = list_grants(5, tid)
    data["grant"] = grants[0] if grants else {}
    # 变更前后对照 + 本次动作类型（新开 / 续费顺延 / 重置），供前端二次确认展示
    data["previous_state"] = previous_state
    data["action"] = ("重置周期" if mode == "reset" else
                      ("续费顺延" if previous_state.get("activated") and previous_state.get("state") != "expired"
                       else "新开/恢复"))
    data["repeat"] = bool(previous_state.get("activated") and previous_state.get("state") in ("active", "expiring"))
    return data


def list_grants(limit: int = 100, tid: int = 0) -> list:
    try:
        limit = max(1, min(int(limit or 100), 1000))
    except (TypeError, ValueError):
        limit = 100
    m = db.master_connect()
    try:
        args = []
        where = "WHERE 1=1"
        if tid and int(tid) > 0:
            where += " AND tenant_id=?"; args.append(int(tid))
        args.append(limit)
        rows = m.execute(
            f"SELECT * FROM subscription_grants {where} ORDER BY id DESC LIMIT ?", tuple(args)).fetchall()
    finally:
        m.close()
    return [dict(r) for r in rows]


# ---------------- 授权码（备用） ----------------
def normalize_code(raw: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]", "", raw or "").upper()
    if s.startswith("AL") and len(s) == 14:
        return f"AL-{s[2:6]}-{s[6:10]}-{s[10:14]}"
    if len(s) == 12:
        return f"AL-{s[0:4]}-{s[4:8]}-{s[8:12]}"
    return (raw or "").strip().upper()


def _new_code(m) -> str:
    for _ in range(30):
        body = "".join(secrets.choice(CODE_ALPHABET) for _ in range(12))
        code = f"AL-{body[0:4]}-{body[4:8]}-{body[8:12]}"
        if not m.execute("SELECT 1 FROM license_codes WHERE code=?", (code,)).fetchone():
            return code
    raise RuntimeError("生成授权码失败，请重试")


def create_codes(count: int, plan: str, days: int, ai_quota: int, max_users: int = 0,
                 note: str = "", created_by: str = "") -> list:
    ts = db.now()
    m = db.master_connect()
    out = []
    try:
        for _ in range(count):
            code = _new_code(m)
            m.execute(
                "INSERT INTO license_codes(code,plan,days,ai_quota,max_users,note,status,created_by,created_at) "
                "VALUES(?,?,?,?,?,?,'unused',?,?)",
                (code, plan, days, ai_quota, max_users, note, created_by, ts))
            out.append({"code": code, "plan": plan, "days": days, "ai_quota": ai_quota,
                        "max_users": max_users, "note": note, "status": "unused", "created_at": ts})
        m.commit()
    finally:
        m.close()
    return out


def list_codes(limit: int = 300) -> list:
    try:
        limit = max(1, min(int(limit or 300), 1000))
    except (TypeError, ValueError):
        limit = 300
    m = db.master_connect()
    rows = m.execute("SELECT * FROM license_codes ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    m.close()
    out = []
    for r in rows:
        d = dict(r)
        d["status_label"] = {"unused": "未使用", "used": "已使用", "revoked": "已作废"}.get(d.get("status") or "", d.get("status") or "")
        out.append(d)
    return out


def revoke_code(cid: int) -> dict:
    m = db.master_connect()
    try:
        row = m.execute("SELECT * FROM license_codes WHERE id=?", (cid,)).fetchone()
        if not row:
            raise HTTPException(404, "授权码不存在")
        if row["status"] == "used":
            raise HTTPException(400, "该授权码已被企业兑换，不能作废")
        if row["status"] == "revoked":
            return {"ok": True, "already": True}
        m.execute("UPDATE license_codes SET status='revoked' WHERE id=?", (cid,))
        m.commit()
    finally:
        m.close()
    return {"ok": True}


def redeem(tid: int, raw_code: str, actor: str = "") -> dict:
    """企业兑换授权码：正式开通 / 续费 + 分配 AI 使用次数。"""
    code = normalize_code(raw_code)
    if not code:
        raise HTTPException(400, "请输入授权码")
    m = db.master_connect()
    try:
        trow = m.execute("SELECT * FROM tenants WHERE id=?", (tid,)).fetchone()
        if not trow:
            raise HTTPException(404, "企业不存在")
        crow = m.execute("SELECT * FROM license_codes WHERE code=?", (code,)).fetchone()
        if not crow:
            raise HTTPException(404, "授权码不存在，请核对后重新输入")
        if crow["status"] == "used":
            raise HTTPException(409, "该授权码已被使用，不能重复兑换")
        if crow["status"] != "unused":
            raise HTTPException(400, "该授权码已作废，请联系平台管理员")
        now_dt = datetime.now()
        ts = db.now()
        period_ts = db.now_us()  # 微秒级：兑换当刻之前（含同一秒内）的旧用量不计入新周期
        old_exp = _parse_dt(trow["subscription_expires_at"])
        base_dt = old_exp if (old_exp and old_exp > now_dt) else now_dt
        days = max(1, int(crow["days"] or 365))
        new_exp = (base_dt + timedelta(days=days)).isoformat(timespec="seconds")
        started = trow["subscription_started_at"] or ts
        plan = (crow["plan"] or trow["plan"] or "standard").strip() or "standard"
        if plan not in platform_settings.PLANS:
            raise HTTPException(400, "该授权码的套餐配置无效，请联系平台管理员")
        ai_q = int(crow["ai_quota"] or 0)
        max_users = int(crow["max_users"] or 0)
        if max_users > 0:
            cur_users = m.execute("SELECT COUNT(*) c FROM users WHERE tenant_id=?", (tid,)).fetchone()["c"]
            if max_users < int(cur_users or 0):
                raise HTTPException(400, f"该企业当前已有 {cur_users} 个账号，授权码的账号上限不能小于 {cur_users}")
        cur = m.execute(
            "UPDATE license_codes SET status='used', used_by_tenant=?, used_by_name=?, used_at=?, "
            "expires_at=?, subscription_start=? WHERE id=? AND status='unused'",
            (tid, trow["name"], ts, new_exp, ts, crow["id"]))
        if cur.rowcount != 1:
            raise HTTPException(409, "该授权码已被使用，请刷新后重试")
        sql = ("UPDATE tenants SET plan=?, subscription_started_at=?, subscription_expires_at=?, "
               "ai_trial_limit=?, ai_period_start=?, last_reminder_at='', updated_at=?")
        args = [plan, started, new_exp, ai_q, period_ts, ts]
        if max_users > 0:
            sql += ", max_users=?"; args.append(max_users)
        sql += " WHERE id=?"; args.append(tid)
        m.execute(sql, args)
        ai_txt = "不限次数" if ai_q <= 0 else f"{ai_q} 次"
        detail = (f"兑换授权码 {code}：套餐 {plan}，有效期 +{days} 天（到期 {new_exp.replace('T', ' ')[:16]}），"
                  f"AI 次数 {ai_txt}")
        m.execute("INSERT INTO platform_activities(tenant_id,type,detail,created_at) VALUES(?,?,?,?)",
                  (tid, "license_redeemed", detail, ts))
        m.commit()
    finally:
        m.close()
    data = tenant_license(tid)
    data["redeemed_code"] = code
    return data


# ---------------- 企业订阅 / 用量汇总 ----------------
def tenant_license(tid: int) -> dict:
    row = ai_quota._tenant_row(tid)
    if not row:
        return {}
    sub = subscription_from_fields(row.get("plan"), row.get("subscription_started_at"),
                                   row.get("subscription_expires_at"))
    ai = ai_quota.snapshot(tid)
    return {"tenant_id": int(tid), "tenant_code": row.get("code") or "",
            "tenant_name": row.get("name") or "", "status": row.get("status") or "",
            "subscription": sub, "ai": ai,
            "last_reminder_at": row.get("last_reminder_at") or "",
            "server_time": db.now()}


# ---------------- 续费提醒 ----------------
def _public_link() -> str:
    base = (os.getenv("AL_PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if not base:
        if (os.getenv("AL_RUNTIME") or "").strip().lower() == "cloud":
            base = "https://your-domain.example.com"
        else:
            base = "http://127.0.0.1:8000"
    return base + "/"


def send_reminder(tid: int, operator: str = "系统自动", force: bool = False) -> dict:
    """给企业管理员邮箱发送临期 / 到期续费提醒；每天最多自动发送一次，force=True 可人工立即重发。"""
    m = db.master_connect()
    t = m.execute("SELECT * FROM tenants WHERE id=?", (tid,)).fetchone()
    admin = m.execute(
        "SELECT id,username,email,email_verified FROM users WHERE tenant_id=? "
        "ORDER BY (role='admin') DESC, id LIMIT 1", (tid,)).fetchone()
    m.close()
    if not t:
        return {"ok": False, "sent": False, "message": "企业不存在"}
    info = subscription_from_fields(t["plan"], t["subscription_started_at"], t["subscription_expires_at"])
    if info["state"] not in ("expiring", "expired"):
        return {"ok": True, "sent": False, "skipped": True, "subscription": info,
                "message": "该企业订阅未临期或到期，无需发送续费提醒"}
    email = ((admin["email"] if admin else "") or t["contact_email"] or "").strip().lower()
    if not email:
        return {"ok": False, "sent": False, "subscription": info,
                "message": "该企业管理员尚未绑定邮箱，无法发送续费提醒"}
    today = date.today().isoformat()
    if not force and (t["last_reminder_at"] or "").startswith(today):
        return {"ok": True, "sent": False, "skipped": True, "subscription": info,
                "message": "今日已发送过续费提醒"}
    ai = ai_quota.snapshot(tid)
    ai_text = "不限次数" if ai.get("unlimited") else (
        f"已用 {ai.get('used', 0)} / {ai.get('limit', 0)} 次（剩余 {ai.get('remaining', 0)} 次）")
    exp_txt = str(info.get("expires_at") or "").replace("T", " ")[:16]
    subject, text, html = mailer.subscription_reminder_html(
        t["name"], info["plan"], exp_txt, int(info.get("days_left") or 0), bool(info.get("expired")),
        _public_link(), ai_text)
    res = mailer.send(email, subject, text, html)
    mailer.log_mail(tid, admin["id"] if admin else 0, email, "subscription_reminder", res,
                    operator=operator, detail="续费提醒：" + (res.get("message") or ""))
    if res.get("ok"):
        ts = db.now()
        m2 = db.master_connect()
        m2.execute("UPDATE tenants SET last_reminder_at=?, updated_at=? WHERE id=?", (ts, ts, tid))
        m2.execute("INSERT INTO platform_activities(tenant_id,type,detail,created_at) VALUES(?,?,?,?)",
                   (tid, "renewal_reminder", f"向 {email} 发送订阅续费提醒（{operator}）", ts))
        m2.commit()
        m2.close()
        return {"ok": True, "sent": True, "email": email, "subscription": info,
                "message": "续费提醒邮件已发送至 " + email}
    return {"ok": False, "sent": False, "email": email, "subscription": info,
            "configured": bool(res.get("configured")),
            "message": res.get("message") or "续费提醒发送失败"}


def run_reminder_cycle(force: bool = False) -> dict:
    """扫描所有已开通且临期 / 到期的企业，发送当日续费提醒（未配置发信邮箱时跳过）。"""
    if not mailer.configured():
        return {"checked": 0, "sent": 0, "skipped": True, "reason": "系统发信邮箱未配置"}
    m = db.master_connect()
    rows = m.execute(
        "SELECT id FROM tenants WHERE status='active' AND subscription_expires_at IS NOT NULL "
        "AND subscription_expires_at<>''").fetchall()
    m.close()
    checked, sent, details = 0, 0, []
    for r in rows:
        try:
            lid = tenant_license(r["id"])
            state = ((lid.get("subscription") or {}).get("state")) or ""
            if state not in ("expiring", "expired"):
                continue
            checked += 1
            res = send_reminder(r["id"], operator="系统自动", force=force)
            if res.get("sent"):
                sent += 1
            details.append({"tenant_id": r["id"], "sent": bool(res.get("sent")),
                            "skipped": bool(res.get("skipped")), "message": res.get("message")})
        except Exception as e:  # 单个企业失败不影响其它企业
            log.warning(f"订阅续费提醒处理失败 tenant={r['id']}: {e}")
    return {"checked": checked, "sent": sent, "skipped": False, "details": details}


_reminder_thread_lock = threading.Lock()


def start_reminder_thread(interval_seconds: int = 1800, first_delay: int = 10):
    """启动后台守护线程：定期检查临期 / 到期企业并发送续费提醒邮件（幂等，仅启动一次）。"""
    if (os.getenv("AL_DISABLE_REMINDER_THREAD") or "").strip().lower() in ("1", "true", "yes"):
        return False
    with _reminder_thread_lock:
        if getattr(start_reminder_thread, "_started", False):
            return False
        start_reminder_thread._started = True

    def _loop():
        import time as _time
        _time.sleep(max(1, first_delay))
        while True:
            try:
                r = run_reminder_cycle()
                if r.get("sent"):
                    log.info(f"订阅续费提醒：检查 {r.get('checked')} 家，发送 {r.get('sent')} 封")
            except Exception as e:
                log.warning(f"订阅续费提醒后台任务异常：{e}")
            _time.sleep(max(60, interval_seconds))

    threading.Thread(target=_loop, daemon=True, name="al-subscription-reminder").start()
    return True


# ---------------- 企业端接口 ----------------
def _actor(request: Request) -> dict:
    u = getattr(request.state, "user", None)
    if not u:
        raise HTTPException(401, "未登录或登录已失效，请重新登录")
    return u


class RedeemIn(BaseModel):
    code: str = ""


@router.get("/api/license/status")
def get_license_status(request: Request):
    """当前企业的订阅状态、到期时间与 AI 使用量（企业端核算）。"""
    u = _actor(request)
    tid = int(u.get("tenant_id") or 0)
    if tid <= 0:
        raise HTTPException(400, "平台管理员没有企业订阅")
    data = tenant_license(tid)
    data["can_redeem"] = bool(u.get("role") == "admin" or u.get("real_role") in ("superadmin", "operator"))
    return data


@router.post("/api/license/redeem")
def redeem_license(payload: RedeemIn, request: Request):
    """企业管理员输入授权码：正式开通 / 续费 + 领取本周期 AI 使用次数。"""
    u = _actor(request)
    tid = int(u.get("tenant_id") or 0)
    if tid <= 0:
        raise HTTPException(400, "平台管理员没有企业订阅，请到平台控制台生成授权码")
    if u.get("role") != "admin":
        raise HTTPException(403, "仅企业管理员可兑换授权码，请联系本企业管理员")
    code = (payload.code or "").strip()
    if not code:
        raise HTTPException(400, "请输入授权码")
    auth._throttle_hit("redeem_ip", auth._client_ip(request), 20, 600)
    auth._throttle_hit("redeem_tenant", str(tid), 10, 600)
    data = redeem(tid, code, actor=str(u.get("username") or ""))
    sub = data.get("subscription") or {}
    auth.log_activity(tid, "license",
                      f"企业管理员 {u.get('username')} 兑换授权码完成开通/续费：套餐 {sub.get('plan')}，"
                      f"到期 {str(sub.get('expires_at') or '').replace('T', ' ')[:16]}")
    ai = data.get("ai") or {}
    ai_txt = "不限次数" if ai.get("unlimited") else f"{ai.get('limit', 0)} 次"
    return {"ok": True, "message": f"授权码兑换成功：已开通/续费，到期时间 {str(sub.get('expires_at') or '').replace('T', ' ')[:16]}，"
                                   f"本周期 AI 使用次数 {ai_txt}。", "license": data, "subscription": sub, "ai": ai}
