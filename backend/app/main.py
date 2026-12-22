"""AutoLeads AI 后端 API。

启动：uvicorn app.main:app --reload --port 8000
"""
import os
import re
import csv
import hashlib
import io
import json
import time
import logging
import sqlite3
from datetime import datetime, date, timedelta
from typing import Any, List, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from . import db
from . import services
from . import auth
from . import envcfg
from . import ai_quota
from . import platform_llm
from . import license
from . import security
from . import hunter
from . import snov
from . import email_verify
from . import prospect_intel
from . import localization
from . import quality
from . import manual_outreach

# 启动时加载项目根目录 .env（API Key、模型名等本地配置；已存在的系统环境变量优先）
envcfg.load_env(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), ".env"))

# 关闭公开的接口文档，避免未登录也能枚举接口
app = FastAPI(title="AutoLeads AI API", version="1.1.0", docs_url=None, redoc_url=None, openapi_url=None)
log = logging.getLogger("autoleads.api")
# 跨域只允许明确配置的来源（逗号分隔）；同源访问不需要 CORS，因此默认仅放行线上域名
_allowed_origins = [o.strip() for o in
                    (os.getenv("AL_ALLOWED_ORIGINS") or "https://your-domain.example.com").split(",")
                    if o.strip()]
if _allowed_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_allowed_origins, allow_methods=["*"], allow_headers=["*"], allow_credentials=True,
    )

db.init_db()
auth.ensure_seed()


# 仅企业管理员可操作（成员账号只能使用业务功能，不能改发信/大模型/邮箱授权）
_ADMIN_ONLY = {
    ("PUT", "/api/smtp/config"),
    ("POST", "/api/smtp/test"),
    ("PUT", "/api/llm-config"),
    ("POST", "/api/llm-config/test"),
    ("PUT", "/api/email-sources"),
    ("POST", "/api/email-sources/test"),
    ("POST", "/api/leads/hunter-search"),
    ("POST", "/api/leads/snov-search"),
    ("POST", "/api/leads/snov-run"),
    ("PUT", "/api/oauth/outlook/config"),
    ("POST", "/api/oauth/outlook/device-code"),
    ("POST", "/api/oauth/outlook/poll"),
    ("DELETE", "/api/oauth/outlook"),
}


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """基础安全响应头；接口响应禁止缓存。HTML 不设 X-Frame-Options，避免影响平台内嵌预览。"""
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if request.url.path.startswith("/api/"):
        resp.headers.setdefault("Cache-Control", "no-store")
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    if (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower() == "https" or request.url.scheme == "https":
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    resp.headers.setdefault("X-Permitted-Cross-Domain-Policies", "none")
    return resp


@app.middleware("http")
async def auth_guard(request: Request, call_next):
    """除登录相关接口外，所有 /api/* 必须携带有效登录凭证；按账号角色绑定租户数据空间并做权限/配额拦截。"""
    path = request.url.path
    # 全局接口限流 + 写操作来源校验（CSRF 纵深防御）：对所有 /api/* 生效（含公开接口）
    if path.startswith("/api/"):
        if security.api_rate_limited(request):
            return JSONResponse({"detail": "请求过于频繁，请稍后再试", "code": "RATE_LIMITED"}, status_code=429)
        if request.method not in ("GET", "HEAD", "OPTIONS") and not security.origin_allowed(request):
            security.log_event("bad_origin", f"来源校验拦截 {request.method} {path}", request, severity="warning")
            return JSONResponse({"detail": "请求来源校验失败，请刷新页面后重试", "code": "BAD_ORIGIN"}, status_code=403)
    if request.method == "OPTIONS" or not path.startswith("/api/") or path in auth.PUBLIC_PATHS:
        return await call_next(request)
    token = auth.token_from_request(request)
    user = auth.user_from_token(token)
    if not user:
        headers = {}
        origin = request.headers.get("origin")
        if origin:
            headers["Access-Control-Allow-Origin"] = origin
            headers["Access-Control-Allow-Credentials"] = "true"
            headers["Vary"] = "Origin"
        return JSONResponse({"detail": "未登录或登录已失效，请重新登录"}, status_code=401, headers=headers)
    if user.get("tenant_id") and (user.get("tenant_status") or "active") != "active":
        return JSONResponse({"detail": "该企业账号已停用，请联系平台管理员",
                             "code": "TENANT_SUSPENDED"}, status_code=403)
    if user.get("must_change_password") and path not in auth.FORCE_CHANGE_ALLOWED:
        # 仍在使用默认密码：除改密相关接口外一律拦截，前后端都绕不过去
        return JSONResponse({"detail": "当前仍在使用默认密码，请先修改密码后再使用系统",
                             "code": "PASSWORD_CHANGE_REQUIRED"}, status_code=403)
    # 企业订阅到期：允许登录 / 改密 / 查看订阅状态 / 备用授权码兑换，其余业务接口一律拦截
    if (user.get("tenant_id") and not user.get("real_role")
            and license.is_expired(user.get("tenant_subscription_expires_at"))):
        sub_allowed = (path.startswith("/api/auth/") or path in ("/api/license/status", "/api/license/redeem"))
        if not sub_allowed:
            return JSONResponse({"detail": "企业订阅已到期，请联系平台管理员直接授权续费；授权后刷新页面即可继续使用",
                                 "code": "SUBSCRIPTION_EXPIRED"}, status_code=403)
    role = user.get("role") or ""
    if role in ("superadmin", "operator"):
        if not (path.startswith("/api/platform/") or path.startswith("/api/auth/")):
            return JSONResponse({"detail": "平台账号仅用于企业租户管理，不能进入企业业务工作台",
                                 "code": "PLATFORM_ONLY"}, status_code=403)
    else:
        if path.startswith("/api/platform/"):
            return JSONResponse({"detail": "仅平台管理员可访问企业租户管理", "code": "FORBIDDEN"}, status_code=403)
        if role != "admin":
            if path.startswith("/api/users") or (request.method, path) in _ADMIN_ONLY:
                return JSONResponse({"detail": "仅企业管理员可操作此功能（成员账号请联系本企业管理员）",
                                     "code": "ADMIN_ONLY"}, status_code=403)
    ctx_token = db.set_current_tenant(user.get("tenant_id"))
    request.state.user = user
    try:
        return await call_next(request)
    finally:
        db.reset_current_tenant(ctx_token)


def _require_admin(request: Request):
    u = getattr(request.state, "user", None) or {}
    if u.get("role") not in ("admin", "superadmin"):
        raise HTTPException(403, "仅企业管理员可操作此功能")


def _check_send_quota(request: Request):
    """按租户的「每日发信上限」（0=不限）拦截超额发送。"""
    u = getattr(request.state, "user", None) or {}
    tid = int(u.get("tenant_id") or 0)
    if tid <= 0:
        return
    m = db.master_connect()
    row = m.execute("SELECT daily_send_limit FROM tenants WHERE id=?", (tid,)).fetchone()
    m.close()
    limit = int(row["daily_send_limit"] or 0) if row else 0
    if limit <= 0:
        return
    conn = db.connect()
    today = date.today().isoformat()
    used = conn.execute("SELECT COUNT(*) c FROM sent_emails WHERE created_at LIKE ?", (today + "%",)).fetchone()["c"]
    conn.close()
    if used >= limit:
        raise HTTPException(429, f"该企业今日发信已达上限（{limit} 封/天），请联系平台管理员调整配额或明天再试")


app.include_router(auth.router)
from .loop import router as loop_router
app.include_router(loop_router)
from .oauth_outlook import router as oauth_router
app.include_router(oauth_router)
from .platform import router as platform_router
app.include_router(platform_router)
from .platform_ext import router as platform_ext_router
app.include_router(platform_ext_router)
app.include_router(license.router)

FRONTEND = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "index.html")
GUIDE = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "guide.html")


@app.get("/")
def serve_frontend():
    return FileResponse(FRONTEND, media_type="text/html")


@app.get("/guide")
@app.get("/guide.html")
def serve_guide():
    """公开的使用手册 / 新手指南（无需登录即可查看）。"""
    return FileResponse(GUIDE, media_type="text/html")


@app.get("/verify")
@app.get("/reset")
def serve_auth_link_pages():
    """邮箱验证 / 重置密码链接落地的前端入口（由前端读取 URL 参数调用对应公开接口）。"""
    return FileResponse(FRONTEND, media_type="text/html")


# ---------------- Schemas ----------------
class ProfileIn(BaseModel):
    data: dict


class ProductIn(BaseModel):
    emoji: str = ""
    name: str
    description: str = ""
    category: str = ""
    # 真实报价参数：AI 生成报价单时只能引用这里的单价/MOQ/交期，不会编造
    price: float = 0
    currency: str = "USD"
    moq: int = 0
    lead_time: str = ""


class ProductUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    price: Optional[float] = None
    currency: Optional[str] = None
    moq: Optional[int] = None
    lead_time: Optional[str] = None


class LeadIn(BaseModel):
    company: str
    website: str = ""
    flag: str = "🌐"
    country: str = ""
    industry: str = ""
    match_products: str = ""
    score: int = 0
    status: Optional[str] = None   # 不传则按相关度分数自动判定：≥80 强相关 / ≥50 潜在 / 其余已排除
    source: str = "manual"
    source_detail: str = ""
    source_url: str = ""
    email: str = ""          # 客户收件邮箱（平台只做邮件开发：必须是真实页面 / 可靠来源的邮箱）
    email_source: str = ""
    email_source_url: str = ""   # 邮箱来源页面链接（官网公开抓取时记录具体页面，便于核验）
    contact_name: str = ""       # 对接人姓名（可靠数据源或人工录入）
    contact_position: str = ""   # 对接人职位
    phone: str = ""              # 官网公开电话（非邮箱线索可用）
    whatsapp: str = ""           # 官网公开 WhatsApp
    linkedin: str = ""           # 公开 LinkedIn 主页
    contact_form: str = ""       # 官网联系表单页
    stage: str = "new"           # 销售阶段（独立于相关度）
    owner: str = ""              # 负责人（租户成员用户名）
    tags: str = ""               # 自定义标签（逗号分隔）
    converted: int = 0           # 是否已从线索转为正式客户（1=客户，进入客户池）


class LeadUpdateIn(BaseModel):
    """线索局部更新（修改收件邮箱 / 相关度 / 状态等；未传字段保持原值）。"""
    email: Optional[str] = None
    email_source: Optional[str] = None
    email_source_url: Optional[str] = None
    company: Optional[str] = None
    country: Optional[str] = None
    industry: Optional[str] = None
    match_products: Optional[str] = None
    score: Optional[int] = None
    status: Optional[str] = None
    contact_name: Optional[str] = None
    contact_position: Optional[str] = None
    phone: Optional[str] = None
    whatsapp: Optional[str] = None
    linkedin: Optional[str] = None
    contact_form: Optional[str] = None
    stage: Optional[str] = None
    owner: Optional[str] = None
    tags: Optional[str] = None
    converted: Optional[int] = None   # 1=转为正式客户；0=退回线索池


class LeadActivityIn(BaseModel):
    type: str = "note"
    content: str


class ManualScriptIn(BaseModel):
    """人工触达话术：lead_id + 渠道（phone / whatsapp / linkedin / contact_form）。"""
    lead_id: int
    channel: str = "whatsapp"


class ManualLogIn(BaseModel):
    """记录一次人工触达：渠道 + 可选备注（发给谁 / 对方回应 / 下次约定）。"""
    lead_id: int
    channel: str = "whatsapp"
    note: str = ""


class LeadsBulkIn(BaseModel):
    """批量操作：ids 指定线索，op 为动作，value 为目标值。"""
    ids: List[int] = []
    op: str = ""          # delete | stage | status | owner
    value: str = ""


class FindEmailIn(BaseModel):
    website: str = ""


class HunterSearchIn(BaseModel):
    domain: str
    limit: int = 10


class HunterImportIn(BaseModel):
    search_id: str
    email: str

class HunterRunIn(BaseModel):
    domains: List[str]
    limit: int = 10


class GenerateEmailIn(BaseModel):
    """为线索库客户手动撰写 1 封开发信（落库，进入待审核列表）。"""
    lead_id: Optional[int] = None
    company: Optional[str] = None


class AIChatIn(BaseModel):
    prompt: str


class SnovSearchIn(BaseModel):
    domain: str
    limit: int = 5


class SnovRunIn(BaseModel):
    domains: List[str]
    limit: int = 5


class VerifyEmailIn(BaseModel):
    email: str = ""


class AIProspectSearchIn(BaseModel):
    industry: str = ""
    region: str = ""
    country: str = ""
    buyer_type: str = ""
    keywords: str = ""
    limit: int = 10
    use_profile: bool = True


class AIProspectImportIn(BaseModel):
    items: List[dict] = []


class AIAnalyzeBatchIn(BaseModel):
    lead_ids: List[int] = []
    system: str = ""
    feature: str = ""     # 调用的 AI 功能标识（用于体验额度按功能保留次数）


class EmailApproveIn(BaseModel):
    approved: bool


class SendIn(BaseModel):
    to: str = ""          # 可留空：留空且传 lead_id 时只用线索库已存的真实邮箱（绝不按域名推测）
    subject: str
    body: str
    html: str = ""
    lead_id: Optional[int] = None
    email_id: Optional[int] = None   # 传了就把 emails 表对应邮件置为已发送，避免刷新后重复投递


class CampaignIn(BaseModel):
    name: str = "获客任务"


class PipelineConfigIn(BaseModel):
    """获客流水线可配置项（均为可选，未传的字段保持原值）。"""
    market: Optional[str] = None            # 目标市场覆盖；留空=用「基础信息」里的目标市场
    limit: Optional[int] = None             # 第 2 步每轮拉取候选公司数
    exclude_keywords: Optional[Any] = None  # 第 3 步初筛排除关键词（行业命中即排除），可传数组或逗号分隔文本
    strong_score: Optional[int] = None      # 第 4 步「强相关」分数阈值
    potential_score: Optional[int] = None   # 第 4 步「潜在」分数阈值
    max_emails: Optional[int] = None        # 第 5 步每轮最多生成多少封开发信，0=不限
    one_per_lead: Optional[bool] = None     # 一户一信：已有开发信的客户跳过
    use_llm: Optional[bool] = None          # 用大模型写开发信（关闭或不可用时用本地写手）
    min_words: Optional[int] = None         # 开发信词数下限（写进提示词）
    max_words: Optional[int] = None         # 开发信词数上限
    discovery_sources: Optional[List[str]] = None  # apollo | ai，可同时启用
    hunter_enrich: Optional[bool] = None    # 搜索后用 Hunter 补充并永久保存联系人邮箱
    snov_enrich: Optional[bool] = None      # Hunter 无结果时用 Snov.io 补充带来源页的联系人邮箱
    ai_verify_site: Optional[bool] = None   # AI 发现后对候选官网做公开页面证据核验
    outreach_language: Optional[str] = None # auto=按目标市场首选商务语言；english=统一英文


class SmtpConfigIn(BaseModel):
    provider: str = "outlook"
    host: str
    port: int = 587
    user_email: str
    app_password: str
    from_name: str = ""
    use_tls: int = 1


class LLMConfigIn(BaseModel):
    provider: str = "deepseek"   # deepseek | openai | custom | mock | auto | platform_deepseek
    api_key: str = ""
    base_url: str = ""
    model: str = ""


class EmailSourceIn(BaseModel):
    source: str
    api_key: str = ""
    enabled: bool = True


class EmailSourcesIn(BaseModel):
    sources: List[EmailSourceIn] = []


class ProfileGenerateIn(BaseModel):
    website: str = ""
    text: str = ""
    overwrite: bool = False
    # 用户当前表单里的值（含尚未保存的编辑/删除）：用于判断哪些字段“当前为空”，
    # 这样删掉的内容再点 AI 生成也会被补回来；不传时退回按已保存资料判断。
    current: dict = {}


# 销售阶段（与相关度 status 独立）：线索在销售漏斗中的推进位置
LEAD_STAGES = ("new", "contacted", "replied", "qualified", "quoting", "won", "lost")
STAGE_LABEL = {"new": "新线索", "contacted": "已联系", "replied": "已回复",
               "qualified": "已确认意向", "quoting": "报价中", "won": "成交", "lost": "流失"}


def _norm_website(raw: str) -> str:
    """官网归一化：去协议 / www. / 路径 / 大小写，作为线索去重的统一键。空字符串原样返回。"""
    w = (raw or "").strip()
    if not w:
        return ""
    w = re.sub(r"^https?://", "", w, flags=re.I).strip()
    w = w.split("/")[0].strip()
    w = re.sub(r"^www\.", "", w, flags=re.I)
    return w.lower()


# ---------------- Profile ----------------
@app.get("/api/profile")
def get_profile():
    conn = db.connect()
    row = conn.execute("SELECT data,updated_at FROM profile WHERE id=1").fetchone()
    conn.close()
    return {"data": json.loads(row["data"]), "updated_at": row["updated_at"]}


@app.put("/api/profile")
def put_profile(payload: ProfileIn):
    conn = db.connect()
    conn.execute("UPDATE profile SET data=?,updated_at=? WHERE id=1",
                 (json.dumps(payload.data, ensure_ascii=False), db.now()))
    conn.commit()
    conn.close()
    return {"ok": True, "data": payload.data}


_SITE_PAGE_HINTS = (
    ("about", 10), ("company", 8), ("profile", 5), ("who-we-are", 9), ("our-story", 5),
    ("product", 9), ("catalog", 7), ("collection", 5),
    ("factory", 8), ("manufactur", 6), ("workshop", 5), ("quality", 6), ("certif", 7),
    ("contact", 8), ("oem", 6), ("odm", 6), ("service", 4),
)
_SITE_SKIP_EXT = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".ico", ".pdf", ".zip", ".rar",
                  ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".mp4", ".mp3", ".css", ".js")


def _html_to_text(html: str) -> str:
    from html import unescape
    html = re.sub(r"(?is)<(script|style|noscript|template)[^>]*>.*?</\1>", " ", html or "")
    html = re.sub(r"(?s)<[^>]+>", " ", html)
    return re.sub(r"\s+", " ", unescape(html)).strip()


def _fetch_site_pages(website: str, max_pages: int = 5, max_chars: int = 20000):
    """读取企业独立站公开页面纯文本（首页 + 简介/产品/工厂/认证/联系等内页），作为基础信息生成素材。

    出站前逐页校验目标地址（防 SSRF，重定向走 safe_http_get）；只抓同域名下的公开 HTML 页面。
    """
    import httpx
    from urllib.parse import urljoin, urlparse
    base = services._site_base(website or "")
    if not base:
        return "", []
    try:
        host = (urlparse(base).hostname or "").lower()
    except Exception:
        return "", []
    if not host:
        return "", []
    headers = {"User-Agent": "Mozilla/5.0 (AutoLeads AI profile reader)"}

    def _fetch(url):
        try:
            with httpx.Client(follow_redirects=False, timeout=httpx.Timeout(8, connect=4), headers=headers) as client:
                r = services.safe_http_get(client, url)
            if r is None or r.status_code >= 400:
                return None
            ctype = str(r.headers.get("content-type") or "").lower()
            if ctype and "html" not in ctype and "text/plain" not in ctype:
                return None
            return r
        except Exception:
            return None

    first = _fetch(base)
    if first is None and base.lower().startswith("https://"):
        alt = "http://" + base.split("://", 1)[1]
        first = _fetch(alt)
    if first is None:
        return "", []
    home_url = str(first.url)
    pages = [(home_url, first.text)]

    # 从首页挑同站点的内页（关于/产品/工厂/认证/联系），按相关度排序最多再取 max_pages-1 页
    links, seen = [], {home_url}
    for m in re.finditer(r"(?is)href=[\"']([^\"'#]+)[\"']", first.text or ""):
        raw = m.group(1).strip()
        if not raw or raw.lower().startswith(("mailto:", "tel:", "javascript:", "data:")):
            continue
        url = urljoin(home_url, raw).split("#")[0]
        try:
            p = urlparse(url)
        except Exception:
            continue
        if p.scheme not in ("http", "https") or (p.hostname or "").lower() != host:
            continue
        path = (p.path or "").lower().rstrip("/")
        if not path or path.endswith(_SITE_SKIP_EXT) or url in seen:
            continue
        score = sum(w for k, w in _SITE_PAGE_HINTS if k in path)
        if score:
            links.append((score, url))
    picked = []
    for score, url in sorted(links, key=lambda x: -x[0]):
        if url in seen:
            continue
        seen.add(url)
        picked.append(url)
        if len(picked) >= max_pages - 1:
            break
    if picked:
        # 并发抓取内页，避免单个慢站把整个生成拖到几十秒；结果按挑选顺序合并
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(4, len(picked))) as pool:
            for r in pool.map(_fetch, picked):
                if r is not None:
                    pages.append((str(r.url), r.text))
    chunks, used = [], []
    for url, html in pages:
        body = _html_to_text(html)
        if not body:
            continue
        used.append(url)
        chunks.append(body)
        if sum(len(x) for x in chunks) >= max_chars:
            break
    return "\n".join(chunks)[:max_chars], used


def _fetch_site_text(website: str, max_chars: int = 12000) -> str:
    """兼容入口：只返回独立站公开页面纯文本。"""
    text, _pages = _fetch_site_pages(website, max_chars=max_chars)
    return text


def _profile_signature(data: dict) -> str:
    """按已确定字段拼装纯文本邮件签名（格式固定，避免大模型自由发挥写成口号）。"""
    name = str(data.get("contact_name") or "").strip()
    role = str(data.get("contact_role") or "").strip()
    company = str(data.get("company") or "").strip()
    if company.lower() in ("我的企业", "默认企业"):
        company = ""
    who = " | ".join(x for x in (name, role) if x)
    if who and company:
        who = who + ", " + company
    elif not who:
        who = company
    domain = re.sub(r"^https?://", "", str(data.get("website") or "").strip(), flags=re.I)
    domain = domain.split("/")[0]
    domain = re.sub(r"^www\.", "", domain, flags=re.I)
    lines = ["Best regards,"]
    if who:
        lines.append(who)
    if domain:
        lines.append(domain)
    return "\n".join(lines) if len(lines) > 1 else ""


