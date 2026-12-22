# AutoLeads AI — AI 驱动的多租户获客平台

FastAPI + SQLite 的本地可运行平台：一套系统服务多家企业，每家企业拥有独立的企业代码、账号体系、业务数据库与配置。外部服务（大模型 / 数据源 / 邮件）可插拔，未配置时以本地规则兜底，零配置即可跑通全流程。

## 快速开始

双击 `start.bat`（自动启动后端并打开首页），或手动：

```bash
cd backend
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

- 平台首页：http://127.0.0.1:8000/
- 使用手册：http://127.0.0.1:8000/guide
- 关闭服务：`stop.bat`

> 登录凭据由平台管理员私下发放，首次登录强制修改密码；仓库、脚本与公开手册中均不保存任何真实账号或密码。API 文档（`/docs`）在生产形态下关闭，接口清单见文末「主要 API」。

## 界面与品牌

- 采用「深海蓝琉璃」主题：深墨蓝背景、青蓝 / 紫色折射光、半透明玻璃面板、细亮边框与轻量动效。
- 玻璃质感用于登录页、应用导航、工作台 Hero、关键指标卡、任务状态和弹窗；表格、表单、邮件正文与 PI 保持高不透明度实色表面，优先保证可读性和操作效率。
- 工作台 Hero 突出「启动获客」主行动，并持续展示真实邮箱可追溯、人工审核发送、客户阶段自动推进等信任信息。
- 概览采用「领导驾驶舱」：经营健康度、核心 KPI、全链路转化漏斗、近 7 日触达趋势、高意向客户与唯一优先行动一屏呈现；数据来自真实业务库，移动端自动重排。
- 系统管理端同步采用「平台领导驾驶舱」：企业启用率、订阅转化、AI 配额消耗、套餐分布、续费风险、系统健康与最近审计一屏呈现，指标可跳转至对应管理分区。
- 支持移动端抽屉导航与单列布局；无 `backdrop-filter` 时自动降级为实色面板，`prefers-reduced-motion` 下关闭非必要动效。

## 目录结构

```
index.html                前端单页（按角色渲染，fetch 调后端 API）
guide.html                对外使用手册（不含任何账号 / 密钥 / 内部实现细节）
backend/
  app/main.py             FastAPI 路由 + 五步流水线编排
  app/db.py               SQLite 建表 / 迁移 / 多租户隔离 / 客户主数据
  app/auth.py             登录、两步验证（TOTP）、登录设备管理、会话、强制改密、注册 / 邮箱验证 / 找回密码、角色校验
  app/security.py         安全基础设施：安全事件、接口限流、登录 IP 防爆破、来源校验（CSRF）、TOTP / 备用码、随机密码、CSV 安全
  app/platform_settings.py 平台运营设置（站点名 / 公告 / 注册开关 / 默认配额）与公开站点配置
  app/mailer.py           系统邮件发信（注册验证 / 找回密码 / 后台改密链接 / 续费提醒；SMTP）与发送记录
  app/platform_llm.py     平台共享模型配置与健康冷却（服务商不限，Key 仅存主库）
  app/ai_quota.py         AI 使用次数（试用每功能至少 1 次；订阅按周期配额；企业端 / 平台端同口径核算）
  app/license.py          订阅直接授权 / 授权码备用（批量生成 / 兑换 / 到期拦截状态 / 临期续费提醒）
  app/platform.py         平台控制台：企业租户管理、代管、总览、系统邮件配置、授权码、AI 分配、续费提醒（分权：超管 / 平台运营）
  app/platform_ext.py     平台管理端扩展：审计与安全事件查询、CSV 导出、企业 360 详情 / 备注 / 强制下线 / 归档注销、平台账号、运营设置、发信测试
  app/loop.py             AI 成单驾驶舱 / 跟进信 / 回复直发 / 报价草稿 / 一键推进、回复意向分析与起草、收件箱与订单（AI 优先，规则兜底）
  app/services.py         外部服务适配（LLM / 数据源 / 邮件 / 官网抓取）
  app/quality.py          线索质量分（纯函数）：5 因子 + 6 类风险扣分 → A/B/C/D 等级与下一步建议
  app/manual_outreach.py  人工触达（非邮箱线索）：渠道判定 + 四渠道话术约束 / 模板兜底 / 提示词（纯函数）
  app/oauth_outlook.py    Outlook OAuth 授权
  data/master.db          主库：企业、账号、会话、平台日志
  data/tenants/tenant_<id>.db   各企业独立业务库
