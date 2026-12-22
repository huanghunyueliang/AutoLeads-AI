"""MySQL 数据库初始化命令行入口。

示例：
  python backend/init_mysql.py --host 127.0.0.1 --user root --password 你的密码
  python backend/init_mysql.py --database autoleads_prod --prefix al_

也可通过环境变量配置：AL_MYSQL_HOST / PORT / USER / PASSWORD / DATABASE / PREFIX，
初始化后启动时设置 AL_DB_BACKEND=mysql 即可切换到 MySQL（默认仍为 SQLite）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from app import mysql_init  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(mysql_init.main())
