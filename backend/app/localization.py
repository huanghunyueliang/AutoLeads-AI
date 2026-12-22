# -*- coding: utf-8 -*-
"""分国家 / 语言 / 商务习俗适配（开发信、跟进信、回复草稿、跟进话术共用）。

规则：
- 不编造任何事实、资质或数字；本地化只影响语言、称呼、语气、结构、礼仪与沟通禁忌。
- 回复类（客户回复草稿 / 跟进信 / 跟进话术）：客户用什么语言写信，就用什么语言回复；客户用英语则用英语。
- 首封开发信：按目标市场首选商务语言（`outreach_language=auto`），也可在流水线配置强制统一英文（`english`）。
- 国家字段支持中文名、英文名、ISO 两位代码与常见写法；认不出时按通用英语商务策略处理。
"""
import json
import re

LANG_NAMES = {
    "en": ("英语", "English"), "zh": ("中文", "Chinese"), "de": ("德语", "German"),
    "fr": ("法语", "French"), "es": ("西班牙语", "Spanish"), "pt": ("葡萄牙语", "Portuguese"),
    "it": ("意大利语", "Italian"), "nl": ("荷兰语", "Dutch"), "pl": ("波兰语", "Polish"),
    "ja": ("日语", "Japanese"), "ko": ("韩语", "Korean"), "ar": ("阿拉伯语", "Arabic"),
    "ru": ("俄语", "Russian"), "tr": ("土耳其语", "Turkish"), "vi": ("越南语", "Vietnamese"),
    "th": ("泰语", "Thai"), "id": ("印度尼西亚语", "Indonesian"),
}
SUPPORTED_LANGS = tuple(LANG_NAMES.keys())

# 每种语言的建议称呼 / 礼貌结束语（{company} 为公司简称）
GREETINGS = {
    "en": ("Hi {company} team,", "Best regards,"),
    "zh": ("您好，{company} 团队：", "顺祝商祺"),
    "de": ("Guten Tag {company}-Team,", "Mit freundlichen Grüßen"),
    "fr": ("Bonjour {company},", "Cordialement"),
    "es": ("Hola, equipo de {company}:", "Saludos cordiales"),
    "pt": ("Olá, equipe {company},", "Atenciosamente"),
    "it": ("Buongiorno {company},", "Cordiali saluti"),
    "nl": ("Beste {company},", "Met vriendelijke groet"),
    "pl": ("Dzień dobry, zespole {company},", "Z poważaniem"),
    "ja": ("{company} ご担当者様", "何卒よろしくお願い申し上げます。"),
    "ko": ("{company} 담당자님께", "감사합니다."),
    "ar": ("مرحباً فريق {company}،", "مع أطيب التحيات"),
    "ru": ("Здравствуйте, команда {company}!", "С уважением"),
    "tr": ("Merhaba {company} ekibi,", "Saygılarımızla"),
    "vi": ("Xin chào đội ngũ {company},", "Trân trọng"),
    "th": ("เรียน ทีม {company},", "ขอแสดงความนับถือ"),
    "id": ("Halo tim {company},", "Salam hormat"),
}

# 主题行模板（首封开发信）：{product} 主推产品英文名，{company} 客户公司
SUBJECT_TEMPLATES = {
    "en": "{product} — a quick question for {company}",
    "de": "{product} – eine kurze Frage an {company}",
    "fr": "{product} – une question rapide pour {company}",
    "es": "{product}: una pregunta rápida para {company}",
    "pt": "{product} — uma pergunta rápida para {company}",
    "it": "{product}: una domanda veloce per {company}",
    "nl": "{product} – een korte vraag voor {company}",
    "pl": "{product} – krótkie pytanie do {company}",
    "ja": "{product}について — {company}様への簡単なご質問",
    "ko": "{product} 관련 — {company}님께 짧은 질문",
    "ar": "{product} — سؤال سريع إلى {company}",
    "ru": "{product} — короткий вопрос для {company}",
    "tr": "{product} hakkında {company} ekibine kısa bir soru",
    "vi": "{product} — một câu hỏi nhanh gửi {company}",
    "th": "{product} — คำถามสั้น ๆ ถึง {company}",
    "id": "{product} — pertanyaan singkat untuk {company}",
    "zh": "关于 {product} —— 想向 {company} 请教一个问题",
}

