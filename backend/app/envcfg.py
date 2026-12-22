"""轻量 .env 加载：启动时读取项目根目录的 .env 文件并写入环境变量。

规则：
- 每行 KEY=VALUE；空行与 # 开头的行忽略；值两侧的引号会自动去掉
- 已存在的系统/启动脚本环境变量优先（不会被 .env 覆盖）
- 不依赖 python-dotenv
"""
import os


def load_env(path: str) -> int:
    """读取 .env 并写入 os.environ；返回实际写入的变量个数。文件不存在返回 0。"""
    if not path or not os.path.isfile(path):
        return 0
    n = 0
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if line.lower().startswith("export "):
                    line = line[7:].strip()
                if "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                    v = v[1:-1]
                if k and k not in os.environ:
                    os.environ[k] = v
                    n += 1
    except Exception:
        return n
    return n
