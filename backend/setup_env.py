"""AutoLeads AI 本机运行环境一键安装 / 配置 / 自检。

用法（在项目根目录）：
    python backend/setup_env.py                 # 一键：venv + 依赖 + .env + 初始化 + 自检
    python backend/setup_env.py --configure     # 交互式重新配置 .env
    python backend/setup_env.py --mysql         # 初始化 MySQL（参数取 .env 或命令行）
    python backend/setup_env.py --migrate       # 把现有 SQLite 数据迁移到 MySQL
    python backend/setup_env.py --check         # 只做环境与配置自检
    python backend/setup_env.py --start         # 安装配置完成后启动本机服务

设计约束：
- 不自动下载 / 安装 Python 本身；只检测 Python 3.10+，缺少时给出明确安装指引。
- 密钥通过 getpass 输入，不回显、不写入日志；已有 .env 不覆盖无关配置。
- 数据库默认 SQLite；只有显式 --mysql 或交互选择 MySQL 才初始化 MySQL。
- 本程序只操作本机，不连接、不部署任何云端演示环境。
"""
from __future__ import print_function

import argparse
import getpass
import importlib
import os
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
VENV_DIR = ROOT / ".venv"
VENV_PY = VENV_DIR / ("Scripts" if os.name == "nt" else "bin") / ("python.exe" if os.name == "nt" else "python")
ENV_FILE = ROOT / ".env"
ENV_EXAMPLE = ROOT / ".env.example"
REQUIREMENTS = BACKEND / "requirements.txt"

LLM_PRESETS = {
    "deepseek": ("https://api.deepseek.com/v1", "deepseek-chat"),
    "openai": ("https://api.openai.com/v1", "gpt-4o-mini"),
    "qwen": ("https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen-plus"),
    "doubao": ("https://ark.cn-beijing.volces.com/api/v3", "doubao-pro-32k"),
    "kimi": ("https://api.moonshot.cn/v1", "moonshot-v1-8k"),
    "glm": ("https://open.bigmodel.cn/api/paas/v4", "glm-4-flash"),
    "custom": ("", ""),
}
PROVIDER_LABELS = {
    "deepseek": "DeepSeek", "openai": "OpenAI", "qwen": "通义千问",
    "doubao": "豆包", "kimi": "Kimi", "glm": "智谱 GLM", "custom": "自定义 OpenAI 兼容接口",
}


def info(msg):
    print("[安装配置] " + str(msg), flush=True)


def warn(msg):
    print("[警告] " + str(msg), flush=True)


def fail(msg, code=1):
    print("[错误] " + str(msg), file=sys.stderr, flush=True)
    raise SystemExit(code)


def run(cmd, cwd=None, env=None, check=True):
    """执行外部命令；实时继承输出，失败时给出可读提示。"""
    info("运行：" + " ".join(str(x) for x in cmd))
    proc = subprocess.run([str(x) for x in cmd], cwd=str(cwd or ROOT), env=env)
    if check and proc.returncode != 0:
        fail("命令执行失败（退出码 %s）：%s" % (proc.returncode, " ".join(str(x) for x in cmd)))
    return proc