# 商务文化画像（按市场圈层复用）
CLUSTERS = {
    "dach": {
        "zh": "德语区（德国 / 奥地利 / 瑞士）", "cold_lang": "de", "formality": "formal",
        "notes": [
            "优先用德语正式称呼（Guten Tag / Sehr geehrte），称呼对方公司团队或姓氏+头衔；不确定姓名时用公司名最稳妥",
            "先给事实、规格、资质与明确下一步，少用夸张形容词和空泛卖点",
            "重视精确、守时、合规（数据保护意识强），承诺的时限与参数必须真实",
            "决策偏审慎，跟进保持礼貌、简洁、有新增信息，不催促",
        ],
        "avoid": ["不要用 Hey 或美式夸张推销词", "不要一上来套近乎或施压成交", "不要含糊承诺或给不实数字"],
        "reply_notes": ["直接、条理清晰地回答对方问题；不确定的给出明确答复时间", "避免过多寒暄，重点放在事实与下一步"],
    },
    "fr": {
        "zh": "法国 / 法语区", "cold_lang": "fr", "formality": "formal",
        "notes": [
            "法语优先，正式称呼（Bonjour / Madame, Monsieur），先礼貌建立关系再谈业务",
            "语气克制、有分寸，不硬推；避免像群发广告",
            "重视品质、设计与品牌调性，逻辑清楚、文字讲究",
            "决策与跟进节奏相对从容，急于催单容易失礼",
        ],
        "avoid": ["不要用 Hey 或过于随意的开场", "不要一上来只谈价格或强推成交"],
        "reply_notes": ["保持礼貌与克制，先回应对方关切再给下一步", "避免高压销售话术"],
    },
    "uk": {
        "zh": "英国 / 爱尔兰", "cold_lang": "en", "formality": "semi",
        "notes": [
            "英语即可；英式表达含蓄礼貌（understatement），避免夸张感叹",
            "简短直接、尊重对方时间，先说明为何联系与带来什么价值",
            "看重专业、可靠与长期关系，跟进要礼貌不催促",
        ],
        "avoid": ["不要用美式夸张形容词与感叹号", "不要连续追问或施压"],
        "reply_notes": ["礼貌简洁、先回答问题再给选择", "避免过度热情或强硬推销"],
    },
    "us": {
        "zh": "美国 / 加拿大（英语区）", "cold_lang": "en", "formality": "neutral",
        "notes": [
            "开门见山，第一段就说清价值与为何联系对方",
            "段落短、要点清楚，结尾给出一个明确、好回答的问题或下一步",
            "语气自信、友好、务实，不绕弯也不浮夸",
            "加拿大魁北克地区偏好法语，可优先法语或双语",
        ],
        "avoid": ["不要冗长铺垫与过多寒暄", "不要含糊其辞或给不实承诺"],
        "reply_notes": ["直接回答、给出清晰的下一步选项", "保持简洁，重点前置"],
    },
    "nordics": {
        "zh": "北欧（瑞典 / 挪威 / 丹麦 / 芬兰）", "cold_lang": "en", "formality": "casual",
        "notes": [
            "商务英语普及率高，用英语即可；语气平等、直接、务实",
            "少寒暄，重实用价值、可持续与透明度；守时守信",
            "决策偏共识式，可能需要几轮内部沟通，耐心跟进不催促",
        ],
        "avoid": ["不要等级化称呼或过度客套", "不要夸大其词或施压成交"],
        "reply_notes": ["简洁、平等、直接回应问题", "给出清楚事实与下一步即可"],
    },
    "japan": {
        "zh": "日本", "cold_lang": "ja", "formality": "formal",
        "notes": [
            "日语优先，使用敬语（です・ます / 謙譲語），称呼「{company} ご担当者様」",
            "开头先自报公司名与姓名，语气谦逊；避免直接否定或强硬推销",
            "重视细节、品质、长期关系与流程；请求要具体明确，便于对方内部转达",
            "决策链较长，跟进要有耐心与礼貌，每次提供新信息而非催促",
        ],
        "avoid": ["不要用随意口语、表情或网络用语", "不要给强硬成交期限或贬低同行"],
        "reply_notes": ["措辞更礼貌、简短；对「検討します（会考虑）」保持耐心，不视为明确高意向", "给出清晰资料与可执行的下一步，避免过度承诺"],
    },
    "korea": {
        "zh": "韩国", "cold_lang": "ko", "formality": "formal",
        "notes": [
            "韩语优先，使用敬语（습니다 / 합니다 体），称呼「{company} 담당자님」",
            "先问候并自报家门，尊重职级与头衔；关系与信任很重要",
            "商务节奏快但重视礼貌，信息清楚、回复及时；可主动提供资料与样品信息",
        ],
        "avoid": ["不要跳过敬语或过于随意", "不要施压或贬低竞争对手"],
        "reply_notes": ["用敬语、简洁明确地回应", "保持礼貌，同时给出清楚的下一步"],
    },
    "spain": {
        "zh": "西班牙", "cold_lang": "es", "formality": "semi",
        "notes": [
            "西班牙语优先，先礼貌问候建立关系再谈业务",
            "语气温和热情但不过分；重视个人关系与信任",
            "决策与跟进节奏较从容，保持耐心；WhatsApp 沟通常见（先经对方同意）",
        ],
        "avoid": ["不要一上来硬推或催促", "不要冷淡公文化的模板信"],
        "reply_notes": ["先回应关系与关切，再给具体下一步", "保持温和专业，避免强硬催单"],
    },
    "latam": {
        "zh": "拉美（墨西哥 / 阿根廷 / 智利 / 哥伦比亚 / 秘鲁等）", "cold_lang": "es", "formality": "semi",
        "notes": [
            "西班牙语优先，先建立信任与个人关系，适度寒暄",
            "语气友好热情、尊重对方，避免高压销售",
            "关注付款方式、物流与进口细节时说明清楚；决策可能多层级，耐心跟进",
        ],
        "avoid": ["不要催促或强硬谈判", "不要忽略对方称呼与礼貌问候"],
        "reply_notes": ["先回应关切、保持温度，再给清晰选项", "耐心推动，避免逼单"],
    },
    "brazil": {
        "zh": "巴西 / 葡萄牙", "cold_lang": "pt", "formality": "semi",
        "notes": [
            "葡萄牙语优先，友好热情、关系导向，适度寒暄",
            "重视信任与灵活合作，避免直接强硬；清楚说明规格、交期与贸易条款",
            "WhatsApp 沟通常见（先经同意）；决策可能较慢，耐心跟进",
        ],
        "avoid": ["不要冷淡或一上来只谈价格", "不要施压催单"],
        "reply_notes": ["语气友好、先回应关切再给下一步", "把选项说清楚，方便对方内部讨论"],
    },
    "italy": {
        "zh": "意大利", "cold_lang": "it", "formality": "semi",
        "notes": [
            "意大利语优先，礼貌问候并先建立关系；重视品质、设计与信任",
            "表达有温度但不夸张，先给价值与资质",
            "决策与节奏较从容，跟进保持礼貌耐心",
        ],
        "avoid": ["不要用随意口语或硬推", "不要只谈低价"],
        "reply_notes": ["礼貌、清晰，先回应对方关心点", "提供具体资料与下一步"],
    },
    "nl": {
        "zh": "荷兰 / 比利时（荷语区）", "cold_lang": "en", "formality": "neutral",
        "notes": [
            "商务英语普及度高，英语即可；荷兰语问候更亲切",
            "直接、务实、平等、守时；少客套，重实际价值与可持续",
            "比利时需注意法语区与荷语区差异，不确定时英语最稳妥",
        ],
        "avoid": ["不要过度客套或夸张推销", "不要含糊其辞"],
        "reply_notes": ["直接清楚、给出要点与下一步", "保持简洁务实"],
    },
    "poland": {
        "zh": "波兰", "cold_lang": "pl", "formality": "formal",
        "notes": [
            "波兰语优先，正式务实（Dzień dobry / Szanowni Państwo）",
            "重视资质、规格、交期与性价比，但首封不谈价格",
            "先给事实与可信度，再问需求；耐心跟进",
        ],
        "avoid": ["不要过于随意或夸张", "不要给不实承诺"],
        "reply_notes": ["直接、具体地回应问题", "给出清楚的规格、资料或下一步"],
    },
    "mena_ar": {
        "zh": "中东阿语市场（沙特 / 埃及 / 卡塔尔 / 科威特 / 阿曼 / 巴林）", "cold_lang": "ar", "formality": "formal",
        "notes": [
            "阿拉伯语优先（可附英文资料），先用尊重的问候建立信任",
            "关系导向，重视诚信与长期合作；避免直接施压或催单",
            "尊重当地宗教与作息（如斋月节奏放慢、周五休息），耐心多次跟进",
        ],
        "avoid": ["不要涉及宗教、政治等敏感话题", "不要用强硬成交期限或随意玩笑"],
        "reply_notes": ["礼貌尊重、先回应关系与关切", "给出清晰资料与下一步，保持耐心"],
    },
    "mena_en": {
        "zh": "阿联酋 / 海湾英语商务区", "cold_lang": "en", "formality": "semi",
        "notes": [
            "商务英语通用且正式礼貌；关系与信任同样重要",
            "尊重当地作息与周五休息，避免宗教/政治话题",
            "决策链可能较长，耐心跟进，提供清晰资料",
        ],
        "avoid": ["不要涉及宗教与政治", "不要催促或过度随意"],
        "reply_notes": ["正式礼貌、简洁回应", "给出明确资料与下一步"],
    },
    "india": {
        "zh": "印度 / 南亚英语区", "cold_lang": "en", "formality": "neutral",
        "notes": [
            "英语通用，表达直接、信息具体",
            "关注价格竞争力、认证与交期细节，但首封不报价",
            "决策层级较多，回复可能慢；WhatsApp / 电话跟进常见（先确认是否方便）",
        ],
        "avoid": ["不要含糊其辞或夸大口径", "不要一上来只谈低价"],
        "reply_notes": ["直接、具体地回答问题", "给出清晰资料、规格与下一步"],
    },
    "vietnam": {
        "zh": "越南", "cold_lang": "vi", "formality": "formal",
        "notes": [
            "越南语优先，先问候并自报家门；礼貌尊重、重视关系与面子",
            "避免让对方当众难堪或直接否定；表达可委婉但信息要清楚",
            "价格敏感但先讲价值、资质与稳定供货；决策可能较慢，耐心跟进",
        ],
        "avoid": ["不要强硬施压或让对方丢面子", "不要用不敬称呼"],
        "reply_notes": ["礼貌、简洁、给对方留余地", "给出清楚资料与下一步"],
    },
    "thailand": {
        "zh": "泰国", "cold_lang": "th", "formality": "formal",
        "notes": [
            "泰语优先，使用礼貌用语（ครับ / ค่ะ），语气温和谦和",
            "避免直接否定或让对方为难；重视关系与长期合作",
            "决策可能较慢，耐心跟进，保持礼貌",
        ],
        "avoid": ["不要强硬催单或当众否定", "不要用随意口语"],
        "reply_notes": ["温和礼貌、先回应关切", "给出清晰选项，避免逼迫"],
    },
    "indonesia": {
        "zh": "印度尼西亚", "cold_lang": "id", "formality": "formal",
        "notes": [
            "印尼语优先，礼貌称呼（Bapak / Ibu），先问候自报家门",
            "重视关系、信任与礼貌；避免强硬推销",
            "决策可能较慢，耐心跟进，提供清晰资料",
        ],
        "avoid": ["不要催促或失礼", "不要过度夸张承诺"],
        "reply_notes": ["礼貌、简洁、清楚", "给出资料与下一步"],
    },
    "sea_en": {
        "zh": "东南亚英语商务区（新加坡 / 马来西亚 / 菲律宾）", "cold_lang": "en", "formality": "neutral",
        "notes": [
            "英语通用，礼貌、专业、简洁；多元文化环境，尊重差异",
            "关系导向，重视信任与响应速度；马来西亚可适度用马来语问候",
            "信息清楚、给出明确下一步；跟进保持礼貌",
        ],
        "avoid": ["不要涉及种族、宗教等敏感话题", "不要强硬施压"],
        "reply_notes": ["简洁礼貌、直接回应问题", "给出清楚选项与下一步"],
    },
    "russia": {
        "zh": "俄罗斯 / 俄语区", "cold_lang": "ru", "formality": "formal",
        "notes": [
            "俄语优先，正式严谨（Здравствуйте / Уважаемый...），先给事实、规格与资质",
            "重视技术细节、证书与交期可靠性；语气坚定礼貌、不夸大",
            "信任建立需要时间，跟进保持稳定节奏",
        ],
        "avoid": ["不要夸张推销或含糊承诺", "不要过于随意"],
        "reply_notes": ["直接、具体、有条理", "给出明确资料与下一步"],
    },
    "turkey": {
        "zh": "土耳其", "cold_lang": "tr", "formality": "semi",
        "notes": [
            "土耳其语优先，热情友好、关系导向，先问候建立信任",
            "重视长期合作与可靠性，表达直接但保持礼貌",
            "决策可能较快，但价格与条款会反复沟通；耐心跟进",
        ],
        "avoid": ["不要冷淡或强硬施压", "不要含糊承诺"],
        "reply_notes": ["友好、直接、清楚", "给出具体选项，推动下一步"],
    },
    "aus": {
        "zh": "澳大利亚 / 新西兰", "cold_lang": "en", "formality": "casual",
        "notes": [
            "英语，友好直率、轻松务实，不需要过度正式",
            "简短清晰、少夸张；重视可靠与实用",
            "跟进礼貌直接，不催促",
        ],
        "avoid": ["不要过度正式冗长或浮夸", "不要强硬推销"],
        "reply_notes": ["友好直接、简洁明了", "给出清楚下一步"],
    },
    "africa_en": {
        "zh": "非洲英语区（尼日利亚 / 肯尼亚 / 加纳 / 南非等）", "cold_lang": "en", "formality": "semi",
        "notes": [
            "英语通用，礼貌、清晰、有耐心；关系与信任导向",
            "重视价格、付款方式与物流条款的清晰度，但首封不谈价",
            "决策可能多层级，保持耐心并确认关键信息",
        ],
        "avoid": ["不要居高临下或含糊承诺", "不要频繁催单"],
        "reply_notes": ["清晰回应问题，确认关键商务细节", "礼貌耐心推动下一步"],
    },
    "default": {
        "zh": "通用国际市场", "cold_lang": "en", "formality": "neutral",
        "notes": [
            "英语通用；先说明为何联系对方与带来的价值，礼貌简洁",
            "给出具体、好回答的问题作为下一步；不夸大、不强推",
            "不确定当地习惯时，保持专业、尊重与简洁最稳妥",
        ],
        "avoid": ["不要夸张推销或给不实承诺", "不要施压成交"],
        "reply_notes": ["直接回答客户问题，给出清晰下一步", "保持礼貌简洁"],
    },
}

