"""
创建或恢复第一个管理员账号

新库里没有启用的管理员：公开注册只会建出待审批账号，审批又要管理员来做，没人能登录。
用这个脚本建第一个管理员；用户名已存在时把它提成管理员并启用（密码只在 --reset-password 时重置）。

用法:
  cd /path/to/project
  source .venv/bin/activate
  ADMIN_PASSWORD='...' PYTHONPATH=src/Backend python scripts/create_admin.py --username admin --email admin@example.com

密码从环境变量 ADMIN_PASSWORD 读，没设就交互式询问（不回显）；不能写在命令行参数里（会留在 shell 历史
和进程列表里），脚本也不会把它打印出来。
"""

import argparse
import getpass
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src', 'Backend'))

from app.core.database import Base, engine, SessionLocal  # noqa: E402
import app.models  # noqa: E402,F401  建表前要把所有模型注册到 Base.metadata
from app.models.warehouse_config import WarehouseConfig  # noqa: E402,F401
from app.services.account_service import ensure_admin  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="创建第一个管理员，或把已有账号提成管理员并启用")
    parser.add_argument("--username", required=True, help="用户名（3-50 位字母、数字、汉字和 _ . -）")
    parser.add_argument("--email", required=True, help="邮箱（账号已存在时只校验，不改）")
    parser.add_argument("--reset-password", action="store_true", help="用户名已存在时也重置密码")
    args = parser.parse_args()

    password = os.environ.get("ADMIN_PASSWORD")
    if not password:
        try:
            password = getpass.getpass("管理员密码（8 位以上，不回显）: ")
        except EOFError:
            # 没有终端、stdin 也读不到内容（CI、stdin 重定向到 /dev/null）：说明原因，不要吐一屏 traceback
            print(file=sys.stderr)
            print("错误：没有设置 ADMIN_PASSWORD，也无法从终端读取密码", file=sys.stderr)
            return 1

    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    try:
        try:
            user = ensure_admin(db, args.username, args.email, password, reset_password=args.reset_password)
        except ValueError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return 1
        print(f"username={user.username} role={user.role} is_active={user.is_active}")
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