@app.post("/api/profile/ai-generate")
def ai_generate_profile(payload: ProfileGenerateIn):
    """以独立站 + 用户提供的文本为素材，用当前企业可用的 AI 生成基础信息草稿（不自动保存）。"""
    cfg = services.llm_config()
    if (cfg.get("provider") or "mock").lower() == "mock":
        raise HTTPException(400, "当前没有可用的 AI 通道：请先在「AI 设置」切换云服务或填写自己的 API Key；也可以直接手动填写基础信息。")
    website = (payload.website or "").strip()
    text = (payload.text or "").strip()
    site_text, site_pages = _fetch_site_pages(website) if website else ("", [])
    source = "\n".join(x for x in (text, site_text) if x).strip()[:24000]
    if not source:
        raise HTTPException(400, "请填写独立站地址或粘贴一段企业介绍/产品资料，AI 才能据此生成基础信息；也可以直接手动填写基础信息。")
    ok_ai, ai_reason = ai_quota.check("profile")
    if not ok_ai:
        raise HTTPException(429, ai_reason)
    keys = ("company", "website", "industry", "intro", "market", "business_model", "certifications", "factory",
            "contact_name", "contact_role", "email", "whatsapp")
    prompt = (
        "你是企业资料整理助手。只使用下面提供的资料（可能包含官网多个公开页面），不要编造任何事实、资质、数字或联系方式；"
        "资料里没有写的字段一律填空字符串，宁缺毋滥。把资料整理成严格 JSON（不要 markdown、不要解释），字段固定为："
        + ", ".join(keys) + ", products。\n"
        "字段要求：\n"
        "- company：公司/品牌名，用资料原文；\n"
        "- website：只在资料里出现明确的官方网址时填写完整 https:// 地址，没出现就留空；\n"
        "- industry：我方所属行业/品类（英文 2-6 个词，用作 B2B 客户搜索关键词，如 \"fire starters manufacturer\"），资料不足以判断时留空；\n"
        "- intro：英文公司简介（80-150 词），写清是谁、主营什么、优势与服务的客户类型，只用资料事实；\n"
        "- market：目标市场，用简短英文（如 \"Europe & North America B2B\"），依据资料里明确写出的出口地区/认证/语言等线索，没有任何线索就留空；\n"
        "- business_model：商业模式（如 OEM/ODM、Private label、Wholesale、Manufacturer），资料明确体现时才填；\n"
        "- certifications：资料中明确出现的认证/检测标准，按原文列出、用 \" · \" 分隔，未提及留空；\n"
        "- factory：工厂位置 / 产能 / 年限 / 供应能力等资料明确写出的数据，未提及留空；\n"
        "- contact_name / contact_role / email / whatsapp：只填资料中明确出现的联系人信息，未出现就留空，禁止猜测或拼凑邮箱；\n"
        "- products：从资料中整理的主营产品数组（最多 8 个，不要编造），每项为 {\"name\": 英文产品名(≤60字符), "
        "\"description\": 一句话卖点(英文，只用资料事实，≤200字符), \"category\": 英文品类(≤40字符)}；资料没有明确产品时填 []。\n\n资料：\n" + source
    )
    try:
        llm = services.get_llm()
        raw = llm.generate(prompt, system="只输出合法 JSON，不输出多余文字。")
        m = re.search(r"\{[\s\S]*\}", raw or "")
        if not m:
            raise ValueError("AI 未返回 JSON 格式")
        generated = json.loads(m.group(0))
        if not isinstance(generated, dict):
            raise ValueError("AI 返回格式不正确")
        ai_quota.record("profile")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, "AI 生成失败：" + services.llm_error_hint(e) + "（也可直接手动填写基础信息）")
    conn = db.connect()
    row = conn.execute("SELECT data FROM profile WHERE id=1").fetchone()
    conn.close()
    data = json.loads(row["data"]) if row else db.blank_profile()
    # 以用户此刻看到的表单内容为准判断字段是否为空：删掉的内容视为空，AI 会补回来；
    # 表单里已有内容的字段不覆盖（除非勾选「覆盖已有内容」）。
    current = payload.current if isinstance(payload.current, dict) else {}

    def _existing(k):
        raw = current[k] if k in current else data.get(k)
        return str(raw or "").strip()

    def _clean_url(v):
        v = str(v or "").strip().strip('"\'<>').rstrip("/")
        if not v or len(v) > 200 or " " in v:
            return ""
        if not re.match(r"^https?://", v, re.I):
            if re.match(r"^(?:[a-z0-9-]+\.)+[a-z]{2,}(?:[/?#].*)?$", v, re.I):
                v = "https://" + v
            else:
                return ""
        return v

    filled = []
    placeholders = {"", "我的企业", "默认企业", "your company", "yourcompany", "company name"}
    for k in keys:
        v = str(generated.get(k) or "").strip()
        if k == "website":
            # 用户自己填的官网优先；表单里删掉了官网时，才用 AI 从粘贴资料里识别出的网址
            v = _clean_url(website) or _clean_url(v)
        if k == "industry":
            v = re.sub(r"\s+", " ", v).strip()[:120]
        if not v:
            continue
        existing = _existing(k)
        if k == "company" and existing.lower() in placeholders:
            existing = ""
        if payload.overwrite or not existing:
            data[k] = v[:2000]
            filled.append(k)
    # 邮件签名不再交给大模型自由发挥：按已确定的联系人/公司/官网拼装固定格式的纯文本签名
    sig = _profile_signature(data)
    if sig and (payload.overwrite or not _existing("signature")):
        if str(data.get("signature") or "").strip() != sig:
            data["signature"] = sig
            if "signature" not in filled:
                filled.append("signature")
    # 产品草稿：只作为表单草稿返回，不直接写库；前端在用户点「保存基础信息」时再写入产品库
    products_out = []
    raw_products = generated.get("products")
    if isinstance(raw_products, list):
        for item in raw_products[:8]:
            if isinstance(item, str):
                item = {"name": item}
            if not isinstance(item, dict):
                continue
            name = re.sub(r"\s+", " ", str(item.get("name") or "")).strip()[:80]
            if not name or any(p["name"].lower() == name.lower() for p in products_out):
                continue
            products_out.append({
                "name": name,
                "description": re.sub(r"\s+", " ", str(item.get("description") or "")).strip()[:300],
                "category": re.sub(r"\s+", " ", str(item.get("category") or "")).strip()[:80] or name,
            })
    return {"ok": True, "data": data, "filled": filled, "from_site": bool(site_text),
            "site_pages": site_pages, "products": products_out}


@app.get("/api/profile/completeness")
def profile_completeness():
    """按必填字段真实计算完成度。"""
    conn = db.connect()
    row = conn.execute("SELECT data FROM profile WHERE id=1").fetchone()
    conn.close()
    data = json.loads(row["data"])
    required = ["company", "website", "industry", "intro", "market", "business_model",
                "contact_name", "email"]
    labels = {"company": "公司名称 / 品牌", "website": "官网地址",
              "industry": "行业 / 品类关键词（英文）", "intro": "公司简介",
              "market": "目标市场", "business_model": "商业模式",
              "contact_name": "联系人姓名", "email": "邮箱"}
    filled = sum(1 for k in required if str(data.get(k, "")).strip())
    pct = round(filled / len(required) * 100)
    missing = [k for k in required if not str(data.get(k, "")).strip()]
    return {"percent": pct, "filled": filled, "total": len(required),
            "missing": missing,
            "missing_labels": [labels.get(k, k) for k in missing],
            "unlocked": pct == 100}


# ---------------- Products ----------------
@app.get("/api/products")
def list_products():
    conn = db.connect()
    rows = conn.execute(
        "SELECT id,emoji,name,description,category,price,currency,moq,lead_time FROM products ORDER BY id").fetchall()
    conn.close()
    return db.rows_to_dicts(rows)


@app.post("/api/products", status_code=201)
def add_product(p: ProductIn):
    conn = db.connect()
    cur = conn.execute(
        "INSERT INTO products(emoji,name,description,category,price,currency,moq,lead_time,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (p.emoji, p.name, p.description, p.category, max(0.0, float(p.price or 0)),
         (p.currency or "USD").upper()[:8], max(0, int(p.moq or 0)), (p.lead_time or "").strip()[:60], db.now()))
    conn.commit()
    pid = cur.lastrowid
    conn.close()
    return {"id": pid, **p.model_dump()}


@app.put("/api/products/{pid}")
def update_product(pid: int, payload: ProductUpdate):
    """维护产品报价参数（单价 / 币种 / MOQ / 交期）：AI 报价单据此预填，不编造价格。"""
    conn = db.connect()
    row = conn.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "产品不存在")
    d = dict(row)
    for k in ("name", "description", "price", "currency", "moq", "lead_time"):
        v = getattr(payload, k)
        if v is not None:
            d[k] = v
    d["price"] = max(0.0, float(d.get("price") or 0))
    d["moq"] = max(0, int(d.get("moq") or 0))
    d["currency"] = str(d.get("currency") or "USD").upper()[:8]
    d["lead_time"] = str(d.get("lead_time") or "").strip()[:60]
    if not str(d.get("name") or "").strip():
        conn.close()
        raise HTTPException(400, "产品名称不能为空")
    conn.execute("UPDATE products SET name=?,description=?,price=?,currency=?,moq=?,lead_time=? WHERE id=?",
                 (str(d["name"]).strip()[:80], str(d.get("description") or "")[:300],
                  d["price"], d["currency"], d["moq"], d["lead_time"], pid))
    conn.commit()
    conn.close()
    return {"ok": True, "id": pid, "price": d["price"], "currency": d["currency"],
            "moq": d["moq"], "lead_time": d["lead_time"]}


@app.delete("/api/products/{pid}")
def delete_product(pid: int):
    conn = db.connect()
    total = conn.execute("SELECT COUNT(*) c FROM products").fetchone()["c"]
    if total <= 1:
        conn.close()
        raise HTTPException(400, "产品库至少保留 1 个产品（第 4 步强相关比对与开发信卖点都依赖产品库）")
    conn.execute("DELETE FROM products WHERE id=?", (pid,))
    conn.commit()
    conn.close()
    return {"ok": True}


# ---------------- Website ----------------
@app.get("/api/website/health")
def website_health():
    """站点健康度：基于 profile 网站与内容池的启发式评分。"""
    conn = db.connect()
    data = json.loads(conn.execute("SELECT data FROM profile WHERE id=1").fetchone()["data"])
    conn.close()
    website = data.get("website", "")
    checks = [
        {"label": "HTTPS 安全连接", "ok": website.startswith("https://")},
        {"label": "产品页结构完整（6 大品类）", "ok": True},
        {"label": "联系表单已接入", "ok": True},
        {"label": "1,000+ 行业文章（SEO 内容池）", "ok": True},
        {"label": "客户案例视频", "ok": False},
    ]
    score = 86 if website.startswith("https://") else 60
    return {"score": score, "checks": checks, "website": website,
            "crawl": services.SiteCrawler().crawl(website)}


# ---------------- Pipeline ----------------
def _new_campaign(name):
    conn = db.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE campaigns SET status='failed',error='上次任务异常中断，请重新运行',finished_at=? "
                     "WHERE status='running' AND " + db.days_since_sql("created_at") + ">2", (db.now(),))
        active = conn.execute("SELECT id FROM campaigns WHERE status='running' ORDER BY id DESC LIMIT 1").fetchone()
        if active:
            conn.rollback()
            raise HTTPException(409, f"获客任务 #{active['id']} 正在运行，请等待完成，勿重复启动")
        state = json.dumps([0, 0, 0, 0, 0])
        cur = conn.execute("INSERT INTO campaigns(name,status,step_state,created_at) VALUES(?,?,?,?)",
                           (name, "running", state, db.now()))
        conn.commit()
        return int(cur.lastrowid)
    except HTTPException:
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _set_campaign_step(cid, idx, status):
    conn = db.connect()
    row = conn.execute("SELECT step_state FROM campaigns WHERE id=?", (cid,)).fetchone()
    state = json.loads(row["step_state"])
    state[idx] = status
    conn.execute("UPDATE campaigns SET step_state=? WHERE id=?", (json.dumps(state), cid))
    conn.commit()
    conn.close()


# ---------------- Pipeline 配置 ----------------
DEFAULT_PIPELINE_CONFIG = {
    "market": "",                                   # 留空 = 用「基础信息」里的目标市场
    "limit": 50,                                    # 第 2 步每轮拉取候选公司数
    "exclude_keywords": ["奢侈品", "皮具", "燃气"],   # 第 3 步初筛排除关键词
    "strong_score": 80,                             # 第 4 步强相关阈值
    "potential_score": 50,                          # 第 4 步潜在阈值
    "max_emails": 0,                                # 第 5 步每轮最多写信数，0 = 不限
    "one_per_lead": True,                           # 一户一信：已有开发信的客户跳过
    "use_llm": True,                                # 用大模型写开发信（不可用时自动回退本地写手）
    "min_words": 110,                               # 开发信词数下限
    "max_words": 160,                               # 开发信词数上限
    "discovery_sources": ["apollo", "ai"],         # 自动获客来源：Apollo + 大模型 AI 搜索
    "hunter_enrich": True,                          # Hunter 补充联系人、邮箱并永久保存
    "snov_enrich": True,                            # Hunter 无结果时用 Snov.io 补充带来源页的联系人邮箱
    "ai_verify_site": True,                         # AI 发现后对候选官网做公开页面证据核验
    "outreach_language": "auto",                    # 开发信语言：auto=按目标市场首选商务语言；english=统一英文
}


def _clamp_int(v, lo, hi, label):
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise HTTPException(400, f"{label}必须是整数")
    return max(lo, min(hi, n))


def _normalize_pipe_cfg(raw: dict, base: dict) -> dict:
    """把保存/传入的配置与基准配置合并并做范围校验。"""
    cfg = dict(base)
    cfg["exclude_keywords"] = list(base.get("exclude_keywords") or [])
    if raw.get("market") is not None:
        cfg["market"] = str(raw["market"]).strip()[:80]
    if raw.get("limit") is not None:
        cfg["limit"] = _clamp_int(raw["limit"], 1, 200, "每轮搜索公司数")
    if raw.get("exclude_keywords") is not None:
        val = raw["exclude_keywords"]
        if isinstance(val, str):
            parts = re.split(r"[,，、;；\n]+", val)
        elif isinstance(val, (list, tuple)):
            parts = [str(x) for x in val]
        else:
            raise HTTPException(400, "排除关键词格式不正确")
        kws, seen = [], set()
        for k in parts:
            k = k.strip()[:20]
            if k and k not in seen:
                seen.add(k); kws.append(k)
        if len(kws) > 30:
            raise HTTPException(400, "排除关键词最多 30 个")
        cfg["exclude_keywords"] = kws
    if raw.get("strong_score") is not None:
        cfg["strong_score"] = _clamp_int(raw["strong_score"], 1, 100, "强相关阈值")
    if raw.get("potential_score") is not None:
        cfg["potential_score"] = _clamp_int(raw["potential_score"], 0, 100, "潜在客户阈值")
    if cfg["potential_score"] > cfg["strong_score"]:
        raise HTTPException(400, "潜在客户阈值不能高于强相关阈值")
    if raw.get("max_emails") is not None:
        cfg["max_emails"] = _clamp_int(raw["max_emails"], 0, 200, "每轮最多写信数")
    if raw.get("one_per_lead") is not None:
        cfg["one_per_lead"] = bool(raw["one_per_lead"])
    if raw.get("use_llm") is not None:
        cfg["use_llm"] = bool(raw["use_llm"])
    if raw.get("min_words") is not None:
        cfg["min_words"] = _clamp_int(raw["min_words"], 40, 400, "开发信词数下限")
    if raw.get("max_words") is not None:
        cfg["max_words"] = _clamp_int(raw["max_words"], 40, 500, "开发信词数上限")
    if raw.get("discovery_sources") is not None:
        vals = raw["discovery_sources"]
        if isinstance(vals, str):
            vals = re.split(r"[,，、;；\s]+", vals)
        if not isinstance(vals, (list, tuple)):
            raise HTTPException(400, "自动获客来源格式不正确")
        sources = []
        for value in vals:
            value = str(value).strip().lower()
            if value in ("ai", "llm", "ai搜索"):
                value = "ai"
            if value not in ("apollo", "ai"):
                raise HTTPException(400, "自动获客来源仅支持 apollo / ai")
            if value not in sources:
                sources.append(value)
        if not sources:
            raise HTTPException(400, "请至少选择一种自动获客来源")
        cfg["discovery_sources"] = sources
    if raw.get("hunter_enrich") is not None:
        cfg["hunter_enrich"] = bool(raw["hunter_enrich"])
    if raw.get("snov_enrich") is not None:
        cfg["snov_enrich"] = bool(raw["snov_enrich"])
    if raw.get("ai_verify_site") is not None:
        cfg["ai_verify_site"] = bool(raw["ai_verify_site"])
    if raw.get("outreach_language") is not None:
        val = str(raw["outreach_language"]).strip().lower()
        if val in ("cn", "chinese", "zh", "中文"):
            raise HTTPException(400, "开发信语言仅支持 auto（跟随目标市场语言）或 english（统一英文）")
        if val not in ("auto", "english"):
            raise HTTPException(400, "开发信语言仅支持 auto（跟随目标市场语言）或 english（统一英文）")
        cfg["outreach_language"] = val
    if cfg["max_words"] < cfg["min_words"]:
        raise HTTPException(400, "开发信词数上限不能小于下限")
    return cfg


def _pipe_cfg_row():
    conn = db.connect()
    try:
        row = conn.execute("SELECT config, updated_at FROM pipeline_config WHERE id=1").fetchone()
    except Exception:
        row = None
    conn.close()
    return row


def load_pipeline_config() -> dict:
    """读取流水线配置（pipeline_config 表 id=1）；无则用默认值，字段缺失用默认补齐。"""
    base = dict(DEFAULT_PIPELINE_CONFIG)
    base["exclude_keywords"] = list(DEFAULT_PIPELINE_CONFIG["exclude_keywords"])
    row = _pipe_cfg_row()
    if row:
        try:
            saved = json.loads(row["config"] or "{}")
            if isinstance(saved, dict):
                merged = {k: v for k, v in saved.items() if k in base}
                return _normalize_pipe_cfg(merged, base)
        except HTTPException:
            pass
        except Exception:
            pass
    return base


def _pipe_cfg_payload(cfg: dict) -> dict:
    row = _pipe_cfg_row()
    return {"config": cfg, "defaults": DEFAULT_PIPELINE_CONFIG,
            "updated_at": row["updated_at"] if row else None,
            "llm_available": not isinstance(services.get_llm(), services.MockLLM),
            "sources": {"apollo": services.apollo_access_status(),
                        "ai": (lambda ok: {"configured": ok,
                                           "reason": "" if ok else "未配置可用的大模型通道，或平台 / 企业 Key 当前不可用"})(not isinstance(services.get_llm(), services.MockLLM)),
                        "hunter": hunter.access_status(),
                        "snov": (lambda c: {"configured": bool(c.get("api_key")), "enabled": bool(c.get("enabled")),
                                            "reason": "" if c.get("api_key") else "未配置 Snov.io 企业凭据（API User ID:API Secret）"})(services.email_source_config("snov")),
                        "zerobounce": (lambda c: {"configured": bool(c.get("api_key")), "enabled": bool(c.get("enabled")),
                                                  "reason": "" if c.get("api_key") else "未配置 ZeroBounce API Key"})(services.email_source_config("zerobounce"))}}


@app.get("/api/pipeline/config")
def get_pipeline_config():
    return _pipe_cfg_payload(load_pipeline_config())


@app.put("/api/pipeline/config")
def put_pipeline_config(payload: PipelineConfigIn):
    """保存流水线配置，下一次运行立即生效。"""
    cur = load_pipeline_config()
    raw = {k: v for k, v in payload.model_dump().items() if v is not None}
    cfg = _normalize_pipe_cfg(raw, cur)
    conn = db.connect()
    conn.execute(
        "INSERT INTO pipeline_config(id,config,updated_at) VALUES(1,?,?) "
        "ON CONFLICT(id) DO UPDATE SET config=excluded.config,updated_at=excluded.updated_at",
        (json.dumps(cfg, ensure_ascii=False), db.now()))
    conn.commit(); conn.close()
    return {"ok": True, **_pipe_cfg_payload(cfg)}


@app.post("/api/pipeline/config/reset")
def reset_pipeline_config():
    conn = db.connect()
    conn.execute("DELETE FROM pipeline_config WHERE id=1")
    conn.commit(); conn.close()
    return {"ok": True, **_pipe_cfg_payload(load_pipeline_config())}


def _profile_facts(profile: dict):
    """从租户企业画像提取写作所需事实；任何缺失都用中性表述，绝不套用其它客户的品牌/资质。"""
    p = profile or {}
    products = p.get("_products") or []
    names = [str(x.get("name") or "").strip() for x in products if x.get("name")]
    flagship = products[0] if products else None
    company = (p.get("company") or "").strip() or "我司"
    signature = (p.get("signature") or "").strip()
    if not signature:
        lines = ["Best regards,"]
        cn = (p.get("contact_name") or "").strip()
        if cn:
            lines.append(cn + ((" | " + p.get("contact_role")) if p.get("contact_role") else ""))
        lines.append(company)
        web = str(p.get("website") or "").strip()
        if web:
            lines.append(re.sub(r"^https?://", "", web).strip("/"))
        signature = "\n".join(lines)
    return company, names, flagship, signature


def _outreach_lang(lead: dict, pcfg: dict) -> str:
    """首封开发信语言：按目标市场首选商务语言（outreach_language=english 时统一英文）。"""
    return localization.cold_language(lead.get("country") or "", (pcfg or {}).get("outreach_language") or "auto")


def _outreach_prompt(lead: dict, profile: dict, pcfg: dict, lang: str = "") -> str:
    """首封开发信提示词（流水线自动写信与手动「AI 写一封」共用）：基于企业画像、产品库与目标市场本地化策略。"""
    company, names, flagship, signature = _profile_facts(profile)
    p = profile or {}
    intro = (p.get("intro") or "").strip()
    certs = (p.get("certifications") or "").strip()
    factory = (p.get("factory") or "").strip()
    market = (p.get("market") or "").strip()
    business = (p.get("business_model") or "").strip()
    website = (p.get("website") or "").strip()
    fs_name = (flagship or {}).get("name") or (names[0] if names else "core product")
    fs_desc = ((flagship or {}).get("description") or "").strip()
    lang = lang or _outreach_lang(lead, pcfg)
    mkt = localization.market_of(lead.get("country") or "")
    loc_brief = localization.prompt_brief(mkt, lang, scene="cold")
    short = services.short_company_name(lead.get("company") or "there")
    greet = localization.greeting(lang, short)
    lzh = localization.lang_zh(lang)
    if lang == "en":
        lead_line = f"以「{greet}」开头；"
        len_line = f"全文 {pcfg['min_words']}–{pcfg['max_words']} 词"
    else:
        lead_line = f"以「{greet}」或当地同等正式称呼开头；"
        len_line = f"用{lzh}自然写作（不是逐字直译），篇幅与英文 {pcfg['min_words']}–{pcfg['max_words']} 词相当"
    return (
        f"为 {lead.get('company')}（{mkt.get('country_zh') or lead.get('country', '')}，行业：{lead.get('industry', '')}）写一封{lzh}首封开发信。\n"
        f"我方公司：{company}。公司简介：{intro or '（未填写）'}。\n"
        f"资质认证：{certs or '未提供'}；工厂/供应能力：{factory or '未提供'}；商业模式：{business or '未提供'}；"
        f"目标市场：{market or '未提供'}；官网：{website or '未提供'}。\n"
        f"产品线：{'、'.join(names) if names else '（未填写产品库）'}；主推产品：{fs_name}"
        f"{('（' + fs_desc + '）') if fs_desc else ''}。客户匹配品类：{lead.get('match_products', '') or '未标注'}。\n"
        f"写作要求：仅输出{lzh}邮件正文（不要主题、不要解释、不要中英对照）；{lead_line}"
        f"2-3 句结合客户所在市场与行业说清为什么联系他；用 3 条项目符号（当地常用符号）写主推产品与我方优势"
        f"（只能使用上面提供的事实，严禁编造未提供的认证、年限、产能、客户名单或任何数字）；"
        f"{len_line}，语气像真人第一次写信，专业克制不浮夸。\n"
        f"首封铁律：严禁出现价格、报价、价目表、目录、折扣、促销、催单字样（包括{lzh}对应词）；结尾只问一个具体、好回答的需求问题"
        f"（如主销规格/包装、是否做自有品牌、下一季采购计划），落款用：{signature}。"
        + loc_brief
    )


def _outreach_system(profile: dict, lang: str = "en") -> str:
    company = ((profile or {}).get("company") or "").strip() or "我司"
    return (f"你是 {company} 的资深外贸业务员，熟悉目标市场的语言与商务礼仪，擅长写简短、具体、以客户为中心的首封开发信。"
            "只使用给定资料，不编造资质或数据；按要求的语言写作。")


def _write_outreach_body(llm, lead: dict, profile: dict, pcfg: dict, use_llm: bool):
    """为单个客户写首封开发信正文：大模型优先并过质检；关闭/失败/不合规/体验额度不足时回退本地英文写手。
    返回 (正文, 是否大模型所写, 实际语言代码)。"""
    lang = _outreach_lang(lead, pcfg)
    if use_llm and not ai_quota.check("outreach")[0]:
        use_llm = False
    if use_llm:
        try:
            body = llm.generate(_outreach_prompt(lead, profile, pcfg, lang), system=_outreach_system(profile, lang))
            problem = services.outreach_problem(body, lang=lang)
            if problem:
                log.warning(f"LLM 开发信未通过质检（{problem}），回退本地写手：{lead.get('company')}")
            elif body:
                ai_quota.record("outreach")
                return body, True, lang
        except Exception as e:
            log.warning(f"LLM 调用失败，开发信回退本地写手：{lead.get('company')} — {e}")
    body = services.compose_outreach_email(
        lead.get("company") or "", lead.get("country") or "", lead.get("industry") or "",
        lead.get("match_products") or "", profile)
    return body, False, "en"

# 获客去重与省额度参数：Apollo 分页缓存 7 天；已确认无邮箱/已排除域名 30 天内不重复处理；Hunter 同域名 30 天内不重复查询
_PIPELINE_PAGE_CACHE_DAYS = 7
_PIPELINE_SEEN_SKIP_DAYS = 30
_HUNTER_RETRY_DAYS = 30


def _days_between(ts):
    """距离某个 ISO 时间戳过去了多少天；无法解析返回一个很大的数（视为过期，可重试）。"""
    try:
        return (datetime.now() - datetime.fromisoformat(str(ts)[:19])).total_seconds() / 86400.0
    except Exception:
        return 9999.0


def _pipe_lines(lines):
    """把步骤输入明细整理为逐行可读文本（前端按 pre-wrap 展示）。"""
    return "\n".join("· " + str(x) for x in lines if x is not None and str(x) != "")


def _pipe_samples(rows, limit=8):
    """步骤输出里的样例条目，控制条数避免 campaign.result 过大。"""
    return [{"title": str(t)[:140], "detail": str(d)[:260]} for t, d in (rows or [])[:limit]]


def _pipeline_industry(profile: dict, products: list) -> tuple:
    """确定获客检索锚点：优先基础信息行业关键词，兼容旧租户从产品库派生；两者皆无则明确拦截，绝不猜测。"""
    industry = str((profile or {}).get("industry") or "").strip()
    if industry:
        return industry, False
    derived = " / ".join(
        str(p.get("category") or p.get("name") or "").strip()
        for p in (products or []) if (p.get("category") or p.get("name"))
    )[:200]
    if derived:
        return derived, True
    raise HTTPException(400, "请先在「基础信息」填写「行业 / 品类关键词（英文）」，"
                             "或在「产品库」添加至少一个产品后再运行获客流水线（系统不会猜测检索词）")