# (规范中文名, 别名列表（含英文名/代码/常见写法）, cluster, 可选覆盖 cold_lang)
_COUNTRIES = [
    ("德国", ["germany", "deutschland", "de", "ger"], "dach", None),
    ("奥地利", ["austria", "österreich", "osterreich", "at", "aut"], "dach", None),
    ("瑞士", ["switzerland", "schweiz", "suisse", "ch", "che"], "dach", None),
    ("英国", ["uk", "united kingdom", "great britain", "england", "gb", "gbr", "britain"], "uk", None),
    ("爱尔兰", ["ireland", "ie", "irl"], "uk", None),
    ("美国", ["usa", "us", "united states", "united states of america", "america", "u.s.", "u.s.a."], "us", None),
    ("加拿大", ["canada", "ca", "can"], "us", None),
    ("法国", ["france", "fr", "fra"], "fr", None),
    ("比利时", ["belgium", "belgique", "belgië", "be", "bel"], "nl", "fr"),
    ("荷兰", ["netherlands", "holland", "nederland", "nl", "nld"], "nl", None),
    ("意大利", ["italy", "italia", "it", "ita"], "italy", None),
    ("西班牙", ["spain", "españa", "espana", "es", "esp"], "spain", None),
    ("葡萄牙", ["portugal", "pt", "prt"], "brazil", "pt"),
    ("波兰", ["poland", "polska", "pl", "pol"], "poland", None),
    ("瑞典", ["sweden", "sverige", "se", "swe"], "nordics", None),
    ("挪威", ["norway", "norge", "no", "nor"], "nordics", None),
    ("丹麦", ["denmark", "danmark", "dk", "dnk"], "nordics", None),
    ("芬兰", ["finland", "suomi", "fi", "fin"], "nordics", None),
    ("日本", ["japan", "jp", "jpn"], "japan", None),
    ("韩国", ["south korea", "korea", "republic of korea", "kr", "kor"], "korea", None),
    ("墨西哥", ["mexico", "méxico", "mx", "mex"], "latam", None),
    ("阿根廷", ["argentina", "ar", "arg"], "latam", None),
    ("智利", ["chile", "cl", "chl"], "latam", None),
    ("哥伦比亚", ["colombia", "co", "col"], "latam", None),
    ("秘鲁", ["peru", "pe", "per"], "latam", None),
    ("巴西", ["brazil", "brasil", "br", "bra"], "brazil", None),
    ("俄罗斯", ["russia", "russian federation", "ru", "rus"], "russia", None),
    ("土耳其", ["turkey", "türkiye", "turkiye", "tr", "tur"], "turkey", None),
    ("印度", ["india", "in", "ind"], "india", None),
    ("越南", ["vietnam", "viet nam", "vi", "vnm"], "vietnam", None),
    ("泰国", ["thailand", "th", "tha"], "thailand", None),
    ("印度尼西亚", ["indonesia", "id", "idn"], "indonesia", None),
    ("马来西亚", ["malaysia", "my", "mys"], "sea_en", None),
    ("新加坡", ["singapore", "sg", "sgp"], "sea_en", None),
    ("菲律宾", ["philippines", "ph", "phl"], "sea_en", None),
    ("阿联酋", ["uae", "united arab emirates", "dubai", "ae", "are"], "mena_en", None),
    ("沙特阿拉伯", ["saudi arabia", "ksa", "sa", "sau", "saudi"], "mena_ar", None),
    ("埃及", ["egypt", "eg", "egy"], "mena_ar", None),
    ("卡塔尔", ["qatar", "qa", "qat"], "mena_ar", None),
    ("科威特", ["kuwait", "kw", "kwt"], "mena_ar", None),
    ("阿曼", ["oman", "om", "omn"], "mena_ar", None),
    ("巴林", ["bahrain", "bh", "bhr"], "mena_ar", None),
    ("澳大利亚", ["australia", "au", "aus"], "aus", None),
    ("新西兰", ["new zealand", "nz", "nzl"], "aus", None),
    ("南非", ["south africa", "za", "zaf"], "africa_en", None),
    ("尼日利亚", ["nigeria", "ng", "nga"], "africa_en", None),
    ("肯尼亚", ["kenya", "ke", "ken"], "africa_en", None),
    ("加纳", ["ghana", "gh", "gha"], "africa_en", None),
]