start.bat / stop.bat      一键启停
```

## 多租户与数据模型

- **主库** `backend/data/master.db` 只存企业、账号、会话与平台操作日志。
- **业务库** `backend/data/tenants/tenant_<id>.db` 每家企业一个文件，物理隔离；通过 `AL_DATA_DIR` 可切换数据目录（测试隔离用）。
- **客户主数据**：`leads` 是唯一客户主体，`replies` / `orders` / `sent_emails` / `emails` / `lead_activities` 通过 `lead_id` 归属到它；新增/导入时按 邮箱 → 公司 → 域名 解析归属（`db.resolve_lead_id`），历史数据启动时幂等回填。
- **客户资源与多邮箱**：`customer_resources` 永久保存 Hunter 公司资源与结构化查询结果，`lead_contacts` 保存同一客户的全部邮箱及主次关系，`hunter_searches` 保存每次搜索历史；每个客户只有唯一主邮箱，切换后原主邮箱自动保留为备用。30 分钟 `hunter_search_cache` 仅兼容旧导入入口，不再是永久存储。
- **旧库自动迁移**：启动时补齐新增列、表与索引，不需要手工改库；历史真实主邮箱会自动迁移为联系人资源。

## 核心业务规则

### 1. 邮箱准入：绝不预测邮箱

只接受**官网真实公开页面**或**可靠数据源明确给出且来源可核验**的邮箱：

- 每条线索记录邮箱来源与来源页，可点击核验；来源包括官网公开抓取、Apollo / Hunter.io（企业自配 API Key）、人工核实录入。
- Hunter.io 在「线索库 → Hunter 一键获客」按官网域名检索公开收录联系人，支持单域名或一次最多 20 个域名；查询成功后**自动永久保存公司资源、全部符合来源规则的邮箱、姓名、职位、置信度、验证状态与来源页**。同一客户多个邮箱分主次，主邮箱用于发信，可在客户 360 中切换且不丢历史邮箱；同公司只保留一条主线索，已有官网/人工主邮箱优先保留。无来源页或跨域名邮箱会被过滤，不预测邮箱、不自动发信。接口：`GET /api/hunter/status`、`POST /api/leads/hunter-search`、`POST /api/leads/hunter-run`、`GET /api/leads/{id}/contacts`、`PUT /api/leads/{id}/contacts/{contact_id}/primary`；旧 `POST /api/leads/hunter-import` 仅用于兼容，不重复扣额度、不改变主邮箱。
- **Hunter 使用资格**：平台超管可在「系统设置」配置共享 Hunter Key、开关与体验次数（默认 1 次）；仅自助注册企业可获得平台免费体验，成功查询计 1 次，失败自动退回，并发占额原子校验。企业自行配置并启用 Hunter Key 后不限平台体验次数；平台 Key 只存主库，页面仅显示尾号。
- 不按域名拼接 `sales@`、`info@` 等推测地址；预测类结果一律不采用。
- **非邮箱线索池（只人工触达、不自动发信）**：官网公开页面没有邮箱，但页面上真实出现公开电话 / WhatsApp / LinkedIn 公司页 / 联系表单的公司，不再直接丢弃，而是作为「非邮箱线索」入库，写入 `phone / whatsapp / linkedin / contact_form / channel_source_url` 字段并在线索库标注「待补邮箱 · 非邮箱线索 · 仅人工触达，不自动发信」。系统只采信页面真实出现的 `tel:` 链接或国际格式号码、`wa.me` / `api.whatsapp.com`、`linkedin.com/company`（公司页优先于个人页）、联系表单页，不做任何推断拼接；非邮箱线索**不生成开发信、不自动发信**，补上真实邮箱后才参与自动写信。
- 只填官网手动添加时，系统访问其公开页面查找邮箱；找不到邮箱但有上述公开联系方式也入库为「非邮箱线索」，二者都没有才如实提示、不收录（400）。非邮箱线索可人工补充公开电话 / WhatsApp / LinkedIn / 联系表单，也可随时在线索库「补邮箱」。
- 线索库新增联系方式筛选：全部联系方式 / 有邮箱 / 非邮箱线索（待补邮箱）/ 无联系方式；支持按公开电话、WhatsApp、LinkedIn 检索；CSV 导出新增「公开电话、WhatsApp、LinkedIn、联系表单」四列。
- 无邮箱且无任何公开联系方式的历史线索仍可见并标注「缺邮箱 · 不参与开发」，补上真实邮箱后才参与开发。
- 官网归一化 + 官网/邮箱双重去重，避免重复入库。

### 2. 线索生命周期与客户管理

- 销售阶段 `stage`：`new → contacted → replied → qualified → quoting → won / lost`，只前进不后退，终态锁定；与 AI 相关度 `status` 相互独立，每次流转自动记入跟进时间线。
- **客户自动浮现**：线索一旦收到回复、推进到「有意向及以后」阶段或创建报价单，即自动转为正式客户（仅发开发信不算）；历史数据启动时自动回填。手动转化入口保留为补充。
- **客户经营视图** `GET /api/customers`：正式客户池 + 温度（取最新一条已标记回复的 AI 意向 hot/warm/cold，不沿用历史最高温）+ 往来计数（回复 / 订单 / 已发信 / 成交额）+ 最近触点 + 阶段；支持公司 / 联系人 / 邮箱搜索及负责人、温度、阶段筛选。
- **数据一致性**：备用邮箱回信同样归属主客户；合并保留唯一主邮箱、全部备用邮箱、最高阶段、客户状态、负责人、标签与公司资源；单条 / 批量转客户均把新线索推进到已联系；CSV 导出带齐状态、阶段、来源、标签、陈旧度与搜索条件。
- 客户 360° 档案：聚合档案、邮件往来、回复、报价订单、跟进时间线、已发信与统计摘要，并展示 Hunter 公司资源、全部主次邮箱、置信度、验证状态与来源页；支持切换主邮箱、导出单客户 JSON、合并重复客户、退回线索池（往来保留）。线索列表与 CSV 导出均包含邮箱数量及全部主次邮箱。
- **线索质量分与判断信号卡**（`backend/app/quality.py`，纯函数）：与「相关度 / 匹配分」（产品对口程度）不同，质量分回答「**这条线索值不值得现在投入人力跟进**」。满分 100 = 5 个正向因子（对口度 30 = 匹配分折算，已排除为 0；可触达 25 = 邮箱来源可核验 > 仅官网公开渠道 > 无；可核验 15 = 是否带来源页 URL；联系人 20 = 姓名+职位 > 仅姓名，占位词「待核实」不计；多渠道 10 = 邮箱外还有电话 / WhatsApp / LinkedIn / 表单）− 6 类风险扣分（同行 / 竞品 −30、聚合目录来源 −12、通用邮箱 info@/sales@ 等 −8、邮箱域名与官网不一致 −6、免费邮箱 −4、历史退信 −25，退信从 `replies` 主题 / 发件人识别）。等级：A ≥ 75 优先跟进 / B ≥ 60 可跟进 / C ≥ 40 培育池 / D < 40 不建议主动开发，并为每家客户只给**一个下一步建议**（退信 → 同行 → 目录核实 → 非邮箱人工触达 → 无联系方式 → 各等级跟进动作）。质量分只用于排序与提示，不改变收录规则（不预测邮箱、非邮箱线索不自动发信仍由主流程硬约束）。接口：`GET /api/leads` 每条附带 `quality`（score / grade / label / next / email_kind / factors / risks），支持 `grade=A|B|C|D` 筛选与 `sort=quality|recent` 排序；`GET /api/leads/export` 末尾新增「质量分、质量等级、主要风险、下一步建议」4 列并透传 `grade` / `sort`；`GET /api/leads/{id}/profile` 返回 `quality` 供客户 360 判断信号卡使用。前端线索库新增「质量」列（等级徽章 + 分数 + 行内风险标签 + 悬浮因子明细）、A/B/C/D 摘要 chips（点击即筛）、质量筛选与排序下拉，搜索框可搜质量建议 / 风险词；客户 360° 新增「判断信号卡」（分数、等级、下一步建议、5 因子条、风险扣分明细），小屏因子折 2 列。
- 删除线索时开发信与跟进随之删除，回复 / 订单 / 已发信解除归属保留。
- **人工触达工作台（非邮箱线索）**：没有真实邮箱、只有公开电话 / WhatsApp / LinkedIn / 联系表单的线索不会收到自动开发信，系统在「私域运营 → 人工触达 · 非邮箱线索」把它们按质量分从高到低排成待办（未触达在前、已触达在后；已触达超过 3 天无新进展标 `due` 可再跟一次）。每条线索可按其已有公开渠道生成话术：WhatsApp（短消息 ≈55 词）、LinkedIn（专业私信 / 连接附言）、电话（30 秒四段口播脚本：开场 / 来意 / 一个问题 / 收尾）、联系表单（留言并请转采购）；有可用大模型时结合企业资料与目标市场语言 / 商务习惯生成（计入「AI 生成跟进话术」次数），未配置模型 / 额度用完 / 调用失败时自动降级为本地英文通用模板并如实标注；话术只引用给定资料，不编造价格、MOQ、交期、资质，不出现报价 / 目录 / 折扣 / 催单字样。业务员复制后**人工发送**（系统不自动发消息、不自动提交表单）；发完点「记一笔触达」→ 写入 `lead_activities`（type = `call / whatsapp / linkedin / form`，内容「人工触达 · 渠道：备注」），首次触达自动把阶段从「新线索」推进到「已联系」（只前进不后退；不会因此转为正式客户——成为客户仍需真实回复或商务推进），再次触达只追加记录。接口：`GET /api/outreach/todo`（待办列表 + 摘要 total / untouched / touched / due，每条带 `quality` 与渠道）、`POST /api/outreach/script`（`{lead_id, channel}`，仅非邮箱线索且须为该线索已有渠道）、`POST /api/outreach/log`（`{lead_id, channel, note}`，仅记录不发送）。线索库与客户 360 跟进时间线同步显示（WhatsApp / LinkedIn / 联系表单 标签）。

### 3. 五步流水线

1. **画像** — 根据基础信息与产品库生成 ICP
2. **搜索与邮箱核验** — Apollo / 大模型发现公司，Hunter 补充联系人，官网公开邮箱兜底（每轮数量可配）；官网无邮箱但有公开电话 / WhatsApp / LinkedIn / 联系表单的公司作为「非邮箱线索」入库（不写开发信、不自动发信）；线索库已有真实邮箱的客户直接复用，不重复调用 Hunter；AI 搜索会把线索库已有域名排除在提示词之外，减少重复推荐
3. **规则初筛** — 按数据源行业字段和排除关键词过滤；不宣称逐站访问或语义审阅
4. **来源匹配分筛选** — 按 Apollo 行业匹配分或大模型匹配分划分强相关 / 潜在 / 已排除（阈值可配，分数不等于确认采购需求）
5. **写信** — 一户一信生成开发信，需人工审核后发送

运行控制：同一租户同时只允许一条获客任务，异常中断超过 2 小时的旧任务自动标记失败；任务结果与错误持久化到 `campaigns.result/error`。所有已启用来源均失败时返回明确错误，前端不再用演示数据或假进度伪装成功。已转为正式客户的域名不再进入冷开发队列，也不会被流水线改写来源 / 状态；AI 搜索返回的公开证据页写入线索 `source_url` 便于追溯。运行前前端会读取 `/api/pipeline/config` 的来源可用状态，全部来源不可用时直接提示而不发出无效请求。

配置项：`market`、`limit`、`exclude_keywords`、`strong_score`、`potential_score`、`max_emails`、`one_per_lead`、`use_llm`、`min_words`、`max_words`，存于 `pipeline_config` 表，保存即生效，可一键恢复默认。
固定规则：只给有真实邮箱的客户写开发信；主推产品取自企业产品库；首封不谈报价。

**分国家 / 语言 / 商务习俗策略（`backend/app/localization.py`）**：覆盖 40+ 国家/地区、17 种语言（英/中/德/法/西/葡/意/荷/波/日/韩/阿/俄/土/越/泰/印尼）。`pipeline_config.outreach_language`：`auto`（默认，开发信按目标市场首选商务语言：德国/奥地利/瑞士德语、法国法语、日本日语、韩国韩语、巴西/葡萄牙葡语、沙特等阿语、多数英语商务区英语）或 `english`（统一英文，仍按国家调整称呼与礼仪）。开发信提示词注入当地称呼/正式度/直接度/沟通禁忌；主题行按语言本地化（产品名保留英文）；多语言质检支持当地称呼、问号与本地化报价禁用词（如 Rabatt / 打折 / 割引 / خصم）。客户回复草稿、跟进信、CRM 跟进话术跟随客户来信语言（`detect_language` 识别），无来信时按市场语言或上一封已发邮件语言；意向判断提示加入文化差异（日韩委婉不等于高意向、德语区直接、中东/拉美关系导向）。无大模型时本地写手仍输出英文，但按市场调整称呼（Dear / Hi）与结束语（Kind regards / Best regards）。

**减少手动输入（保留手动兜底）**：平台开通企业时企业代码由企业名自动生成（可手动改，服务端仍做唯一性校验）；添加线索可从已有线索一键带入全部字段，填官网域名自动推断公司名与国家；Hunter 搜索域名从已有线索官网联想；开发信从客户下拉选择（留空自动选第一家），不再要求手打公司名；客户回复可一键带入手动粘贴表单，转报价单时按邮箱匹配线索带入真实公司/国家；企业邮箱配置按服务商预设自动填 SMTP 与端口。

### 4. 账号：平台开通 + 企业自助注册

- **平台开通**：控制台创建租户（独立业务库），管理员初始密码首次登录强制修改；填写的联系邮箱会同时绑定为管理员邮箱。
- **自助注册**：`POST /api/auth/register`（企业名称 + 工作邮箱 + 密码），自动生成唯一企业代码、创建 `pending` 租户与管理员账号并发送验证邮件；**邮箱全局唯一**（不区分大小写）。
- **先验证再登录**：未完成邮箱验证（`email_verified=0` / 租户 `pending`）禁止登录；验证链接 24 小时有效、一次性。登录支持「用户名或注册邮箱」，不填企业代码时按唯一账号匹配。
- **找回密码**：`POST /api/auth/forgot-password` 发送 60 分钟有效、一次性的重置链接；重置后旧密码与全部旧会话失效。平台控制台可向企业管理员邮箱发送「改密链接」，也可重置为初始密码。
- **系统邮件**：`mailer.py` 统一发信，配置存 `master.platform_settings`（`platform_smtp`），环境变量 `PLATFORM_SMTP_*`（或复用 `SMTP_*`）兜底。
  - 已配置：真实 SMTP 发送；发送失败不向页面泄露链接。
  - 未配置且**本机访问**（开发模式）：验证 / 改密链接直接随接口返回，便于本地联调。
  - 未配置且**非本机访问**：注册 / 找回 / 重发返回 503 提示联系平台管理员，绝不返回链接（避免公网账号接管）。

### 5. 自动获客来源、AI 通道与使用次数

- **自动获客三来源**：获客流水线第 2 步支持同时启用 Apollo、大模型 AI 搜索与 Hunter 邮箱补充，配置项为 `discovery_sources=['apollo','ai']` 与 `hunter_enrich`。
  - Apollo：企业配置自有 Key 后调用官方 `mixed_people/search`，解析 `accounts` 与 `people[].organization`，按 ICP 行业 / 地区发现公司；中文地区描述会映射为 Apollo 可识别的英文地区名，常见中文行业词会映射为英文检索词；行业字段缺失时保持为空，不再把查询词回填成企业真实行业。
  - AI 搜索：使用企业当前可用的大模型返回严格 JSON 候选（公司、官网、公开证据页、匹配分）；拒绝非法域名、内网地址、无证据页候选及线索库已有域名，**大模型不生成邮箱**；候选官网仅用于公开页面邮箱核验，不宣称逐站核对首页标题与主营品类。
  - Hunter：对去重后的候选域名自动补充联系人邮箱，并永久保存公司资源、全部主次邮箱与搜索历史；查询失败不阻断其它来源，失败原因写入步骤输出；已有真实邮箱的线索直接复用不重复调用；同域名 30 天内已查过且仍无可用邮箱的，跳过重复调用，不浪费平台体验次数或企业 Key 额度。
  - 所有候选统一按官网域名去重；邮箱只接受 Hunter / Apollo 真实来源或官网公开页面抓取。未找到邮箱的候选不进入开发信流程、不自动发信：若官网公开页面有电话 / WhatsApp / LinkedIn / 联系表单则作为「非邮箱线索」入库供人工触达（步骤 2 输出非邮箱线索数量与提示，写信步骤跳过这类线索）；什么可核验联系方式都没有的候选跳过并提示。
  - **重复运行省额度**：ICP 画像按企业资料指纹缓存（资料没变不重复调大模型、不重复扣 AI 次数）；Apollo 按查询条件缓存分页结果并逐轮翻页（7 天内复用缓存，翻到末页自动回第 1 页，避免每次重复拉第 1 页）；AI 搜索排除线索库与已尝试域名，未返回新候选时不扣 AI 次数；已发现但未收录（无任何可核验联系方式 `no_contact` / 被规则排除 / 同邮箱重复）的域名记入 `discovery_seen`，30 天内不再重复推荐、抓官网或调 Hunter；候选邮箱若已属于线索库另一家客户（不同官网），在调 Hunter 前按同邮箱去重跳过。
- 大模型用于 8 项功能：基础信息生成、ICP 画像、AI 自动搜索发现客户、首封开发信、图文开发信编排、回复意向判断、回复起草、跟进话术；ICP 与 AI 搜索分别计次，避免试用保底（按功能数）在连续调用时被预留规则误拦。
- **WorkBuddy 云 AI 已停用**：不再加载浏览器端 SDK、不再提供云 AI 选项，也不会在平台系统 Key 失败后自动切换云 AI；旧 `cloud` 配置保存时返回 400。
- 可用通道：企业默认使用系统管理端配置的 API Key，**服务商不限 DeepSeek**，支持 DeepSeek / OpenAI / 通义千问 / 豆包 / Kimi / 智谱 GLM / 自定义 OpenAI 兼容接口（全部走同一套 OpenAI 兼容客户端）。**正式订阅企业管理员**可选择「自动 / 仅平台系统 Key」消耗订阅额度，或配置企业自有 Key（优先且不限平台额度）；试用账户只能使用系统 Key，历史自有配置暂不生效。调用失败或额度用完时降级本地规则，页面明确标注。
- **AI 使用次数**（`ai_quota.py`，`tenants.ai_trial_limit` > 0 时生效，新注册 / 新开通企业默认 10 次，0 或企业自有 Key 表示不限）：
  - **试用账户**：从未正式开通；有效额度至少为 AI 功能总数（当前 8 项），每项至少可体验 1 次。调用前为尚未体验功能预留次数，用完后可联系平台管理端增额或直接授权开通。
  - **订阅账户**：曾正式开通即按直接授权 / 管理端分配的周期额度严格执行，不另加试用保底；已到期账户也不回退试用规则（同时受订阅到期拦截）。
  - 每次成功调用记 1 次（`usage_log` `kind=ai_call`，`detail=feat:<key>`）；按 `ai_period_start` 统计周期用量。
  - 平台系统 Key（任意服务商）计入企业次数；企业自有 Key 不限次数。Hunter 的平台免费体验是独立额度，不与 AI 次数混用。

### 6. 订阅、直接授权与续费提醒

- **直接授权（主流程）** `POST /api/platform/tenants/{id}/subscription-grant`（仅超管）：平台控制台「订阅与授权」选择企业，设置套餐 / 有效天数 / AI 使用次数（0=不限）/ 成员账号上限 / 备注 / 起算方式，保存后立即写入 `plan / subscription_started_at / subscription_expires_at / ai_trial_limit / ai_period_start`，并清空提醒标记；企业端无需输入任何授权码，刷新或下次登录即生效。`start_mode=extend` 未到期从原到期日顺延、已到期从当天起算；`start_mode=reset` 从当天重新起算。每次授权写入 `subscription_grants` 审计表与 `platform_activities` 的 `subscription_granted` 事件。
- **按钮防误触**：直接授权按钮在未选择企业时禁用；平台共享模型未配置 Key 时默认「停用」，保存配置不再报 400；测试邮件未填写收件人且平台账号未绑定邮箱时给出行内提示，不再发送无效请求。
- **授权码（备用）** `AL-XXXX-XXXX-XXXX`（`license.py`）：仅在需要线下发给企业时使用，平台控制台按套餐 / 有效天数 / AI 使用次数 / 成员账号上限 / 备注批量生成（1–50 个），未使用可作废，已兑换不可作废。企业管理员在「AI 设置 → 订阅与授权」的折叠备用入口兑换（大小写、空格容错，限流 `redeem_ip` 20/10 分钟、`redeem_tenant` 10/10 分钟）。
- 订阅状态 `subscription_from_fields`：无到期日 = `trial`（体验版，不拦截）；`active`；剩余 ≤ 7 天（`AL_REMIND_DAYS`）= `expiring`；过期 = `expired`。
- **到期拦截**：`auth_guard` 对 `expired` 企业仅放行 `/api/auth/*`、`/api/license/status`、`/api/license/redeem`，其余返回 403 `code=SUBSCRIPTION_EXPIRED`；登录仍可用，前端弹出到期拦截层，主按钮为「刷新授权状态」（每 10 秒自动检查一次），平台直接授权后点刷新或自动轮询即可恢复；备用授权码入口折叠保留。
- **AI 次数分配 / 增额**：平台控制台可「设置 AI 总额」（0=不限，可选重置已用计数），也可「增加 AI 次数」在当前有效额度上累加且不清零已用次数（`POST /api/platform/tenants/{id}/ai-quota`，`mode=set/add`）。试用增额基于保底后的有效额度，订阅增额基于本周期配额。
- **临期 / 到期提醒**：`license.send_reminder` 给企业管理员邮箱发送续费提醒；系统每天最多自动一次（`last_reminder_at`），平台可手动立即重发；后台守护线程每 30 分钟检查一次（`start_reminder_thread`，`AL_DISABLE_REMINDER_THREAD=1` 可关，测试环境关闭）。平台概览提供正式订阅 / 体验版 / 临期 / 到期统计与临期企业列表。
- **系统邮件发送记录**：注册验证、找回密码、平台改密链接、续费提醒均写入 `master.mail_log`（收件邮箱、用途、状态 `sent/skipped/failed`、触发方、说明），平台控制台「系统邮件发送记录」可逐条核对；该接口仅平台超管可读。

### 7. AI 成单推进（成交驾驶舱）

- **边界**：AI 不签合同、不收款；默认不自动发信；「AI 成单」= AI 推进商机到客户确认报价（判断意向 → 起草回复 → 直接发送 → 报价草稿 → 到期跟进），人只把关发信审核、真实单价与成交确认。
- **AI 自动接待 + 人工接管**（默认关闭）：`GET/PUT /api/deal/autopilot` 开关；开启后收件箱同步 / 一键推进 / 后台巡检（`start_autopilot_thread`，每 3 分钟，`AL_DISABLE_AUTOPILOT_THREAD=1` 可关）会把新客户回复自动判断意向：安全回复（确认收到 / 询问规格，且草稿不含客户原文没有的具体金额、数量、折扣、交期数字）自动发出并记入已发信、受每日发信配额约束；涉及议价 / 付款条款 / 合同 / 投诉质量法律 / 明确要求人工 / 未归属线索 / 已成交或流失 / AI 未配置或额度用完 / AI 回复后客户再次来信，一律标 `needs_human` 并在驾驶舱置顶提示，绝不自动发送；系统自动回复与退信会被忽略。人工接管：`POST /api/replies/{id}/takeover`、`POST /api/replies/{id}/release-ai`、`POST /api/leads/{id}/ai-mode`（`{"mode":"human"|"ai"}`）；人工在界面发出任何回复也会自动把该客户切为人工接管，驾驶舱不再为其自动发信。
- **成交驾驶舱** `GET /api/deal/board`：从 `leads / emails / sent_emails / replies / orders` 实时计算每个商机「当前最佳下一步」（每客户只给一个动作，按优先级排序）：新回复待判断意向 → 高/中意向待起草回复 → 回复草稿待发送 → 报价单待发送 → 高意向已回复待报价 → 报价发出 ≥2 天待跟进 → 首封发出 ≥3 天未回待跟进（最多跟进 3 封）→ 邮件待审核 → 尚未发开发信 → 低意向归档；同时返回 KPI（触达 / 回复率 / 高意向待跟进 / 报价中 / 成交金额 / 报价成交率）与 5 段漏斗。
- **一键推进** `POST /api/deal/auto-run`：同步收件箱（未配置时不报错，仅记录提示）→ 判断未分析回复意向 → 为高/中意向回复起草回复 → 为到期未回/报价未确认客户生成跟进信草稿（来源与上限同上）；**只生成草稿与判断，不自动发送、不自动建报价单**。
- **跟进信** `POST /api/leads/{id}/followup`：AI（额度不足 / 不可用时用本地模板）生成跟进信，写入 `emails`（版本标签 `跟进信 · 第 N 封`），进入「开发信」待审核发送；同一客户有未发送邮件时返回 409，超过 3 次提示换渠道 / 标流失；报价跟进必定引用真实 PI 编号与金额。
- **回复直发** `POST /api/replies/{id}/send-reply`：把 AI 回复草稿（或人工正文）通过已配置邮箱直接回复客户，归档 `sent_emails`、回复标记已处理、客户阶段推进到「已确认意向」；受每日发信上限约束。
- **AI 报价草稿** `POST /api/leads/{id}/quote-draft`：按客户回复原文优先匹配产品库产品、提取数量（如 `2,000 pcs`），单价 / 币种 / MOQ / 交期只取产品库真实值（`PUT /api/products/{id}` 维护）；未填单价时**留空并在 `missing` 返回 `unit_price`，绝不编造**；已有进行中报价单直接复用。
- **产品价格参数**：`products` 新增 `price / currency / moq / lead_time`（旧库启动自动补列），产品库「价格」按钮维护；产品库未填单价时页面明确提示。

### 8. 平台管理端与安全加固

- **平台角色分权**：`superadmin`（超级管理员，全部权限）与 `operator`（平台运营 / 客服）。运营账号可查看全部信息、发送改密链接、续费提醒、强制下线、代管、添加跟进备注、导出报表；**不能**修改系统设置、企业直接授权 / 配额 / 授权码、平台发信 / 共享模型配置、平台账号，也不能注销企业（服务端 `_require_owner` 强制校验，越权返回 403）。
- **运营总览与健康检查**：`GET /api/platform/overview` 新增待验证 / 自助注册 / 近 7 天新增 / 近 30 天新增 / 近 7 天活跃企业、套餐分布、平台账号数、24h 安全事件与登录失败数、系统发信邮箱 / 平台共享模型 / 续费提醒任务 / 运行环境健康状态、今日 AI 调用与产品数。
- **企业 360 详情** `GET /api/platform/tenants/{id}`：基本信息、账号成员、在线会话数、跟进备注、授权码兑换记录、平台 + 企业操作记录、邮件记录，以及脱敏后的配置状态（发信 / 大模型 / Outlook / 邮箱来源 / 企业资料）。配套 `POST .../notes`（跟进备注，1–1000 字）、`POST .../force-logout`（强制下线全部会话）。
- **归档注销企业** `DELETE /api/platform/tenants/{id}`（仅超管，body `confirm_code` 须等于企业代码）：先用 SQLite 备份 API 完整备份到 `data/backups/tenant_<id>_<时间戳>/`（`meta.json` + `tenant.db`），再删除企业、账号、会话、备用码、备注与租户库文件，并写入审计与警告级安全事件。
- **审计与安全事件**：`GET /api/platform/audit-logs`（类型 / 关键字 / 企业筛选，返回条数与类型列表）、`GET /api/platform/security-events`（事件类型 / 级别 / 关键字筛选）。安全事件表 `security_events` 记录登录成败、账号 / IP 锁定、两步验证、设备下线、来源拦截、限流、代管、强制下线、平台账号与系统设置变更、注销企业等。
- **CSV 导出** `GET /api/platform/export?type=tenants|usage|grants|license_codes|mail_logs|audit|security`：UTF-8 BOM、`attachment`、单元格经 `csv_safe` 防公式注入（`= + - @` 开头加单引号）。`grants` 为直接授权记录。
- **平台账号管理** `/api/platform/admins`（仅超管）：新增（一次性随机初始密码、首次登录强制改密）、修改角色 / 资料 / 停用 / 重置密码（同时清空两步验证与备用码并下线全部会话）、删除；禁止停用 / 删除自己，始终保留至少 1 个启用的超级管理员。
- **系统运营设置** `GET/PUT /api/platform/settings`（写操作仅超管）：站点名称、客服邮箱、登录页公告、企业自助注册开关、新企业默认套餐 / AI 次数 / 账号上限 / 日发信上限，以及平台共享 Hunter 开关 / Key / 自助注册企业免费体验次数；Hunter Key 仅返回脱敏尾号。公开接口 `GET /api/site/config` 供登录页读取站点名、公告、注册开关与默认体验次数。关闭注册后 `POST /api/auth/register` 返回 403。
- **登录两步验证（2FA）**（仅平台账号）：`GET /api/auth/2fa/status`、`POST /api/auth/2fa/setup`（校验当前密码，返回 TOTP 密钥与 otpauth 链接）、`POST /api/auth/2fa/enable`（校验动态码，返回 8 个一次性备用码，仅存哈希）、`POST /api/auth/2fa/disable`（当前密码 + 动态码或未使用备用码）。登录 `POST /api/auth/login` 支持 `totp` 字段（6 位动态码或备用码）；开启后缺失 / 错误返回 400 并提示「两步验证」，连续 5 次失败锁定 300 秒；动态码按 `totp_last_step` 防重放。
- **登录设备管理**：`GET /api/auth/sessions` 列出本账号全部有效会话（当前设备标记、登录 / 过期 / 最近活跃时间、UA、是否代管）；`POST /api/auth/sessions/revoke` 下线指定会话（`sid`）或其它全部设备（`others=true`），不能下线当前设备。每账号最多保留最近 20 个会话（`AL_MAX_SESSIONS_PER_USER`）。
- **访问安全**：
  - 全局限流：所有 `/api/*` 按来源 IP 计数（`AL_RATE_LIMIT_PER_MIN`，默认 600 次 / 分钟，本机地址不限），超限 429 `code=RATE_LIMITED` 并记安全事件。
  - 登录 IP 防爆破：同一 IP 10 分钟内累计失败 `AL_LOGIN_IP_MAX_FAILS`（默认 30）次后临时限制 `AL_LOGIN_IP_LOCK_SECONDS`（默认 600）秒，期间即使密码正确也返回 429。
  - 来源校验（防 CSRF）：非 GET / HEAD / OPTIONS 的 `/api/*` 请求，若 `Sec-Fetch-Site: cross-site` 或 `Origin` 不在白名单（`AL_ALLOWED_ORIGINS` / 同源 / `AL_PUBLIC_BASE_URL`）则 403 `code=BAD_ORIGIN` 并记安全事件。
  - 安全响应头：`X-Content-Type-Options: nosniff`、`X-Frame-Options: SAMEORIGIN`、`Referrer-Policy`、`Permissions-Policy`、`X-Permitted-Cross-Domain-Policies: none`，HTTPS 请求附加 `Strict-Transport-Security`。
  - 审计 / 安全事件详情中的疑似 Key（`sk-...` 等）自动脱敏；页面与接口不回显密码哈希与任何密钥。

## 配置

默认全本地规则模式。推荐在项目根目录 `.env` 中配置（模板去掉行首 `#` 填入即可，改完重启生效）；系统环境变量优先于 `.env`：

| 服务 | 变量 | 说明 |
|------|------|------|
| LLM | `LLM_PROVIDER=openai`, `OPENAI_API_KEY`, `OPENAI_MODEL` | 接入 OpenAI 兼容接口 |
| 数据源 | `APOLLO_PROVIDER=apollo`, `APOLLO_API_KEY` | 接入 Apollo.io 搜索 |
| 邮件 | `EMAIL_PROVIDER=smtp`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS` | 企业发信（开发信 / 回复） |
| 系统邮件 | `PLATFORM_SMTP_HOST`, `PLATFORM_SMTP_PORT`, `PLATFORM_SMTP_USER`, `PLATFORM_SMTP_PASS`, `PLATFORM_SMTP_FROM` | 注册验证 / 找回密码 / 后台改密链接 / 续费提醒；也可在平台控制台配置（优先） |
| 平台共享模型（任意服务商） | `PLATFORM_LLM_PROVIDER`, `PLATFORM_LLM_API_KEY`, `PLATFORM_LLM_BASE_URL`, `PLATFORM_LLM_MODEL`（兼容旧 `PLATFORM_DEEPSEEK_*`） | 注册企业默认自动通道使用；推荐在平台控制台选择服务商并配置（优先） |
| 平台模型冷却 | `PLATFORM_LLM_FAIL_COOLDOWN` | 平台系统 Key 调用失败后的冷却秒数（默认 300，期间回退本地规则）；更换服务商或 Key 立即解除冷却 |
| 订阅续费提醒 | `AL_REMIND_DAYS`、`AL_DISABLE_REMINDER_THREAD` | 提前提醒天数（默认 7）；设 `1` 可关闭后台定时提醒线程（测试用） |
| 上线 | `AL_PUBLIC_BASE_URL`、`AL_ALLOWED_ORIGINS` | 生成邮件链接的对外地址；允许跨域的来源（逗号分隔，默认仅线上域名） |
| 访问安全 | `AL_RATE_LIMIT_PER_MIN`、`AL_LOGIN_IP_MAX_FAILS`、`AL_LOGIN_IP_LOCK_SECONDS`、`AL_MAX_SESSIONS_PER_USER` | 每 IP 每分钟接口上限（默认 600，本机不限）；同 IP 登录失败上限（默认 30 次 / 10 分钟）与临时限制秒数（默认 600）；每账号最多保留会话数（默认 20） |
| 账号初始值 | `AL_DEFAULT_PASSWORD`、`AL_SUPER_PASSWORD` | 仅首次初始化/重置使用，部署后应强制改密并妥善保管 |

- `.env` 与 `backend/data/*.db` 含密钥与业务数据，**不要提交到版本库、不要外传**（`.gitignore` 已排除）。
- 页面保存的 AI Key / 发信授权码只存服务端，页面仅显示尾号。
- `/api/health` 未登录仅返回服务存活状态；企业用户登录后可查看本企业各 provider 状态（不返回任何密钥）。

## 主要 API

- 认证：`POST /api/auth/login`（平台账号可带 `totp`）、`POST /api/auth/register`、`POST /api/auth/verify-email`、`POST /api/auth/resend-verification`、`POST /api/auth/forgot-password`、`POST /api/auth/reset-password`、`POST /api/auth/change-password`、`POST /api/auth/logout`、`GET /api/site/config`
- 账号安全：`GET /api/auth/sessions`、`POST /api/auth/sessions/revoke`、`GET /api/auth/2fa/status`、`POST /api/auth/2fa/setup`、`POST /api/auth/2fa/enable`、`POST /api/auth/2fa/disable`
- 基础资料：`GET/PUT /api/profile`、`POST /api/profile/ai-generate`、`GET /api/profile/completeness`、`GET/POST /api/products`、`PUT /api/products/{id}`（单价 / MOQ / 交期）
- 流水线：`POST /api/pipeline/run`、`GET/PUT /api/pipeline/config`、`POST /api/pipeline/config/reset`
- 线索：`GET/POST /api/leads`（支持 `grade=A|B|C|D`、`sort=quality|recent`，每条返回 `quality` 质量分）、`PUT/DELETE /api/leads/{id}`、`POST /api/leads/find-email`、`POST /api/leads/bulk`、`POST /api/leads/merge`、`GET /api/leads/export`（末尾含质量分 / 质量等级 / 主要风险 / 下一步建议）、`GET /api/leads/{id}/contacts`、`PUT /api/leads/{id}/contacts/{contact_id}/primary`
- Hunter 获客：`GET /api/hunter/status`、`POST /api/leads/hunter-search`、`POST /api/leads/hunter-run`、`POST /api/leads/hunter-import`（旧入口兼容）
- 客户：`GET /api/leads/{id}/profile`（含 `quality` 判断信号卡数据）、`POST /api/leads/{id}/convert`、`GET /api/customers`、`GET /api/leads/{id}/export`、`GET/POST /api/leads/{id}/activities`
- 开发信与回复：`GET /api/emails`、`PUT /api/emails/{id}/approve`、`POST /api/emails/{id}/send`；`GET/PUT /api/pipeline/config` 支持 `outreach_language=auto|english`
- 转化：订单 `/api/orders`、私域 `GET /api/crm/leads` / `GET /api/crm/script`、数据看板 `GET /api/analytics`
- AI 成单：`GET /api/deal/board`、`POST /api/deal/auto-run`、`POST /api/leads/{id}/followup`、`POST /api/leads/{id}/quote-draft`、`POST /api/replies/{id}/send-reply`
- AI 自动接待 + 人工接管：`GET/PUT /api/deal/autopilot`、`POST /api/replies/{id}/takeover`、`POST /api/replies/{id}/release-ai`、`POST /api/leads/{id}/ai-mode`
- 人工触达（非邮箱线索）：`GET /api/outreach/todo`、`POST /api/outreach/script`、`POST /api/outreach/log`
- AI：`POST /api/ai/chat`（`feature` 标识功能；返回 `provider / fallback_used`）、`GET /api/ai/quota`
- 订阅：`GET /api/license/status`、`POST /api/license/redeem`（企业管理员，备用授权码）
- 设置：`/api/smtp/config`、`/api/email-sources`、`/api/llm-config`（`PUT` 默认 `auto` 自动通道）、`/api/llm-config/test`、`/api/health`
- 平台：`/api/platform/overview`、`/api/platform/tenants`、`POST /api/platform/tenants/{id}/subscription-grant`（直接授权）、`GET /api/platform/subscription-grants`（授权记录）、`GET /api/platform/tenants/{id}`、`POST /api/platform/tenants/{id}/notes`、`POST /api/platform/tenants/{id}/force-logout`、`DELETE /api/platform/tenants/{id}`、`/api/platform/tenants/{id}/send-reset-link`、`/api/platform/tenants/{id}/ai-quota`、`/api/platform/tenants/{id}/send-renewal-reminder`、`/api/platform/subscriptions/remind-expiring`、`/api/platform/license-codes`、`/api/platform/license-codes/{id}/revoke`、`/api/platform/mail-logs`、`/api/platform/mail-config`、`POST /api/platform/mail-config/test`、`/api/platform/usage`、`/api/platform/llm-config`、`/api/platform/llm-config/test`、`/api/platform/audit-logs`、`/api/platform/security-events`、`/api/platform/export`、`/api/platform/settings`、`/api/platform/admins`、`/api/platform/admins/{id}`

## 验证

```bash
python -m compileall backend/app          # 后端语法
python backend/verify_frontend.py         # 前端静态校验（括号 / DOM id / 函数引用）
```

仓库内提供 `backend/verify_frontend.py` 做前端静态校验（括号 / DOM id / 函数引用）与 `python -m compileall backend/app` 做后端语法校验。建议开发时以独立 `AL_DATA_DIR` 与端口隔离运行测试，避免污染业务数据；涉及真实大模型调用的测试请通过环境变量传入测试 Key，不要写入脚本、日志或版本库。

## 安全注意

- 不在公开文档、脚本输出、截图中展示真实账号、企业代码、初始密码或密钥。
- 所有业务接口均需登录，角色权限由服务端强制校验；停用企业后其全部会话立即失效。
- 密码只存哈希；密钥仅存服务端。邮箱验证 / 改密令牌只存 SHA-256 摘要，一次性且带有效期。
- 开发模式（验证 / 改密链接随响应返回）仅限服务器本机访问；公网部署必须先在平台控制台配置系统邮件发信邮箱，否则相关公开入口直接拒绝。
- 注册按 IP 限流（10 次 / 10 分钟）；找回密码与重发验证按邮箱（3 次 / 10 分钟）与 IP（20 次 / 10 分钟）限流；`X-Forwarded-For` 只取最右一段，防止伪造绕过。
- 跨域仅放行 `AL_ALLOWED_ORIGINS`（默认线上域名），已关闭 `/docs` 与 `/openapi.json`。
- 所有 `/api/*` 按 IP 限流（`AL_RATE_LIMIT_PER_MIN`，默认 600/分钟，本机不限），写操作校验来源（防 CSRF），失败响应附带安全事件记录（不泄露内部堆栈）。
- 平台账号（含运营账号）建议全部开启两步验证；平台账号密码重置会同时清空两步验证与备用码并强制下线全部会话。
- 生产环境务必使用 HTTPS（HSTS 仅对 HTTPS 请求下发），并定期备份主库、租户库与 `.env`。

## 上线部署提示

1. 部署前备份线上主库、租户库与 `.env`。
2. 注意部署工具是否会把本地 `backend/data/*.db` 打包上传；若会，先确认线上数据保留策略，避免覆盖线上业务数据与账号。
3. 上线后依次冒烟：`/api/health` 返回 200 → `/` 与 `/guide` 返回 200 → 注册并收到验证邮件 → 登录 → 平台控制台发信配置正确。
4. 回滚：停止服务 → 还原代码与备份的 `master.db`、`tenants/*.db`、`.env` → 重启并再次冒烟。

## 文档导航

- [发布版本说明](docs/发布版本说明.md) — 当前版本 v1.1.0 的发布内容、能力清单、校验结果与已知边界
- [代码结构与业务约束](docs/代码结构与业务约束.md) — 文件职责、主库与租户库表清单、五步流水线、写死的业务约束
- [部署安装说明手册](docs/部署安装说明手册.md) — 环境要求、安装、配置、启动、初始化管理员、备份与恢复、安全清单
- [使用手册](docs/使用手册.md) — 面向使用者的分模块操作说明（应用内 `/guide` 同源）

## 许可证

本项目采用 [Apache License 2.0](LICENSE) 授权，详见根目录 `LICENSE` 文件。
