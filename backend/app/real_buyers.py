"""真实海外买家线索（公开网络搜索 + 官网标题人工核验，来源标记「AI搜索」）。

核验方式：curl 抓取各站首页确认域名在线并核对 <title> 与业务匹配；
个别站点 Cloudflare 拦截（403）但为真实公司，仍予收录。
2026-12-15 补充：以下带 email 的条目均为抓取官网公开页面（首页/联系页）实际出现的地址，
并记录来源页面 URL（email_source_url）供核验；没有公开邮箱的条目不写邮箱、不按域名猜测，
由运行时的 find_public_email 再次检查官网公开页面，找不到则不收录。
"""

REAL_BUYERS = [
    # ---- UK ----
    {"company": "Direct Stoves", "website": "directstoves.com", "flag": "🇬🇧", "country": "英国",
     "industry": "壁炉/柴火炉零售", "match": "Wood Fire Starters · Firewood & Charcoal", "score": 94, "status": "strong", "email": "sales@directstoves.com", "email_source": "官网公开抓取", "email_source_url": "https://www.directstoves.com/"},
    {"company": "BBQ World", "website": "bbqworld.co.uk", "flag": "🇬🇧", "country": "英国",
     "industry": "BBQ 零售商", "match": "Firelighters · Magic Fire Powder", "score": 88, "status": "strong"},
    {"company": "Stoves Are Us", "website": "stovesareus.co.uk", "flag": "🇬🇧", "country": "英国",
     "industry": "壁炉/柴火炉零售", "match": "Wood Fire Starters · Firewood & Charcoal", "score": 86, "status": "strong"},
    {"company": "HeatandPlumb", "website": "heatandplumb.com", "flag": "🇬🇧", "country": "英国",
     "industry": "供暖/壁炉电商", "match": "Fire Starters · Firewood", "score": 78, "status": "potential", "email": "support@heatandplumb.com", "email_source": "官网公开抓取", "email_source_url": "https://www.heatandplumb.com/"},
    {"company": "Dobbies Garden Centres", "website": "dobbies.com", "flag": "🇬🇧", "country": "英国",
     "industry": "花园中心连锁", "match": "Pine Cones · Wax Torches · Firewood", "score": 84, "status": "strong"},
    {"company": "Crocus", "website": "crocus.co.uk", "flag": "🇬🇧", "country": "英国",
     "industry": "园艺电商", "match": "Wax Torches · Fire Pit Décor", "score": 80, "status": "strong"},
    # ---- Germany ----
    {"company": "Grillfürst", "website": "grillfuerst.de", "flag": "🇩🇪", "country": "德国",
     "industry": "烧烤设备零售", "match": "Firelighters · Magic Fire Powder", "score": 91, "status": "strong", "email": "shop@grillfuerst.de", "email_source": "官网公开抓取", "email_source_url": "https://www.grillfuerst.de/"},
    {"company": "SANTOS Grills", "website": "santosgrills.de", "flag": "🇩🇪", "country": "德国",
     "industry": "烧烤设备与配件", "match": "Firelighters · Fire Starters", "score": 90, "status": "strong"},
    {"company": "BURNHARD", "website": "burnhard.de", "flag": "🇩🇪", "country": "德国",
     "industry": "BBQ/户外设备", "match": "Firelighters · Fire Starters", "score": 88, "status": "strong"},
    {"company": "GrillStar", "website": "grillstar.de", "flag": "🇩🇪", "country": "德国",
     "industry": "BBQ 用品零售", "match": "Firelighters · Magic Fire Powder", "score": 86, "status": "strong"},
    # ---- Canada ----
    {"company": "Maple Firewood", "website": "maplefirewood.com", "flag": "🇨🇦", "country": "加拿大",
     "industry": "木柴/引火物零售", "match": "Firewood & Charcoal · Fire Starters", "score": 90, "status": "strong", "email": "info@maplefirewood.com", "email_source": "官网公开抓取", "email_source_url": "https://maplefirewood.com"},
    # ---- USA ----
    {"company": "Woodland Direct", "website": "woodlanddirect.com", "flag": "🇺🇸", "country": "美国",
     "industry": "火盆/壁炉配件", "match": "Fire Pit Décor & Props · Fire Starters", "score": 92, "status": "strong"},
    {"company": "Fireplaces Direct", "website": "fireplacesdirect.com", "flag": "🇺🇸", "country": "美国",
     "industry": "壁炉/火盆零售", "match": "Fire Starters · Color Pine Cones", "score": 89, "status": "strong", "email": "support@fireplacesdirect.com", "email_source": "官网公开抓取", "email_source_url": "https://fireplacesdirect.com"},
    {"company": "Woodstove", "website": "woodstove.com", "flag": "🇺🇸", "country": "美国",
     "industry": "柴火炉", "match": "Wood Fire Starters · Firewood", "score": 82, "status": "strong", "email": "info@woodstove.com", "email_source": "官网公开抓取", "email_source_url": "https://www.woodstove.com/contact-us"},
    # ---- Australia ----
    {"company": "BCF", "website": "bcf.com.au", "flag": "🇦🇺", "country": "澳大利亚",
     "industry": "户外露营零售", "match": "Fire Starters · Wax Torches", "score": 86, "status": "strong"},
    # ---- Netherlands ----
    {"company": "Kachels.nl", "website": "kachels.nl", "flag": "🇳🇱", "country": "荷兰",
     "industry": "壁炉/炉具零售", "match": "Firewood & Charcoal · Fire Starters", "score": 83, "status": "strong"},
]
