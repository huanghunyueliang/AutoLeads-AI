# -*- coding: utf-8 -*-
"""一键恢复默认账号并重新开启「首次登录必须修改密码」。

用法：
  - 双击项目根目录 reset-admin.bat
  - 或 python backend/reset_admin.py

行为：
  1. 平台超级管理员恢复为 superadmin / 123456（AL_SUPER_PASSWORD 可覆盖）；
  2. 每个企业租户的管理员恢复初始密码 123456（AL_DEFAULT_PASSWORD 可覆盖），
     保留该企业现有管理员用户名，若该租户还没有管理员账号则补建 admin；
  3. 以上账号 must_change_pw 全部置 1，下次登录强制改密；
  4. 清空全部登录会话，所有已登录设备立即失效。
不影响线索、开发信、订单等任何业务数据。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app import auth, db  # noqa: E402


def reset_admin():
    db.init_db()
    m = db.master_connect()
    now = db.now()
    try:
        # 1) 平台超管
        row = m.execute("SELECT id FROM users WHERE tenant_id=0 AND username=?", (auth.SUPER_USERNAME,)).fetchone()
        if row:
            m.execute("UPDATE users SET password_hash=?,role='superadmin',must_change_pw=1,updated_at=? WHERE id=?",
                      (auth.hash_password(auth.DEFAULT_SUPER_PASSWORD), now, row["id"]))
        else:
            m.execute("DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE tenant_id=0)")
            m.execute("DELETE FROM users WHERE tenant_id=0")
            m.execute(
                "INSERT INTO users(tenant_id,username,password_hash,role,display_name,must_change_pw,created_at,updated_at) "
                "VALUES(0,?,?,'superadmin','平台管理员',1,?,?)",
                (auth.SUPER_USERNAME, auth.hash_password(auth.DEFAULT_SUPER_PASSWORD), now, now))
        # 2) 各企业管理员
        tenants = m.execute("SELECT id,code,name FROM tenants ORDER BY id").fetchall()
        for t in tenants:
            admins = m.execute("SELECT id,username FROM users WHERE tenant_id=? AND role='admin' ORDER BY id",
                               (t["id"],)).fetchall()
            if admins:
                target = admins[0]
                m.execute("UPDATE users SET password_hash=?,must_change_pw=1,updated_at=? WHERE id=?",
                          (auth.hash_password(auth.DEFAULT_PASSWORD), now, target["id"]))
                uname = target["username"]
            else:
                uname = auth.DEFAULT_USERNAME
                exist = m.execute("SELECT id FROM users WHERE tenant_id=? AND username=?", (t["id"], uname)).fetchone()
                if exist:
                    m.execute("UPDATE users SET password_hash=?,role='admin',must_change_pw=1,updated_at=? WHERE id=?",
                              (auth.hash_password(auth.DEFAULT_PASSWORD), now, exist["id"]))
                else:
                    m.execute(
                        "INSERT INTO users(tenant_id,username,password_hash,role,display_name,must_change_pw,created_at,updated_at) "
                        "VALUES(?,?,?,'admin','企业管理员',1,?,?)",
                        (t["id"], uname, auth.hash_password(auth.DEFAULT_PASSWORD), now, now))
            print(f"  企业 [{t['code']}] {t['name']} -> 管理员 {uname} / {auth.DEFAULT_PASSWORD}")
        m.execute("DELETE FROM sessions")
        m.commit()
    finally:
        m.close()

    print("已恢复默认账号：")
    print("  数据目录    :", db.DATA_DIR)
    print("  平台超管    :", auth.SUPER_USERNAME, "/", auth.DEFAULT_SUPER_PASSWORD, "（登录页企业代码留空）")
    print("  企业管理员  : admin /", auth.DEFAULT_PASSWORD, "（登录页填写对应企业代码；单个企业时也可留空）")
    print("  状态        : 以上账号首次登录必须修改密码；所有旧登录会话已失效")
    print("提示：修改后的新密码不会因为重启丢失；再次运行 reset-admin.bat 才会恢复默认。")


if __name__ == "__main__":
    reset_admin()