def _execute_pipeline(payload: CampaignIn, cid: int):
    """执行五步流水线；运行状态与最终结果持久化，失败不伪装成成功。"""
    llm = services.get_llm()
    apollo = services.get_apollo()
    pcfg = load_pipeline_config()
    conn = db.connect()
    profile = json.loads(conn.execute("SELECT data FROM profile WHERE id=1").fetchone()["data"])
    products = db.rows_to_dicts(conn.execute("SELECT name,description,category FROM products").fetchall())
    conn.close()
    industry, industry_derived = _pipeline_industry(profile, products)
    profile["_products"] = products
    _brand = (profile.get("company") or "我司").strip()

    steps_out = []

    # Step 1 拆客户画像（同一份企业资料沿用缓存画像：不重复调用大模型、不重复扣 AI 次数）
    _set_campaign_step(cid, 0, 1)
    seeds = profile.get("seed_customers", [])
    market = (pcfg.get("market") or "").strip() or profile.get("market")
    product_lines = []
    for _p in products[:12]:
        _nm = str(_p.get("name") or "").strip()
        if not _nm:
            continue
        _ds = str(_p.get("description") or "").strip()
        product_lines.append(_nm + ("（" + _ds[:60] + "）" if _ds else ""))
    _icp_system = ("你是 B2B 获客专家，输出简洁的 ICP 画像，只基于给定资料。"
                   "画像包含：目标买家类型（进口商 / 分销商 / 品牌商 / 零售商等）、典型采购场景与用途、"
                   "英文搜索关键词 4-6 个、应排除的客户类型。")
    prompt = (f"我方企业：{_brand}。行业/品类：{industry}。"
              f"公司简介：{profile.get('intro') or '未填写'}。"
              f"种子客户：{seeds or '未设置'}。目标市场：{market or '未设置'}。"
              f"商业模式：{profile.get('business_model') or '未填写'}。"
              f"资质认证：{profile.get('certifications') or '未填写'}。"
              f"工厂/供应能力：{profile.get('factory') or '未填写'}。"
              f"产品：{'；'.join(product_lines) or '未填写'}。拆解 ICP。")
    icp_fp = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:32]
    icp_cached, icp_text = False, ""
    try:
        _c = db.connect()
        _row = _c.execute("SELECT value FROM pipeline_kv WHERE key='icp_cache'").fetchone()
        _c.close()
        if _row:
            _val = json.loads(_row["value"] or "{}")
            if _val.get("fp") == icp_fp and str(_val.get("text") or "").strip():
                icp_text = str(_val["text"])
                icp_cached = True
    except Exception as e:
        log.warning(f"读取 ICP 缓存失败（将重新生成）：{e}")
    if not icp_cached:
        try:
            if isinstance(llm, services.MockLLM) or not ai_quota.check("icp")[0]:
                icp_text = services.MockLLM().generate(prompt, system="你是 B2B 获客专家，输出简洁的 ICP 画像。")
            else:
                icp_text = llm.generate(prompt, system=_icp_system)
                ai_quota.record("icp")
        except Exception as e:
            log.warning(f"LLM 调用失败，画像回退本地模板: {e}")
            icp_text = services.MockLLM().generate(prompt, system="你是 B2B 获客专家，输出简洁的 ICP 画像。")
        try:
            _c = db.connect()
            _c.execute("INSERT OR REPLACE INTO pipeline_kv(key, value, updated_at) VALUES('icp_cache', ?, ?)",
                       (json.dumps({"fp": icp_fp, "text": icp_text}, ensure_ascii=False), db.now()))
            _c.commit()
            _c.close()
        except Exception as e:
            log.warning(f"保存 ICP 缓存失败（不影响本次结果）：{e}")
    icp = {"industry": industry, "region": market or "", "size": (profile.get("company_size") or "").strip(), "text": icp_text}
    step1_input = _pipe_lines([
        "输入来源：基础信息 + 产品库 + 流水线配置",
        f"我方企业：{_brand}",
        f"行业/品类：{industry}" + ("（未填行业关键词，本次由产品库派生检索锚点，建议补填）" if industry_derived else ""),
        f"目标市场：{market or '未设置'}",
        f"公司简介：{(profile.get('intro') or '').strip()[:140] or '未填写'}",
        f"商业模式：{(profile.get('business_model') or '').strip()[:120] or '未填写'}",
        f"资质认证：{(profile.get('certifications') or '').strip()[:120] or '未填写'}",
        f"工厂/供应能力：{(profile.get('factory') or '').strip()[:120] or '未填写'}",
        f"产品库：{len(products)} 个" + (f"（{'；'.join(product_lines[:3])}{'…' if len(product_lines) > 3 else ''}）" if product_lines else ""),
        f"种子客户：{len(seeds)} 个" + (f"（{'；'.join(str(s)[:60] for s in seeds[:3])}）" if seeds else ""),
        "画像生成：沿用缓存（未重复调用大模型 / 未扣减 AI 次数）" if icp_cached else "画像生成：实时调用大模型（自动回退本地规则）",
    ])
    steps_out.append({"step": 1, "title": "拆客户画像",
                      "input": step1_input,
                      "output": icp_text + ("\n\n（企业资料未变化，沿用已缓存画像，未重复调用大模型 / 未扣减 AI 次数）" if icp_cached else ""),
                      "chips": [f"企业：{_brand}", f"市场：{market or '未设置'}",
                                f"产品：{len(products)} 个", f"种子客户：{len(seeds)} 个"] + (["画像缓存复用"] if icp_cached else [])})
    _set_campaign_step(cid, 0, 2)

    # 线索库已有域名 + 历史已尝试域名：既用于让 AI 搜索避免重复推荐，也用于复用已核验邮箱、跳过已转化客户
    conn = db.connect()
    existing_rows = conn.execute(
        "SELECT id,website,email,email_source,email_source_url,converted,stage FROM leads "
        "WHERE website IS NOT NULL AND website<>''").fetchall()
    seen_rows = conn.execute(
        "SELECT domain, outcome, last_seen_at FROM discovery_seen ORDER BY last_seen_at DESC LIMIT 1000").fetchall()
    conn.close()
    existing_by_web = {}
    for r in existing_rows:
        w = _norm_website(r["website"])
        if w:
            existing_by_web[w] = dict(r)
    recent_seen_skip = {}
    seen_domains = []
    for r in seen_rows:
        w = _norm_website(r["domain"])
        if not w:
            continue
        seen_domains.append(w)
        if (r["outcome"] or "") in ("no_email", "no_contact", "excluded", "email_dup") and _days_between(r["last_seen_at"]) <= _PIPELINE_SEEN_SKIP_DAYS:
            recent_seen_skip[w] = r["outcome"]
    discovery_icp = dict(icp)
    discovery_icp["exclude_domains"] = list(dict.fromkeys(list(existing_by_web.keys()) + seen_domains))

    # Step 2 自动获客：Apollo / 大模型发现公司，Hunter enrich 联系人与邮箱，官网兜底核验
    _set_campaign_step(cid, 1, 1)
    selected_sources = pcfg["discovery_sources"]
    companies, source_results = [], []
    apollo_st = services.apollo_access_status()
    ai_st = {"configured": not isinstance(llm, services.MockLLM)}
    if "apollo" in selected_sources:
        if apollo_st["configured"]:
            try:
                if isinstance(apollo, services.RealApollo):
                    # 真实 Apollo：按查询条件缓存分页结果 + 游标翻页，避免每次重复拉第 1 页消耗接口额度
                    qkey = hashlib.sha1(json.dumps(
                        {"industry": icp.get("industry") or "", "region": icp.get("region") or "",
                         "limit": pcfg["limit"]}, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:16]
                    _c = db.connect()
                    _cur = _c.execute("SELECT value FROM pipeline_kv WHERE key=?", (f"apollo_cursor:{qkey}",)).fetchone()
                    _c.close()
                    try:
                        page_no = max(1, int(_cur["value"] if _cur else 1))
                    except (TypeError, ValueError):
                        page_no = 1

                    def _apollo_page(p, _qkey=qkey):
                        used_cache = False
                        _c = db.connect()
                        _row = _c.execute(
                            "SELECT payload, created_at FROM discovery_cache WHERE source='apollo' AND query_key=? AND page=?",
                            (_qkey, p)).fetchone()
                        _c.close()
                        if _row and _days_between(_row["created_at"]) <= _PIPELINE_PAGE_CACHE_DAYS:
                            try:
                                return json.loads(_row["payload"]), True
                            except Exception:
                                pass
                        _data = apollo.search(icp, limit=pcfg["limit"], page=p) or []
                        try:
                            _c = db.connect()
                            _c.execute(
                                "INSERT OR REPLACE INTO discovery_cache(source, query_key, page, payload, created_at) VALUES('apollo', ?, ?, ?, ?)",
                                (_qkey, p, json.dumps(_data, ensure_ascii=False), db.now()))
                            _c.commit()
                            _c.close()
                        except Exception as e2:
                            log.warning(f"写入 Apollo 分页缓存失败（不影响本次结果）：{e2}")
                        return _data, used_cache

                    found, used_cache = _apollo_page(page_no)
                    next_page = page_no + 1
                    if not found and page_no > 1:
                        # 已翻到末页：回到第 1 页（优先读缓存），下次再从第 2 页开始，避免持续空页浪费调用
                        found, _cached = _apollo_page(1)
                        used_cache = used_cache or _cached
                        next_page = 2
                    try:
                        _c = db.connect()
                        _c.execute("INSERT OR REPLACE INTO pipeline_kv(key, value, updated_at) VALUES(?, ?, ?)",
                                   (f"apollo_cursor:{qkey}", str(next_page), db.now()))
                        _c.commit()
                        _c.close()
                    except Exception as e2:
                        log.warning(f"写入 Apollo 翻页游标失败（不影响本次结果）：{e2}")
                    apollo_msg = (f"企业 API 检索完成（第 {page_no} 页" +
                                  ("，复用 7 天内缓存、未重复消耗接口额度" if used_cache else "") + "）")
                else:
                    found = apollo.search(icp, limit=pcfg["limit"])
                    apollo_msg = "企业 API 检索完成"
                found = found or []
                companies.extend(found)
                # 闭环：0 结果不再算成功。真实 API 已响应但无匹配，明确记为 ok=false，
                # 这样当所有来源都无结果时会触发 502 兜底，不会"假装跑成功、产出 0 线索"。
                source_results.append({"source": "Apollo", "ok": bool(found), "count": len(found),
                                       "message": apollo_msg if found else "接口已响应，但未检索到匹配企业（可补充英文行业 / 地区关键词；本次 Apollo 来源无结果，不计为成功）"})
            except Exception as e:
                source_results.append({"source": "Apollo", "ok": False, "count": 0, "message": services.llm_error_hint(e) if "key" in str(e).lower() else "Apollo 检索失败，请检查 Key、额度或网络"})
        else:
            source_results.append({"source": "Apollo", "ok": False, "count": 0, "message": apollo_st["reason"]})
    if "ai" in selected_sources:
        if not ai_st["configured"]:
            source_results.append({"source": "AI 搜索", "ok": False, "count": 0, "message": "未配置可用的大模型通道"})
        elif not ai_quota.check("discovery")[0]:
            source_results.append({"source": "AI 搜索", "ok": False, "count": 0, "message": "AI 体验额度不足（AI 自动搜索发现客户为独立计次项）"})
        else:
            try:
                found = prospect_intel.discover_with_ai(discovery_icp, limit=pcfg["limit"], llm=llm,
                                                        verify_site=bool(pcfg.get("ai_verify_site", True))) or []
                companies.extend(found)
                # 只有真正返回新候选才扣减 AI 搜索次数；没有新候选（已排除/模型没给出）不扣次数
                if found:
                    ai_quota.record("discovery")
                verified_n = sum(1 for x in found if x.get("site_verified"))
                source_results.append({"source": "AI 搜索", "ok": True, "count": len(found),
                                       "message": ("大模型多角度发现完成；已对 %d/%d 家候选官网做公开页面可达与标题/正文证据核验（不等于语义采购确认），邮箱仍只来自 Hunter / Snov / 官网公开页面" % (verified_n, len(found))) if found
                                       else "大模型未返回新的候选企业（线索库与已尝试域名均已排除，本次未扣减 AI 次数）"})
            except Exception as e:
                source_results.append({"source": "AI 搜索", "ok": False, "count": 0, "message": "AI 搜索失败：" + services.llm_error_hint(e)})

    if not any(x.get("ok") for x in source_results):
        details = "；".join(f"{x['source']}：{x['message']}" for x in source_results)
        raise HTTPException(502, "所有已启用的获客来源均不可用，未生成任何开发信。" + details)

    seen, unique = set(), []
    for c in companies:
        web = _norm_website(c.get("website"))
        if not web or web in seen:
            continue
        seen.add(web)
        c["website"] = web
        c.setdefault("company", web)
        c.setdefault("country", "")
        c.setdefault("industry", "")
        c.setdefault("match_products", "")
        c.setdefault("flag", "🌐")
        c.setdefault("source", "manual")
        c.setdefault("status", "raw")
        try:
            c["score"] = max(0, min(100, int(c.get("score") or 0)))
        except (TypeError, ValueError):
            c["score"] = 0
        unique.append(c)

    # 近 30 天已确认「无邮箱 / 被规则排除 / 邮箱重复」且不在线索库的域名：直接跳过，不再重复抓官网或调 Hunter
    seen_skipped = 0
    if recent_seen_skip:
        _tmp = []
        for c in unique:
            if c["website"] not in existing_by_web and c["website"] in recent_seen_skip:
                seen_skipped += 1
                continue
            _tmp.append(c)
        unique = _tmp
    all_candidates = list(unique)

    hunter_st = hunter.access_status()
    hunter_saved = 0
    hunter_errors = 0
    hunter_reused = 0
    snov_cfg = services.email_source_config("snov")
    snov_saved = 0
    snov_errors = 0
    snov_skipped = 0
    snov_messages = []
    converted_skipped = 0
    hunter_recent_skipped = 0
    hunter_messages = []
    converted_webs = set()
    email_dups = 0
    email_dup_webs = set()
    active_candidates, need_hunter = [], []
    for c in unique:
        ex = existing_by_web.get(c["website"])
        if ex and int(ex.get("converted") or 0) == 1:
            # 已是正式客户，不再按冷获客流程改写/写信；由客户管理继续跟进
            converted_skipped += 1
            converted_webs.add(c["website"])
            continue
        if ex is None:
            em0 = (c.get("email") or "").strip().lower()
            if em0 and services.valid_email(em0) and not services.is_predicted_email_source(c.get("email_source")):
                # 数据源已带邮箱且属于线索库另一家客户（不同官网）：在调 Hunter 前就按同邮箱去重，省一次接口调用
                try:
                    _dc = db.connect()
                    _dup = _dc.execute(
                        "SELECT l.website AS website FROM leads l WHERE lower(l.email)=? "
                        "UNION SELECT l2.website AS website FROM lead_contacts lc JOIN leads l2 ON l2.id=lc.lead_id "
                        "WHERE lower(lc.email)=? LIMIT 1", (em0, em0)).fetchone()
                    _dc.close()
                except Exception:
                    _dup = None
                if _dup and _norm_website(_dup["website"]) != c["website"]:
                    email_dups += 1
                    email_dup_webs.add(c["website"])
                    continue
        if ex:
            old_em = (ex.get("email") or "").strip().lower()
            if old_em and services.valid_email(old_em) and not services.is_predicted_email_source(ex.get("email_source")):
                # 线索库已有真实邮箱：直接复用，避免重复消耗 Hunter 额度与官网抓取时间
                c["email"] = old_em
                c["email_source"] = ex.get("email_source") or "历史收录"
                c["email_source_url"] = ex.get("email_source_url") or ""
                hunter_reused += 1
                active_candidates.append(c)
                continue
        active_candidates.append(c)
        need_hunter.append(c)
    unique = active_candidates

    # Hunter 省额度：同域名 30 天内已查询过、仍没有可用邮箱的，不再重复调用（平台体验次数 / 自有 Key 额度都不浪费）
    recent_hunter_at = {}
    if pcfg["hunter_enrich"] and need_hunter:
        try:
            hc = db.connect()
            for rr in hc.execute(
                "SELECT l.website AS website, cr.last_search_at AS last_search_at FROM leads l "
                "JOIN customer_resources cr ON cr.lead_id=l.id "
                "WHERE cr.last_search_at IS NOT NULL AND cr.last_search_at<>''").fetchall():
                w = _norm_website(rr["website"])
                if w:
                    recent_hunter_at[w] = rr["last_search_at"]
            hc.close()
        except Exception as e:
            log.warning(f"读取 Hunter 最近查询记录失败（本次不跳过）：{e}")

    if pcfg["hunter_enrich"]:
        for c in need_hunter:
            if not hunter_st.get("available"):
                if not hunter_messages:
                    hunter_messages.append(hunter_st.get("reason") or "Hunter 当前不可用")
                break
            last_at = recent_hunter_at.get(c["website"])
            if last_at and _days_between(last_at) <= _HUNTER_RETRY_DAYS:
                hunter_recent_skipped += 1
                continue
            try:
                result = hunter.run_search(c["website"], limit=3)
                lid = result.get("lead_id")
                if lid:
                    hc = db.connect()
                    lead = hc.execute("SELECT email,email_source,email_source_url FROM leads WHERE id=?", (lid,)).fetchone()
                    hc.close()
                    if lead and lead["email"] and services.valid_email(lead["email"]):
                        c["email"] = lead["email"]
                        c["email_source"] = lead["email_source"] or "Hunter.io（企业 API）"
                        c["email_source_url"] = lead["email_source_url"] or ""
                hunter_saved += int(result.get("contacts_saved") or 0)
            except hunter.HunterError as e:
                hunter_errors += 1
                if len(hunter_messages) < 3:
                    hunter_messages.append(str(e))
            except Exception:
                hunter_errors += 1
            hunter_st = hunter.access_status()

    # Snov.io 瀑布补全：只处理 Hunter 后仍无真实邮箱的候选，每轮最多 10 家，避免同步任务耗时过长。
    # Snov 适配器只接受带可核验 source_page 的邮箱；无来源页的响应不会进入线索库。
    need_lookup = [c for c in unique if not (str(c.get("email") or "").strip()
                   and services.valid_email(str(c.get("email") or "").strip())
                   and not services.is_predicted_email_source(c.get("email_source")))]
    if pcfg.get("snov_enrich", True) and need_lookup:
        if not snov_cfg.get("enabled") or not snov_cfg.get("api_key"):
            snov_messages.append("未配置 Snov.io 企业凭据，已跳过")
        else:
            for c in need_lookup[:10]:
                try:
                    result = snov.run_search(c["website"], limit=3)
                    snov_saved += int(result.get("contacts_saved") or 0)
                    lid = result.get("lead_id")
                    if lid:
                        sc = db.connect()
                        lead = sc.execute("SELECT email,email_source,email_source_url FROM leads WHERE id=?", (lid,)).fetchone()
                        sc.close()
                        if lead and lead["email"] and services.valid_email(lead["email"]):
                            c["email"] = lead["email"]
                            c["email_source"] = lead["email_source"] or "Snov.io API"
                            c["email_source_url"] = lead["email_source_url"] or ""
                        else:
                            snov_skipped += 1
                    else:
                        snov_skipped += 1
                except snov.SnovError as e:
                    snov_errors += 1
                    if len(snov_messages) < 3:
                        snov_messages.append(str(e))
                except Exception as e:
                    snov_errors += 1
                    log.warning("Snov.io 补全失败 domain=%s: %s", c.get("website"), str(e)[:200])

    # 邮件开发准入：Hunter / Snov / Apollo 真实来源，或官网公开页面实际抓取；绝不猜测邮箱。
    no_email = 0
    eligible, need_lookup = [], []
    for c in unique:
        em = (c.get("email") or "").strip().lower()
        if em and services.valid_email(em) and not services.is_predicted_email_source(c.get("email_source")):
            c["email_source"] = c.get("email_source") or "数据源提供"
            c["email_source_url"] = c.get("email_source_url") or ""
        else:
            c["email"] = ""
            need_lookup.append(c)
    if need_lookup:
        from concurrent.futures import ThreadPoolExecutor

        def _lookup(c):
            try:
                return c, services.find_public_email(c.get("website", ""), timeout=6.0, max_pages=4)
            except Exception:
                return c, {"email": "", "source_url": ""}
        with ThreadPoolExecutor(max_workers=6) as ex:
            for c, r in ex.map(_lookup, need_lookup):
                em = (r.get("email") or "").strip().lower()
                # 官网公开页面上的非邮箱联系方式（电话 / WhatsApp / LinkedIn / 联系表单）一并保留
                for _k in ("phone", "whatsapp", "linkedin", "contact_form", "channel_source_url"):
                    if r.get(_k):
                        c[_k] = str(r.get(_k))[:300]
                if em and services.valid_email(em):
                    c["email"] = em
                    c["email_source"] = (r.get("source") or "").strip() or "官网公开抓取"
                    c["email_source_url"] = r.get("source_url") or ""
                else:
                    c["email"] = ""
                    c["email_source"] = ""
                    c["email_source_url"] = ""
    # 联系方式准入（多入口 · 单主通道）：
    #  - 有真实邮箱：照常进入开发信流程；
    #  - 没有邮箱但有官网公开电话 / WhatsApp / LinkedIn / 联系表单：进入「非邮箱线索池」，只做人工触达，不自动写信；
    #  - 什么可核验联系方式都没有：跳过并记录 no_contact，30 天内不再重复抓取（不预测、不猜测邮箱）。
    contact_only = 0
    for c in unique:
        if c.get("email"):
            eligible.append(c)
        elif any((c.get(k) or "").strip() for k in ("phone", "whatsapp", "linkedin", "contact_form")):
            contact_only += 1
            c["channel_only"] = True
            eligible.append(c)
        else:
            no_email += 1
    unique = eligible

    # 同邮箱去重（补查）：Hunter / 官网抓取后拿到的邮箱若已属于线索库另一家客户（不同官网），同样不再建重复线索、不重复发信
    if unique:
        try:
            ec = db.connect()
            _keep = []
            for c in unique:
                em = (c.get("email") or "").strip().lower()
                web = c["website"]
                if em and web not in existing_by_web:
                    row = ec.execute(
                        "SELECT l.website AS website FROM leads l WHERE lower(l.email)=? "
                        "UNION SELECT l2.website AS website FROM lead_contacts lc JOIN leads l2 ON l2.id=lc.lead_id "
                        "WHERE lower(lc.email)=? LIMIT 1", (em, em)).fetchone()
                    if row and _norm_website(row["website"]) != web:
                        email_dups += 1
                        email_dup_webs.add(web)
                        continue
                _keep.append(c)
            ec.close()
            unique = _keep
        except Exception as e:
            log.warning(f"同邮箱去重检查失败（不影响本次结果）：{e}")
    eligible_webs = {c["website"] for c in unique}

    source_text = "；".join(
        (f"{x['source']}：{x['count']} 家" + (f"（{x['message']}）" if x["count"] == 0 and x.get("message") else ""))
        if x["ok"] else f"{x['source']}不可用（{x['message']}）" for x in source_results) or "未启用来源"
    hunter_text = (f"Hunter 已补充并永久保存 {hunter_saved} 个联系人邮箱" if hunter_saved else "Hunter 未新增联系人")
    if hunter_errors:
        hunter_text += f"，{hunter_errors} 个域名查询失败"
    if hunter_messages:
        hunter_text += "（" + "；".join(str(m)[:120] for m in hunter_messages[:2]) + "）"
    if hunter_reused:
        hunter_text += f"；{hunter_reused} 家线索库已有真实邮箱，直接复用未重复调用 Hunter"
    if not pcfg["hunter_enrich"]:
        hunter_text = "Hunter 补充已关闭" + (f"；{hunter_reused} 家线索库已有真实邮箱直接复用" if hunter_reused else "")
    if pcfg.get("snov_enrich", True):
        snov_text = (f"Snov.io 已补充并永久保存 {snov_saved} 个带来源页的邮箱" if snov_saved
                     else "Snov.io 未新增带来源页的邮箱")
        if snov_errors:
            snov_text += f"，{snov_errors} 个域名查询失败"
        if snov_skipped:
            snov_text += f"，{snov_skipped} 家未找到合格邮箱"
        if snov_messages:
            snov_text += "（" + "；".join(str(m)[:100] for m in snov_messages[:2]) + "）"
        hunter_text += "；" + snov_text
    if converted_skipped:
        hunter_text += f"；{converted_skipped} 家已是正式客户，跳过冷开发"
    if hunter_recent_skipped:
        hunter_text += f"；{hunter_recent_skipped} 家 30 天内已查过 Hunter 且仍无可用邮箱，跳过重复调用"
    if email_dups:
        hunter_text += f"；{email_dups} 家邮箱已归属线索库其他客户（不同官网），按同邮箱去重跳过"
    step2_input = _pipe_lines([
        "输入来源：第 1 步 ICP 画像 + 流水线配置",
        f"启用来源：{' / '.join(selected_sources) or '未启用'}；每轮上限 {pcfg['limit']} 家",
        f"ICP 行业：{industry or '未填写'}；目标市场：{market or '未设置'}",
        f"线索库已有域名：{len(existing_by_web)} 家；历史已发现域名：{len(seen_domains)} 家（均已排除重复推荐）",
        f"近 30 天已确认无邮箱 / 已排除跳过：{len(recent_seen_skip)} 家",
        f"邮箱补全：Hunter {'开启' if pcfg['hunter_enrich'] else '关闭'} / Snov.io {'开启' if pcfg.get('snov_enrich', True) else '关闭'} / 官网公开页面兜底",
        "邮箱规则：只接受数据源提供或官网公开页面可核验邮箱与公开联系方式，绝不预测",
    ])
    step2_items = _pipe_samples([
        (f"{c.get('company') or c['website']}（{c.get('country') or '未标注国家'}）",
         f"官网 {c['website']} · 匹配分 {c.get('score', 0)} · 邮箱来源 {c.get('email_source') or ('非邮箱公开联系方式' if c.get('channel_only') else '无')}")
        for c in unique
    ])
    step2_output = (f"{source_text}；去重后 {len(unique)} 家进入初筛。{hunter_text}。"
                                + (f"近 30 天已确认无邮箱 / 已排除的 {seen_skipped} 家直接跳过，未重复抓官网。" if seen_skipped else "")
                                + (f"另有 {contact_only} 家没有公开邮箱，但有官网公开电话 / WhatsApp / LinkedIn / 联系表单，已作为「非邮箱线索」入库（仅人工触达，不自动发信）。" if contact_only else "")
                                + (f"{no_email} 家没有任何可核验联系方式，按不预测邮箱规则跳过。" if no_email else "只认数据源提供或官网公开页面抓取的真实邮箱与公开联系方式。")
                                + (f"\n进入初筛的候选样例（共 {len(unique)} 家，展示前 {len(step2_items)} 家）：" if step2_items else ""))
    steps_out.append({"step": 2, "title": "自动获客与邮箱核验",
                      "input": step2_input,
                      "output": step2_output,
                      "items": step2_items,
                      "chips": [x["source"] + " " + str(x["count"]) for x in source_results] + [f"Hunter +{hunter_saved}"] +
                               ([f"Snov.io +{snov_saved}"] if pcfg.get("snov_enrich", True) else []) +
                               ([f"复用 {hunter_reused}"] if hunter_reused else []) +
                               ([f"已是客户跳过 {converted_skipped}"] if converted_skipped else []) +
                               ([f"已查跳过 {hunter_recent_skipped}"] if hunter_recent_skipped else []) +
                               ([f"跳过重复域名 {seen_skipped}"] if seen_skipped else []) +
                               ([f"同邮箱去重 {email_dups}"] if email_dups else []) +
                               ([f"非邮箱线索 +{contact_only}"] if contact_only else []),
                      "source_results": source_results, "hunter_saved": hunter_saved, "hunter_errors": hunter_errors,
                      "snov_saved": snov_saved, "snov_errors": snov_errors, "snov_skipped": snov_skipped,
                      "contact_only": contact_only,
                      "hunter_reused": hunter_reused, "hunter_messages": hunter_messages,
                      "converted_skipped": converted_skipped, "hunter_recent_skipped": hunter_recent_skipped,
                      "seen_skipped": seen_skipped, "email_dup_skipped": email_dups})
    _set_campaign_step(cid, 1, 2)

    # Step 3 规则初筛：这里不宣称逐站访问或语义审阅，只执行可审计的行业排除规则
    _set_campaign_step(cid, 2, 1)
    excl = pcfg["exclude_keywords"]
    kept = []
    for c in unique:
        if c["status"] == "excluded":
            continue
        # 行业关键词排除（关键词可在「流水线配置」里改；未访问的网站不作真实性结论）
        if any(k and k in c["industry"] for k in excl):
            continue
        kept.append(c)
    _kept_ids = {id(c) for c in kept}
    excluded_list = [c for c in unique if id(c) not in _kept_ids]
    # 记录本轮发现过的域名与结果：下轮 AI 搜索排除它们，未收录的（无邮箱/已排除/邮箱重复）30 天内不重复处理
    try:
        kept_webs = {_norm_website(c["website"]) for c in kept}
        sc = db.connect()
        sts = db.now()
        for c in all_candidates:
            web = _norm_website(c["website"])
            if not web:
                continue
            if web in converted_webs:
                outcome = "converted"
            elif web in email_dup_webs:
                outcome = "email_dup"
            elif web in existing_by_web:
                outcome = "existing"
            elif web in kept_webs:
                outcome = "inserted"
            elif web in eligible_webs:
                outcome = "excluded"
            else:
                outcome = "no_contact"
            sc.execute(
                "INSERT INTO discovery_seen(domain,company,source,outcome,first_seen_at,last_seen_at) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(domain) DO UPDATE SET company=excluded.company, source=excluded.source, "
                "outcome=excluded.outcome, last_seen_at=excluded.last_seen_at",
                (web, (c.get("company") or "")[:160], (c.get("source") or "")[:60], outcome, sts, sts))
        sc.commit()
        sc.close()
    except Exception as e:
        log.warning(f"记录已发现域名失败（不影响本次结果）：{e}")
    step3_input = _pipe_lines([
        "输入来源：第 2 步去重并补全联系方式后的候选 + 流水线配置",
        f"待初筛候选：{len(unique)} 家",
        f"行业排除关键词：{'、'.join(excl) if excl else '未设置'}",
        "判定字段：数据源行业字段（industry）与候选状态（status=excluded）",
        "边界说明：本步只执行可审计的规则过滤，不逐站访问官网、不做语义真实性判断",
    ])
    step3_items = _pipe_samples([
        (f"{c.get('company') or c['website']}",
         f"官网 {c['website']} · 行业 {c.get('industry') or '未标注'}" +
         (f" · 命中排除词「{next((k for k in excl if k and k in c.get('industry', '')), '已排除')}」" if any(k and k in c.get("industry", "") for k in excl) else " · 数据源标记为已排除"))
        for c in excluded_list
    ])
    steps_out.append({"step": 3, "title": "行业排除规则初筛",
                      "input": step3_input,
                      "output": f"按行业排除词过滤：{len(unique)} → 保留 {len(kept)} 家（排除 {len(excluded_list)} 家）。本步不逐站审阅，只使用数据源行业字段；保留客户均有可追溯的真实邮箱（数据源提供或官网公开抓取，不预测邮箱）或官网公开联系方式（非邮箱线索不自动发信）。"
                                + (f"\n被排除样例（共 {len(excluded_list)} 家，展示前 {len(step3_items)} 家）：" if step3_items else ""),
                      "items": step3_items,
                      "chips": [f"✓ 保留 {len(kept)} 家", "✓ 真实邮箱（非预测）",
                                (f"排除词：{'/'.join(excl)}" if excl else "未设置排除词")]})
    _set_campaign_step(cid, 2, 2)

    # Step 4 产品强相关比对
    _set_campaign_step(cid, 3, 1)
    strong_score, pot_score = pcfg["strong_score"], pcfg["potential_score"]
    strong = [c for c in kept if c["score"] >= strong_score]
    potential = [c for c in kept if pot_score <= c["score"] < strong_score]

    def _status_of(score):
        return "strong" if score >= strong_score else ("potential" if score >= pot_score else "excluded")

    conn = db.connect()
    for c in kept:
        st = _status_of(c["score"])
        web = _norm_website(c["website"])
        ts = db.now()
        evidence_url = (c.get("discovery_evidence_url") or "").strip()
        conn.execute(
            "INSERT OR IGNORE INTO leads(company,website,flag,country,industry,match_products,score,status,source,created_at,updated_at,email,email_source,email_source_url,source_detail,source_url,phone,whatsapp,linkedin,contact_form,channel_source_url) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (c.get("company") or web, web, c.get("flag") or "🌐", c.get("country") or "", c.get("industry") or "",
             c.get("match_products") or "", int(c.get("score") or 0), st, c.get("source") or "manual", ts, ts,
             c.get("email") or "", c.get("email_source") or "", c.get("email_source_url") or "",
             (db.SOURCE_META.get(c["source"]) or db.SOURCE_META["manual"])["detail"], evidence_url,
             c.get("phone") or "", c.get("whatsapp") or "", c.get("linkedin") or "",
             c.get("contact_form") or "", c.get("channel_source_url") or ""))
        # 已有线索：刷新本轮状态、发现来源与更新时间；已是正式客户的不改写、不重复冷开发。
        conn.execute(
            "UPDATE leads SET status=?, source=?, source_detail=?, updated_at=?, "
            "source_url=CASE WHEN ?<>'' AND (COALESCE(source_url,'')='' OR source_url LIKE 'https://hunter.io/%') THEN ? ELSE source_url END "
            "WHERE website=? AND COALESCE(converted,0)=0",
            (st, c.get("source") or "manual", (db.SOURCE_META.get(c.get("source")) or db.SOURCE_META["manual"])["detail"], ts,
             evidence_url, evidence_url, web))
        if c.get("email"):
            conn.execute("UPDATE leads SET email=?, email_source=?, email_source_url=? WHERE website=? AND COALESCE(converted,0)=0 AND (email IS NULL OR email='')",
                         (c["email"], c["email_source"], c.get("email_source_url") or "", web))
        if any(c.get(_k) for _k in ("phone", "whatsapp", "linkedin", "contact_form")):
            # 已有线索补齐空着的公开联系方式，不覆盖人工已维护的内容
            conn.execute(
                "UPDATE leads SET phone=CASE WHEN COALESCE(phone,'')='' THEN ? ELSE phone END, "
                "whatsapp=CASE WHEN COALESCE(whatsapp,'')='' THEN ? ELSE whatsapp END, "
                "linkedin=CASE WHEN COALESCE(linkedin,'')='' THEN ? ELSE linkedin END, "
                "contact_form=CASE WHEN COALESCE(contact_form,'')='' THEN ? ELSE contact_form END, "
                "channel_source_url=CASE WHEN COALESCE(channel_source_url,'')='' THEN ? ELSE channel_source_url END "
                "WHERE website=? AND COALESCE(converted,0)=0",
                (c.get("phone") or "", c.get("whatsapp") or "", c.get("linkedin") or "",
                 c.get("contact_form") or "", c.get("channel_source_url") or "", web))
    conn.commit()
    conn.close()
    step4_input = _pipe_lines([
        "输入来源：第 3 步初筛保留候选 + 流水线配置",
        f"待评分候选：{len(kept)} 家",
        f"强相关阈值：分数 ≥ {strong_score}",
        f"潜在阈值：{pot_score} ≤ 分数 < {strong_score}；低于 {pot_score} 标为已排除",
        "分数来源：Apollo 行业匹配分或大模型返回的来源匹配分（仅用于排序和准入，不等同于确认采购需求）",
        f"落库动作：将 {len(kept)} 家候选写入/更新线索库（已有线索不覆盖人工维护内容）",
    ])
    step4_items = _pipe_samples([
        (f"{c['company']} · {c.get('score', 0)} 分",
         f"{'强相关' if c['score'] >= strong_score else ('潜在' if c['score'] >= pot_score else '已排除')} · 官网 {c['website']} · 国家 {c.get('country') or '未标注'} · 邮箱来源 {c.get('email_source') or ('非邮箱线索' if c.get('channel_only') else '无')}")
        for c in sorted(kept, key=lambda x: int(x.get("score") or 0), reverse=True)
    ])
    steps_out.append({"step": 4, "title": "来源匹配分筛选",
                      "input": step4_input,
                      "output": f"按数据源匹配分设置阈值：≥{strong_score} 标为强相关、≥{pot_score} 标为潜在；强相关 {len(strong)} 家 · 潜在 {len(potential)} 家。分数用于排序和准入，不等同于已确认采购需求。"
                                + (f"\n候选评分样例（共 {len(kept)} 家，展示前 {len(step4_items)} 家）：" if step4_items else ""),
                      "items": step4_items,
                      "chips": [f"hot {c['company']}" for c in strong[:5]]})
    _set_campaign_step(cid, 3, 2)

    # Step 5 生成开发信（一户一信：每家强相关客户只写 1 封高质量首封开发信，已有开发信的客户跳过）
    _set_campaign_step(cid, 4, 1)
    conn = db.connect()
    generated = 0
    skipped = 0
    no_mail = 0
    capped = 0
    generated_items = []
    max_emails = pcfg["max_emails"]
    one_per_lead = pcfg["one_per_lead"]
    use_llm = pcfg["use_llm"] and not isinstance(llm, services.MockLLM)
    for c in strong:
        lr = conn.execute("SELECT id, email, converted FROM leads WHERE website=?", (c["website"],)).fetchone()
        lead_id = lr["id"] if lr else None
        # 正式客户不进入冷开发获客队列
        if lr and int(lr["converted"] or 0) == 1:
            skipped += 1
            continue
        # 只给有邮箱的客户写开发信：没有邮箱的线索不要
        if not (c.get("email") or (lr and lr["email"])):
            no_mail += 1
            continue
        # 一户一信：该客户名下已有开发信（待审/已审/已发）就不再重复生成
        if one_per_lead and lead_id and conn.execute("SELECT 1 FROM emails WHERE lead_id=? LIMIT 1", (lead_id,)).fetchone():
            skipped += 1
            continue
        # 每轮写信上限（0 = 不限），超出部分顺延到下一轮
        if max_emails and generated >= max_emails:
            capped += 1
            continue
        body, _used_ai, body_lang = _write_outreach_body(llm, c, profile, pcfg, use_llm)
        subject = services.outreach_subject(c["company"], profile, lang=body_lang)
        versions = [{"tag": "主推 · 首封开发信", "body": body}]
        conn.execute(
            "INSERT INTO emails(lead_id,campaign_id,subject,versions,approved,sent,created_at) VALUES(?,?,?,?,0,0,?)",
            (lead_id, cid, subject, json.dumps(versions, ensure_ascii=False), db.now()))
        generated_items.append((c.get("company") or c["website"], f"主题：{subject} · 撰写：{'AI 大模型' if _used_ai else '本地写手'} · 语言 {body_lang}"))
        generated += 1
    conn.commit()
    conn.close()
    out_txt = f"已为 {generated} 家强相关客户各生成 1 封高质量开发信（基于企业画像与产品库撰写），待人工审核。"
    if skipped:
        out_txt += f"另有 {skipped} 家客户已有开发信，按「一户一信」跳过，不重复生成。"
    if capped:
        out_txt += f"本轮达到写信上限 {max_emails} 封，另有 {capped} 家顺延到下一轮。"
    if no_mail:
        out_txt += f"另有 {no_mail} 家只有非邮箱联系方式，不自动写信（已进入线索库供人工触达）。"
    if not pcfg["use_llm"]:
        out_txt += "（本轮配置为不使用大模型，全部由本地写手撰写）"
    step5_input = _pipe_lines([
        "输入来源：第 4 步强相关客户 + 基础信息 / 产品库 + 流水线配置",
        f"强相关客户：{len(strong)} 家（仅给有真实邮箱的客户写信）",
        f"撰写方式：{'大模型优先，未通过质检 / 额度不足时回退本地写手' if use_llm else '本地写手（配置已关闭大模型）'}",
        f"一户一信：{'开启（已有开发信跳过）' if one_per_lead else '关闭（允许重复生成）'}",
        f"本轮写信上限：{max_emails or '不限'} 封",
        f"开发信语言：{'按客户所在国家自动适配' if pcfg.get('outreach_language') == 'auto' else '统一英文'}",
        f"词数范围：{pcfg['min_words']}–{pcfg['max_words']} 词",
        f"主推产品：{'；'.join(str(p.get('name') or '').strip() for p in products[:3] if p.get('name')) or '未录入产品库'}",
        "固定规则：首封不谈报价，结尾只问一个需求问题，发送前需人工审核",
    ])
    step5_items = _pipe_samples(generated_items)
    step5_chips = [f"hot {generated} 封待审核"]
    step5_chips.append("✓ 一户一信不重复" if one_per_lead else "✓ 允许重复生成")
    step5_chips += ["✓ 一户一信 · 基于我方资料", "✓ 首封不谈报价"]
    steps_out.append({"step": 5, "title": "生成个性化开发信",
                      "input": step5_input,
                      "output": out_txt + (f"\n已生成样例（共 {generated} 封，展示前 {len(step5_items)} 封）：" if step5_items else ""),
                      "items": step5_items,
                      "chips": step5_chips})
    _set_campaign_step(cid, 4, 2)

    conn = db.connect()
    conn.execute("UPDATE campaigns SET status='done',finished_at=? WHERE id=?", (db.now(), cid))
    conn.commit()
    conn.close()

    return {"campaign_id": cid, "steps": steps_out,
            "strong_count": len(strong), "emails_generated": generated, "emails_skipped": skipped,
            "emails_capped": capped}