_LOOKUP = {}
for _zh, _aliases, _cluster, _lang in _COUNTRIES:
    _info = {"zh": _zh, "cluster": _cluster, "lang": _lang}
    _LOOKUP[_zh] = _info
    for _a in _aliases:
        _LOOKUP[str(_a).strip().lower()] = _info

_FORMALITY_ZH = {
    "formal": "正式（保持敬语与尊称，不随便套近乎）",
    "semi": "半正式（礼貌得体，不过度拘谨）",
    "neutral": "自然商务风（专业、直接、友好）",
    "casual": "轻松务实（平等直接、少客套）",
}


def lang_zh(code: str) -> str:
    return (LANG_NAMES.get(code) or LANG_NAMES["en"])[0]


def lang_en(code: str) -> str:
    return (LANG_NAMES.get(code) or LANG_NAMES["en"])[1]


def normalize_country(raw: str) -> str:
    """把国家字段归一化为规范中文名；认不出返回原文。"""
    s = re.sub(r"\s+", " ", str(raw or "").strip())
    if not s:
        return ""
    info = _LOOKUP.get(s.lower()) or _LOOKUP.get(s)
    if info:
        return info["zh"]
    low = s.lower()
    # 宽松匹配：国家字段里带英文名或中文名（如 "Germany (Berlin)" / "德国 柏林"）
    for key, val in _LOOKUP.items():
        if len(key) >= 4 and re.search(r"(?<![a-z])" + re.escape(key) + r"(?![a-z])", low):
            return val["zh"]
    for zh, val in ((x["zh"], x) for x in _LOOKUP.values()):
        if zh and zh in s:
            return zh
    return s