def python_ok(exe):
    if not exe or not Path(exe).exists():
        return False
    try:
        p = subprocess.run([str(exe), "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
                           capture_output=True, text=True, timeout=10)
        return p.returncode == 0 and tuple(int(x) for x in p.stdout.strip().split(".")[:2]) >= (3, 10)
    except Exception:
        return False


def find_python():
    """优先级：当前解释器 -> 项目 .venv -> Windows py launcher -> PATH。"""
    candidates = [sys.executable, str(VENV_PY)]
    if os.name == "nt":
        for ver in ("3.12", "3.11", "3.10"):
            try:
                p = subprocess.run(["py", "-" + ver, "-c", "import sys; print(sys.executable)"],
                                   capture_output=True, text=True, timeout=10)
                if p.returncode == 0 and p.stdout.strip():
                    candidates.append(p.stdout.strip())
            except Exception:
                pass
    candidates.append(shutil.which("python") or "")
    candidates.append(shutil.which("python3") or "")
    seen = set()
    for c in candidates:
        if not c or c in seen:
            continue
        seen.add(c)
        if python_ok(c):
            return c
    return ""


def ensure_venv(use_venv=True):
    if not use_venv:
        py = find_python()
        if not py:
            fail("未找到 Python 3.10+。请先安装 Python 3.12：https://www.python.org/downloads/windows/ "
                 "或执行 winget install Python.Python.3.12")
        return py
    if python_ok(str(VENV_PY)):
        info("检测到项目虚拟环境：" + str(VENV_DIR))
        return str(VENV_PY)
    base = find_python()
    if not base:
        fail("未找到 Python 3.10+，无法创建虚拟环境。请先安装 Python 3.12 并勾选 Add to PATH："
             "https://www.python.org/downloads/windows/ （或 winget install Python.Python.3.12）")
    info("使用 %s 创建项目虚拟环境 .venv" % base)
    run([base, "-m", "venv", VENV_DIR])
    if not python_ok(str(VENV_PY)):
        fail("虚拟环境创建失败，请检查 Python 安装是否包含 venv / pip。")
    return str(VENV_PY)


def install_deps(py, mirror=""):
    info("安装 / 更新项目依赖（首次安装可能需要几分钟）")
    pip_upgrade = run([py, "-m", "pip", "install", "--upgrade", "pip"], check=False)
    if pip_upgrade.returncode != 0:
        warn("pip 自升级失败，将继续使用现有 pip 安装依赖")
    cmd = [py, "-m", "pip", "install", "-r", REQUIREMENTS]
    if mirror:
        cmd.extend(["-i", mirror])
    run(cmd)


def read_env(path=ENV_FILE):
    """读取 .env 为有序字典；忽略注释与空行。"""
    data = {}
    if not Path(path).exists():
        return data
    for raw in Path(path).read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.lower().startswith("export "):
            line = line[7:].strip()
        k, v = line.split("=", 1)
        data[k.strip()] = v.strip().strip('"').strip("'")
    return data


def update_env(values):
    """更新 / 追加 .env；保留原注释与未涉及行。已有值只在调用方明确要求时覆盖。"""
    if not ENV_FILE.exists():
        if ENV_EXAMPLE.exists():
            shutil.copyfile(str(ENV_EXAMPLE), str(ENV_FILE))
        else:
            ENV_FILE.write_text("# AutoLeads AI 本地配置\n", encoding="utf-8")
    lines = ENV_FILE.read_text(encoding="utf-8-sig").splitlines()
    remaining = dict(values)
    out = []
    for raw in lines:
        stripped = raw.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in remaining:
                out.append("%s=%s" % (key, remaining.pop(key)))
                continue
        out.append(raw)
    if remaining:
        if out and out[-1].strip():
            out.append("")
        out.append("# ---- 由一键安装配置程序写入 ----")
        for k, v in remaining.items():
            out.append("%s=%s" % (k, v))
    ENV_FILE.write_text("\n".join(out) + "\n", encoding="utf-8")
    info("已保存 .env（密钥不会在屏幕回显）")


def ask_choice(prompt, options, default):
    """options 为 [(value, label), ...]；返回 value。"""
    print(prompt)
    for i, (_, label) in enumerate(options, 1):
        print("  %d. %s" % (i, label))
    while True:
        raw = input("请选择 [%s]：" % default).strip()
        if not raw:
            return default
        if raw.isdigit() and 1 <= int(raw) <= len(options):
            return options[int(raw) - 1][0]
        for value, _ in options:
            if raw.lower() == str(value).lower():
                return value
        print("输入无效，请重新选择。")


def ask_text(prompt, default="", secret=False):
    suffix = ("（留空保持默认 %s）" % default) if default else ""
    if secret:
        value = getpass.getpass(prompt + suffix + "：")
    else:
        value = input(prompt + suffix + "：").strip()
    return value.strip() if hasattr(value, "strip") else value


def configure_env(interactive=True, force_mysql=False, non_interactive=False):
    """生成 / 更新 .env。交互式只覆盖用户明确输入的字段。"""
    if not ENV_FILE.exists() and ENV_EXAMPLE.exists():
        shutil.copyfile(str(ENV_EXAMPLE), str(ENV_FILE))
        info("已从 .env.example 生成 .env")
    current = read_env()
    values = {}
    do_interactive = interactive and not non_interactive and sys.stdin.isatty()

    if do_interactive:
        print("\n=== AutoLeads AI 本机配置向导 ===")
        print("直接回车使用默认值；API Key 输入时不显示。")
        provider = ask_choice("1) 选择大模型服务商", [(k, PROVIDER_LABELS[k]) for k in LLM_PRESETS],
                              current.get("LLM_PROVIDER") or "deepseek")
        base_url, model = LLM_PRESETS[provider]
        key = ask_text("2) %s API Key" % PROVIDER_LABELS[provider], secret=True)
        base = ask_text("3) API Base URL", current.get("OPENAI_BASE_URL") or base_url)
        mod = ask_text("4) 模型名称", current.get("OPENAI_MODEL") or model)
        values.update({"LLM_PROVIDER": provider, "OPENAI_BASE_URL": base, "OPENAI_MODEL": mod})
        if key:
            values["OPENAI_API_KEY"] = key
        elif current.get("OPENAI_API_KEY"):
            values["OPENAI_API_KEY"] = current["OPENAI_API_KEY"]

        db_choice = "mysql" if force_mysql else ask_choice(
            "5) 选择数据库", [("sqlite", "SQLite（默认，零依赖，适合本机演示）"),
                              ("mysql", "MySQL 8.0+（主库 + 每企业独立库，适合多机部署）")],
            current.get("AL_DB_BACKEND") or "sqlite")
        values["AL_DB_BACKEND"] = db_choice
        if db_choice == "mysql":
            values.update({
                "AL_MYSQL_HOST": ask_text("MySQL 主机", current.get("AL_MYSQL_HOST") or "127.0.0.1"),
                "AL_MYSQL_PORT": ask_text("MySQL 端口", current.get("AL_MYSQL_PORT") or "3306"),
                "AL_MYSQL_USER": ask_text("MySQL 用户", current.get("AL_MYSQL_USER") or "root"),
                "AL_MYSQL_DATABASE": ask_text("主库名", current.get("AL_MYSQL_DATABASE") or "autoleads_master"),
                "AL_MYSQL_PREFIX": ask_text("租户库前缀", current.get("AL_MYSQL_PREFIX") or "al_"),
            })
            pw = ask_text("MySQL 密码", secret=True)
            if pw:
                values["AL_MYSQL_PASSWORD"] = pw
            elif current.get("AL_MYSQL_PASSWORD"):
                values["AL_MYSQL_PASSWORD"] = current["AL_MYSQL_PASSWORD"]
        port = ask_text("6) 本机服务端口", current.get("AL_LISTEN_PORT") or "8000")
        values["AL_LISTEN_PORT"] = port or "8000"
        values["AL_DISABLE_REMINDER_THREAD"] = "1"
    else:
        # 非交互：只补必要默认值，绝不覆盖已有配置。
        values.setdefault("AL_DB_BACKEND", "mysql" if force_mysql else (current.get("AL_DB_BACKEND") or "sqlite"))
        values.setdefault("AL_LISTEN_PORT", current.get("AL_LISTEN_PORT") or "8000")
        if force_mysql:
            values["AL_DB_BACKEND"] = "mysql"
            for k, default in (("AL_MYSQL_HOST", "127.0.0.1"), ("AL_MYSQL_PORT", "3306"),
                               ("AL_MYSQL_USER", "root"), ("AL_MYSQL_DATABASE", "autoleads_master"),
                               ("AL_MYSQL_PREFIX", "al_")):
                values.setdefault(k, current.get(k) or default)
        if not ENV_FILE.exists():
            values.setdefault("AL_DISABLE_REMINDER_THREAD", "1")
    update_env(values)
    return read_env()


def child_env(extra=None):
    env = os.environ.copy()
    env["AL_DISABLE_REMINDER_THREAD"] = "1"
    if extra:
        env.update({str(k): str(v) for k, v in extra.items()})
    return env


def init_database(cfg, migrate=False):
    """按 .env 的后端初始化；SQLite 直接调用 db.init_db，MySQL 调 init_mysql.py。"""
    sys.path.insert(0, str(BACKEND))
    os.environ["AL_DISABLE_REMINDER_THREAD"] = "1"
    backend = (cfg.get("AL_DB_BACKEND") or "sqlite").strip().lower()
    if backend == "mysql":
        info("初始化 MySQL 主库与租户库…")
        cmd = [sys.executable, str(BACKEND / "init_mysql.py"),
               "--host", cfg.get("AL_MYSQL_HOST") or "127.0.0.1",
               "--port", cfg.get("AL_MYSQL_PORT") or "3306",
               "--user", cfg.get("AL_MYSQL_USER") or "root",
               "--database", cfg.get("AL_MYSQL_DATABASE") or "autoleads_master",
               "--prefix", cfg.get("AL_MYSQL_PREFIX") or "al_"]
        pw = cfg.get("AL_MYSQL_PASSWORD") or ""
        if pw:
            cmd.extend(["--password", pw])
        run(cmd, env=child_env())
        if migrate:
            info("迁移现有 SQLite 数据到 MySQL…")
            mcmd = [sys.executable, str(BACKEND / "migrate_sqlite_to_mysql.py"),
                    "--host", cfg.get("AL_MYSQL_HOST") or "127.0.0.1",
                    "--port", cfg.get("AL_MYSQL_PORT") or "3306",
                    "--user", cfg.get("AL_MYSQL_USER") or "root"]
            if pw:
                mcmd.extend(["--password", pw])
            run(mcmd, env=child_env())
    else:
        info("初始化 SQLite 主库与默认企业业务库…")
        code = "from app import db; db.init_db(); print('SQLite 初始化完成')"
        run([sys.executable, "-c", code], cwd=BACKEND, env=child_env())


def check_env(cfg=None):
    cfg = cfg or read_env()
    errors, warnings = [], []
    print("\n=== AutoLeads AI 环境自检 ===")
    v = sys.version_info
    print("[%s] Python %d.%d.%d" % ("OK" if v[:2] >= (3, 10) else "FAIL", v.major, v.minor, v.micro))
    if v[:2] < (3, 10):
        errors.append("需要 Python 3.10+")
    for mod in ("fastapi", "uvicorn", "httpx", "openai", "pymysql"):
        try:
            importlib.import_module(mod)
            print("[OK] 依赖 " + mod)
        except Exception as e:
            print("[FAIL] 依赖 " + mod + "：" + str(e))
            errors.append("缺少依赖 " + mod)
    if not ENV_FILE.exists():
        print("[FAIL] .env 不存在")
        errors.append("缺少 .env")
    else:
        print("[OK] .env 存在（内容不回显）")
    data_dir = Path(cfg.get("AL_DATA_DIR") or (BACKEND / "data"))
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        test_file = data_dir / ".setup_write_test"
        test_file.write_text("ok", encoding="utf-8")
        test_file.unlink()
        print("[OK] 数据目录可写：" + str(data_dir))
    except Exception as e:
        print("[FAIL] 数据目录不可写：" + str(e))
        errors.append("数据目录不可写")
    backend = (cfg.get("AL_DB_BACKEND") or "sqlite").strip().lower()
    if backend == "mysql":
        print("[INFO] 数据库：MySQL " + (cfg.get("AL_MYSQL_HOST") or "127.0.0.1") + ":" + (cfg.get("AL_MYSQL_PORT") or "3306"))
        try:
            import pymysql
            conn = pymysql.connect(host=cfg.get("AL_MYSQL_HOST") or "127.0.0.1",
                                   port=int(cfg.get("AL_MYSQL_PORT") or 3306),
                                   user=cfg.get("AL_MYSQL_USER") or "root",
                                   password=cfg.get("AL_MYSQL_PASSWORD") or "",
                                   database=cfg.get("AL_MYSQL_DATABASE") or "autoleads_master",
                                   connect_timeout=4, read_timeout=4)
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
            conn.close()
            print("[OK] MySQL 连接成功")
        except Exception as e:
            print("[FAIL] MySQL 连接失败：" + str(e))
            errors.append("MySQL 连接失败")
    else:
        print("[INFO] 数据库：SQLite " + str(Path(cfg.get("AL_MASTER_DB") or (data_dir / "master.db"))))
    provider = cfg.get("LLM_PROVIDER") or ""
    key = cfg.get("OPENAI_API_KEY") or ""
    if key:
        print("[OK] 大模型已配置：" + (provider or "openai") + "（Key 不回显）")
    else:
        print("[WARN] 大模型未配置：本地规则模式可用，AI 搜索 / 分析不可用")
        warnings.append("大模型未配置")
    port = int(cfg.get("AL_LISTEN_PORT") or 8000)
    s = socket.socket()
    s.settimeout(1)
    try:
        s.connect(("127.0.0.1", port))
        print("[WARN] 端口 %d 已有服务监听" % port)
        warnings.append("端口已占用")
    except Exception:
        print("[OK] 端口 %d 可用" % port)
    finally:
        s.close()
    if errors:
        print("\n自检未通过：" + "；".join(errors))
        return 1
    print("\n自检通过。" + ("（提示：" + "；".join(warnings) + "）" if warnings else ""))
    return 0


def main():
    parser = argparse.ArgumentParser(description="AutoLeads AI 一键安装 / 配置 / 自检")
    parser.add_argument("--configure", action="store_true", help="交互式重新配置 .env")
    parser.add_argument("--mysql", action="store_true", help="启用并初始化 MySQL")
    parser.add_argument("--migrate", action="store_true", help="初始化 MySQL 后迁移现有 SQLite 数据")
    parser.add_argument("--check", action="store_true", help="只检查环境，不安装、不初始化")
    parser.add_argument("--start", action="store_true", help="完成后启动本机服务")
    parser.add_argument("--no-venv", action="store_true", help="使用系统 Python，不创建 .venv")
    parser.add_argument("--non-interactive", action="store_true", help="不询问，使用默认值 / 现有配置")
    parser.add_argument("--mirror", default=os.environ.get("AL_PIP_MIRROR", ""), help="pip 镜像 URL")
    args = parser.parse_args()

    if args.check:
        return check_env()
    cfg = read_env()
    interactive = args.configure or not ENV_FILE.exists()
    py = ensure_venv(use_venv=not args.no_venv)
    install_deps(py, mirror=args.mirror)
    cfg = configure_env(interactive=interactive, force_mysql=args.mysql, non_interactive=args.non_interactive)
    # 让 init_database 的子进程使用同一套 Python（系统 Python 模式也兼容）。
    old_exe, sys.executable = sys.executable, py
    try:
        init_database(cfg, migrate=args.migrate)
    finally:
        sys.executable = old_exe
    rc = check_env(cfg)
    if rc != 0:
        return rc
    if args.start:
        info("正在启动本机服务…")
        if os.name == "nt":
            run(["cmd", "/c", "start", "", str(ROOT / "start.bat")], check=False)
        else:
            info("请手动执行：cd backend && python -m uvicorn app.main:app --host 127.0.0.1 --port %s" %
                 (cfg.get("AL_LISTEN_PORT") or "8000"))
    else:
        info("安装配置完成。双击 start.bat 启动平台，或运行：python backend/setup_env.py --start")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