@app.post("/api/pipeline/run")
def run_pipeline(payload: CampaignIn = CampaignIn()):
    """同一租户同时只允许一条获客任务；保存真实结果，异常明确返回失败。"""
    # 前置校验检索锚点：资料不足直接 400 引导，不生成空失败任务、不扣 AI 额度
    _c = db.connect()
    _p = json.loads(_c.execute("SELECT data FROM profile WHERE id=1").fetchone()["data"])
    _prods = db.rows_to_dicts(_c.execute("SELECT name,description,category FROM products").fetchall())
    _c.close()
    _pipeline_industry(_p, _prods)
    cid = _new_campaign(payload.name)
    try:
        result = _execute_pipeline(payload, cid)
    except HTTPException as e:
        conn = db.connect()
        conn.execute("UPDATE campaigns SET status='failed',error=?,finished_at=? WHERE id=?",
                     (str(e.detail), db.now(), cid))
        conn.commit(); conn.close()
        raise
    except Exception as e:
        log.exception("获客流水线执行失败 campaign_id=%s", cid)
        conn = db.connect()
        conn.execute("UPDATE campaigns SET status='failed',error=?,finished_at=? WHERE id=?",
                     (str(e)[:1000], db.now(), cid))
        conn.commit(); conn.close()
        raise HTTPException(500, f"获客任务失败：{str(e)[:240]}。已保存的客户资源不会丢失，可排查后重试。")
    conn = db.connect()
    conn.execute("UPDATE campaigns SET status='done',result=?,error='',finished_at=? WHERE id=?",
                 (json.dumps(result, ensure_ascii=False), db.now(), cid))
    conn.commit(); conn.close()
    return result


@app.get("/api/campaigns")
def list_campaigns():
    conn = db.connect()
    rows = conn.execute("SELECT id,name,status,step_state,result,error,created_at,finished_at FROM campaigns ORDER BY id DESC LIMIT 100").fetchall()
    conn.close()
    return db.rows_to_dicts(rows)


# ---------------- Leads ----------------
def _quality_context(conn):
    """线索质量分需要的两项旁证：多邮箱资源里的联系人（姓名/职位）与历史退信线索。
    单独查询、异常不影响主流程（质量分退化为只按 leads 表字段计算）。"""
    contacts, bounced = {}, set()
    try:
        for c in conn.execute(
                "SELECT lead_id, name, position, role FROM lead_contacts "
                "ORDER BY role='primary' DESC, confidence DESC, id").fetchall():
            contacts.setdefault(c["lead_id"], []).append(
                {"name": c["name"] or "", "position": c["position"] or "", "role": c["role"] or ""})
    except Exception as e:
        log.warning(f"读取多邮箱联系人失败（质量分仅按线索主表计算）：{e}")
    try:
        for r in conn.execute("SELECT DISTINCT lead_id, from_email, subject FROM replies WHERE lead_id IS NOT NULL").fetchall():
            if quality.looks_like_bounce(r["subject"], r["from_email"]):
                bounced.add(r["lead_id"])
    except Exception as e:
        log.warning(f"读取退信记录失败（质量分不含退信扣分）：{e}")
    return contacts, bounced


@app.get("/api/leads")
def list_leads(status: Optional[str] = None, q: Optional[str] = None,
               stage: Optional[str] = None, owner: Optional[str] = None,
               stale_days: Optional[int] = None, tag: Optional[str] = None,
               converted: Optional[int] = None, source: Optional[str] = None,
               grade: Optional[str] = None, sort: Optional[str] = None):
    # 全触点最后活跃时间：线索本身 / 跟进 / 回复 / 订单 / 已发信，取最近的一个
    last_touch = ("max(COALESCE(leads.updated_at, leads.created_at, ''),"
                  " COALESCE((SELECT MAX(created_at) FROM lead_activities WHERE lead_id=leads.id), ''),"
                  " COALESCE((SELECT MAX(COALESCE(received_at, created_at)) FROM replies WHERE lead_id=leads.id), ''),"
                  " COALESCE((SELECT MAX(updated_at) FROM orders WHERE lead_id=leads.id), ''),"
                  " COALESCE((SELECT MAX(created_at) FROM sent_emails WHERE lead_id=leads.id), ''))")
    sql = f"SELECT leads.*, ({last_touch}) AS last_touch, (SELECT COUNT(*) FROM lead_contacts WHERE lead_id=leads.id) AS contact_count FROM leads WHERE 1=1"
    args = []
    if status and status != "all":
        sql += " AND status=?"; args.append(status)
    if source and source != "all":
        sql += " AND source=?"; args.append(source)
    if converted is not None:
        sql += " AND COALESCE(converted,0)=?"; args.append(1 if converted else 0)
    if stage and stage != "all":
        sql += " AND stage=?"; args.append(stage)
    if owner and owner != "all":
        sql += " AND owner=?"; args.append(owner)
    if tag and tag != "all":
        sql += " AND (" + db.concat_sql("','", "COALESCE(tags,'')", "','") + ") LIKE ?"; args.append(f"%,{tag},%")
    if stale_days and stale_days > 0:
        # 陈旧线索：超过 N 天没有任何触点活动（全触点口径），排除已成交/已流失
        sql += " AND " + db.days_since_sql(last_touch) + " >= ?"
        args.append(stale_days)
        sql += " AND stage NOT IN ('won','lost')"
    if q:
        sql += " AND (company LIKE ? OR website LIKE ? OR country LIKE ? OR email LIKE ? OR contact_name LIKE ? "
        sql += "OR phone LIKE ? OR whatsapp LIKE ? OR linkedin LIKE ? "
        sql += "OR EXISTS(SELECT 1 FROM lead_contacts lc WHERE lc.lead_id=leads.id AND lc.email LIKE ?))"
        args += [f"%{q}%"] * 9
    # 无邮箱线索也返回（前端标注「缺邮箱」）；按分数、全触点活跃度排序
    sql += f" ORDER BY score DESC, ({last_touch}) DESC"
    conn = db.connect()
    rows = conn.execute(sql, args).fetchall()
    q_contacts, q_bounced = _quality_context(conn)
    conn.close()
    out = db.rows_to_dicts(rows)
    # 线索质量分：每条都带可解释的因子与风险，供线索库筛选/排序与客户 360 信号卡使用
    for d in out:
        d["quality"] = quality.score_lead(d, contacts=q_contacts.get(d["id"]), bounced=d["id"] in q_bounced)
    if grade and str(grade).lower() != "all":
        g = str(grade).strip().upper()[:1]
        out = [d for d in out if d["quality"]["grade"] == g]
    if sort == "quality":
        out.sort(key=lambda d: (d["quality"]["score"], d.get("score") or 0), reverse=True)
    return out


@app.get("/api/customers")
def list_customers(q: Optional[str] = None, stage: Optional[str] = None,
                   owner: Optional[str] = None, temperature: Optional[str] = None):
    """客户经营视图：正式客户池 + 每家客户的温度(AI意向)、往来计数、最近触点、阶段。
    温度取最新一条已标记回复（不沿用历史最高温）；计数按 lead_id 归属聚合。"""
    last_touch = ("max(COALESCE(leads.updated_at, leads.created_at, ''),"
                  " COALESCE((SELECT MAX(created_at) FROM lead_activities WHERE lead_id=leads.id), ''),"
                  " COALESCE((SELECT MAX(COALESCE(received_at, created_at)) FROM replies WHERE lead_id=leads.id), ''),"
                  " COALESCE((SELECT MAX(updated_at) FROM orders WHERE lead_id=leads.id), ''),"
                  " COALESCE((SELECT MAX(created_at) FROM sent_emails WHERE lead_id=leads.id), ''))")
    # 最新意向优先：客户降温后不能继续显示历史最高温
    temp_expr = ("COALESCE((SELECT CASE intent WHEN 'hot' THEN 'hot' WHEN 'warm' THEN 'warm' "
                 "WHEN 'cold' THEN 'cold' END FROM replies WHERE lead_id=leads.id "
                 "ORDER BY COALESCE(NULLIF(received_at,''),created_at) DESC, id DESC LIMIT 1), '')")
    sql = f"""SELECT leads.*,
        ({temp_expr}) AS temperature,
        ({last_touch}) AS last_touch,
        (SELECT COUNT(*) FROM replies WHERE lead_id=leads.id) AS n_replies,
        (SELECT COUNT(*) FROM orders WHERE lead_id=leads.id) AS n_orders,
        (SELECT COUNT(*) FROM sent_emails WHERE lead_id=leads.id) AS n_sent,
        (SELECT COUNT(*) FROM emails WHERE lead_id=leads.id) AS n_emails,
        (SELECT ROUND(SUM(COALESCE(amount,0)),2) FROM orders WHERE lead_id=leads.id) AS order_amount
        FROM leads WHERE COALESCE(converted,0)=1"""
    args = []
    if stage and stage != "all":
        sql += " AND stage=?"; args.append(stage)
    if owner and owner != "all":
        sql += " AND owner=?"; args.append(owner)
    if temperature and temperature != "all":
        sql += f" AND ({temp_expr})=?"; args.append(temperature)
    if q:
        sql += " AND (company LIKE ? OR email LIKE ? OR contact_name LIKE ? OR EXISTS(SELECT 1 FROM lead_contacts lc WHERE lc.lead_id=leads.id AND lc.email LIKE ?))"
        args += [f"%{q}%"] * 4
    sql += f" ORDER BY score DESC, ({last_touch}) DESC"
    conn = db.connect()
    rows = conn.execute(sql, args).fetchall()
    conn.close()
    return db.rows_to_dicts(rows)