def market_of(country: str) -> dict:
    """返回某国家的市场策略画像：{country_zh, cluster, cluster_zh, cold_lang, formality, notes, avoid, reply_notes}。"""
    raw = str(country or "").strip()
    info = None
    if raw:
        info = _LOOKUP.get(raw.lower()) or _LOOKUP.get(raw)
        if not info:
            zh = normalize_country(raw)
            info = _LOOKUP.get(zh)
    cluster_key = info["cluster"] if info else "default"
    cluster = CLUSTERS.get(cluster_key) or CLUSTERS["default"]
    cold = (info or {}).get("lang") or cluster["cold_lang"]
    return {
        "country_zh": info["zh"] if info else (normalize_country(raw) or "未标注"),
        "cluster": cluster_key,
        "cluster_zh": cluster["zh"],
        "cold_lang": cold,
        "formality": cluster["formality"],
        "formality_zh": _FORMALITY_ZH.get(cluster["formality"], cluster["formality"]),
        "notes": list(cluster["notes"]),
        "avoid": list(cluster["avoid"]),
        "reply_notes": list(cluster["reply_notes"]),
    }


def cold_language(country: str, mode: str = "auto") -> str:
    """首封开发信语言：mode=english 统一英文；auto 按市场首选商务语言。"""
    if (mode or "auto").strip().lower() == "english":
        return "en"
    return market_of(country)["cold_lang"] or "en"


