"""云端启动入口：读取 PORT 环境变量并启动 uvicorn（避免 shell 变量展开差异）。"""
import os
import sys

# 标记为线上运行环境：大模型统一走 WorkBuddy 云服务（免 API Key），不使用也不保存个人 Key。
# 本地运行请用 start.bat（uvicorn 直接启动 app.main:app，AL_RUNTIME 默认 local，使用 .env / 页面保存的 API Key）。
os.environ["AL_RUNTIME"] = "cloud"
# 线上固定对外地址与跨域白名单（若部署环境已显式注入则以环境变量为准）
os.environ.setdefault("AL_PUBLIC_BASE_URL", "https://your-domain.example.com")
os.environ.setdefault("AL_ALLOWED_ORIGINS", "https://your-domain.example.com")

# 确保 backend 目录在导入路径中，使 app 包可被找到
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import uvicorn
from app.main import app

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info")
