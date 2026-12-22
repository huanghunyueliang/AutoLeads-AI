"""把现有 SQLite 数据迁移到 MySQL（先初始化目标库，再按表逐行导入）。

示例：
  python backend/migrate_sqlite_to_mysql.py --host 127.0.0.1 --user root --password 你的密码
  python backend/migrate_sqlite_to_mysql.py --overwrite   # 清空目标表后重导（谨慎）

默认策略：目标表已有数据则跳过，避免误覆盖；幂等可重复执行。
"""
import argparse
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from app import mysql_adapter, mysql_init  # noqa: E402

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DATA_DIR = os.path.join(BACKEND_DIR, "data")


def _mysql_columns(conn, table):
    return [r["name"] for r in conn.execute(
        "SELECT COLUMN_NAME AS name FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s ORDER BY ORDINAL_POSITION",
        (table,)).fetchall()]


def _sqlite_tables(sconn):
    return [r[0] for r in sconn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()]


def _copy_db(src_path, dst_db_name, overwrite=False):
    s = sqlite3.connect(src_path)
    s.row_factory = sqlite3.Row
    d = mysql_adapter.connect_mysql(dst_db_name)
    stats = {"tables": 0, "rows": 0, "skipped": []}
    try:
        for tbl in _sqlite_tables(s):
            dst_cols = _mysql_columns(d, tbl)
            if not dst_cols:
                continue
            src_cols = [r["name"] for r in s.execute(f"PRAGMA table_info(`{tbl}`)").fetchall()]
            cols = [c for c in dst_cols if c in src_cols]
            if not cols:
                continue
            dst_cnt = int(d.execute(f"SELECT COUNT(*) FROM `{tbl}`").fetchone()[0] or 0)
            if dst_cnt and not overwrite:
                stats["skipped"].append(f"{tbl}({dst_cnt})")
                continue
            if dst_cnt and overwrite:
                d.execute(f"DELETE FROM `{tbl}`")
            rows = s.execute(f"SELECT {', '.join('`' + c + '`' for c in cols)} FROM `{tbl}`").fetchall()
            if rows:
                ph = ", ".join(["%s"] * len(cols))
                sql = (f"INSERT INTO `{tbl}` ({', '.join('`' + c + '`' for c in cols)}) "
                       f"VALUES ({ph})")
                d.executemany(sql, [tuple(r[c] for c in cols) for r in rows])
            d.commit()
            stats["tables"] += 1
            stats["rows"] += len(rows)
    finally:
        s.close()
        d.close()
    return stats


def main(argv=None):
    ap = argparse.ArgumentParser(description="迁移 AutoLeads AI 的 SQLite 数据到 MySQL")
    ap.add_argument("--sqlite-dir", default=DEFAULT_DATA_DIR, help="SQLite 数据目录，默认 backend/data")
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--user", default=None)
    ap.add_argument("--password", default=None)
    ap.add_argument("--database", default=None)
    ap.add_argument("--prefix", default=None)
    ap.add_argument("--overwrite", action="store_true", help="清空目标表后重新导入（默认非空跳过）")
    ap.add_argument("--no-seed", action="store_true", help="不创建默认企业（仅迁移已有 SQLite 数据时使用）")
    args = ap.parse_args(argv)

    overrides = dict(host=args.host, port=args.port, user=args.user, password=args.password,
                     database=args.database, prefix=args.prefix)
    try:
        info = mysql_init.init_mysql(seed=not args.no_seed, **overrides)
        master_sqlite = os.path.join(args.sqlite_dir, "master.db")
        total = {"tables": 0, "rows": 0}
        if os.path.isfile(master_sqlite):
            st = _copy_db(master_sqlite, info["master"], overwrite=args.overwrite)
            total["tables"] += st["tables"]
            total["rows"] += st["rows"]
            print(f"主库迁移：{st['tables']} 表 / {st['rows']} 行"
                  + (f"，跳过非空表：{', '.join(st['skipped'])}" if st["skipped"] else ""))
        m = mysql_adapter.connect_mysql(info["master"])
        tid_rows = m.execute("SELECT id, code FROM tenants ORDER BY id").fetchall()
        m.close()
        tenants_dir = os.path.join(args.sqlite_dir, "tenants")
        for r in tid_rows:
            src = os.path.join(tenants_dir, f"tenant_{r['id']}.db")
            if not os.path.isfile(src):
                continue
            dst = mysql_adapter.tenant_database(r["id"])
            st = _copy_db(src, dst, overwrite=args.overwrite)
            total["tables"] += st["tables"]
            total["rows"] += st["rows"]
            print(f"租户 {r['code']} → {dst}：{st['tables']} 表 / {st['rows']} 行"
                  + (f"，跳过非空表：{', '.join(st['skipped'])}" if st["skipped"] else ""))
        print(f"[完成] 共迁移 {total['tables']} 表 / {total['rows']} 行。")
    except Exception as e:
        print(f"[失败] 迁移未完成：{e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