def greeting(lang: str, company: str) -> str:
    g = (GREETINGS.get(lang) or GREETINGS["en"])[0]
    return g.replace("{company}", (company or "there").strip())


def closing(lang: str) -> str:
    return (GREETINGS.get(lang) or GREETINGS["en"])[1]


def subject_for(company: str, flagship: str = "", myco: str = "", lang: str = "en") -> str:
    """首封开发信主题行：英文保持原格式，其它语言使用当地语言模板（产品名保留英文原名）。"""
    name = (company or "").strip() or "your range"
    product = (flagship or "").strip()
    if (lang or "en") == "en":
        if product:
            return f"{product} — a quick question for {name}"
        return f"A quick question for {name}" + (f" about {myco}" if myco else "")
    tpl = SUBJECT_TEMPLATES.get(lang)
    if tpl and product:
        return tpl.format(product=product, company=name)
    # 没有产品名时退回英文主题，避免生硬直译
    return f"{product or 'A quick question'} — {name}" if product else f"A quick question for {name}"


# ---------------- 语言识别 ----------------
_RE_JA = re.compile(r"[\u3040-\u30ff]")
_RE_KO = re.compile(r"[\uac00-\ud7af]")
_RE_ZH = re.compile(r"[\u4e00-\u9fff]")
_RE_AR = re.compile(r"[\u0600-\u06ff]")
_RE_RU = re.compile(r"[\u0400-\u04ff]")
_RE_TH = re.compile(r"[\u0e00-\u0e7f]")
_RE_VI = re.compile(r"[ăâđêôơưạảấầẩẫậắằẳẵặẹẻẽếềểễệỉịọỏốồổỗộớờởỡợụủứừửữựỳỵỷỹ]", re.I)

