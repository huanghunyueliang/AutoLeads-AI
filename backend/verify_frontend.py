"""前端静态校验：提取内联 JS，检查括号配对、关键函数、DOM id 引用一致性。"""
import re, sys

HTML = r"e:\AutomatedAIdrivencustomeracquisition\index.html"
html = open(HTML, encoding="utf-8").read()

scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
js = "\n".join(scripts)

errors = []

# 1. 括号配对（忽略字符串/注释的粗略检查）
for op, cl in [("(", ")"), ("{", "}"), ("[", "]")]:
    if js.count(op) != js.count(cl):
        errors.append(f"括号不配对 {op}{cl}: {js.count(op)} vs {js.count(cl)}")

# 2. 关键函数存在
need_funcs = ["loadFromApi", "executePipeline", "calcProfile", "renderKanban",
              "approveMail", "sendMail", "regenScript", "recrawlSite", "renderDonut"]
for f in need_funcs:
    if not re.search(r"function\s+" + f + r"\s*\(", js) and not re.search(r"async\s+function\s+" + f + r"\s*\(", js):
        errors.append(f"缺少函数 {f}")

# 3. getElementById / $ 引用的 id 是否在 HTML 中存在（含动态 id 跳过）
html_ids = set(re.findall(r'id="([^"]+)"', html))
refs = set(re.findall(r"(?:getElementById\(|\$\()'([^']+)'\)", js))
# 跳过动态拼接或运行时生成的
dynamic = {"mailbody"}
missing = sorted(r for r in refs if r not in html_ids and r not in dynamic)
if missing:
    errors.append("缺失 DOM id: " + ", ".join(missing))

# 4. onclick 引用的函数是否定义
handlers = set(re.findall(r'onclick="(\w+)\(', html))
for h in handlers:
    if h in ("event",): continue
    if not re.search(r"function\s+" + h + r"\s*\(", js) and not re.search(r"async\s+function\s+" + h + r"\s*\(", js):
        errors.append(f"onclick 未定义函数: {h}")

if errors:
    print("FAIL")
    for e in errors: print(" -", e)
    sys.exit(1)
else:
    print("OK: 静态校验通过")
    print(f"   JS 行数: {js.count(chr(10))+1}")
    print(f"   DOM id 引用匹配: {len(refs)} 个")
    print(f"   onclick 处理函数: {len(handlers)} 个")