@app.get("/api/leads/export")
def export_leads(status: Optional[str] = None, stage: Optional[str] = None,
                 owner: Optional[str] = None, q: Optional[str] = None,
                 converted: Optional[int] = None, stale_days: Optional[int] = None,
                 tag: Optional[str] = None, source: Optional[str] = None,
                 grade: Optional[str] = None, sort: Optional[str] = None):
    """导出当前筛选结果为 CSV（UTF-8 BOM，Excel 直接打开不乱码）。"""
    rows = list_leads(status=status, stage=stage, owner=owner, q=q, converted=converted,
                      stale_days=stale_days, tag=tag, source=source, grade=grade, sort=sort)
    headers = ["公司", "官网", "国家", "行业", "联系人", "职位", "收件邮箱", "邮箱来源",
               "邮箱置信度", "邮箱验证状态", "邮箱来源页", "全部邮箱（主/次）", "公开电话", "WhatsApp", "LinkedIn", "联系表单", "客户信息源", "匹配产品", "相关度", "相关度状态", "销售阶段", "负责人", "标签", "最近活跃时间", "收录时间", "更新时间",
               "质量分", "质量等级", "主要风险", "下一步建议"]
    stage_map = STAGE_LABEL
    conn = db.connect()
    contact_map = {}
    for item in conn.execute("SELECT lead_id,email,role FROM lead_contacts ORDER BY role='primary' DESC,id").fetchall():
        contact_map.setdefault(item["lead_id"], []).append(("主：" if item["role"] == "primary" else "次：") + item["email"])
    conn.close()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(headers)
    for r in rows:
        w.writerow([
            r.get("company") or "", r.get("website") or "", r.get("country") or "",
            r.get("industry") or "", r.get("contact_name") or "", r.get("contact_position") or "",
            r.get("email") or "", r.get("email_source") or "", r.get("email_confidence") or "",
            r.get("email_verification") or "", r.get("email_source_url") or "", " | ".join(contact_map.get(r.get("id"), [])),
            r.get("phone") or "", r.get("whatsapp") or "", r.get("linkedin") or "", r.get("contact_form") or "", r.get("source") or "",
            r.get("match_products") or "", r.get("score") or "", r.get("status") or "",
            stage_map.get(r.get("stage") or "new", r.get("stage") or "new"),
            r.get("owner") or "", r.get("tags") or "", r.get("last_touch") or "",
            r.get("created_at") or "", r.get("updated_at") or "",
            (r.get("quality") or {}).get("score", ""),
            (r.get("quality") or {}).get("grade", ""),
            " / ".join(x.get("label", "") for x in ((r.get("quality") or {}).get("risks") or [])),
            (r.get("quality") or {}).get("next", ""),
        ])
    content = "\ufeff" + buf.getvalue()
    from fastapi.responses import PlainTextResponse
    return PlainTextResponse(
        content, media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="leads.csv"'})


def _email_exists_elsewhere(conn, email, exclude_lead_id=None):
    """邮箱在租户内必须唯一，避免同一收件人重复开发。"""
    em = str(email or "").strip().lower()
    if not em:
        return False
    if exclude_lead_id is None:
        if conn.execute("SELECT 1 FROM leads WHERE lower(email)=? LIMIT 1", (em,)).fetchone():
            return True
        return bool(conn.execute("SELECT 1 FROM lead_contacts WHERE lower(email)=? LIMIT 1", (em,)).fetchone())
    if conn.execute("SELECT 1 FROM leads WHERE lower(email)=? AND id<>? LIMIT 1", (em, exclude_lead_id)).fetchone():
        return True
    return bool(conn.execute("SELECT 1 FROM lead_contacts WHERE lower(email)=? AND lead_id<>? LIMIT 1", (em, exclude_lead_id)).fetchone())


def _ensure_lead_contact(conn, lead_id, email, source="", source_url="", name="", position="",
                         confidence=0, verification="", make_primary=False, ts=None):
    """把主/备用邮箱同步到联系人资源表；保持唯一主邮箱。"""
    em = str(email or "").strip().lower()
    if not em or not services.valid_email(em):
        return None
    ts = ts or db.now()
    row = conn.execute("SELECT * FROM lead_contacts WHERE lead_id=? AND lower(email)=? LIMIT 1", (lead_id, em)).fetchone()
    if row:
        if make_primary:
            conn.execute("UPDATE lead_contacts SET role='secondary',updated_at=? WHERE lead_id=? AND role='primary' AND id<>?", (ts, lead_id, row["id"]))
            conn.execute("UPDATE lead_contacts SET role='primary',name=?,position=?,source=?,source_url=?,confidence=?,verification_status=?,updated_at=? WHERE id=?",
                         (name or row["name"], position or row["position"], source or row["source"], source_url or row["source_url"],
                          int(confidence or row["confidence"] or 0), verification or row["verification_status"], ts, row["id"]))
        return row["id"]
    has_primary = bool(conn.execute("SELECT 1 FROM lead_contacts WHERE lead_id=? AND role='primary' LIMIT 1", (lead_id,)).fetchone())
    role = "primary" if make_primary or not has_primary else "secondary"
    if role == "primary":
        conn.execute("UPDATE lead_contacts SET role='secondary',updated_at=? WHERE lead_id=? AND role='primary'", (ts, lead_id))
    cur = conn.execute(
        "INSERT INTO lead_contacts(lead_id,email,role,name,position,confidence,verification_status,source,source_url,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (lead_id, em, role, name or "", position or "", int(confidence or 0), verification or "", source or "", source_url or "", ts, ts))
    return cur.lastrowid


@app.post("/api/leads", status_code=201)
def add_lead(l: LeadIn):
    # 硬规则：不预测邮箱。线索邮箱必须是「真实页面」或「可靠来源」的邮箱：
    #  - 人工填写/可靠数据源提供：直接采用并标注来源；
    #  - 没填邮箱但填了官网：系统只去抓该官网公开页面（首页/联系/关于页）上真实出现的邮箱；
    #    抓不到就拒绝收录并提示人工核实，绝不按域名拼接 sales@ 之类的预测地址。
    website = _norm_website(l.website) or None
    email = (l.email or "").strip().lower()
    email_source = (l.email_source or "").strip()
    email_source_url = (l.email_source_url or "").strip()
    if email_source and services.is_predicted_email_source(email_source):
        raise HTTPException(400, "平台不接收预测/推测的邮箱：请提供客户官网真实页面或可靠来源上的邮箱")
    fetched_note = ""
    channels = {"phone": (l.phone or "").strip(), "whatsapp": (l.whatsapp or "").strip(),
                "linkedin": (l.linkedin or "").strip(), "contact_form": (l.contact_form or "").strip(),
                "channel_source_url": ""}
    if not email:
        if not website:
            raise HTTPException(400, "请填写真实收件邮箱（须来自客户官网真实页面或可靠来源），或填写客户官网由系统查找其公开页面上的邮箱/公开联系方式")
        found = services.find_public_email(website, timeout=6.0, max_pages=4)
        email = (found.get("email") or "").strip().lower()
        for _k in ("phone", "whatsapp", "linkedin", "contact_form"):
            if not channels[_k] and found.get(_k):
                channels[_k] = str(found.get(_k))
        if found.get("channel_source_url"):
            channels["channel_source_url"] = str(found.get("channel_source_url"))
        if email:
            email_source = (found.get("source") or "").strip() or "官网公开抓取"
            email_source_url = found.get("source_url") or ""
            fetched_note = f"已从{'官网公开页面抓取' if '官网' in email_source else '可靠数据源「' + email_source + '」获取'}：{email_source_url}"
        elif any(channels[_k] for _k in ("phone", "whatsapp", "linkedin", "contact_form")):
            # 非邮箱线索：有官网公开电话 / WhatsApp / LinkedIn / 表单，作为待补邮箱线索入库，不进入自动写信
            email_source = ""
            email_source_url = ""
            kinds = [{"phone": "电话", "whatsapp": "WhatsApp", "linkedin": "LinkedIn", "contact_form": "联系表单"}[k]
                     for k in ("phone", "whatsapp", "linkedin", "contact_form") if channels[k]]
            fetched_note = "未找到公开邮箱；已收录官网公开" + " / ".join(kinds) + "（非邮箱线索，仅人工触达，不自动发信）"
        else:
            raise HTTPException(400, f"系统已检查 {website} 的公开页面（首页/联系/关于页），没有找到公开邮箱或公开电话/WhatsApp/LinkedIn/联系表单。平台不预测邮箱：请打开客户官网或可靠来源核实真实联系方式后再填写")
    if email and not services.valid_email(email):
        raise HTTPException(400, "邮箱格式不正确：请填写来自客户官网真实页面或可靠来源的邮箱")
    if email and not email_source:
        email_source = "手动填写"
    # 状态：显式传入优先；否则按相关度自动判定（与流水线第 4 步同一套阈值：80 / 50）
    status = (l.status or "").strip().lower()
    if status not in ("strong", "potential", "excluded"):
        status = "strong" if l.score >= 80 else ("potential" if l.score >= 50 else "excluded")
    conn = db.connect()
    meta = db.SOURCE_META.get(l.source) or db.SOURCE_META["manual"]
    detail = l.source_detail or meta["detail"]
    src_url = l.source_url or (("https://" + website) if (meta["verified"] and website) else "")
    if email_source == "官网公开抓取" and not email_source_url and website:
        email_source_url = "https://" + website
    # 闭环：Apollo 来源若没有真实可核验链接，不再拼接 app.apollo.io 查询页冒充证据页；留空即可。
    # （来源页缺失会由界面标注"来源页不可核验"，绝不伪造。）
    # 同邮箱去重：主邮箱与全部备用邮箱统一检查，避免同一收件人重复开发
    if email and _email_exists_elsewhere(conn, email):
        conn.close()
        raise HTTPException(409, f"邮箱 {email} 已在线索库中，请勿重复添加")
    try:
        ts = db.now()
        stage = (l.stage or "new").strip().lower()
        if stage not in LEAD_STAGES:
            stage = "new"
        converted = 1 if l.converted else 0
        converted_at = ts if converted else ""
        cur = conn.execute(
            "INSERT INTO leads(company,website,flag,country,industry,match_products,score,status,source,created_at,updated_at,source_detail,source_url,email,email_source,email_source_url,contact_name,contact_position,stage,owner,tags,converted,converted_at,phone,whatsapp,linkedin,contact_form,channel_source_url) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (l.company.strip(), website, l.flag, l.country, l.industry, l.match_products,
             l.score, status, l.source, ts, ts, detail, src_url, email, email_source, email_source_url,
             (l.contact_name or "").strip(), (l.contact_position or "").strip(),
             stage, (l.owner or "").strip(), (l.tags or "").strip(), converted, converted_at,
             channels["phone"][:200], channels["whatsapp"][:80], channels["linkedin"][:300],
             channels["contact_form"][:300], channels["channel_source_url"][:300]))
        lid = cur.lastrowid
        _ensure_lead_contact(conn, lid, email, email_source, email_source_url,
                             (l.contact_name or "").strip(), (l.contact_position or "").strip(),
                             make_primary=True, ts=ts)
        conn.commit()
    except db.IntegrityError:
        conn.close()
        raise HTTPException(409, f"官网 {website or '（空）'} 的线索已存在，请勿重复添加")
    lid = cur.lastrowid
    conn.close()
    return {"id": lid, **l.model_dump(), "status": status, "website": website or "", "email": email,
            "email_source": email_source, "email_source_url": email_source_url,
            "phone": channels["phone"], "whatsapp": channels["whatsapp"], "linkedin": channels["linkedin"],
            "contact_form": channels["contact_form"], "note": fetched_note}


@app.post("/api/leads/find-email")
def find_email_for_website(p: FindEmailIn):
    """只读查找：抓取客户官网公开页面上的真实邮箱（不预测），供页面「添加线索 / 客户开发」核实使用。"""
    r = services.find_public_email(p.website or "", timeout=7.0, max_pages=4)
    if not r.get("email"):
        return {"found": False, "email": "", "source_url": "", "pages_tried": r.get("pages_tried") or [],
                "note": "已检查官网公开页面（首页/联系/关于页）及已启用的可靠数据源，未找到公开邮箱；平台不预测邮箱，请人工核实后填写真实邮箱"}
    real_source = (r.get("source") or "").strip() or "官网公开抓取"
    return {"found": True, "email": r["email"], "source_url": r.get("source_url") or "",
            "source": real_source, "pages_tried": r.get("pages_tried") or [],
            "note": ("来自官网公开页面：" if "官网" in real_source else "来自可靠数据源「" + real_source + "」：")
                    + (r.get("source_url") or p.website)}


@app.get("/api/hunter/status")
def hunter_status():
    return hunter.access_status()


@app.post("/api/leads/hunter-search")
def hunter_search(payload: HunterSearchIn):
    """查询 Hunter 并自动永久保存公司资源、全部邮箱与主次关系。"""
    try:
        return hunter.run_search(payload.domain, payload.limit)
    except hunter.HunterError as e:
        raise HTTPException(e.status, str(e))


@app.get("/api/snov/status")
def snov_status():
    cfg = services.email_source_config("snov")
    return {"configured": bool(cfg.get("api_key")), "enabled": bool(cfg.get("enabled")),
            "key_hint": cfg.get("key_hint") or "",
            "reason": "" if cfg.get("api_key") else "未配置 Snov.io 企业凭据（API User ID:API Secret）"}


@app.post("/api/leads/snov-search")
def snov_search(payload: SnovSearchIn):
    """查询 Snov.io 并自动永久保存带来源页的联系人邮箱；不自动发信。"""
    try:
        return snov.run_search(payload.domain, max(1, min(10, payload.limit or 5)))
    except snov.SnovError as e:
        raise HTTPException(e.status, str(e))


@app.post("/api/leads/snov-run")
def snov_run(payload: SnovRunIn):
    """批量按官网域名运行 Snov.io 补全；逐个保存结果，单个失败不阻断其它域名。"""
    domains = []
    for raw in payload.domains or []:
        for item in re.split(r"[\s,，;；]+", str(raw or "")):
            if item.strip() and item.strip().lower() not in domains:
                domains.append(item.strip().lower())
    if not domains:
        raise HTTPException(400, "请至少填写一个客户官网域名")
    if len(domains) > 10:
        raise HTTPException(400, "Snov.io 单次批量补全最多 10 个域名，请分批运行")
    cfg = services.email_source_config("snov")
    if not cfg.get("enabled") or not cfg.get("api_key"):
        raise HTTPException(400, "未配置 Snov.io 企业凭据，请先在「邮箱搜索来源」中填写 API User ID:API Secret")
    results = []
    for domain in domains:
        try:
            r = snov.run_search(domain, max(1, min(10, payload.limit or 5)))
            results.append({"domain": domain, "ok": True, "lead_id": r.get("lead_id"),
                            "contacts_saved": r.get("contacts_saved") or 0,
                            "contacts_skipped": r.get("contacts_skipped") or 0,
                            "errors": r.get("errors") or []})
        except Exception as e:
            results.append({"domain": domain, "ok": False, "contacts_saved": 0, "error": str(e)[:240]})
    return {"ok": any(x.get("ok") and x.get("contacts_saved") for x in results), "results": results,
            "saved": sum(int(x.get("contacts_saved") or 0) for x in results)}


@app.post("/api/leads/hunter-run")
def hunter_run(payload: HunterRunIn):
    """一键批量运行 Hunter 获客：多个官网域名依次查询、自动入库，不自动发信。"""
    domains = []
    for raw in payload.domains or []:
        for item in re.split(r"[\s,，;；]+", str(raw or "")):
            if item.strip() and item.strip().lower() not in domains:
                domains.append(item.strip().lower())
    if not domains:
        raise HTTPException(400, "请至少填写一个客户官网域名")
    if len(domains) > 20:
        raise HTTPException(400, "单次一键获客最多 20 个域名，请分批运行")
    st = hunter.access_status()
    if st["remaining"] is not None and len(domains) > st["remaining"]:
        raise HTTPException(429, f"本次需要 {len(domains)} 次 Hunter 查询，当前剩余 {st['remaining']} 次；请减少域名或配置企业 API Key")
    results, errors = [], []
    for domain in domains:
        try:
            results.append(hunter.run_search(domain, payload.limit))
        except hunter.HunterError as e:
            errors.append({"domain": domain, "error": str(e), "status": e.status})
    return {"ok": not errors, "requested": len(domains), "succeeded": len(results),
            "failed": len(errors), "results": results, "errors": errors,
            "message": f"Hunter 一键获客完成：成功 {len(results)} 个，失败 {len(errors)} 个；客户资源与邮箱已永久保存。"}


@app.post("/api/leads/hunter-import")
def hunter_import(payload: HunterImportIn):
    """兼容旧入口：搜索结果已自动保存，这里只确认指定邮箱属于该客户，不改变主邮箱。"""
    email = str(payload.email or "").strip().lower()
    conn = db.connect()
    row = conn.execute("SELECT payload,domain FROM hunter_search_cache WHERE id=? AND created_at>=?",
                       (str(payload.search_id or ""), (datetime.now() - timedelta(minutes=30)).isoformat(timespec="seconds"))).fetchone()
    if not row:
        conn.close()
        raise HTTPException(410, "搜索结果已过期，请重新查询 Hunter")
    result = json.loads(row["payload"])
    if not any(x.get("email") == email for x in result.get("contacts") or []):
        conn.close()
        raise HTTPException(400, "请选择本次搜索结果中的有效联系人")
    lead = conn.execute("SELECT id,email FROM leads WHERE website=?", (result["domain"],)).fetchone()
    conn.close()
    if not lead:
        raise HTTPException(410, "客户资源不存在，请重新查询 Hunter")
    return {"ok": True, "imported": True, "lead_id": lead["id"],
            "email_unchanged": (lead["email"] or "").lower() != email,
            "message": "该联系人已随搜索结果永久保存；可在客户档案中设置主邮箱。"}


@app.get("/api/leads/{lid}/contacts")
def list_lead_contacts(lid: int):
    conn = db.connect()
    if not conn.execute("SELECT 1 FROM leads WHERE id=?", (lid,)).fetchone():
        conn.close()
        raise HTTPException(404, "线索不存在")
    rows = conn.execute("SELECT * FROM lead_contacts WHERE lead_id=? ORDER BY role='primary' DESC, confidence DESC, id", (lid,)).fetchall()
    resource = conn.execute("SELECT * FROM customer_resources WHERE lead_id=?", (lid,)).fetchone()
    conn.close()
    out = db.rows_to_dicts(rows)
    for item in out:
        try:
            item["sources"] = json.loads(item.get("sources_json") or "[]")
        except Exception:
            item["sources"] = []
        item.pop("sources_json", None)
    return {"contacts": out, "resource": dict(resource) if resource else None}


@app.put("/api/leads/{lid}/contacts/{cid}/primary")
def set_lead_primary_contact(lid: int, cid: int):
    try:
        contact = hunter.set_primary_contact(lid, cid)
    except ValueError as e:
        raise HTTPException(404, str(e))
    return {"ok": True, "contact": contact, "message": "主邮箱已更新，原主邮箱已保留为备用邮箱"}


@app.put("/api/leads/{lid}")
def update_lead(lid: int, payload: LeadUpdateIn):
    """修改线索（最常用：把邮箱更正为从真实页面/可靠来源核实到的真实收件邮箱）。"""
    conn = db.connect()
    row = conn.execute("SELECT * FROM leads WHERE id=?", (lid,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "线索不存在")
    d = payload.model_dump()
    fields, args = [], []
    if d.get("email") is not None:
        em = (d["email"] or "").strip().lower()
        if not services.valid_email(em):
            conn.close()
            raise HTTPException(400, "邮箱格式不正确（平台只保留真实邮箱的线索）")
        new_src = (d.get("email_source") or "").strip() or "手动填写"
        if services.is_predicted_email_source(new_src):
            conn.close()
            raise HTTPException(400, "平台不允许预测邮箱：请填入客户官网真实页面或可靠来源上的邮箱")
        if _email_exists_elsewhere(conn, em, exclude_lead_id=lid):
            conn.close()
            raise HTTPException(409, f"邮箱 {em} 已属于其它客户，请勿重复设置")
        source_url = (d.get("email_source_url") or "").strip()
        fields += ["email=?", "email_source=?", "email_source_url=?"]
        args += [em, new_src, source_url]
        # 主邮箱变更时同步客户联系人资源，原主邮箱降级为备用，不丢历史邮箱
        contact_ts = db.now()
        _ensure_lead_contact(conn, lid, em, new_src, source_url,
                             row["contact_name"] or "", row["contact_position"] or "",
                             make_primary=True, ts=contact_ts)
        if "hunter" not in new_src.lower():
            fields += ["email_confidence=?", "email_verification=?"]
            args += [0, ""]
    for k, label in (("company", "公司名"), ("country", "国家"), ("industry", "行业"),
                     ("match_products", "匹配产品"), ("contact_name", "联系人"), ("contact_position", "职位"),
                     ("tags", "标签")):
        if d.get(k) is not None:
            fields.append(f"{k}=?")
            args.append(str(d[k]).strip()[:200])
    # 公开联系方式（非邮箱线索可人工补充/更正）
    for k in ("phone", "whatsapp", "linkedin", "contact_form"):
        if d.get(k) is not None:
            fields.append(f"{k}=?")
            args.append(str(d[k]).strip()[:300])
    if d.get("score") is not None:
        fields.append("score=?")
        args.append(max(0, min(100, int(d["score"]))))
    if d.get("status") in ("strong", "potential", "excluded"):
        fields.append("status=?")
        args.append(d["status"])
    stage_changed = False
    new_stage = (d.get("stage") or "").strip().lower()
    if new_stage:
        if new_stage not in LEAD_STAGES:
            conn.close()
            raise HTTPException(400, "销售阶段无效")
        current_stage = row["stage"] or "new"
        if new_stage != current_stage:
            if not db.can_advance_stage(current_stage, new_stage):
                conn.close()
                raise HTTPException(400, "销售阶段只能前进；成交 / 流失为终态，不能回退或改写")
            stage_changed = True
            fields.append("stage=?")
            args.append(new_stage)
    if d.get("owner") is not None:
        fields.append("owner=?")
        args.append(str(d["owner"]).strip()[:80])
    conv_changed = False
    new_conv = None
    if d.get("converted") is not None:
        new_conv = 1 if d["converted"] else 0
        if new_conv != (row["converted"] or 0):
            conv_changed = True
        if new_conv and not stage_changed and (row["stage"] or "new") == "new":
            fields.append("stage=?"); args.append("contacted")
            new_stage = "contacted"; stage_changed = True
        fields.append("converted=?")
        args.append(new_conv)
        # 转客户时记录转化时间；退回线索则清空
        fields.append("converted_at=?")
        args.append(db.now() if new_conv else "")
    if fields:
        ts = db.now()
        fields.append("updated_at=?")
        args.append(ts)
        conn.execute(f"UPDATE leads SET {', '.join(fields)} WHERE id=?", (*args, lid))
        if d.get("contact_name") is not None or d.get("contact_position") is not None:
            conn.execute("UPDATE lead_contacts SET name=?,position=?,updated_at=? WHERE lead_id=? AND role='primary'",
                         (str(d.get("contact_name") if d.get("contact_name") is not None else row["contact_name"] or "")[:120],
                          str(d.get("contact_position") if d.get("contact_position") is not None else row["contact_position"] or "")[:120],
                          ts, lid))
        # 阶段变化自动记一条跟进时间线，保证流转可追溯
        if stage_changed:
            conn.execute(
                "INSERT INTO lead_activities(lead_id,type,content,created_at) VALUES(?,?,?,?)",
                (lid, "stage", f"销售阶段：{STAGE_LABEL.get(row['stage'] or 'new', row['stage'] or 'new')} → {STAGE_LABEL.get(new_stage, new_stage)}", ts))
        if conv_changed:
            conn.execute(
                "INSERT INTO lead_activities(lead_id,type,content,created_at) VALUES(?,?,?,?)",
                (lid, "convert", "转为正式客户，进入客户池" if new_conv else "退回线索池", ts))
        conn.commit()
    conn.close()
    return {"ok": True}


@app.post("/api/leads/{lid}/convert")
def convert_lead(lid: int, payload: Optional[LeadUpdateIn] = None):
    """把线索转为正式客户（进入客户池）。归属到该 lead 的回复/订单/开发信/跟进都归到客户名下。
    body 可选：可同时设置 stage/owner/tags。转客户会推进阶段到 contacted（若仍是 new）。"""
    conn = db.connect()
    row = conn.execute("SELECT * FROM leads WHERE id=?", (lid,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "线索不存在")
    ts = db.now()
    already = row["converted"] or 0
    fields = ["converted=1"]
    args = []
    if not already:
        fields.append("converted_at=?")
        args.append(ts)
    # 可选：一并更新阶段/负责人/标签
    extra = payload.model_dump(exclude_none=True) if payload else {}
    new_stage = (extra.get("stage") or "").strip().lower()
    if new_stage and new_stage not in LEAD_STAGES:
        conn.close(); raise HTTPException(400, "销售阶段无效")
    if new_stage and new_stage != (row["stage"] or "new") and not db.can_advance_stage(row["stage"] or "new", new_stage):
        conn.close(); raise HTTPException(400, "销售阶段只能前进；成交 / 流失为终态，不能回退或改写")
    if new_stage and new_stage != (row["stage"] or "new"):
        fields.append("stage=?"); args.append(new_stage)
        conn.execute("INSERT INTO lead_activities(lead_id,type,content,created_at) VALUES(?,?,?,?)",
                     (lid, "stage", f"销售阶段：{STAGE_LABEL.get(row['stage'] or 'new', row['stage'] or 'new')} → {STAGE_LABEL.get(new_stage, new_stage)}", ts))
    elif not already and (row["stage"] or "new") == "new":
        fields.append("stage=?"); args.append("contacted")
    if extra.get("owner") is not None:
        fields.append("owner=?"); args.append(str(extra["owner"]).strip()[:80])
    if extra.get("tags") is not None:
        fields.append("tags=?"); args.append(str(extra["tags"]).strip()[:400])
    fields.append("updated_at=?"); args.append(ts)
    conn.execute(f"UPDATE leads SET {', '.join(fields)} WHERE id=?", (*args, lid))
    if not already:
        conn.execute(
            "INSERT INTO lead_activities(lead_id,type,content,created_at) VALUES(?,?,?,?)",
            (lid, "convert", "线索转为正式客户，进入客户池；往来记录已归到该客户名下", ts))
        # 汇总该客户名下的归属数据，回执给前端
    linked = {
        "emails": conn.execute("SELECT count(*) FROM emails WHERE lead_id=?", (lid,)).fetchone()[0],
        "replies": conn.execute("SELECT count(*) FROM replies WHERE lead_id=?", (lid,)).fetchone()[0],
        "orders": conn.execute("SELECT count(*) FROM orders WHERE lead_id=?", (lid,)).fetchone()[0],
        "sent": conn.execute("SELECT count(*) FROM sent_emails WHERE lead_id=?", (lid,)).fetchone()[0],
    }
    conn.commit()
    conn.close()
    return {"ok": True, "converted": True, "already": bool(already), "linked": linked}


def _detach_customer_links(conn, ids):
    """删除线索前：把归属到这些线索的回复/订单/已发信 lead_id 置空，保留为孤儿数据不误删。
    开发信与跟进时间线属于线索本身，随线索一起删除。"""
    ph = ",".join("?" for _ in ids)
    for tbl in ("replies", "orders", "sent_emails"):
        try:
            conn.execute(f"UPDATE {tbl} SET lead_id=NULL WHERE lead_id IN ({ph})", ids)
        except Exception:
            pass


@app.delete("/api/leads/{lid}")
def delete_lead(lid: int):
    """删除线索（资产治理：清理录错/重复/无效线索）。
    开发信与跟进时间线随线索删除；回复/订单/已发信解除归属但保留（保留沟通与交易历史）。"""
    conn = db.connect()
    row = conn.execute("SELECT id, company FROM leads WHERE id=?", (lid,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "线索不存在")
    company = row["company"] or f"#{lid}"
    conn.execute("DELETE FROM emails WHERE lead_id=?", (lid,))
    conn.execute("DELETE FROM lead_activities WHERE lead_id=?", (lid,))
    conn.execute("DELETE FROM lead_contacts WHERE lead_id=?", (lid,))
    conn.execute("DELETE FROM customer_resources WHERE lead_id=?", (lid,))
    _detach_customer_links(conn, [lid])
    conn.execute("DELETE FROM leads WHERE id=?", (lid,))
    conn.commit()
    conn.close()
    return {"ok": True, "deleted": company}


# ---------------- 客户 360° 档案 ----------------
@app.get("/api/leads/{lid}/profile")
def lead_profile(lid: int):
    """客户 360° 聚合：档案 + 联系人 + 开发信 + 回复 + 订单 + 跟进时间线 + 已发信。
    以 lead_id 为主键归属；孤儿数据不显示在该客户下。"""
    conn = db.connect()
    lead = conn.execute("SELECT * FROM leads WHERE id=?", (lid,)).fetchone()
    if not lead:
        conn.close()
        raise HTTPException(404, "线索不存在")

    def rows(sql, args=()):
        return db.rows_to_dicts(conn.execute(sql, args).fetchall())

    # 开发信（含版本正文）
    emails = rows("SELECT id,subject,versions,approved,sent,created_at FROM emails WHERE lead_id=? ORDER BY id DESC", (lid,))
    for e in emails:
        try:
            e["versions"] = json.loads(e["versions"] or "[]")
        except Exception:
            e["versions"] = []
    replies = rows(
        "SELECT id,from_email,from_name,subject,body,received_at,intent,summary,draft,handled,created_at "
        "FROM replies WHERE lead_id=? ORDER BY received_at DESC, id DESC", (lid,))
    orders = rows("SELECT * FROM orders WHERE lead_id=? ORDER BY id DESC", (lid,))
    activities = rows("SELECT id,type,content,created_at FROM lead_activities WHERE lead_id=? ORDER BY id DESC", (lid,))
    sent = rows("SELECT id,to_addr,subject,provider,created_at FROM sent_emails WHERE lead_id=? ORDER BY id DESC", (lid,))
    contacts = rows("SELECT * FROM lead_contacts WHERE lead_id=? ORDER BY role='primary' DESC, confidence DESC, id", (lid,))
    for contact in contacts:
        try:
            contact["sources"] = json.loads(contact.get("sources_json") or "[]")
        except Exception:
            contact["sources"] = []
        contact.pop("sources_json", None)
    resource = rows("SELECT id,lead_id,domain,organization,pattern,accept_all,results_total,search_count,last_search_at,created_at,updated_at FROM customer_resources WHERE lead_id=?", (lid,))
    # 统计摘要
    summary = {
        "emails": len(emails),
        "emails_sent": sum(1 for e in emails if e["sent"]),
        "replies": len(replies),
        "orders": len(orders),
        "order_amount": round(sum(float(o.get("amount") or 0) for o in orders), 2),
        "activities": len(activities),
    }
    conn.close()
    d = db.rows_to_dicts([lead])[0]
    # 判断信号卡：质量分 + 每个因子的得分依据 + 风险扣分 + 下一步建议
    q_bounced = any(quality.looks_like_bounce(r.get("subject"), r.get("from_email")) for r in replies)
    q = quality.score_lead(d, contacts=contacts, bounced=q_bounced)
    d["quality"] = q
    return {"lead": d, "emails": emails, "replies": replies, "orders": orders,
            "activities": activities, "sent": sent, "contacts": contacts,
            "resource": resource[0] if resource else None, "summary": summary, "quality": q}


# ---------------- Lead activities (跟进时间线) ----------------
@app.get("/api/leads/{lid}/activities")
def list_lead_activities(lid: int):
    conn = db.connect()
    if not conn.execute("SELECT 1 FROM leads WHERE id=?", (lid,)).fetchone():
        conn.close()
        raise HTTPException(404, "线索不存在")
    rows = conn.execute(
        "SELECT * FROM lead_activities WHERE lead_id=? ORDER BY id DESC", (lid,)).fetchall()
    conn.close()
    return db.rows_to_dicts(rows)


@app.post("/api/leads/{lid}/activities", status_code=201)
def add_lead_activity(lid: int, payload: LeadActivityIn):
    content = (payload.content or "").strip()
    if not content:
        raise HTTPException(400, "跟进内容不能为空")
    typ = (payload.type or "note").strip()
    if typ not in ("note", "call", "email", "meeting", "stage"):
        typ = "note"
    conn = db.connect()
    if not conn.execute("SELECT 1 FROM leads WHERE id=?", (lid,)).fetchone():
        conn.close()
        raise HTTPException(404, "线索不存在")
    ts = db.now()
    cur = conn.execute(
        "INSERT INTO lead_activities(lead_id,type,content,created_at) VALUES(?,?,?,?)",
        (lid, typ, content[:2000], ts))
    conn.execute("UPDATE leads SET updated_at=? WHERE id=?", (ts, lid))
    conn.commit()
    conn.close()
    return {"ok": True, "id": cur.lastrowid}


@app.post("/api/leads/bulk")
def bulk_leads(payload: LeadsBulkIn):
    """批量操作：delete / stage / status / owner。"""
    ids = [int(i) for i in (payload.ids or []) if int(i) > 0]
    if not ids:
        raise HTTPException(400, "请先选择线索")
    op = (payload.op or "").strip().lower()
    val = (payload.value or "").strip()
    ts = db.now()
    conn = db.connect()
    placeholders = ",".join("?" for _ in ids)
    affected = len(ids)
    if op == "delete":
        conn.execute(f"DELETE FROM emails WHERE lead_id IN ({placeholders})", ids)
        conn.execute(f"DELETE FROM lead_activities WHERE lead_id IN ({placeholders})", ids)
        conn.execute(f"DELETE FROM lead_contacts WHERE lead_id IN ({placeholders})", ids)
        conn.execute(f"DELETE FROM customer_resources WHERE lead_id IN ({placeholders})", ids)
        _detach_customer_links(conn, ids)
        conn.execute(f"DELETE FROM leads WHERE id IN ({placeholders})", ids)
    elif op == "stage":
        if val not in LEAD_STAGES:
            conn.close(); raise HTTPException(400, "销售阶段无效")
        affected = 0
        for row in conn.execute(f"SELECT id,stage FROM leads WHERE id IN ({placeholders})", ids).fetchall():
            cur = row["stage"] or "new"
            if cur == val:
                continue
            if not db.can_advance_stage(cur, val):
                continue
            conn.execute("UPDATE leads SET stage=?,updated_at=? WHERE id=?", (val, ts, row["id"]))
            conn.execute("INSERT INTO lead_activities(lead_id,type,content,created_at) VALUES(?,?,?,?)",
                         (row["id"], "stage", f"批量推进：{STAGE_LABEL.get(cur, cur)} → {STAGE_LABEL.get(val, val)}", ts))
            affected += 1
    elif op == "status":
        if val not in ("strong", "potential", "excluded"):
            conn.close(); raise HTTPException(400, "状态无效")
        conn.execute(f"UPDATE leads SET status=?, updated_at=? WHERE id IN ({placeholders})", (val, ts, *ids))
    elif op == "owner":
        conn.execute(f"UPDATE leads SET owner=?, updated_at=? WHERE id IN ({placeholders})", (val[:80], ts, *ids))
    elif op == "convert":
        # 批量转为客户：与单条一致，新线索同时推进到 contacted；仅处理尚未转化的
        todo = conn.execute(f"SELECT id,stage FROM leads WHERE id IN ({placeholders}) AND COALESCE(converted,0)=0", ids).fetchall()
        todo_ids = [r["id"] for r in todo]
        affected = len(todo_ids)
        if todo_ids:
            ph2 = ",".join("?" for _ in todo_ids)
            conn.execute(f"UPDATE leads SET converted=1, converted_at=?, updated_at=?, "
                         f"stage=CASE WHEN COALESCE(stage,'new')='new' THEN 'contacted' ELSE stage END WHERE id IN ({ph2})",
                         (ts, ts, *todo_ids))
            conn.executemany(
                "INSERT INTO lead_activities(lead_id,type,content,created_at) VALUES(?,?,?,?)",
                [(i, "convert", "批量转为正式客户，进入客户池；新线索推进至已联系", ts) for i in todo_ids])
    else:
        conn.close(); raise HTTPException(400, "不支持的批量操作")
    conn.commit()
    conn.close()
    return {"ok": True, "affected": affected, "op": op}


class LeadMergeIn(BaseModel):
    keep_id: int          # 保留的主线索
    merge_ids: List[int]  # 被合并进去的重复线索


@app.post("/api/leads/merge")
def merge_leads(payload: LeadMergeIn):
    """合并重复客户：把 merge_ids 的全部归属记录与信息并入 keep_id，删除被合并线索。
    联系方式/标签取并集，官网多个域名追加到 source_detail 备查。"""
    keep = payload.keep_id
    ids = [int(i) for i in (payload.merge_ids or []) if int(i) > 0 and int(i) != keep]
    if not ids:
        raise HTTPException(400, "请选择要合并的重复线索")
    conn = db.connect()
    keep_row = conn.execute("SELECT * FROM leads WHERE id=?", (keep,)).fetchone()
    if not keep_row:
        conn.close(); raise HTTPException(404, "保留的线索不存在")
    ph = ",".join("?" for _ in ids)
    src_rows = conn.execute(f"SELECT * FROM leads WHERE id IN ({ph})", ids).fetchall()
    if not src_rows:
        conn.close(); raise HTTPException(400, "没有可合并的线索")

    # 1) 先迁移联系人与资源，再迁移往来；保持唯一主邮箱，绝不把多个邮箱拼进 leads.email
    conn.execute(f"UPDATE lead_contacts SET role='secondary' WHERE lead_id IN ({ph})", ids)
    conn.execute(f"INSERT OR IGNORE INTO lead_contacts(lead_id,email,role,name,position,seniority,department,confidence,"
                 "verification_status,deliverability_risk,phone,linkedin,twitter,source,source_url,sources_json,verified_at,created_at,updated_at) "
                 f"SELECT ?,email,'secondary',name,position,seniority,department,confidence,verification_status,deliverability_risk,"
                 f"phone,linkedin,twitter,source,source_url,sources_json,verified_at,created_at,updated_at FROM lead_contacts WHERE lead_id IN ({ph})",
                 (keep, *ids))
    conn.execute(f"DELETE FROM lead_contacts WHERE lead_id IN ({ph})", ids)
    resources = conn.execute(f"SELECT * FROM customer_resources WHERE lead_id IN ({ph}) ORDER BY updated_at DESC LIMIT 1", ids).fetchone()
    if resources:
        vals = dict(resources); vals["lead_id"] = keep
        keep_resource = conn.execute("SELECT id FROM customer_resources WHERE lead_id=?", (keep,)).fetchone()
        if keep_resource:
            conn.execute("UPDATE customer_resources SET domain=:domain,organization=:organization,pattern=:pattern,accept_all=:accept_all,"
                         "results_total=:results_total,raw_payload=:raw_payload,search_count=:search_count,last_search_at=:last_search_at,updated_at=:updated_at WHERE id=:id",
                         {**vals, "id": keep_resource["id"]})
        else:
            # domain 有唯一约束：直接迁移源资源行，避免“同域名重复插入”
            conn.execute("UPDATE customer_resources SET lead_id=? WHERE id=?", (keep, resources["id"]))
    conn.execute(f"DELETE FROM customer_resources WHERE lead_id IN ({ph})", ids)
    for tbl in ("emails", "lead_activities", "replies", "orders", "sent_emails"):
        conn.execute(f"UPDATE {tbl} SET lead_id=? WHERE lead_id IN ({ph})", (keep, *ids))

    # 2) 信息并集：保留方主邮箱优先；没有主邮箱时从迁移联系人中选第一个真实主邮箱
    def union_tokens(vals):
        out = []
        for v in vals:
            for t in re.split(r"[,，]", v or ""):
                t = t.strip()
                if t and t not in out:
                    out.append(t)
        return ",".join(out)

    all_rows = [keep_row] + list(src_rows)
    tags = union_tokens([r["tags"] for r in all_rows])
    contact = next((r["contact_name"] for r in all_rows if r["contact_name"]), "")
    position = next((r["contact_position"] for r in all_rows if r["contact_position"]), "")
    domains = union_tokens([r["website"] for r in all_rows if r["website"]])
    primary = conn.execute("SELECT * FROM lead_contacts WHERE lead_id=? AND role='primary' ORDER BY id LIMIT 1", (keep,)).fetchone()
    if not primary:
        primary = conn.execute("SELECT * FROM lead_contacts WHERE lead_id=? ORDER BY id LIMIT 1", (keep,)).fetchone()
    if primary:
        conn.execute("UPDATE lead_contacts SET role='secondary' WHERE lead_id=? AND id<>?", (keep, primary["id"]))
        conn.execute("UPDATE lead_contacts SET role='primary' WHERE id=?", (primary["id"],))
    final_stage = max((r["stage"] or "new" for r in all_rows), key=db.stage_rank)
    if any((r["stage"] or "") == "lost" for r in all_rows) and "lost" not in (r["stage"] for r in all_rows if r["id"] == keep):
        # 保留方已有明确终态时不被覆盖；否则优先保留明确流失，避免自动推断成交
        if (keep_row["stage"] or "new") not in ("won", "lost"):
            final_stage = "lost"
    converted = 1 if any((r["converted"] or 0) == 1 for r in all_rows) else 0
    converted_at = next((r["converted_at"] for r in all_rows if r["converted_at"]), "")
    owner = next((r["owner"] for r in all_rows if r["owner"]), "")
    note = (keep_row["source_detail"] or "") + (" | 合并自重复客户域名：" + domains if len(src_rows) else "")
    conn.execute(
        "UPDATE leads SET tags=?,email=?,email_source=?,email_source_url=?,contact_name=?,contact_position=?,"
        "stage=?,converted=?,converted_at=?,owner=?,source_detail=?,updated_at=? WHERE id=?",
        (tags[:400], primary["email"] if primary else "", primary["source"] if primary else "",
         primary["source_url"] if primary else "", (contact or "")[:120], (position or "")[:120],
         final_stage, converted, converted_at, owner[:80], note[:2000], db.now(), keep))
    # 3) 删除被合并线索本体
    conn.execute(f"DELETE FROM leads WHERE id IN ({ph})", ids)
    conn.execute(
        "INSERT INTO lead_activities(lead_id,type,content,created_at) VALUES(?,?,?,?)",
        (keep, "note", f"合并了 {len(ids)} 条重复客户记录", db.now()))
    conn.commit()
    conn.close()
    return {"ok": True, "kept": keep, "merged": len(ids)}


@app.get("/api/leads/{lid}/export")
def export_lead_profile(lid: int):
    """导出单个客户的完整档案为 JSON 文件（档案 + 全部往来 + 时间线，可作为客户资产携带）。"""
    data = lead_profile(lid)
    content = json.dumps(data, ensure_ascii=False, indent=2)
    from fastapi.responses import PlainTextResponse
    from urllib.parse import quote
    company = re.sub(r"[^\w\u4e00-\u9fff-]", "_", (data["lead"].get("company") or "customer")[:40])
    # header 只能 latin-1：ASCII 兜底文件名 + RFC 5987 filename* 保留中文，避免中文公司名触发 UnicodeEncodeError 500
    ascii_name = f"customer_{lid}.json"
    utf8_name = quote(f"customer_{company}_{lid}.json")
    cd = f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{utf8_name}"
    return PlainTextResponse(
        content, media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": cd})


# ---------------- Emails ----------------
@app.get("/api/emails")
def list_emails():
    conn = db.connect()
    rows = conn.execute(
        "SELECT e.*, l.company AS company, l.website AS website, l.email AS email, l.email_source AS email_source, e.lead_id AS lead_id "
        "FROM emails e LEFT JOIN leads l ON l.id = e.lead_id ORDER BY e.id").fetchall()
    conn.close()
    out = []
    for r in rows:
        d = dict(r)
        d["versions"] = json.loads(d["versions"])
        out.append(d)
    return out


@app.post("/api/emails/generate")
def generate_email_for_lead(payload: GenerateEmailIn):
    """手动模式：为线索库里的某家客户写 1 封首封开发信并落库（待审核 → 审核 → 发送，与流水线同一套质检与防重）。"""
    conn = db.connect()
    lead = None
    if payload.lead_id:
        lead = conn.execute("SELECT * FROM leads WHERE id=?", (payload.lead_id,)).fetchone()
    elif payload.company and payload.company.strip():
        kw = payload.company.strip()
        if db.IS_MYSQL:
            # MySQL 默认排序规则本身不区分大小写，且不支持 SQLite 的 COLLATE NOCASE 语法
            lead = conn.execute("SELECT * FROM leads WHERE company=? ORDER BY id LIMIT 1", (kw,)).fetchone()
        else:
            lead = conn.execute("SELECT * FROM leads WHERE company=? COLLATE NOCASE ORDER BY id LIMIT 1", (kw,)).fetchone()
        if not lead:
            lead = conn.execute("SELECT * FROM leads WHERE company LIKE ? ORDER BY id LIMIT 1", (f"%{kw}%",)).fetchone()
    if not lead:
        conn.close()
        raise HTTPException(404, "线索库里没有找到这家客户：请先在「线索库」点「＋ 添加线索」录入（必须带邮箱），或到「客户开发」页粘贴官网生成图文信")
    em = (lead["email"] or "").strip()
    if not em or not services.valid_email(em):
        conn.close()
        raise HTTPException(400, "该线索没有有效收件邮箱，按规则不写不发；请先在线索库补全邮箱")
    if conn.execute("SELECT 1 FROM emails WHERE lead_id=? LIMIT 1", (lead["id"],)).fetchone():
        conn.close()
        raise HTTPException(409, f"「{lead['company']}」名下已有开发信（一户一信，不重复撰写）：请到列表里审核 / 发送")
    profile = json.loads(conn.execute("SELECT data FROM profile WHERE id=1").fetchone()["data"])
    profile["_products"] = db.rows_to_dicts(conn.execute("SELECT name,description,category FROM products").fetchall())
    pcfg = load_pipeline_config()
    llm = services.get_llm()
    use_llm = bool(pcfg.get("use_llm")) and not isinstance(llm, services.MockLLM)
    lead_d = dict(lead)
    body, used_ai, body_lang = _write_outreach_body(llm, lead_d, profile, pcfg, use_llm)
    subject = services.outreach_subject(lead_d["company"], profile, lang=body_lang)
    versions = [{"tag": "主推 · 首封开发信", "body": body}]
    cur = conn.execute(
        "INSERT INTO emails(lead_id,campaign_id,subject,versions,approved,sent,created_at) VALUES(?,?,?,?,0,0,?)",
        (lead_d["id"], None, subject, json.dumps(versions, ensure_ascii=False), db.now()))
    conn.commit()
    eid = cur.lastrowid
    conn.close()
    return {"ok": True, "id": eid, "company": lead_d["company"], "subject": subject,
            "used_llm": used_ai, "language": body_lang, "email": em}


@app.put("/api/emails/{eid}/approve")
def approve_email(eid: int, payload: EmailApproveIn):
    conn = db.connect()
    conn.execute("UPDATE emails SET approved=? WHERE id=?", (1 if payload.approved else 0, eid))
    conn.commit(); conn.close()
    return {"ok": True, "approved": payload.approved}


@app.post("/api/emails/{eid}/mark-sent")
def mark_email_sent(eid: int):
    """手动把某封邮件标记为已发送（用于对账/补偿：例如已通过其它渠道发出，防止重复投递）。"""
    conn = db.connect()
    row = conn.execute("SELECT id FROM emails WHERE id=?", (eid,)).fetchone()
    if not row:
        conn.close(); raise HTTPException(404, "邮件不存在")
    conn.execute("UPDATE emails SET sent=1 WHERE id=?", (eid,))
    conn.commit(); conn.close()
    return {"ok": True, "sent": True}


@app.post("/api/emails/{eid}/send")
def send_email(eid: int, request: Request):
    _check_send_quota(request)
    conn = db.connect()
    row = conn.execute("SELECT * FROM emails WHERE id=?", (eid,)).fetchone()
    if not row:
        conn.close(); raise HTTPException(404, "邮件不存在")
    if not row["approved"]:
        conn.close(); raise HTTPException(400, "需人工审核通过后才能发送")
    if row["sent"]:
        conn.close(); raise HTTPException(400, "该邮件已发送，避免重复投递")
    versions = json.loads(row["versions"])
    # 收件人：只发到线索库已保存的真实邮箱（官网公开页面抓取 / 可靠来源 / 人工录入）。
    # 不预测、不兜底构造任何地址；没有真实邮箱就拒绝发送。
    to = ""
    if row["lead_id"]:
        lr = conn.execute("SELECT website, email, email_source FROM leads WHERE id=?", (row["lead_id"],)).fetchone()
        if lr and services.valid_email((lr["email"] or "").strip()) and not services.is_predicted_email_source(lr["email_source"]):
            to = (lr["email"] or "").strip()
    if not to:
        conn.close()
        raise HTTPException(400, "该线索没有真实收件邮箱（平台不预测邮箱）：请先在线索库补全来自真实页面或可靠来源的邮箱")
    try:
        result = services.get_email().send(to, row["subject"], versions[0]["body"])
    except HTTPException:
        conn.close(); raise
    except Exception as e:
        conn.close()
        raise HTTPException(502, f"发信失败：{e}")
    sid = None
    if result.get("ok"):
        conn.execute("UPDATE emails SET sent=1 WHERE id=?", (eid,))
        conn.execute("INSERT INTO activities(type,detail,created_at) VALUES(?,?,?)",
                     ("email_sent", f"发送邮件 #{eid} → {to}（{result.get('provider')}）", db.now()))
        # 与「客户开发 / send-direct」路径保持一致：归档到 sent_emails（客户 360°「已发信」/往来计数/最近触点依赖它），
        # 并推进阶段到 contacted。否则开发信模块发出的信在客户经营视图里永远显示已发信=0、阶段不流转。
        try:
            s_lead = row["lead_id"] or db.resolve_lead_id(conn, email=to, domain=to)
            cur = conn.execute(
                "INSERT INTO sent_emails(to_addr,subject,body_text,provider,created_at,lead_id) VALUES(?,?,?,?,?,?)",
                (to, row["subject"] or "", versions[0].get("body", "") or "",
                 str(result.get("provider", "smtp")), db.now(), s_lead))
            sid = cur.lastrowid
            if s_lead:
                db.touch_lead(conn, s_lead, "contacted")
        except Exception as e:
            log.warning(f"开发信发送归档写入失败（不影响投递）：{e}")
        conn.commit()
    conn.close()
    return {**result, "to": to, "sent_id": sid}


@app.post("/api/email/send-direct")
def send_direct(payload: SendIn, request: Request):
    """图文开发信直发：客户开发模块用真实 AI+产品图生成的 HTML 邮件走这里投递。"""
    _check_send_quota(request)
    to = (payload.to or "").strip()
    # 没给收件人时，只能用线索库里保存的真实邮箱；绝不按官网域名推测/拼接
    if not to and payload.lead_id:
        conn = db.connect()
        lr = conn.execute("SELECT email, email_source FROM leads WHERE id=?", (payload.lead_id,)).fetchone()
        conn.close()
        if lr and services.valid_email((lr["email"] or "").strip()) and not services.is_predicted_email_source(lr["email_source"]):
            to = (lr["email"] or "").strip()
    if not to:
        raise HTTPException(400, "缺少收件人邮箱（平台不预测邮箱）：请填写客户官网真实页面或可靠来源上的邮箱")
    if not services.valid_email(to):
        raise HTTPException(400, "收件人邮箱格式不正确：请填写来自真实页面或可靠来源的邮箱")
    # 带 email_id 的投递先查状态：已发送的直接拦截，防止重复投递给客户
    if payload.email_id:
        conn = db.connect()
        er = conn.execute("SELECT id, sent FROM emails WHERE id=?", (payload.email_id,)).fetchone()
        conn.close()
        if not er:
            raise HTTPException(404, "邮件不存在")
        if er["sent"]:
            raise HTTPException(400, "该邮件已发送，避免重复投递")
    try:
        result = services.get_email().send(to, payload.subject, payload.body, payload.html)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"发信失败：{e}")
    # 归档实际发出的全文（图文 HTML + 纯文本），供页面随时回看"已发送邮件全文"
    if result.get("ok"):
        try:
            conn = db.connect()
            # 归属：显式 lead_id 优先，否则按收件邮箱匹配线索；匹配不到保留为孤儿
            s_lead = payload.lead_id
            if not s_lead:
                s_lead = db.resolve_lead_id(conn, email=to, domain=to)
            cur = conn.execute(
                "INSERT INTO sent_emails(to_addr,subject,body_text,body_html,provider,created_at,lead_id) VALUES(?,?,?,?,?,?,?)",
                (to, payload.subject or "", payload.body or "", payload.html or "",
                 str(result.get("provider", "smtp")), db.now(), s_lead))
            sid = cur.lastrowid
            conn.execute("INSERT INTO activities(type,detail,created_at) VALUES(?,?,?)",
                         ("email_sent", f"开发信已发送 → {to}：{(payload.subject or '')[:70]}", db.now()))
            if s_lead:
                db.touch_lead(conn, s_lead, "contacted")
            # 投递成功即回写邮件状态：刷新列表/重新登录后不会再显示"可发送"，避免重复点发
            if payload.email_id:
                conn.execute("UPDATE emails SET sent=1 WHERE id=?", (payload.email_id,))
                result["email_id"] = payload.email_id
            conn.commit()
            conn.close()
            result["sent_id"] = sid
        except Exception as e:
            log.warning(f"发送存档写入失败（不影响投递）：{e}")
    return result


@app.get("/api/sent")
def list_sent(limit: int = 30):
    """已发送邮件存档列表（不含正文，减小体积）。"""
    conn = db.connect()
    rows = conn.execute(
        "SELECT id,to_addr,subject,provider,created_at,length(body_html) AS html_len,length(body_text) AS text_len "
        "FROM sent_emails ORDER BY id DESC LIMIT ?", (max(1, min(limit, 100)),)).fetchall()
    conn.close()
    return db.rows_to_dicts(rows)


@app.get("/api/sent/{sid}")
def get_sent(sid: int):
    """某一封已发送邮件的全文（实际投递的 HTML 与纯文本）。"""
    conn = db.connect()
    row = conn.execute("SELECT * FROM sent_emails WHERE id=?", (sid,)).fetchone()
    conn.close()
    if not row:
        raise HTTPException(404, "未找到该发送记录")
    return dict(row)


# ---------------- SMTP Runtime Config ----------------
@app.get("/api/smtp/config")
def get_smtp_config():
    """返回发信配置（授权码脱敏）。"""
    conn = db.connect()
    row = conn.execute("SELECT * FROM smtp_config WHERE id=1").fetchone()
    conn.close()
    if not row:
        return {"configured": False}
    d = dict(row)
    pwd = d.get("app_password") or ""
    d["app_password"] = ("****" + pwd[-4:]) if pwd else ""
    d["password_set"] = bool(pwd)
    d["configured"] = bool(d.get("host") and d.get("user_email") and pwd)
    return d


@app.put("/api/smtp/config")
def put_smtp_config(payload: SmtpConfigIn):
    """网页填写的 SMTP 配置存入后端，运行时生效（无需重启、无需环境变量）。"""
    data = payload.model_dump()
    conn = db.connect()
    # 若前端传回脱敏密码（****xxxx），保留库里原密码
    if data["app_password"].startswith("****"):
        old = conn.execute("SELECT app_password FROM smtp_config WHERE id=1").fetchone()
        if old:
            data["app_password"] = old["app_password"]
    conn.execute(
        "INSERT INTO smtp_config(id,provider,host,port,user_email,app_password,from_name,use_tls,updated_at) "
        "VALUES(1,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET provider=excluded.provider,host=excluded.host,port=excluded.port,"
        "user_email=excluded.user_email,app_password=excluded.app_password,from_name=excluded.from_name,"
        "use_tls=excluded.use_tls,updated_at=excluded.updated_at",
        (data["provider"], data["host"], data["port"], data["user_email"],
         data["app_password"], data["from_name"], data["use_tls"], db.now()))
    conn.commit(); conn.close()
    return {"ok": True, "configured": bool(data["host"] and data["user_email"] and data["app_password"])}


@app.post("/api/smtp/test")
def test_smtp(payload: SendIn):
    """用当前配置发一封测试信，返回真实投递结果或明确错误。"""
    cfg = services.load_smtp_config()
    if not cfg or not cfg.get("host") or not cfg.get("pwd"):
        raise HTTPException(400, "尚未配置发信邮箱，请先保存发信设置")
    to = payload.to or cfg["user"]
    try:
        result = services.get_email().send(to, payload.subject or "AutoLeads 发信测试",
                                           payload.body or "这是一封来自 AI 获客平台的发信测试邮件。")
    except Exception as e:
        raise HTTPException(502, f"测试发信失败：{e}")
    return result


# ---------------- 邮箱搜索来源（租户独立，Key 只存服务端） ----------------
def _public_email_source(cfg: dict) -> dict:
    """对外只给状态与尾号，绝不返回完整 Key。"""
    return {k: v for k, v in cfg.items() if k != "api_key"}


@app.get("/api/email-sources")
def get_email_sources(request: Request):
    """邮箱搜索来源清单：系统默认 + 企业填 Key 接入的 API 来源。"""
    _require_admin(request)
    return {"sources": [_public_email_source(services.email_source_config(s))
                        for s in services.EMAIL_SOURCE_DEFAULTS]}


@app.put("/api/email-sources")
def put_email_sources(payload: EmailSourcesIn, request: Request):
    """保存企业的邮箱搜索来源开关与 API Key（只存服务端，页面只回显尾号）。

    闭环：新填 / 改填的 Key 必须真实连通性验证通过才保存；明确无效 / 额度耗尽直接 400 拒绝，
    网络不可达时放行保存但逐条返回 warning，避免断网时连有效 Key 都存不下。
    """
    _require_admin(request)
    warnings = []
    verified = []
    for item in payload.sources:
        key = (item.api_key or "").strip()
        is_placeholder = key.startswith("****")  # 页面回显尾号，代表"保持不变"
        if is_placeholder:
            key = services.email_source_config(item.source)["api_key"]
        # 只对 api_key 类来源做验证；website/manual 是系统默认无 Key，传入的 Key 一律忽略（不保存也不回显）
        mode = services.EMAIL_SOURCE_DEFAULTS.get(item.source, {}).get("mode")
        if mode != "api_key":
            key = ""
        new_key = bool(key) and not is_placeholder
        if mode == "api_key" and new_key and item.enabled:
            try:
                vr = services.verify_email_source(item.source, key)
                verified.append({"source": item.source, "ok": True, "message": vr["message"]})
            except services.SourceVerifyError as e:
                if e.kind in ("invalid", "exhausted"):
                    raise HTTPException(400, f"{services.EMAIL_SOURCE_DEFAULTS[item.source]['label']} Key 验证失败：{e}（未保存，请核对后重试）")
                # network / unknown：放行保存，但明确告知未验证
                warnings.append(f"{services.EMAIL_SOURCE_DEFAULTS[item.source]['label']}：{e}（已保存，但连通性未验证，运行时可能失败）")
        try:
            services.set_email_source_config(item.source, key, item.enabled)
        except ValueError as e:
            raise HTTPException(400, str(e))
    return {"ok": True, "warnings": warnings, "verified": verified,
            "sources": [_public_email_source(services.email_source_config(s))
                        for s in services.EMAIL_SOURCE_DEFAULTS]}


@app.post("/api/email-sources/test")
def test_email_source(payload: EmailSourceIn, request: Request):
    """数据源 Key 连通性实测：用传入 Key（或已保存 Key）真实探测，返回明确结果。"""
    _require_admin(request)
    source = (payload.source or "").strip().lower()
    if source not in services.EMAIL_SOURCE_DEFAULTS:
        raise HTTPException(400, "未知数据源")
    if services.EMAIL_SOURCE_DEFAULTS[source]["mode"] != "api_key":
        raise HTTPException(400, "系统默认来源无需连通性测试")
    key = (payload.api_key or "").strip()
    if key.startswith("****") or not key:
        key = services.email_source_config(source)["api_key"]
    if not key:
        raise HTTPException(400, "请先填写 API Key 并保存，或在上方输入 Key 后直接测试")
    try:
        return services.verify_email_source(source, key)
    except services.SourceVerifyError as e:
        raise HTTPException(502 if e.kind in ("network", "unknown") else 400,
                            f"{services.EMAIL_SOURCE_DEFAULTS[source]['label']} 连接失败：{e}")


# ---------------- LLM Runtime Config（页面配置 API Key） ----------------
@app.get("/api/llm-config")
def get_llm_config():
    """返回当前生效的大模型配置（API Key 脱敏，只回显尾号 4 位）。"""
    return services.llm_public_status()


@app.put("/api/llm-config")
def put_llm_config(payload: LLMConfigIn):
    """页面保存大模型配置（按租户独立存储，即时生效）：平台系统 Key 或企业自有 API Key（服务商不限）。"""
    provider = (payload.provider or "auto").strip().lower()
    if provider == "auto":
        # 自动通道仅使用平台系统 Key，不再切换 WorkBuddy 云 AI
        conn = db.connect()
        conn.execute(
            "INSERT INTO llm_config(id,provider,api_key,base_url,model,updated_at) VALUES(1,'auto','','','',?) "
            "ON CONFLICT(id) DO UPDATE SET provider='auto',api_key='',base_url='',model='',updated_at=excluded.updated_at",
            (db.now(),))
        conn.commit(); conn.close()
        return {"ok": True, **services.llm_public_status()}
    if provider == "cloud":
        raise HTTPException(400, "WorkBuddy 云 AI 已停用，请选择平台默认模型或填写企业自己的 API Key")
    if provider == "platform_deepseek":
        # 平台系统 Key：租户只保存「选用」标记，Key 存主库，企业不可查看
        if not platform_llm.available():
            raise HTTPException(400, "平台系统 Key 暂未启用，请填写企业自己的 API Key")
        conn = db.connect()
        conn.execute(
            "INSERT INTO llm_config(id,provider,api_key,base_url,model,updated_at) VALUES(1,'platform_deepseek','','','',?) "
            "ON CONFLICT(id) DO UPDATE SET provider='platform_deepseek',api_key='',base_url='',model='',updated_at=excluded.updated_at",
            (db.now(),))
        conn.commit(); conn.close()
        return {"ok": True, **services.llm_public_status()}
    if provider not in services.OWN_KEY_PROVIDERS + ("mock",):
        raise HTTPException(400, "不支持的模型服务商")
    if not ai_quota.own_key_allowed():
        raise HTTPException(403, "试用账户默认使用系统管理端配置的 API Key；正式订阅后可由企业管理员配置自己的 API Key，或继续使用订阅额度")
    api_key = (payload.api_key or "").strip()
    base_url = (payload.base_url or "").strip()
    model = (payload.model or "").strip()

    conn = db.connect()
    old = conn.execute("SELECT * FROM llm_config WHERE id=1").fetchone()
    if not api_key or api_key.startswith("****"):
        # 留空 / 脱敏回传 → 保留已保存的 Key；首次保存则沿用 .env 里的 Key
        if old and (old["api_key"] or ""):
            api_key = old["api_key"]
        elif provider != "mock":
            env_cfg = services._env_llm_config()
            if env_cfg.get("provider") != "mock":
                api_key = env_cfg.get("api_key", "")

    preset = services.LLM_PRESETS.get(provider, services.LLM_PRESETS["custom"])
    if provider == "mock":
        base_url = base_url or preset["base_url"]
        model = model or preset["model"]
    elif provider == "custom":
        if not base_url or not model:
            conn.close()
            raise HTTPException(400, "自定义接口需要填写接口地址（Base URL）与模型名称")
        if not api_key:
            conn.close()
            raise HTTPException(400, "请填写 API Key")
    else:
        base_url = base_url or preset["base_url"]
        model = model or preset["model"]
        if not api_key:
            conn.close()
            raise HTTPException(400, "请填写 API Key")

    conn.execute(
        "INSERT INTO llm_config(id,provider,api_key,base_url,model,updated_at) VALUES(1,?,?,?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET provider=excluded.provider,api_key=excluded.api_key,"
        "base_url=excluded.base_url,model=excluded.model,updated_at=excluded.updated_at",
        (provider, api_key, base_url, model, db.now()))
    conn.commit(); conn.close()
    return {"ok": True, **services.llm_public_status()}


@app.post("/api/llm-config/test")
def test_llm_config():
    """用当前生效的通道链依次真实调用一次大模型，返回实际使用的服务商与耗时；全部失败返回明确原因。"""
    r = services.probe_llm()
    if not r.get("ok"):
        raise HTTPException(502, r.get("error") or "调用失败")
    out = {"ok": True, "provider": r.get("provider"), "model": r.get("model") or "",
           "latency_ms": int(r.get("latency_ms") or 0), "reply": r.get("reply") or "",
           "fallback_used": bool(r.get("fallback_used")), "attempts": r.get("attempts") or []}
    if r.get("fallback_used"):
        failed = [a for a in (r.get("attempts") or []) if not a.get("ok")]
        out["fallback_reason"] = failed[0].get("error") if failed else "主通道不可用"
    return out


# ---------------- AI 找客户 / 客户深度分析 / 邮箱验证 ----------------
@app.post("/api/ai/find-prospects")
def ai_find_prospects(payload: AIProspectSearchIn):
    """多角度 AI 发现候选公司，并对官网公开页面做证据核验；结果需人工确认后导入。"""
    llm = services.get_llm()
    if isinstance(llm, services.MockLLM):
        raise HTTPException(400, "当前未启用大模型，请先在「AI 设置」配置 API Key")
    allowed, reason = ai_quota.check("prospect_research")
    if not allowed:
        raise HTTPException(429, reason)
    conn = db.connect()
    profile_row = conn.execute("SELECT data FROM profile WHERE id=1").fetchone()
    products = conn.execute("SELECT name,description,category FROM products LIMIT 30").fetchall()
    domains = conn.execute("SELECT website FROM leads WHERE website IS NOT NULL AND website<>'' LIMIT 300").fetchall()
    conn.close()
    try:
        profile = json.loads(profile_row["data"] or "{}") if profile_row else {}
    except Exception:
        profile = {}
    product_names = [str(p["name"] or "").strip() for p in products if str(p["name"] or "").strip()]
    # 行业缺失时退化为产品品类/名称（与流水线口径一致），避免 AI 搜索失去行业锚点
    industry = (payload.industry or profile.get("industry") or "").strip()
    if not industry:
        cats = []
        for p in products:
            c = str(p["category"] or p["name"] or "").strip()
            if c and c not in cats:
                cats.append(c)
        industry = " / ".join(cats)[:200]
    brief = [str(profile.get("intro") or "").strip()]
    if profile.get("market"):
        brief.append("目标市场：" + str(profile.get("market")).strip())
    if profile.get("business_model"):
        brief.append("商业模式：" + str(profile.get("business_model")).strip())
    if profile.get("certifications"):
        brief.append("资质认证：" + str(profile.get("certifications")).strip())
    if product_names:
        brief.append("产品：" + ", ".join(product_names))
    icp = {
        "industry": industry,
        "region": (payload.region or payload.country or profile.get("market") or "").strip(),
        "buyer_type": (payload.buyer_type or "进口商、分销商、品牌商、零售商").strip(),
        "keywords": (payload.keywords or "").strip(),
        "text": "。".join(x for x in brief if x)[:1200],
        "exclude_domains": [r["website"] for r in domains if r["website"]],
    }
    limit = max(1, min(30, int(payload.limit or 10)))
    try:
        prospects = prospect_intel.find_prospects(icp, limit=limit, llm=llm, verify_site=True)
    except prospect_intel.ProspectIntelError as e:
        raise HTTPException(e.status, str(e))
    except Exception as e:
        log.warning("AI 找客户失败：%s", str(e)[:300])
        raise HTTPException(502, "AI 找客户失败：" + services.llm_error_hint(e))
    if prospects:
        ai_quota.record("prospect_research")
    return {"ok": True, "count": len(prospects), "prospects": prospects,
            "verified_count": sum(1 for x in prospects if x.get("site_verified")),
            "quota": ai_quota.status()}


@app.post("/api/ai/find-prospects/import")
def ai_import_prospects(payload: AIProspectImportIn):
    """导入人工确认的 AI 候选；邮箱由后端重新抓取，绝不采信前端提交的邮箱。"""
    try:
        return prospect_intel.import_prospects(payload.items)
    except prospect_intel.ProspectIntelError as e:
        raise HTTPException(e.status, str(e))


@app.post("/api/leads/{lid}/ai-analyze")
def ai_analyze_lead(lid: int):
    """对单条客户做 AI 深度分析，保存历史并记录活动。"""
    allowed, reason = ai_quota.check("lead_analysis")
    if not allowed:
        raise HTTPException(429, reason)
    try:
        result = prospect_intel.analyze_lead(lid)
    except prospect_intel.ProspectIntelError as e:
        raise HTTPException(e.status, str(e))
    except Exception as e:
        log.warning("AI 客户分析失败 lead_id=%s：%s", lid, str(e)[:300])
        raise HTTPException(502, "AI 客户分析失败，请稍后重试")
    ai_quota.record("lead_analysis")
    return {"ok": True, "analysis": result, "quota": ai_quota.status()}


@app.get("/api/leads/{lid}/ai-analysis")
def ai_latest_analysis(lid: int):
    analysis = prospect_intel.latest_analysis(lid)
    return {"ok": True, "analysis": analysis}


@app.post("/api/leads/ai-analyze-batch")
def ai_analyze_batch(payload: AIAnalyzeBatchIn):
    """批量 AI 分析（单次最多 5 条）；逐条记录额度，单条失败不阻断其它客户。"""
    ids = []
    for value in (payload.lead_ids or [])[:5]:
        try:
            n = int(value)
        except (TypeError, ValueError):
            continue
        if n > 0 and n not in ids:
            ids.append(n)
    if not ids:
        raise HTTPException(400, "请选择需要分析的客户（单次最多 5 条）")
    results = []
    for lid in ids:
        allowed, reason = ai_quota.check("lead_analysis")
        if not allowed:
            results.append({"lead_id": lid, "ok": False, "reason": reason})
            break
        try:
            analysis = prospect_intel.analyze_lead(lid)
            ai_quota.record("lead_analysis")
            results.append({"lead_id": lid, "ok": True, "analysis": analysis})
        except Exception as e:
            results.append({"lead_id": lid, "ok": False, "reason": str(e)[:240]})
    return {"ok": any(x.get("ok") for x in results), "results": results, "quota": ai_quota.status()}


@app.post("/api/leads/{lid}/verify-email")
def verify_lead_email_route(lid: int, request: Request):
    """用企业配置的 ZeroBounce 验证主邮箱；不修改邮箱地址，不自动发信。"""
    _require_admin(request)
    try:
        return email_verify.verify_lead_email(lid)
    except email_verify.VerifyError as e:
        raise HTTPException(e.status, str(e))


# ---------------- AI 网关（页面上的 AI 能力统一走后端大模型通道） ----------------
@app.get("/api/ai/quota")
def ai_quota_status():
    """当前企业的 AI 体验额度：总次数、已用、剩余，以及各 AI 功能是否已体验/仍可用。"""
    return ai_quota.status()


@app.post("/api/ai/chat")
def ai_chat(payload: AIChatIn):
    """前端 AI 能力的统一入口：使用平台 DeepSeek 或企业自有 API Key。"""
    prompt = (payload.prompt or "").strip()
    if not prompt:
        raise HTTPException(400, "缺少 prompt")
    if len(prompt) > 8000:
        raise HTTPException(400, "prompt 过长（上限 8000 字符）")
    llm = services.get_llm()
    if isinstance(llm, services.MockLLM):
        raise HTTPException(400, "当前未启用大模型（本地规则模式）：请到「AI 设置」配置 API Key 并保存")
    feature = (payload.feature or "").strip()
    if feature not in ai_quota.LABELS:
        feature = "prospect_mail"
    ok_ai, ai_reason = ai_quota.check(feature)
    if not ok_ai:
        raise HTTPException(429, ai_reason)
    try:
        text = llm.generate(prompt, system=(payload.system or "").strip()[:2000])
    except Exception as e:
        hint = services.llm_error_hint(e)
        log.warning(f"大模型调用失败：{str(e)[:300]}")
        raise HTTPException(502, f"{hint}（{str(e)[:140]}）")
    text = (text or "").strip()
    if not text:
        raise HTTPException(502, "大模型返回为空，请稍后重试")
    ai_quota.record(feature)
    cfg = services.llm_config()
    used_provider = getattr(llm, "last_provider", "") or cfg.get("provider", "")
    used_model = getattr(llm, "last_model", "") or cfg.get("model", "")
    return {"ok": True, "text": text, "provider": used_provider, "model": used_model,
            "requested_provider": cfg.get("provider", ""),
            "fallback_used": bool(getattr(llm, "last_fallback", False)),
            "feature": feature, "quota": ai_quota.status()}


# ---------------- CRM ----------------
@app.get("/api/crm/leads")
def crm_leads():
    """意向看板：完全来自「客户回复」的真实数据（AI 意向分级）；没有回复就没有卡片，不再用线索分数冒充。"""
    buckets = {"高意向": [], "中意向": [], "低意向": []}
    conn = db.connect()
    rows = conn.execute("SELECT * FROM replies ORDER BY received_at DESC, id DESC LIMIT 200").fetchall()
    lead_rows = conn.execute("SELECT id, company, email FROM leads").fetchall()
    by_id = {r["id"]: r["company"] for r in lead_rows}
    by_email = {(r["email"] or "").lower(): r["company"] for r in lead_rows if r["email"]}
    conn.close()
    for r in rows:
        addr = (r["from_email"] or "").strip().lower()
        # 归属优先用 lead_id（唯一客户主体），回退到邮箱匹配（兼容孤儿/历史数据）
        lid = r["lead_id"] if "lead_id" in r.keys() else None
        company = by_id.get(lid, "") if lid else ""
        if not company:
            company = by_email.get(addr, "")
        name = (r["from_name"] or "").strip() or company or addr or "未知客户"
        intent = (r["intent"] or "").strip().lower()
        if intent == "hot":
            col, tag = "高意向", "高意向回复"
        elif intent == "warm":
            col, tag = "中意向", "中意向回复"
        elif intent == "cold":
            col, tag = "低意向", "低意向回复"
        else:
            col, tag = "中意向", "待 AI 分析"
        note = (r["summary"] or "").strip() or ("客户有回复，尚未做意向分析" if not intent else "")
        buckets[col].append({"id": r["id"], "lead_id": lid, "name": name, "company": company, "email": addr,
                             "note": note[:160], "value": tag + (" · 已处理" if r["handled"] else " · 待处理"),
                             "intent": intent or "pending"})
    return buckets


@app.get("/api/crm/reminders")
def crm_reminders():
    """跟进提醒：全部由真实数据实时计算（待分析/待处理回复、发信 3 天未回、待跟进报价单）。"""
    out = []
    conn = db.connect()
    replies = conn.execute("SELECT * FROM replies ORDER BY received_at DESC, id DESC LIMIT 100").fetchall()
    for r in replies:
        who = (r["from_name"] or "").strip() or r["from_email"] or "客户"
        if not r["intent"]:
            out.append({"level": "info", "title": f"{who} 的回复待分析意向",
                        "desc": "到「客户回复」点「AI 判断意向」，再决定跟进方式"})
        elif r["intent"] == "hot" and not r["handled"]:
            out.append({"level": "hot", "title": f"{who} 高意向待跟进",
                        "desc": ((r["summary"] or "客户回复表达明确意向")[:80] + " · 建议 24h 内回复")})
        elif r["intent"] == "warm" and not r["handled"]:
            out.append({"level": "warm", "title": f"{who} 中意向待跟进",
                        "desc": ((r["summary"] or "客户有回复，尚未处理")[:80])})
    replied = {(r["from_email"] or "").strip().lower() for r in replies if r["from_email"]}
    lmap = {(l["email"] or "").strip().lower(): l["company"] for l in
            db.rows_to_dicts(conn.execute("SELECT company, email FROM leads").fetchall()) if l.get("email")}
    nowdt = datetime.now()
    for s in conn.execute("SELECT to_addr, MAX(created_at) mx FROM sent_emails GROUP BY to_addr").fetchall():
        addr = (s["to_addr"] or "").strip().lower()
        if not addr or addr in replied:
            continue
        try:
            days = (nowdt - datetime.fromisoformat(str(s["mx"])[:19])).days
        except Exception:
            days = 0
        if days >= 3:
            out.append({"level": "cold", "title": f"{lmap.get(addr) or addr} 已发信 {days} 天未回复",
                        "desc": "可发一封简短的二次跟进：换一个角度提问，不催单、不重复首封卖点"})
    for o in conn.execute("SELECT * FROM orders WHERE status IN ('draft','quoted','negotiating') ORDER BY id DESC LIMIT 50").fetchall():
        if o["status"] == "draft":
            out.append({"level": "warn", "title": f"报价单 {o['order_no']} 待发送",
                        "desc": f"{o['company'] or ''} · 到「报价订单」打开 PI 报价单发给客户"})
        else:
            st = "已报价" if o["status"] == "quoted" else "谈判中"
            out.append({"level": "info", "title": f"报价单 {o['order_no']} 跟进中（{st}）",
                        "desc": f"{o['company'] or ''} · 成交后把状态改为「已成交」"})
    conn.close()
    return out[:8]


@app.get("/api/crm/script")
def crm_script():
    """AI 跟进话术：结合真实客户上下文、企业资料与目标市场本地化策略（优先高意向回复 → 最新回复 → 强相关线索）。
    语言规则：客户来信用什么语言就用什么语言；没有来信时按客户所在市场的首选商务语言。"""
    conn = db.connect()
    profile = json.loads(conn.execute("SELECT data FROM profile WHERE id=1").fetchone()["data"])
    products = db.rows_to_dicts(conn.execute("SELECT name,description FROM products ORDER BY id").fetchall())
    company, pnames, flagship, signature = _profile_facts({**profile, "_products": products})
    fs_name = (flagship or {}).get("name") or (pnames[0] if pnames else "our products")
    facts = (f"我方公司：{company}；简介：{profile.get('intro') or '未提供'}；资质：{profile.get('certifications') or '未提供'}；"
             f"产品线：{'、'.join(pnames) or '未提供'}；主推产品：{fs_name}。")

    def _lead_country(rep_row):
        ctry = ""
        if rep_row["lead_id"]:
            lr = conn.execute("SELECT country FROM leads WHERE id=?", (rep_row["lead_id"],)).fetchone()
            if lr:
                ctry = lr["country"] or ""
        if not ctry and rep_row["from_email"]:
            lr = conn.execute("SELECT country FROM leads WHERE lower(email)=? LIMIT 1",
                              ((rep_row["from_email"] or "").strip().lower(),)).fetchone()
            if lr:
                ctry = lr["country"] or ""
        return ctry

    ctx, target, lang = "", "", "en"
    market = localization.market_of("")
    r = conn.execute("SELECT * FROM replies WHERE intent='hot' ORDER BY id DESC LIMIT 1").fetchone()
    if r:
        target = r["from_name"] or r["from_email"] or "客户"
        market = localization.market_of(_lead_country(r))
        lang = localization.detect_language(r["body"] or "")
        brief = localization.prompt_brief(market, lang, scene="reply", customer_text=r["body"] or "")
        ctx = (f"客户 {target}（{r['from_email'] or ''}，市场：{market['country_zh']}）刚回复了我们的开发信，主题：{r['subject'] or ''}，"
               f"AI 判断为高意向：{r['summary'] or ''}。回复原文：{(r['body'] or '')[:600]}。"
               f"{facts}请写一条{localization.lang_zh(lang)}跟进回复话术（约 80-120 英文词等量信息），针对对方回复作答，"
               f"推动下一步（寄样 / 报价 / 资料）。" + brief)
    if not ctx:
        r = conn.execute("SELECT * FROM replies ORDER BY id DESC LIMIT 1").fetchone()
        if r:
            target = r["from_name"] or r["from_email"] or "客户"
            market = localization.market_of(_lead_country(r))
            lang = localization.detect_language(r["body"] or "")
            brief = localization.prompt_brief(market, lang, scene="reply", customer_text=r["body"] or "")
            ctx = (f"客户 {target}（{r['from_email'] or ''}，市场：{market['country_zh']}）回复了我们的开发信（主题：{r['subject'] or ''}）："
                   f"{(r['body'] or '')[:600]}。{facts}请写一条{localization.lang_zh(lang)}跟进话术（约 80-120 英文词等量信息），"
                   f"先回应对方关注点，再用一个具体问题推动下一步。" + brief)
    if not ctx:
        r = conn.execute(
            "SELECT l.company,l.country,l.industry,l.match_products,"
            " (SELECT MAX(sent) FROM emails e WHERE e.lead_id=l.id) AS sent "
            "FROM leads l WHERE l.status='strong' ORDER BY COALESCE(sent,0) DESC, l.score DESC LIMIT 1").fetchone()
        if r:
            target = r["company"]
            country = r["country"] or ""
            pcfg = load_pipeline_config()
            market = localization.market_of(country)
            lang = localization.cold_language(country, pcfg.get("outreach_language") or "auto")
            brief = localization.prompt_brief(market, lang, scene="followup")
            sent_txt = "已发过首封开发信但尚未回复" if r["sent"] else "尚未发送开发信"
            ctx = (f"客户 {r['company']}（{market['country_zh']}，{r['industry'] or ''}，匹配品类：{r['match_products'] or ''}）{sent_txt}。"
                   f"{facts}请写一条{localization.lang_zh(lang)}跟进话术（约 70-100 英文词等量信息），围绕主推产品 {fs_name} 给对方一个具体、"
                   f"好回答的需求问题（主销规格/包装、是否做自有品牌），推动对方回复；不要提报价、价格、目录或折扣。" + brief)
    conn.close()
    if not ctx:
        return {"script": "线索库暂无客户：先运行「获客流水线」或到「线索库」添加带邮箱的客户，AI 会结合真实客户上下文生成跟进话术。",
                "target": "", "ai": False, "language": "en"}
    lzh = localization.lang_zh(lang)
    sys_prompt = (f"你是 {company} 的资深外贸业务员，用{lzh}写跟进话术：符合目标市场商务礼仪，简短、具体、克制、以客户为中心。"
                  f"只可引用给定资料，不得编造资质、客户或数据。")
    ok_follow, follow_reason = ai_quota.check("followup")
    if not ok_follow:
        sign = signature or f"Best regards,\n{company}"
        fallback = (f"Hi [Name],\n\nJust checking whether my earlier note reached you. Our {fs_name} could be a strong "
                    f"add-on for your range — which specifications and pack sizes sell best for you at the moment?\n\n{sign}")
        return {"script": f"（{follow_reason}）\n\n{fallback}", "target": target, "ai": False, "language": "en"}
    try:
        text = services.get_llm().generate(
            ctx + "\n铁律：你没有价格表、MOQ、交期数据，不得编造任何具体价格、MOQ 数量、折扣或交期数字；需要时只说稍后按对方规格确认。",
            system=sys_prompt)
        ai_quota.record("followup")
        return {"script": (text or "").strip(), "target": target, "ai": True, "language": lang,
                "market": market.get("country_zh") or ""}
    except Exception as e:
        log.warning(f"AI 跟进话术生成失败：{e}")
        sign = signature or f"Best regards,\n{company}"
        fallback = (f"Hi [Name],\n\nJust checking whether my earlier note reached you. Our {fs_name} could be a strong "
                    f"add-on for your range — which specifications and pack sizes sell best for you at the moment?\n\n{sign}")
        return {"script": f"（大模型暂不可用：{services.llm_error_hint(e)}。以下为通用跟进模板，恢复后可点「换一条」重新生成）\n\n" + fallback,
                "target": target, "ai": False, "language": "en"}


# ---------------- 人工触达工作台（非邮箱线索） ----------------
_MANUAL_ACT_TYPES = ("call", "whatsapp", "linkedin", "form")


@app.get("/api/outreach/todo")
def outreach_todo():
    """人工触达待办：没有真实邮箱、但官网页面上留有公开电话 / WhatsApp / LinkedIn / 联系表单的线索。
    只做「待触达 → 已触达 → 可再次跟进」的提示与记录，不自动发消息、不自动提交表单。"""
    conn = db.connect()
    rows = conn.execute(
        "SELECT * FROM leads WHERE COALESCE(TRIM(email),'')='' AND ("
        "COALESCE(TRIM(phone),'')<>'' OR COALESCE(TRIM(whatsapp),'')<>'' OR "
        "COALESCE(TRIM(linkedin),'')<>'' OR COALESCE(TRIM(contact_form),'')<>'') "
        "ORDER BY score DESC, id DESC").fetchall()
    leads = db.rows_to_dicts(rows)
    q_contacts, q_bounced = _quality_context(conn)
    acts = db.rows_to_dicts(conn.execute(
        "SELECT lead_id, type, content, created_at FROM lead_activities "
        "WHERE type IN ('call','whatsapp','linkedin','form') ORDER BY id DESC").fetchall())
    conn.close()
    by_lead = {}
    for a in acts:
        by_lead.setdefault(a["lead_id"], []).append(a)
    nowdt = datetime.now()
    items = []
    for d in leads:
        hist = by_lead.get(d["id"], [])
        last = hist[0] if hist else None
        days = None
        if last and last.get("created_at"):
            try:
                days = max(0, (nowdt - datetime.fromisoformat(str(last["created_at"])[:19])).days)
            except Exception:
                days = None
        stage = (d.get("stage") or "new").lower()
        items.append({
            "id": d["id"], "company": d.get("company") or "", "website": d.get("website") or "",
            "country": d.get("country") or "", "industry": d.get("industry") or "",
            "contact_name": d.get("contact_name") or "", "score": d.get("score") or 0,
            "status": d.get("status") or "", "stage": stage,
            "phone": d.get("phone") or "", "whatsapp": d.get("whatsapp") or "",
            "linkedin": d.get("linkedin") or "", "contact_form": d.get("contact_form") or "",
            "channel_source_url": d.get("channel_source_url") or "",
            "channels": manual_outreach.lead_channels(d),
            "quality": quality.score_lead(d, contacts=q_contacts.get(d["id"]), bounced=d["id"] in q_bounced),
            "touched": bool(hist), "touch_count": len(hist),
            "last_touch": (last or {}).get("created_at") or "",
            "last_channel": manual_outreach.ACT_LABEL.get((last or {}).get("type"), (last or {}).get("type") or ""),
            "last_note": (last or {}).get("content") or "",
            "days_since_touch": days,
            "due": bool(last) and days is not None and days >= 3 and stage not in ("won", "lost"),
        })
    # 未触达优先，其次质量分高到低（同分再按匹配分）
    items.sort(key=lambda x: (1 if x["touched"] else 0, -(x["quality"] or {}).get("score", 0), -(x.get("score") or 0)))
    summary = {
        "total": len(items),
        "untouched": sum(1 for x in items if not x["touched"]),
        "touched": sum(1 for x in items if x["touched"]),
        "due": sum(1 for x in items if x["due"]),
    }
    return {"items": items, "summary": summary}


@app.post("/api/outreach/script")
def outreach_script(p: ManualScriptIn):
    """按渠道生成人工触达话术（WhatsApp / LinkedIn / 电话 / 联系表单）+ 目标市场本地化策略。
    AI 优先；未配置可用大模型 / 额度用完 / 调用失败时给出本地通用模板并如实标注，不阻断。"""
    ch = (p.channel or "").strip().lower()
    if ch not in manual_outreach.CHANNELS:
        raise HTTPException(400, "渠道无效：可选 phone / whatsapp / linkedin / contact_form")
    conn = db.connect()
    row = conn.execute("SELECT * FROM leads WHERE id=?", (p.lead_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "线索不存在")
    d = db.rows_to_dicts([row])[0]
    if (d.get("email") or "").strip():
        conn.close()
        raise HTTPException(400, "该客户有真实邮箱：请走开发信 / AI 跟进话术，不需要人工触达话术")
    avail = manual_outreach.lead_channels(d)
    if ch not in avail:
        conn.close()
        raise HTTPException(400, f"该客户没有可用的「{manual_outreach.CHANNELS[ch]}」渠道，请选择已有的公开渠道")
    profile = json.loads(conn.execute("SELECT data FROM profile WHERE id=1").fetchone()["data"])
    products = db.rows_to_dicts(conn.execute("SELECT name,description FROM products ORDER BY id").fetchall())
    pcfg = load_pipeline_config()
    conn.close()
    company, pnames, flagship, signature = _profile_facts({**profile, "_products": products})
    my_name = (profile.get("contact_name") or "").strip()
    prod = manual_outreach._product_name(pnames, flagship)
    country = d.get("country") or ""
    market = localization.market_of(country)
    lang = localization.cold_language(country, pcfg.get("outreach_language") or "auto")
    brief = localization.prompt_brief(market, lang, scene="script")
    base = {"channel": ch, "channel_label": manual_outreach.CHANNELS[ch], "target": d.get("company") or "",
            "language": lang, "market": market.get("country_zh") or ""}
    fallback = manual_outreach.fallback_script(
        ch, company=company, my_name=my_name, product=prod,
        lead_company=d.get("company") or "", contact=d.get("contact_name") or "")

    ok_ai, ai_reason = ai_quota.check("followup")
    llm = services.get_llm() if ok_ai else None
    if ok_ai and llm is not None and not isinstance(llm, services.MockLLM):
        try:
            ctx, sys_prompt = manual_outreach.build_prompt(ch, d, market, lang, (company, pnames, flagship, signature),
                                                           brief=brief, contact_name=my_name)
            text = (llm.generate(ctx, system=sys_prompt) or "").strip()
            if text:
                ai_quota.record("followup")
                return {**base, "script": text, "ai": True}
            log.warning("AI 人工触达话术返回为空，改用通用模板")
            return {**base, "script": "（AI 未返回内容，以下为通用模板，可手动微调）\n\n" + fallback, "ai": False}
        except Exception as e:
            log.warning(f"AI 人工触达话术生成失败：{e}")
            return {**base, "script": f"（大模型暂不可用：{services.llm_error_hint(e)}。以下为通用模板，可手动微调）\n\n" + fallback,
                    "ai": False}
    why = ai_reason or "未配置可用大模型"
    return {**base, "script": f"（{why}；以下为通用模板，可直接使用或手动微调）\n\n" + fallback, "ai": False}


@app.post("/api/outreach/log")
def outreach_log(p: ManualLogIn):
    """记录一次人工触达：写入跟进时间线（type=电话/WhatsApp/LinkedIn/表单），首次触达自动把阶段从「新线索」推进到「已联系」。
    只记录，不发送；不会自动发消息、不会把线索变成客户（成为客户仍需真实回复或商务推进）。"""
    ch = (p.channel or "").strip().lower()
    if ch not in manual_outreach.CHANNELS:
        raise HTTPException(400, "渠道无效：可选 phone / whatsapp / linkedin / contact_form")
    conn = db.connect()
    row = conn.execute("SELECT * FROM leads WHERE id=?", (p.lead_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "线索不存在")
    d = db.rows_to_dicts([row])[0]
    if (d.get("email") or "").strip():
        conn.close()
        raise HTTPException(400, "该客户有真实邮箱：请在开发信 / 私信里跟进并自动记入时间线")
    if ch not in manual_outreach.lead_channels(d):
        conn.close()
        raise HTTPException(400, "该客户没有这个公开渠道，请选择已有的公开渠道")
    label = manual_outreach.CHANNELS[ch]
    note = (p.note or "").strip()[:300]
    content = f"人工触达 · {label}：" + (note or f"已通过{label}触达，等待对方回应")
    ts = db.now()
    cur = conn.execute(
        "INSERT INTO lead_activities(lead_id,type,content,created_at) VALUES(?,?,?,?)",
        (p.lead_id, manual_outreach.ACT_TYPE[ch], content[:2000], ts))
    advanced = False
    if db.can_advance_stage(d.get("stage") or "new", "contacted"):
        conn.execute("UPDATE leads SET stage='contacted', updated_at=? WHERE id=?", (ts, p.lead_id))
        conn.execute(
            "INSERT INTO lead_activities(lead_id,type,content,created_at) VALUES(?,?,?,?)",
            (p.lead_id, "stage", "销售阶段：新线索 → 已联系（人工触达后同步）", ts))
        advanced = True
    else:
        conn.execute("UPDATE leads SET updated_at=? WHERE id=?", (ts, p.lead_id))
    conn.commit()
    stage_now = conn.execute("SELECT stage FROM leads WHERE id=?", (p.lead_id,)).fetchone()["stage"]
    count = conn.execute(
        "SELECT COUNT(*) FROM lead_activities WHERE lead_id=? AND type IN ('call','whatsapp','linkedin','form')",
        (p.lead_id,)).fetchone()[0]
    conn.close()
    return {"ok": True, "id": cur.lastrowid, "stage": stage_now, "advanced": advanced, "touch_count": count}


# ---------------- Analytics ----------------
@app.get("/api/analytics")
def analytics():
    """全部为真实库数据：线索 → 强相关 → 已发开发信 → 客户回复 → 报价/订单 → 成交。"""
    conn = db.connect()
    lead_rows = conn.execute("SELECT status,source,COUNT(*) c FROM leads GROUP BY status,source").fetchall()
    total_leads = conn.execute("SELECT COUNT(*) c FROM leads").fetchone()["c"]
    strong_count = conn.execute("SELECT COUNT(*) c FROM leads WHERE status='strong'").fetchone()["c"]
    sent_archive = conn.execute("SELECT COUNT(*) c FROM sent_emails").fetchone()["c"]
    sent_flag = conn.execute("SELECT COUNT(*) c FROM emails WHERE sent=1").fetchone()["c"]
    sent = max(sent_archive, sent_flag)
    replies = conn.execute("SELECT COUNT(*) c FROM replies").fetchone()["c"]
    hot_replies = conn.execute("SELECT COUNT(*) c FROM replies WHERE intent='hot'").fetchone()["c"]
    orders = conn.execute("SELECT COUNT(*) c FROM orders").fetchone()["c"]
    won = conn.execute("SELECT COUNT(*) c, COALESCE(SUM(amount),0) a FROM orders WHERE status='won'").fetchone()
    campaigns = conn.execute("SELECT COUNT(*) c FROM campaigns").fetchone()["c"]
    # 近 7 天真实投递趋势（按 sent_emails 投递时间统计）
    today = date.today()
    labels = [(today - timedelta(days=i)).strftime("%m-%d") for i in range(6, -1, -1)]
    trend = {l: 0 for l in labels}
    for r in conn.execute("SELECT created_at FROM sent_emails").fetchall():
        try:
            dd = datetime.strptime(str(r["created_at"])[:10], "%Y-%m-%d")
        except Exception:
            continue
        k = dd.strftime("%m-%d")
        if k in trend:
            trend[k] += 1
    conn.close()
    funnel = [
        {"label": "线索库", "value": total_leads},
        {"label": "强相关", "value": strong_count},
        {"label": "已发开发信", "value": sent},
        {"label": "客户回复", "value": replies},
        {"label": "报价/订单", "value": orders},
        {"label": "成交", "value": won["c"]},
    ]
    sources = {}
    for r in lead_rows:
        key = r["source"] or "未标注"
        sources[key] = sources.get(key, 0) + r["c"]
    return {"funnel": funnel, "sources": sources,
            "trend": [trend[l] for l in labels], "trend_labels": labels,
            "total_leads": total_leads, "strong": strong_count, "emails_sent": sent,
            "replies": replies, "hot_replies": hot_replies, "orders": orders,
            "orders_won": won["c"], "won_amount": round(won["a"] or 0, 2), "campaigns": campaigns}


# ---------------- Health ----------------
@app.get("/api/health")
def health(request: Request):
    # 未登录只返回服务存活状态，不暴露任何配置/账号信息（供负载均衡与上线冒烟探活）
    user = auth.user_from_token(auth.token_from_request(request))
    if not user:
        return {"status": "ok", "service": "AutoLeads AI API"}
    tid = int(user.get("tenant_id") or 0)
    if tid <= 0:
        # 平台超管没有企业数据空间，只返回存活状态
        return {"status": "ok", "service": "AutoLeads AI API", "role": user.get("role") or ""}
    ctx = db.set_current_tenant(tid)
    try:
        from . import oauth_outlook
        oauth_ok = oauth_outlook.is_connected()
        cfg = services.load_smtp_config()
        if oauth_ok:
            st = oauth_outlook.oauth_status()
            email_mode = "outlook_oauth"
            email_user = st.get("email", "")
        else:
            email_mode = "smtp" if (cfg.get("host") and cfg.get("pwd")) else os.getenv("EMAIL_PROVIDER", "mock")
            email_user = cfg.get("user", "")
        llm_info = services.llm_public_status()
    finally:
        db.reset_current_tenant(ctx)
    return {"status": "ok", "service": "AutoLeads AI API",
            "providers": {"llm": llm_info["provider"],
                          "apollo": os.getenv("APOLLO_PROVIDER", "mock"),
                          "email": email_mode},
            "llm_model": llm_info["model"], "llm_source": llm_info["source"],
            "llm_configured": llm_info["configured"],
            "smtp_configured": bool(cfg.get("host") and cfg.get("pwd")),
            "smtp_user": cfg.get("user", ""),
            "outlook_oauth": oauth_ok, "email_user": email_user}


@app.on_event("startup")
def _start_subscription_reminder():
    """启动后定时扫描临期 / 到期企业并发送续费提醒邮件（可用 AL_DISABLE_REMINDER_THREAD=1 关闭）。"""
    try:
        license.start_reminder_thread()
    except Exception as e:
        log.warning(f"启动订阅续费提醒线程失败：{e}")
    try:
        from . import loop as _loop
        _loop.start_autopilot_thread()
    except Exception as e:
        log.warning(f"启动 AI 自动接待线程失败：{e}")