_STOP = {
    "en": set("the and for with your our you we have this that from price please hello regards would could about which".split()),
    "de": set("der die das und nicht wir ihre ihnen für mit von bei guten tag geehrte bitten uns ihr interesse preis angebot".split()),
    "fr": set("le la les et nous vous pour avec notre votre bonjour cordialement merci prix devis intéressé offre".split()),
    "es": set("el los las y para con nuestro nuestra hola gracias saludos precio cotización interesados oferta".split()),
    "pt": set("os as e para com nosso nossa olá obrigado preço orçamento desconto catálogo oferta".split()),
    "it": set("il lo gli e per con nostro nostra buongiorno grazie prezzi preventivo sconto catalogo offerta".split()),
    "nl": set("de het een en voor met ons uw beste groeten prijs korting catalogus".split()),
    "pl": set("i w na z do dla nasz państwo dzień dobry pozdrawiam cena ceny rabat oferta".split()),
    "tr": set("ve için ile bizim sizin merhaba teşekkür fiyat indirim teklif katalog".split()),
    "vi": set("và của cho với chúng tôi xin chào cảm ơn giá báo giảm danh mục".split()),
    "id": set("dan yang untuk dengan kami halo terima kasih harga diskon katalog penawaran".split()),
}


def detect_language(text: str) -> str:
    """识别文本主要语言，返回语言代码；无法确定或主要为英语时返回 en。"""
    t = str(text or "").strip()
    if not t:
        return "en"
    if _RE_JA.search(t):
        return "ja"
    if _RE_KO.search(t):
        return "ko"
    if _RE_ZH.search(t):
        return "zh"
    if _RE_AR.search(t):
        return "ar"
    if _RE_RU.search(t):
        return "ru"
    if _RE_TH.search(t):
        return "th"
    if _RE_VI.search(t) and len(_RE_VI.findall(t)) >= 2:
        return "vi"
    words = re.findall(r"[a-zà-ÿąćęłńóśźżğışçöüéèêëàâîïôûù]+", t.lower())
    if not words:
        return "en"
    scores = {}
    for code, kws in _STOP.items():
        scores[code] = sum(1 for w in words if w in kws)
    top = max(scores, key=lambda k: scores[k])
    top_n = scores.get(top, 0)
    if top == "en":
        return "en"
    if top_n >= 2 and top_n >= scores.get("en", 0) + 1:
        return top
    if top_n >= 4 and top_n > scores.get("en", 0):
        return top
    return "en"


def thread_language(conn, lead_id: int, country: str = "", mode: str = "auto") -> str:
    """判断与某客户的邮件线程应使用的语言：最新客户回复 > 最近已发邮件 > 市场首选语言。"""
    try:
        row = conn.execute(
            "SELECT body FROM replies WHERE lead_id=? ORDER BY COALESCE(received_at, created_at) DESC, id DESC LIMIT 1",
            (lead_id,)).fetchone()
        if row and (row["body"] or "").strip():
            return detect_language(row["body"])
        row = conn.execute(
            "SELECT body_text FROM sent_emails WHERE lead_id=? ORDER BY id DESC LIMIT 1", (lead_id,)).fetchone()
        if row and (row["body_text"] or "").strip():
            return detect_language(row["body_text"])
        row = conn.execute("SELECT versions FROM emails WHERE lead_id=? ORDER BY id DESC LIMIT 1", (lead_id,)).fetchone()
        if row:
            try:
                vs = json.loads(row["versions"] or "[]")
                txt = str((vs[0] if vs else {}).get("body") or "")
                if txt.strip():
                    return detect_language(txt)
            except Exception:
                pass
    except Exception:
        pass
    return cold_language(country, mode)


def prompt_brief(market: dict, lang: str, scene: str = "cold", customer_text: str = "") -> str:
    """生成给大模型的中国语本地化策略提示块（可追溯、可审计）。"""
    lang = lang if lang in LANG_NAMES else "en"
    zh = lang_zh(lang)
    m = market or market_of("")
    lines = [
        "",
        "【本地化策略（必须遵守）】",
        f"- 客户市场：{m.get('country_zh') or '未标注'}（{m.get('cluster_zh') or '通用国际市场'}）",
        f"- 写作语言：{zh}（{lang_en(lang)}）；除了公司名 / 品牌 / 产品型号可保留英文原名，正文和礼貌用语一律用{zh}，不要中英混杂",
        f"- 商务风格：{m.get('formality_zh') or '自然商务风'}",
    ]
    if scene == "cold":
        lines.append("- 本地商务习惯：" + "；".join(m.get("notes") or []))
        lines.append("- 沟通禁忌：" + "；".join(m.get("avoid") or []))
    elif scene == "reply":
        if customer_text:
            det = detect_language(customer_text)
            if det and det != "en":
                lines.append(f"- 客户来信使用{lang_zh(det)}：必须用{lang_zh(det)}回复，保持同一语言与称呼习惯")
            else:
                lines.append("- 客户来信为英语：用英语回复，但遵循当地商务礼仪")
        lines.append("- 当地回复习惯：" + "；".join(m.get("reply_notes") or []))
        lines.append("- 沟通禁忌：" + "；".join(m.get("avoid") or []))
    else:  # followup / script
        lines.append("- 本地商务习惯：" + "；".join(m.get("notes") or []))
        lines.append("- 沟通禁忌：" + "；".join(m.get("avoid") or []))
    lines.append("- 无论使用哪种语言，都不得出现报价、价目表、目录、折扣、促销、催单字样，也不得编造资质、客户、MOQ、价格、交期等事实")
    return "\n".join(lines)
