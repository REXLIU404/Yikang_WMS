import asyncio
import os
import sys
import threading
import time
import unittest
from contextlib import contextmanager
from unittest.mock import patch
from datetime import datetime
from importlib import reload
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_PATH = PROJECT_ROOT / "src" / "Backend"
if str(BACKEND_PATH) not in sys.path:
    sys.path.append(str(BACKEND_PATH))

# 强制使用测试数据库
TEST_DB_URL = "sqlite:///./tests/test_api.db"
os.environ["DATABASE_URL"] = TEST_DB_URL
# RAG 强制离线档位：TF-IDF 检索 + 抽取式回答，测试绝不调用外部模型
os.environ["RAG_EMBEDDING"] = "tfidf"
os.environ["RAG_GENERATE"] = "off"

import app.core.config as config_module
reload(config_module)  # type: ignore
from app.core.config import settings  # type: ignore

import app.core.database as database_module
reload(database_module)  # type: ignore
from app.core.database import Base, engine, SessionLocal  # type: ignore
from sqlalchemy import event
from sqlalchemy.exc import OperationalError as SQLAlchemyOperationalError

from app.core.security import get_password_hash
from app.models.product import Product, ProductCategory
from app.models.inventory import Warehouse, Inventory
from app.models.sales import Distributor, SalesOrder
from app.models.user import User

Base.metadata.drop_all(bind=engine)
Base.metadata.create_all(bind=engine)

from httpx import ASGITransport, AsyncClient
from app.main import app


class APITestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.transport = ASGITransport(app=app)
        cls.base_url = "http://testserver"
        cls._seed_database()

    @classmethod
    def tearDownClass(cls) -> None:
        database_module.engine.dispose()

    @classmethod
    def _seed_database(cls) -> None:
        session = SessionLocal()
        try:
            category = ProductCategory(name="电子产品", description="高频出库类目")
            session.add(category)
            session.flush()

            product = Product(
                name="iPhone 14 Pro",
                sku="APPL-IP14P-256",
                price=9999.0,
                cost=6999.0,
                description="旗舰手机",
                category_id=category.id,
            )
            session.add(product)
            session.flush()

            warehouse = Warehouse(name="A 仓", location="上海", capacity=1000)
            session.add(warehouse)
            session.flush()

            inventory = Inventory(product_id=product.id, warehouse_id=warehouse.id, quantity=25, reserved_quantity=5)
            session.add(inventory)

            distributor = Distributor(
                name="环球科技供应商",
                contact_person="李女士",
                phone="13800010001",
                region="华北美区",
            )
            session.add(distributor)
            session.flush()

            sales_order = SalesOrder(
                order_code="SO-1001",
                distributor_id=distributor.id,
                product_id=product.id,
                product_name=product.name,
                quantity=10,
                unit_price=9999.0,
                total_value=99990.0,
                order_date=datetime(2024, 7, 15),
            )
            session.add(sales_order)

            user = User(
                username="manager",
                email="manager@example.com",
                phone="13800019999",
                hashed_password=get_password_hash("secret"),
                is_active=True,
            )
            session.add(user)

            admin = User(
                username="boss",
                email="boss@example.com",
                phone="13800018888",
                hashed_password=get_password_hash("secret"),
                is_active=True,
                role="admin",
            )
            session.add(admin)

            session.commit()
        finally:
            session.close()

    def setUp(self) -> None:
        # 注意：用户名叫 manager，但 role 是默认的 staff
        self.auth_headers = self._login("manager")

    def _login(self, username: str) -> dict:
        response = self._request(
            "post",
            "/api/v1/auth/login",
            data={"username": username, "password": "secret"},
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
        return {"Authorization": f"Bearer {response.json()['access_token']}"}

    def test_login_returns_token(self):
        response = self._request(
            "post",
            "/api/v1/auth/login",
            data={"username": "manager", "password": "secret"},
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("access_token", response.json())

    def test_register_ignores_client_supplied_role(self):
        response = self._request(
            "post",
            "/api/v1/auth/register",
            json={
                "username": "newcomer",
                "email": "newcomer@example.com",
                "password": "longenough1",
                "role": "admin",
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["role"], "staff")

    def test_register_rejects_blank_or_weak_input(self):
        good = {"username": "someone", "email": "someone@example.com", "password": "longenough1"}
        bad_payloads = {
            "空用户名": {**good, "username": ""},
            "用户名太短": {**good, "username": "ab"},
            "用户名含空格": {**good, "username": "a b c"},
            "空密码": {**good, "password": ""},
            "密码太短": {**good, "password": "1234567"},
            "邮箱格式错误": {**good, "email": "not-an-email"},
            "手机号过长": {**good, "phone": "1" * 21},
            # 看不见的字符能注册出和 "admin" 长得一模一样的用户名
            "用户名含零宽字符": {**good, "username": "some\u200bone"},
            "用户名含方向控制符": {**good, "username": "admin\u202e"},
            "用户名含表情": {**good, "username": "boss😀"},
            # bcrypt 只用前 72 个字节，后面的部分会被悄悄忽略
            "密码超过 72 字节": {**good, "password": "a" * 73},
            "中文密码超过 72 字节": {**good, "password": "密" * 25},
        }
        for index, (case, payload) in enumerate(bad_payloads.items()):
            # 每个用例用不同邮箱：万一某条被误放行，也不会让后面的用例变成"邮箱已被注册"
            if payload["email"] == good["email"]:
                payload = {**payload, "email": f"case{index}@example.com"}
            with self.subTest(case=case):
                response = self._request("post", "/api/v1/auth/register", json=payload)
                self.assertEqual(response.status_code, 422, response.text)

    def test_register_accepts_chinese_username(self):
        response = self._request(
            "post",
            "/api/v1/auth/register",
            json={"username": "张三丰", "email": "zsf@example.com", "password": "longenough1"},
        )
        self.assertEqual(response.status_code, 200, response.text)

    def test_email_validation_errors_are_chinese_and_still_normalise(self):
        """浏览器放行、EmailStr 不认的邮箱（zhang@qq、a@b.local）以前回的是英文句子，前端原样显示。
        注册和管理员建号都要回中文；合法邮箱仍按 EmailStr 的规则规范化（域名小写）后存库。"""
        from app.schemas.user import _EMAIL

        admin = self._login("boss")
        for index, email in enumerate(("zhang@qq", "a@b.local")):
            for route, send in (
                ("注册", lambda payload: self._request("post", "/api/v1/auth/register", json=payload)),
                ("管理员建号", lambda payload: self._admin_create(payload, headers=admin)),
            ):
                with self.subTest(route=route, email=email):
                    payload = {"username": f"bademail{index}", "email": email, "password": "longenough1"}
                    response = send(payload)
                    self.assertEqual(response.status_code, 422, response.text)
                    messages = [error["msg"] for error in response.json()["detail"] if error["loc"][-1] == "email"]
                    self.assertEqual(len(messages), 1, response.text)
                    self.assertIn("邮箱格式不正确", messages[0])
                    self.assertNotIn("valid email", messages[0])
                    self.assertIsNone(self._account(payload["username"]))

        mixed = "Mixed.Case@EXAMPLE.COM"
        expected = _EMAIL.validate_python(mixed)
        self.assertNotEqual(expected, mixed)  # 确认这个例子真的会被规范化
        response = self._register("mixedcase", email=mixed)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["email"], expected)
        session = SessionLocal()
        try:
            self.assertEqual(session.query(User.email).filter(User.username == "mixedcase").scalar(), expected)
        finally:
            session.close()
        created = self._admin_create(
            {"username": "mixedcase2", "email": "Other.Case@EXAMPLE.COM", "password": "longenough1"}, headers=admin
        )
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(created.json()["email"], _EMAIL.validate_python("Other.Case@EXAMPLE.COM"))

    def _register_and_login(self, username: str) -> dict:
        account = {"username": username, "email": f"{username}@example.com", "password": "longenough1"}
        response = self._request("post", "/api/v1/auth/register", json=account)
        self.assertEqual(response.status_code, 200)
        # 新注册的账号要管理员审批后才能登录
        self._approve_ok(response.json()["id"])
        token = self._request(
            "post",
            "/api/v1/auth/login",
            data={"username": username, "password": "longenough1"},
            headers={"content-type": "application/x-www-form-urlencoded"},
        ).json()["access_token"]
        return {"Authorization": f"Bearer {token}"}

    def test_profile_update_cannot_rename_to_lookalike_username(self):
        """注册时挡住了的用户名，也不能通过"修改个人资料"改出来。"""
        headers = self._register_and_login("renamer")
        response = self._request(
            "put", "/api/v1/users/me", json={"username": "admin‮"}, headers=headers
        )
        self.assertEqual(response.status_code, 422, response.text)

        # 不改用户名、只改别的字段时，照常保存
        response = self._request(
            "put", "/api/v1/users/me", json={"username": "renamer", "full_name": "改名测试"}, headers=headers
        )
        self.assertEqual(response.status_code, 200, response.text)

    def test_token_follows_the_account_not_the_username(self):
        """令牌认账号（id）不认用户名：改名后旧令牌还是自己；别人后来用上自己的旧名字，
        自己的令牌也不会变成别人的账号（以前 sub 存用户名，令牌 24 小时内会"跟着名字走"）。"""
        from app.core.security import create_access_token

        headers = self._register_and_login("tokenowner")
        owner_id = self._my_id(headers)
        response = self._request("put", "/api/v1/users/me", json={"username": "tokenowner2"}, headers=headers)
        self.assertEqual(response.status_code, 200, response.text)

        me = self._request("get", "/api/v1/users/me", headers=headers)
        self.assertEqual(me.status_code, 200, me.text)
        self.assertEqual((me.json()["id"], me.json()["username"]), (owner_id, "tokenowner2"))

        # 有人用上了旧名字（邮箱不同：原账号的邮箱还在用）
        account = {"username": "tokenowner", "email": "newcomer-token@example.com", "password": "longenough1"}
        response = self._request("post", "/api/v1/auth/register", json=account)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotEqual(response.json()["id"], owner_id)
        me = self._request("get", "/api/v1/users/me", headers=headers)
        self.assertEqual(me.json()["id"], owner_id)

        # 旧格式（sub=用户名）的令牌不再认：升级后大家重新登录一次
        legacy = create_access_token({"sub": "manager"})
        response = self._request("get", "/api/v1/users/me", headers={"Authorization": f"Bearer {legacy}"})
        self.assertEqual(response.status_code, 401, response.text)

    def test_change_password_rejects_passwords_longer_than_72_bytes(self):
        account = {"username": "longpw", "email": "longpw@example.com", "password": "longenough1"}
        response = self._request("post", "/api/v1/auth/register", json=account)
        self.assertEqual(response.status_code, 200)
        self._approve_ok(response.json()["id"])
        token = self._request(
            "post",
            "/api/v1/auth/login",
            data={"username": "longpw", "password": "longenough1"},
            headers={"content-type": "application/x-www-form-urlencoded"},
        ).json()["access_token"]

        response = self._request(
            "post",
            "/api/v1/users/me/change-password",
            json={"current_password": "longenough1", "new_password": "a" * 73},
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(response.status_code, 422, response.text)

    # --- 注册审批与管理员建号 ---

    PENDING_LOGIN_DETAIL = "账号还没有通过管理员审批，或已被停用，请联系管理员"
    RACE_DUPLICATE_DETAIL = "用户名、邮箱或手机号已被使用"

    def _register(self, username: str, **fields):
        account = {"username": username, "email": f"{username}@example.com", "password": "longenough1", **fields}
        return self._request("post", "/api/v1/auth/register", json=account)

    def _password_login(self, username: str, password: str = "longenough1"):
        return self._request(
            "post",
            "/api/v1/auth/login",
            data={"username": username, "password": password},
            headers={"content-type": "application/x-www-form-urlencoded"},
        )

    def _approve(self, user_id: int, body=None, headers=None):
        kwargs = {} if body is None else {"json": body}
        return self._request(
            "post", f"/api/v1/users/{user_id}/approve", headers=headers or self._login("boss"), **kwargs
        )

    def _approve_ok(self, user_id: int) -> None:
        response = self._approve(user_id)
        self.assertEqual(response.status_code, 200, response.text)

    def _reject(self, user_id: int, headers=None):
        return self._request("post", f"/api/v1/users/{user_id}/reject", headers=headers or self._login("boss"))

    def _admin_create(self, payload: dict, headers=None):
        return self._request("post", "/api/v1/users/", json=payload, headers=headers or self._login("boss"))

    def _list_users(self, query: str = "") -> list:
        response = self._request("get", f"/api/v1/users/?limit=1000{query}", headers=self._login("boss"))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _account(self, username: str):
        """直接查库：(role, is_active)；账号不存在时为 None。"""
        session = SessionLocal()
        try:
            row = session.query(User.role, User.is_active).filter(User.username == username).first()
            return None if row is None else (row.role, row.is_active)
        finally:
            session.close()

    def _approval_notifications(self, user_id: int, *, unread_only: bool) -> list:
        """直接查库：某人收到的注册审批提醒（不受通知接口分页限制）。"""
        from app.models.notification import Notification

        session = SessionLocal()
        try:
            query = session.query(Notification).filter(
                Notification.user_id == user_id,
                Notification.notification_type == "approval",
                Notification.reference_type == "user",
            )
            if unread_only:
                query = query.filter(Notification.is_read == False)  # noqa: E712
            return [(row.id, row.reference_id, row.title, row.message) for row in query.order_by(Notification.id)]
        finally:
            session.close()

    def _notification_is_read(self, notification_id: int) -> bool:
        from app.models.notification import Notification

        session = SessionLocal()
        try:
            return bool(session.query(Notification.is_read).filter(Notification.id == notification_id).scalar())
        finally:
            session.close()

    def _mark_notification_read(self, notification_id: int) -> None:
        from app.models.notification import Notification

        session = SessionLocal()
        try:
            session.query(Notification).filter(Notification.id == notification_id).update({"is_read": True})
            session.commit()
        finally:
            session.close()

    def _pending_looking_ids(self) -> set:
        """直接查库：看起来是待审批注册申请的账号（没启用、角色是 staff 或 NULL、没有头像）。"""
        from sqlalchemy import or_

        session = SessionLocal()
        try:
            rows = session.query(User.id).filter(
                User.is_active.isnot(True), or_(User.role == "staff", User.role.is_(None)), User.avatar_url.is_(None)
            )
            return {row.id for row in rows}
        finally:
            session.close()

    def test_registration_creates_a_pending_staff_account(self):
        """公开注册只建待审批（停用）的 staff 账号：请求体里自带的 role、is_active 都不算数。"""
        response = self._register("pendingone", role="admin", is_active=True, is_superuser=True)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual((body["role"], body["is_active"], body["is_superuser"]), ("staff", False, False))
        self.assertEqual(self._account("pendingone"), ("staff", False))

    def test_pending_account_logs_in_only_after_approval(self):
        """密码对但没审批：400 并说明原因。密码错：和以前一样是 401，不透露账号在等审批。"""
        user_id = self._register("pendinglogin").json()["id"]

        response = self._password_login("pendinglogin")
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json()["detail"], self.PENDING_LOGIN_DETAIL)

        for username in ("pendinglogin", "nosuchaccount"):
            with self.subTest(username=username):
                response = self._password_login(username, "wrongpassword")
                self.assertEqual(response.status_code, 401, response.text)
                self.assertEqual(response.json(), {"detail": "Incorrect username or password"})
                self.assertEqual(response.headers["www-authenticate"], "Bearer")

        approved = self._approve(user_id)
        self.assertEqual(approved.status_code, 200, approved.text)
        body = approved.json()
        self.assertEqual((body["id"], body["is_active"], body["role"]), (user_id, True, "staff"))

        response = self._password_login("pendinglogin")
        self.assertEqual(response.status_code, 200, response.text)
        headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
        self.assertEqual(self._my_id(headers), user_id)

    def test_approval_applies_the_optional_role(self):
        cases = (
            ("不带请求体", None, "staff"),
            ("空对象", {}, "staff"),
            ("role 为 null", {"role": None}, "staff"),
            ("仓库管理员", {"role": "manager"}, "manager"),
            ("测试员", {"role": "tester"}, "tester"),
            ("管理员", {"role": "admin"}, "admin"),
        )
        for index, (case, body, role) in enumerate(cases):
            with self.subTest(case=case):
                username = f"approverole{index}"
                user_id = self._register(username).json()["id"]
                response = self._approve(user_id, body)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual((response.json()["role"], response.json()["is_active"]), (role, True))

                login = self._password_login(username)
                self.assertEqual(login.status_code, 200, login.text)
                me = self._request(
                    "get", "/api/v1/users/me", headers={"Authorization": f"Bearer {login.json()['access_token']}"}
                )
                self.assertEqual(me.json()["role"], role)

    def test_approving_an_active_account_is_a_conflict(self):
        user_id = self._register("approvetwice").json()["id"]
        self._approve_ok(user_id)
        again = self._approve(user_id, {"role": "admin"})
        self.assertEqual(again.status_code, 409, again.text)
        self.assertEqual(again.json()["detail"], "该账号已经启用，不需要审批")
        # 重复审批不能顺手把角色改掉
        self.assertEqual(self._account("approvetwice"), ("staff", True))

        response = self._approve(self._my_id(self.auth_headers))
        self.assertEqual(response.status_code, 409, response.text)

    def test_approve_and_reject_unknown_accounts_are_404(self):
        for action in ("approve", "reject"):
            with self.subTest(action=action):
                response = self._request("post", f"/api/v1/users/987654/{action}", headers=self._login("boss"))
                self.assertEqual(response.status_code, 404, response.text)
                self.assertEqual(response.json()["detail"], "用户不存在")

    def test_account_management_routes_are_admin_only(self):
        user_id = self._register("guardedpending").json()["id"]
        new_account = {
            "username": "sneakyadmin",
            "email": "sneakyadmin@example.com",
            "password": "longenough1",
            "role": "admin",
        }
        routes = (
            ("get", "/api/v1/users/", {}),
            ("get", "/api/v1/users/?is_active=false", {}),
            ("post", "/api/v1/users/", {"json": new_account}),
            ("post", f"/api/v1/users/{user_id}/approve", {}),
            ("post", f"/api/v1/users/{user_id}/approve", {"json": {"role": "admin"}}),
            ("post", f"/api/v1/users/{user_id}/reject", {}),
        )
        callers = (("staff", self.auth_headers, 403), ("anonymous", {}, 401))
        for method, path, kwargs in routes:
            for caller, headers, expected in callers:
                with self.subTest(method=method, path=path, body=kwargs.get("json"), caller=caller):
                    response = self._request(method, path, headers=headers, **kwargs)
                    self.assertEqual(response.status_code, expected, response.text)
        self.assertEqual(self._account("guardedpending"), ("staff", False))
        self.assertIsNone(self._account("sneakyadmin"))

    def test_unknown_roles_are_rejected(self):
        user_id = self._register("badrolepending").json()["id"]
        for role in ("superadmin", "Admin", "", 1):
            with self.subTest(role=role):
                response = self._approve(user_id, {"role": role})
                self.assertEqual(response.status_code, 422, response.text)
                new_account = {"username": "badrolenew", "email": "badrolenew@example.com", "password": "longenough1"}
                response = self._admin_create({**new_account, "role": role})
                self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self._account("badrolepending"), ("staff", False))
        self.assertIsNone(self._account("badrolenew"))

    def test_user_list_filters_by_activation_state(self):
        pending_id = self._register("listpending").json()["id"]
        everyone = self._list_users()
        pending = self._list_users("&is_active=false")
        active = self._list_users("&is_active=true")

        def ids(rows):
            return [row["id"] for row in rows]

        for rows in (everyone, pending, active):
            self.assertEqual(ids(rows), sorted(ids(rows)))
        self.assertIn(pending_id, ids(pending))
        self.assertNotIn(pending_id, ids(active))
        self.assertTrue(all(row["is_active"] is False for row in pending))
        self.assertTrue(all(row["is_active"] is True for row in active))
        self.assertTrue({"boss", "manager"} <= {row["username"] for row in active})
        self.assertEqual(sorted(ids(pending) + ids(active)), ids(everyone))

        # 分页参数照旧：在筛选、排序之后生效
        response = self._request(
            "get", "/api/v1/users/?is_active=false&skip=1&limit=1", headers=self._login("boss")
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(ids(response.json()), ids(pending)[1:2])

    def test_rejecting_deletes_the_pending_account_and_frees_its_name(self):
        from app.models.notification import Notification

        user_id = self._register("rejectme").json()["id"]
        # 账号自己的通知不算业务记录，不能挡住拒绝
        session = SessionLocal()
        try:
            session.add(Notification(user_id=user_id, title="t", message="m", notification_type="system"))
            session.commit()
        finally:
            session.close()

        response = self._reject(user_id)
        self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual(response.content, b"")
        self.assertIsNone(self._account("rejectme"))
        self.assertNotIn(user_id, [row["id"] for row in self._list_users()])
        self.assertEqual(self._password_login("rejectme").status_code, 401)
        self.assertEqual(self._reject(user_id).status_code, 404)

        # 用户名和邮箱都空出来了
        again = self._register("rejectme")
        self.assertEqual(again.status_code, 200, again.text)
        self.assertFalse(again.json()["is_active"])

    def test_rejecting_an_active_account_is_refused(self):
        response = self._reject(self._my_id(self.auth_headers))
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"], "只能拒绝待审批的账号")
        self.assertEqual(self._password_login("manager", "secret").status_code, 200)

        user_id = self._register("approvedkeep").json()["id"]
        self._approve_ok(user_id)
        self.assertEqual(self._reject(user_id).status_code, 409)
        self.assertEqual(self._password_login("approvedkeep").status_code, 200)

    def test_reject_keeps_accounts_that_have_records(self):
        """手工停用的老账号可能已有业务记录，MySQL 的外键不让删：回 409 而不是 500，账号原样保留。"""
        from sqlalchemy.exc import IntegrityError
        from sqlalchemy.orm import Query, Session

        user_id = self._register("hasrecords").json()["id"]
        admin = self._login("boss")
        error = IntegrityError("DELETE FROM users", {}, Exception("FOREIGN KEY constraint failed"))
        # 删除是条件式的批量 DELETE（Query.delete，当场执行），提交是 Session.commit
        for target, step in ((Query, "delete"), (Session, "commit")):
            with self.subTest(step=step):
                with patch.object(target, step, side_effect=error):
                    response = self._reject(user_id, headers=admin)
                self.assertEqual(response.status_code, 409, response.text)
                self.assertEqual(response.json()["detail"], "该账号已有业务记录，不能删除")
                self.assertEqual(self._account("hasrecords"), ("staff", False))
        self.assertEqual(self._reject(user_id, headers=admin).status_code, 204)

    def test_admin_creates_active_accounts(self):
        response = self._admin_create(
            {
                "username": "createdmgr",
                "email": "createdmgr@example.com",
                "password": "longenough1",
                "phone": "13900000001",
                "full_name": "新经理",
                "role": "manager",
                "is_active": False,
                "is_superuser": True,
            }
        )
        self.assertEqual(response.status_code, 201, response.text)
        body = response.json()
        self.assertEqual(
            (body["username"], body["role"], body["is_active"], body["is_superuser"], body["phone"], body["full_name"]),
            ("createdmgr", "manager", True, False, "13900000001", "新经理"),
        )
        login = self._password_login("createdmgr")
        self.assertEqual(login.status_code, 200, login.text)
        me = self._request(
            "get", "/api/v1/users/me", headers={"Authorization": f"Bearer {login.json()['access_token']}"}
        )
        self.assertEqual((me.json()["id"], me.json()["role"]), (body["id"], "manager"))

        response = self._admin_create(
            {"username": "createdstaff", "email": "createdstaff@example.com", "password": "longenough1"}
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual((response.json()["role"], response.json()["is_active"]), ("staff", True))

    def test_registration_and_admin_create_reject_duplicates(self):
        base = {"username": "dupcheck", "email": "dupcheck@example.com", "password": "longenough1"}
        cases = {
            "用户名已被使用": {**base, "username": "manager"},
            "邮箱已被注册": {**base, "email": "boss@example.com"},
            "手机号已被注册": {**base, "phone": "13800019999"},
        }
        admin = self._login("boss")
        for detail, payload in cases.items():
            for route in ("register", "admin"):
                with self.subTest(detail=detail, route=route):
                    if route == "register":
                        response = self._request("post", "/api/v1/auth/register", json=payload)
                    else:
                        response = self._admin_create(payload, headers=admin)
                    self.assertEqual(response.status_code, 400, response.text)
                    self.assertEqual(response.json()["detail"], detail)
        self.assertIsNone(self._account("dupcheck"))

    def test_admin_create_validates_like_registration(self):
        good = {"username": "validnew", "email": "validnew@example.com", "password": "longenough1"}
        bad_payloads = {
            "密码太短": {**good, "password": "1234567"},
            "密码超过 72 字节": {**good, "password": "a" * 73},
            "中文密码超过 72 字节": {**good, "password": "密" * 25},
            "密码含空字符": {**good, "password": "longenough\x00"},
            "用户名太短": {**good, "username": "ab"},
            "用户名含方向控制符": {**good, "username": "admin‮"},
            "用户名含零宽字符": {**good, "username": "bo​ss"},
            "邮箱格式错误": {**good, "email": "not-an-email"},
            "手机号过长": {**good, "phone": "1" * 21},
            "全名过长": {**good, "full_name": "名" * 101},
        }
        admin = self._login("boss")
        for case, payload in bad_payloads.items():
            with self.subTest(case=case):
                response = self._admin_create(payload, headers=admin)
                self.assertEqual(response.status_code, 422, response.text)
        self.assertIsNone(self._account("validnew"))
        self.assertIsNone(self._account("admin‮"))

    def test_duplicates_that_slip_past_the_prechecks_are_400_not_500(self):
        """两个请求同时注册同一个用户名：查重都没查到，提交时才撞上唯一约束，也要回 400 而不是 500。"""
        from app.crud.user import user as user_crud

        payloads = {
            "用户名": {"username": "manager", "email": "racer1@example.com", "password": "longenough1"},
            "邮箱": {"username": "racer2", "email": "manager@example.com", "password": "longenough1"},
        }
        admin = self._login("boss")  # 登录也要按用户名查人：先登录，再打补丁
        with patch.object(user_crud, "get_by_username", return_value=None), patch.object(
            user_crud, "get_by_email", return_value=None
        ):
            for field, payload in payloads.items():
                for route in ("register", "admin"):
                    with self.subTest(field=field, route=route):
                        if route == "register":
                            response = self._request("post", "/api/v1/auth/register", json=payload)
                        else:
                            response = self._admin_create(payload, headers=admin)
                        self.assertEqual(response.status_code, 400, response.text)
                        self.assertEqual(response.json()["detail"], self.RACE_DUPLICATE_DETAIL)
        self.assertIsNone(self._account("racer2"))

    def test_registration_notifies_each_active_admin_once_until_read(self):
        boss = self._login("boss")
        boss_id = self._my_id(boss)
        staff_id = self._my_id(self.auth_headers)
        # 别的测试也在注册：先把已有的提醒标成已读
        for headers in (boss, self.auth_headers):
            self.assertEqual(self._request("put", "/api/v1/notifications/read-all", headers=headers).status_code, 200)
        session = SessionLocal()
        try:
            dormant = User(
                username="dormantadmin",
                email="dormantadmin@example.com",
                hashed_password=get_password_hash("secret"),
                role="admin",
                is_active=False,
            )
            session.add(dormant)
            session.commit()
            dormant_id = dormant.id
        finally:
            session.close()

        flood = [self._register(f"floodreg{i}").json()["id"] for i in range(3)]
        rows = self._approval_notifications(boss_id, unread_only=True)
        self.assertEqual(len(rows), 1, rows)
        notification_id, reference_id, title, message = rows[0]
        self.assertEqual(reference_id, flood[0])
        self.assertEqual(title, "有新的注册申请待审批")
        self.assertEqual(message, "有用户提交了注册申请，请到「设置 → 用户管理」审批。")
        # 铃铛里看得到（未读、未过期）
        unread = self._request("get", "/api/v1/notifications/?unread_only=true", headers=boss).json()
        self.assertIn(notification_id, [item["id"] for item in unread])
        self.assertEqual(self._approval_notifications(staff_id, unread_only=False), [])
        self.assertEqual(self._approval_notifications(dormant_id, unread_only=False), [])

        # 读过之后，下一次注册再提醒一次
        response = self._request("put", f"/api/v1/notifications/{notification_id}/read", headers=boss)
        self.assertEqual(response.status_code, 200, response.text)
        later = self._register("floodreg3").json()["id"]
        rows = self._approval_notifications(boss_id, unread_only=True)
        self.assertEqual([row[1] for row in rows], [later])

    def test_registration_succeeds_when_notifying_admins_fails(self):
        from app.crud.notification import notification as notification_crud

        boss = self._login("boss")
        self.assertEqual(self._request("put", "/api/v1/notifications/read-all", headers=boss).status_code, 200)
        with patch.object(
            notification_crud, "create_with_expiry", side_effect=RuntimeError("通知表不可用")
        ) as failing, self.assertLogs("app.services.account_service", level="ERROR"):
            response = self._register("notifyfails")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(failing.called)
        self.assertFalse(response.json()["is_active"])
        self.assertEqual(self._account("notifyfails"), ("staff", False))

    def test_service_session_stays_usable_after_a_rollback(self):
        """建号撞上唯一约束、发提醒出错都会回滚：同一个会话之后要照常能查、能建号。

        接口测试测不出这一点（每个请求都是新会话），所以直接拿一个会话连着调服务函数。
        """
        from fastapi import HTTPException
        from app.crud.notification import notification as notification_crud
        from app.crud.user import user as user_crud
        from app.schemas.user import UserRegister
        from app.services.account_service import create_account, notify_admins_of_registration

        boss = self._login("boss")
        self.assertEqual(self._request("put", "/api/v1/notifications/read-all", headers=boss).status_code, 200)

        def account(username: str) -> UserRegister:
            return UserRegister(username=username, email=f"{username}@example.com", password="longenough1")

        db = SessionLocal()
        try:
            first = create_account(db, account("samesession1"), role="staff", is_active=False)
            # 绕过查重，让第二次建号在提交时撞上唯一约束
            with patch.object(user_crud, "get_by_username", return_value=None), patch.object(
                user_crud, "get_by_email", return_value=None
            ):
                with self.assertRaises(HTTPException) as caught:
                    create_account(db, account("samesession1"), role="staff", is_active=False)
            self.assertEqual((caught.exception.status_code, caught.exception.detail), (400, self.RACE_DUPLICATE_DETAIL))
            self.assertEqual(db.query(User).filter(User.username == "samesession1").count(), 1)
            second = create_account(db, account("samesession2"), role="staff", is_active=False)
            self.assertGreater(second.id, first.id)

            with patch.object(
                notification_crud, "create_with_expiry", side_effect=RuntimeError("通知表不可用")
            ) as failing, self.assertLogs("app.services.account_service", level="ERROR"):
                notify_admins_of_registration(db, second.id)
            self.assertTrue(failing.called)
            self.assertEqual(db.query(User).filter(User.id == second.id).count(), 1)
            third = create_account(db, account("samesession3"), role="staff", is_active=False)
            self.assertGreater(third.id, second.id)
        finally:
            db.close()
        self.assertEqual(self._account("samesession3"), ("staff", False))

    def test_expired_reminder_does_not_block_a_new_one(self):
        """过期的提醒铃铛里已经看不到，不能拿它挡住新的提醒：再注册要新建一条，铃铛里只列新的。"""
        from datetime import timedelta, timezone
        from app.models.notification import Notification

        boss = self._login("boss")
        boss_id = self._my_id(boss)
        self.assertEqual(self._request("put", "/api/v1/notifications/read-all", headers=boss).status_code, 200)

        first = self._register("expiredreg1").json()["id"]
        rows = self._approval_notifications(boss_id, unread_only=True)
        self.assertEqual([row[1] for row in rows], [first])
        first_notice = rows[0][0]
        # 过期的行 read-all 也碰不到（只标未过期的）：测试结束后标成已读，不留给别的测试
        self.addCleanup(self._mark_notification_read, first_notice)
        session = SessionLocal()
        try:
            session.query(Notification).filter(Notification.id == first_notice).update(
                {"expire_at": datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=1)}
            )
            session.commit()
        finally:
            session.close()

        second = self._register("expiredreg2").json()["id"]
        rows = self._approval_notifications(boss_id, unread_only=True)
        self.assertEqual([row[1] for row in rows], [first, second])
        unread = self._request("get", "/api/v1/notifications/?unread_only=true", headers=boss).json()
        self.assertEqual([item["id"] for item in unread], [rows[1][0]])

    def test_rejected_account_ids_are_never_reused(self):
        """SQLite 默认把删掉的最大 id 再分给下一行：被拒绝账号的旧令牌（认 id，24 小时有效）
        会变成下一个注册者的。users 表要带 AUTOINCREMENT，删过的 id 不再分配。"""
        from sqlalchemy import func
        from app.core.security import create_user_token

        first_id = self._register("idreusex").json()["id"]
        session = SessionLocal()
        try:
            self.assertEqual(session.query(func.max(User.id)).scalar(), first_id)
        finally:
            session.close()
        stale_token = {"Authorization": f"Bearer {create_user_token(first_id)}"}
        self.assertEqual(self._reject(first_id).status_code, 204)

        second_id = self._register("idreusey").json()["id"]
        self.assertGreater(second_id, first_id)
        self._approve_ok(second_id)
        response = self._request("get", "/api/v1/users/me", headers=stale_token)
        self.assertEqual(response.status_code, 401, response.text)

    def test_startup_warns_when_an_old_sqlite_users_table_lacks_autoincrement(self):
        """sqlite_autoincrement 只在建表时生效：已有的 SQLite 开发库会一直复用被删掉的 id。
        启动时看 users 表的建表语句，缺 AUTOINCREMENT 就记一条警告；新建的库不报；不是 SQLite 连都不连。"""
        from types import SimpleNamespace
        from sqlalchemy import create_engine, text
        from app.core.database import warn_if_sqlite_users_table_lacks_autoincrement

        old = create_engine("sqlite://")
        self.addCleanup(old.dispose)
        with old.begin() as conn:
            conn.execute(text("CREATE TABLE users (id INTEGER NOT NULL PRIMARY KEY, username VARCHAR(50))"))
        with self.assertLogs("app.core.database", level="WARNING") as logged:
            self.assertTrue(warn_if_sqlite_users_table_lacks_autoincrement(old))
        self.assertEqual(len(logged.records), 1, logged.output)
        self.assertIn("AUTOINCREMENT", logged.output[0])
        self.assertIn("seed_data.py", logged.output[0])

        fresh = create_engine("sqlite://")
        self.addCleanup(fresh.dispose)
        Base.metadata.create_all(bind=fresh)
        with self.assertNoLogs("app.core.database", level="WARNING"):
            self.assertFalse(warn_if_sqlite_users_table_lacks_autoincrement(fresh))
        # 还没建 users 表的库也不报：create_all 建出来的表自带 AUTOINCREMENT
        empty = create_engine("sqlite://")
        self.addCleanup(empty.dispose)
        with self.assertNoLogs("app.core.database", level="WARNING"):
            self.assertFalse(warn_if_sqlite_users_table_lacks_autoincrement(empty))

        # MySQL 本来就不复用 id：不是 SQLite 就直接返回，连都不连（这个地址上没有服务在听）
        try:
            mysql = create_engine("mysql+pymysql://u:p@127.0.0.1:9/x")
        except ModuleNotFoundError:  # 没装 pymysql：用桩子只测"按方言名判断"
            mysql = SimpleNamespace(dialect=SimpleNamespace(name="mysql"), connect=None, begin=None)
        else:
            self.addCleanup(mysql.dispose)
        refuse = AssertionError("不该连接 MySQL")
        with patch.object(mysql, "connect", side_effect=refuse), patch.object(
            mysql, "begin", side_effect=refuse
        ), self.assertNoLogs("app.core.database", level="WARNING"):
            self.assertFalse(warn_if_sqlite_users_table_lacks_autoincrement(mysql))

    def test_reject_refuses_accounts_that_are_referenced(self):
        """SQLite 不开外键检查：被业务表引用的账号要在删之前查出来，回 409，两边的记录都原样保留。"""
        from app.models.activity_log import ActivityLog
        from app.models.notification import Notification

        boss_id = self._my_id(self._login("boss"))
        cases = {
            "操作日志": lambda uid: ActivityLog(activity_type="inventory", action="入库", item_name="x", user_id=uid),
            "发出的通知": lambda uid: Notification(
                user_id=boss_id, sender_id=uid, title="t", message="m", notification_type="message"
            ),
        }
        for index, (case, make_row) in enumerate(cases.items()):
            with self.subTest(case=case):
                username = f"referenced{index}"
                user_id = self._register(username).json()["id"]
                session = SessionLocal()
                try:
                    row = make_row(user_id)
                    session.add(row)
                    session.commit()
                    row_id, model = row.id, type(row)
                finally:
                    session.close()

                response = self._reject(user_id)
                self.assertEqual(response.status_code, 409, response.text)
                self.assertEqual(response.json()["detail"], "该账号已有业务记录，不能删除")
                self.assertEqual(self._account(username), ("staff", False))
                session = SessionLocal()
                try:
                    self.assertIsNotNone(session.get(model, row_id))
                finally:
                    session.close()

    def test_reject_refuses_accounts_that_are_not_pending_registrations(self):
        """公开注册只建 staff，头像只有登录后才能上传：角色不是 staff、或有头像的停用账号
        都不是注册申请（是手工停用的老账号），不能删。"""
        session = SessionLocal()
        try:
            manager = User(
                username="disabledmgr",
                email="disabledmgr@example.com",
                hashed_password=get_password_hash("secret"),
                role="manager",
                is_active=False,
            )
            session.add(manager)
            session.commit()
            manager_id = manager.id
        finally:
            session.close()
        response = self._reject(manager_id)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"], "该账号不是待审批的注册申请（角色不是员工），不能删除")
        self.assertEqual(self._account("disabledmgr"), ("manager", False))

        user_id = self._register("hasavatar").json()["id"]
        session = SessionLocal()
        try:
            session.query(User).filter(User.id == user_id).update({"avatar_url": f"/static/avatars/{user_id}_0badf00d.jpg"})
            session.commit()
        finally:
            session.close()
        response = self._reject(user_id)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"], "该账号曾登录使用过，不是待审批的注册申请，不能删除")
        self.assertEqual(self._account("hasavatar"), ("staff", False))

    def test_approving_an_account_deleted_meanwhile_is_404_not_500(self):
        """读到行之后、提交之前被另一个请求删掉（SQLite 上 with_for_update 不加锁）：
        UPDATE 匹配 0 行，SQLAlchemy 抛 StaleDataError，要回 404 而不是 500。"""
        from app.api.v1 import users as users_module

        user_id = self._register("vanishes").json()["id"]
        original = users_module._lock_user

        def lock_then_lose_the_row(db, requested_id):
            user = original(db, requested_id)
            other = SessionLocal()
            try:
                other.query(User).filter(User.id == requested_id).delete()
                other.commit()
            finally:
                other.close()
            return user

        with patch.object(users_module, "_lock_user", side_effect=lock_then_lose_the_row):
            response = self._approve(user_id)
        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(response.json()["detail"], "用户不存在")
        self.assertIsNone(self._account("vanishes"))

    def test_rejecting_an_account_approved_meanwhile_is_409_and_keeps_it(self):
        """读到行之后、删除之前被另一个请求审批通过（SQLite 上 with_for_update 不加锁）：
        不能把一个刚启用的账号删掉。只删此刻仍是待审批注册申请的行，匹配 0 行就回 409，
        账号和它自己的通知原样保留。"""
        from app.api.v1 import users as users_module
        from app.models.notification import Notification

        user_id = self._register("approvedmeanwhile").json()["id"]
        session = SessionLocal()
        try:
            session.add(Notification(user_id=user_id, title="t", message="m", notification_type="system"))
            session.commit()
        finally:
            session.close()
        original = users_module._lock_user

        def lock_then_approve_elsewhere(db, requested_id):
            user = original(db, requested_id)
            other = SessionLocal()
            try:
                other.query(User).filter(User.id == requested_id).update({"is_active": True})
                other.commit()
            finally:
                other.close()
            return user

        with patch.object(users_module, "_lock_user", side_effect=lock_then_approve_elsewhere):
            response = self._reject(user_id)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"], "只能拒绝待审批的账号")
        self.assertEqual(self._account("approvedmeanwhile"), ("staff", True))
        session = SessionLocal()
        try:
            self.assertEqual(session.query(Notification).filter(Notification.user_id == user_id).count(), 1)
        finally:
            session.close()
        self.assertEqual(self._password_login("approvedmeanwhile").status_code, 200)

    def test_user_list_paging_parameters_are_bounded(self):
        """limit=-1 在 MySQL 上是语法错误（500），limit 太大会把整张表倒出来：越界的分页参数回 422。"""
        admin = self._login("boss")
        for query in ("limit=-1", "limit=0", "limit=1001", "skip=-1"):
            with self.subTest(query=query):
                response = self._request("get", f"/api/v1/users/?{query}", headers=admin)
                self.assertEqual(response.status_code, 422, response.text)
        response = self._request("get", "/api/v1/users/?skip=0&limit=1000", headers=admin)
        self.assertEqual(response.status_code, 200, response.text)

    def test_rows_with_null_is_active_are_treated_as_pending(self):
        """直接用 SQL 插的行 is_active、is_superuser、role 可能是 NULL（列默认值都在 Python 侧）：
        两个筛选都看不到它，不筛选的列表还会 500（UserInDB.is_active 是严格的 bool，role 是严格的 str）。
        按待审批的 staff 处理。"""
        from sqlalchemy import text

        session = SessionLocal()
        try:
            session.execute(
                text("INSERT INTO users (username, email, hashed_password, role) VALUES (:u, :e, :h, 'staff')"),
                {"u": "nullactive", "e": "nullactive@example.com", "h": get_password_hash("longenough1")},
            )
            # role 也是 NULL 的行
            session.execute(
                text("INSERT INTO users (username, email, hashed_password) VALUES (:u, :e, :h)"),
                {"u": "nullrole", "e": "nullrole@example.com", "h": get_password_hash("longenough1")},
            )
            session.commit()
            user_id = session.execute(text("SELECT id FROM users WHERE username = 'nullactive'")).scalar_one()
            null_role_id = session.execute(text("SELECT id FROM users WHERE username = 'nullrole'")).scalar_one()
        finally:
            session.close()
        self.assertEqual(self._account("nullactive"), ("staff", None))
        self.assertEqual(self._account("nullrole"), (None, None))

        pending = {row["id"]: row for row in self._list_users("&is_active=false")}
        self.assertIn(user_id, pending)
        self.assertEqual((pending[user_id]["is_active"], pending[user_id]["is_superuser"]), (False, False))
        self.assertEqual((pending[null_role_id]["role"], pending[null_role_id]["is_active"]), ("staff", False))
        everyone = {row["id"]: row for row in self._list_users()}
        self.assertIn(user_id, everyone)
        self.assertIs(everyone[user_id]["is_active"], False)
        self.assertEqual(everyone[null_role_id]["role"], "staff")
        active_ids = [row["id"] for row in self._list_users("&is_active=true")]
        self.assertNotIn(user_id, active_ids)
        self.assertNotIn(null_role_id, active_ids)

        response = self._password_login("nullactive")
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json()["detail"], self.PENDING_LOGIN_DETAIL)

        approved = self._approve(user_id)
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertEqual((approved.json()["is_active"], approved.json()["is_superuser"]), (True, False))
        self.assertEqual(self._password_login("nullactive").status_code, 200)
        self.assertEqual(self._account("nullactive"), ("staff", True))

        # role 为 NULL 的行：审批要补成 staff 并存下去，不能先提交了 is_active=True 再在返回时 500
        approved = self._approve(null_role_id)
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertEqual((approved.json()["role"], approved.json()["is_active"]), ("staff", True))
        self.assertEqual(self._account("nullrole"), ("staff", True))
        login = self._password_login("nullrole")
        self.assertEqual(login.status_code, 200, login.text)
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        me = self._request("get", "/api/v1/users/me", headers=headers)
        self.assertEqual(me.status_code, 200, me.text)
        self.assertEqual(me.json()["role"], "staff")
        # 启用之后 role 又被改回 NULL（直接改库）：当前用户信息也按 staff 返回，而不是 500
        session = SessionLocal()
        try:
            session.execute(text("UPDATE users SET role = NULL WHERE id = :id"), {"id": null_role_id})
            session.commit()
        finally:
            session.close()
        me = self._request("get", "/api/v1/users/me", headers=headers)
        self.assertEqual(me.status_code, 200, me.text)
        self.assertEqual(me.json()["role"], "staff")
        session = SessionLocal()
        try:
            session.execute(text("UPDATE users SET role = 'staff' WHERE id = :id"), {"id": null_role_id})
            session.commit()
        finally:
            session.close()

    def test_approving_marks_the_registration_reminder_read(self):
        """管理员在用户管理页审批完不点铃铛，提醒就一直未读，还会挡住下一次注册的提醒（每人最多一条未读）：
        审批之后把这个账号的提醒标成已读。还有别的账号在等审批时要再提醒一次（指向其中一个），
        不然铃铛归零、剩下的申请就没人想起来；都处理完了铃铛才真的归零。标已读出错也不影响审批。"""
        from sqlalchemy.orm import Query

        boss = self._login("boss")
        boss_id = self._my_id(boss)
        self.assertEqual(self._request("put", "/api/v1/notifications/read-all", headers=boss).status_code, 200)

        # 共享的测试库里别的测试也留着待审批账号；这里自己再留一个，保证"还有人在等审批"
        waiting = self._register("remindapprove0").json()["id"]
        rows = self._approval_notifications(boss_id, unread_only=True)
        self.assertEqual([row[1] for row in rows], [waiting])
        self._mark_notification_read(rows[0][0])

        first = self._register("remindapprove1").json()["id"]
        rows = self._approval_notifications(boss_id, unread_only=True)
        self.assertEqual([row[1] for row in rows], [first])
        first_notice = rows[0][0]

        self._approve_ok(first)
        self.assertTrue(self._notification_is_read(first_notice))
        # 还有账号在等审批：补一条新提醒（指向某个还在等的账号），仍然只有一条未读
        rows = self._approval_notifications(boss_id, unread_only=True)
        self.assertEqual(len(rows), 1, rows)
        self.assertNotEqual(rows[0][0], first_notice)
        self.assertNotEqual(rows[0][1], first)
        self.assertIn(rows[0][1], self._pending_looking_ids())
        self._mark_notification_read(rows[0][0])

        second = self._register("remindapprove2").json()["id"]
        rows = self._approval_notifications(boss_id, unread_only=True)
        self.assertEqual([(row[1], row[0] != first_notice) for row in rows], [(second, True)])

        with patch.object(Query, "update", side_effect=RuntimeError("通知表不可用")), self.assertLogs(
            "app.services.account_service", level="ERROR"
        ):
            self._approve_ok(second)
        self.assertEqual(self._account("remindapprove2"), ("staff", True))

    def test_rejecting_marks_the_registration_reminder_read(self):
        boss = self._login("boss")
        boss_id = self._my_id(boss)
        self.assertEqual(self._request("put", "/api/v1/notifications/read-all", headers=boss).status_code, 200)

        waiting = self._register("remindreject0").json()["id"]
        rows = self._approval_notifications(boss_id, unread_only=True)
        self.assertEqual([row[1] for row in rows], [waiting])
        self._mark_notification_read(rows[0][0])

        user_id = self._register("remindreject").json()["id"]
        rows = self._approval_notifications(boss_id, unread_only=True)
        self.assertEqual([row[1] for row in rows], [user_id])
        notice = rows[0][0]

        self.assertEqual(self._reject(user_id).status_code, 204)
        self.assertTrue(self._notification_is_read(notice))
        # 还有账号在等审批：补一条新提醒，仍然只有一条未读
        rows = self._approval_notifications(boss_id, unread_only=True)
        self.assertEqual(len(rows), 1, rows)
        self.assertNotEqual(rows[0][0], notice)
        self.assertNotEqual(rows[0][1], user_id)
        self.assertIn(rows[0][1], self._pending_looking_ids())
        self._mark_notification_read(rows[0][0])

        later = self._register("remindreject2").json()["id"]
        rows = self._approval_notifications(boss_id, unread_only=True)
        self.assertEqual([(row[1], row[0] != notice) for row in rows], [(later, True)])

    def test_handling_one_of_two_pending_accounts_keeps_reminding_about_the_other(self):
        """提醒按人去重：C、D 先后注册只有一条提醒（指向 C）。审批完 C 把它标成已读，铃铛就归零了，
        D 却还在等审批：要再提醒一次、指向 D；D 也处理完才真的归零。
        走完整的接口流程，但用独立的内存库：共享的测试库里别的测试留着待审批账号。"""
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session
        from sqlalchemy.pool import StaticPool
        from app.core.database import get_db
        from app.models.notification import Notification

        # 接口在线程池里跑、每个请求一个会话：所有会话共用这一个内存库连接
        memory_engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
        self.addCleanup(memory_engine.dispose)
        Base.metadata.create_all(bind=memory_engine)

        def memory_db():
            db = Session(memory_engine)
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = memory_db
        self.addCleanup(app.dependency_overrides.pop, get_db, None)
        with Session(memory_engine) as db:
            db.add(
                User(
                    username="boss",
                    email="boss@example.com",
                    hashed_password=get_password_hash("secret"),
                    role="admin",
                    is_active=True,
                )
            )
            db.commit()

        def unread_references() -> list:
            with Session(memory_engine) as db:
                rows = (
                    db.query(Notification.reference_id)
                    .filter(
                        Notification.notification_type == "approval",
                        Notification.reference_type == "user",
                        Notification.is_read.is_(False),
                    )
                    .order_by(Notification.id)
                )
                return [row.reference_id for row in rows]

        boss = self._login("boss")
        first = self._register("twopending1").json()["id"]
        second = self._register("twopending2").json()["id"]
        self.assertEqual(unread_references(), [first])
        self.assertEqual(self._approve(first, headers=boss).status_code, 200)
        self.assertEqual(unread_references(), [second])
        self.assertEqual(self._approve(second, headers=boss).status_code, 200)
        self.assertEqual(unread_references(), [])

    def test_handling_the_last_pending_account_marks_stale_reminders_read(self):
        """修复前审批不会标已读，老提醒可能指向早就处理掉的账号：没有待审批账号了就一起标成已读。
        还有账号在等审批时不能清：老提醒留着，另外补一条指向它的新提醒。手工停用的 manager 不算待审批，
        不能挡住这次清理。用独立的内存库：共享的测试库里别的测试留着待审批账号。"""
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session
        from app.models.notification import Notification
        from app.services.account_service import mark_registration_notices_handled

        memory_engine = create_engine("sqlite://")
        Base.metadata.create_all(bind=memory_engine)
        try:
            with Session(memory_engine) as db:
                admin = User(username="a", email="a@example.com", hashed_password="x", role="admin", is_active=True)
                pending = User(username="p", email="p@example.com", hashed_password="x", role="staff", is_active=False)
                legacy = User(username="l", email="l@example.com", hashed_password="x", role="staff", is_active=False)
                disabled_manager = User(
                    username="m", email="m@example.com", hashed_password="x", role="manager", is_active=False
                )
                db.add_all([admin, pending, legacy, disabled_manager])
                db.commit()
                # 直接用 SQL 插的行 is_active 可能是 NULL：也算待审批。ORM 插入时 None 会被列默认值顶掉，
                # 所以要用 UPDATE 语句把它改成 NULL
                db.query(User).filter(User.id == legacy.id).update({"is_active": None})
                db.commit()
                self.assertIsNone(db.get(User, legacy.id).is_active)

                def notice(**fields) -> Notification:
                    fields = {"notification_type": "approval", "reference_type": "user", **fields}
                    row = Notification(user_id=admin.id, title="t", message="m", **fields)
                    db.add(row)
                    return row

                stale = notice(reference_id=987654)
                current = notice(reference_id=pending.id)
                unrelated = notice(reference_id=pending.id, notification_type="system")
                db.commit()

                def read_flags():
                    db.expire_all()
                    return (bool(stale.is_read), bool(current.is_read), bool(unrelated.is_read))

                def notices_about(reference_id: int) -> list:
                    db.expire_all()
                    rows = db.query(Notification).filter(
                        Notification.user_id == admin.id,
                        Notification.notification_type == "approval",
                        Notification.reference_type == "user",
                        Notification.reference_id == reference_id,
                    )
                    return [(row.id, bool(row.is_read)) for row in rows.order_by(Notification.id)]

                pending.is_active = True
                db.commit()
                mark_registration_notices_handled(db, pending.id)
                # legacy 还在等审批：老提醒留着、这次的标已读，另外补一条指向 legacy 的新提醒
                self.assertEqual(read_flags(), (False, True, False))
                fresh = notices_about(legacy.id)
                self.assertEqual([is_read for _, is_read in fresh], [False])

                legacy.is_active = True
                db.commit()
                mark_registration_notices_handled(db, legacy.id)
                # 没有待审批账号了（停用的 manager 不算）：所有注册审批提醒一起标成已读，system 通知不动
                self.assertEqual(read_flags(), (True, True, False))
                self.assertEqual(notices_about(legacy.id), [(fresh[0][0], True)])
                row = db.query(User.role, User.is_active).filter(User.id == disabled_manager.id).one()
                self.assertEqual(tuple(row), ("manager", False))
        finally:
            memory_engine.dispose()

    def test_ensure_admin_creates_or_promotes_the_first_admin(self):
        """新库里没有启用的管理员就没人能审批：scripts/create_admin.py 靠 ensure_admin 建第一个管理员。"""
        from app.core.security import verify_password
        from app.services.account_service import ensure_admin

        db = SessionLocal()
        try:
            created = ensure_admin(db, "firstadmin", "firstadmin@example.com", "longenough1")
            self.assertEqual((created.role, created.is_active, created.is_superuser), ("admin", True, True))
            original_hash = created.hashed_password
            # 再跑一次：原样保留，密码不动
            again = ensure_admin(db, "firstadmin", "firstadmin@example.com", "otherpassword2")
            self.assertEqual((again.id, again.hashed_password), (created.id, original_hash))
            self.assertEqual(db.query(User).filter(User.username == "firstadmin").count(), 1)
            reset = ensure_admin(db, "firstadmin", "firstadmin@example.com", "otherpassword2", reset_password=True)
            self.assertTrue(verify_password("otherpassword2", reset.hashed_password))
        finally:
            db.close()
        self.assertEqual(self._password_login("firstadmin", "otherpassword2").status_code, 200)

        # 已有的待审批 staff：提成管理员并启用
        pending_id = self._register("promoteme").json()["id"]
        db = SessionLocal()
        try:
            promoted = ensure_admin(db, "promoteme", "promoteme@example.com", "longenough1")
            self.assertEqual((promoted.id, promoted.role, promoted.is_active), (pending_id, "admin", True))
        finally:
            db.close()
        login = self._password_login("promoteme")
        self.assertEqual(login.status_code, 200, login.text)
        me = self._request("get", "/api/v1/users/me", headers={"Authorization": f"Bearer {login.json()['access_token']}"})
        self.assertEqual(me.json()["role"], "admin")

        # 输入不合格：ValueError，而且错误信息里不带密码
        bad_inputs = {
            "用户名太短": ("ab", "ab@example.com", "longenough1"),
            "用户名含零宽字符": ("bo​ss", "badadmin@example.com", "longenough1"),
            "邮箱格式错误": ("badadmin", "not-an-email", "longenough1"),
            "密码太短": ("badadmin", "badadmin@example.com", "short"),
            "邮箱已被别的账号占用": ("badadmin", "boss@example.com", "longenough1"),
        }
        db = SessionLocal()
        try:
            for case, (username, email, password) in bad_inputs.items():
                with self.subTest(case=case):
                    with self.assertRaises(ValueError) as caught:
                        ensure_admin(db, username, email, password)
                    self.assertNotIn(password, str(caught.exception))
        finally:
            db.close()
        self.assertIsNone(self._account("badadmin"))
        self.assertIsNone(self._account("ab"))

    def test_products_endpoint(self):
        response = self._request("get", "/api/v1/products", headers=self.auth_headers)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(any(item["sku"] == "APPL-IP14P-256" for item in data))

    def _seeded_product_id(self) -> int:
        session = SessionLocal()
        try:
            return session.query(Product).filter(Product.sku == "APPL-IP14P-256").one().id
        finally:
            session.close()

    def test_product_image_upload_then_delete_succeeds_and_logs_activity(self):
        from app.models.activity_log import ActivityLog

        product_id = self._seeded_product_id()
        admin = self._login("boss")
        static_dir = BACKEND_PATH / "app" / "static" / "products"
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        saved_url = None
        try:
            # 文件名故意是 .html：扩展名只能由校验过的 content_type 决定，不能信客户端文件名
            response = self._request(
                "post",
                f"/api/v1/products/{product_id}/image",
                files={"file": ("evil.html", png, "image/png")},
                headers=admin,
            )
            self.assertEqual(response.status_code, 200, response.text)
            saved_url = response.json()["image_url"]
            self.assertTrue(saved_url.endswith(".png"), saved_url)
            self.assertTrue((static_dir / saved_url.rsplit("/", 1)[-1]).exists())

            response = self._request("delete", f"/api/v1/products/{product_id}/image", headers=admin)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertFalse((static_dir / saved_url.rsplit("/", 1)[-1]).exists())

            session = SessionLocal()
            try:
                actions = {
                    row.action
                    for row in session.query(ActivityLog).filter(ActivityLog.reference_id == product_id)
                }
            finally:
                session.close()
            self.assertIn("上传产品图片", actions)
            self.assertIn("删除产品图片", actions)
        finally:
            if saved_url:
                (static_dir / saved_url.rsplit("/", 1)[-1]).unlink(missing_ok=True)

    PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    STATIC_DIR = BACKEND_PATH / "app" / "static" / "products"

    def _set_image_url(self, product_id: int, url):
        session = SessionLocal()
        try:
            session.query(Product).filter(Product.id == product_id).update({"image_url": url})
            session.commit()
        finally:
            session.close()

    def _image_url(self, product_id: int):
        session = SessionLocal()
        try:
            return session.query(Product).filter(Product.id == product_id).one().image_url
        finally:
            session.close()

    def test_product_image_content_must_match_declared_type(self):
        """content_type 是客户端自己填的：文件头不是 PNG/JPEG/WEBP 就拒绝。"""
        product_id = self._seeded_product_id()
        response = self._request(
            "post",
            f"/api/v1/products/{product_id}/image",
            files={"file": ("a.png", b"<svg onload=alert(1)></svg>", "image/png")},
            headers=self._login("boss"),
        )
        try:
            self.assertEqual(response.status_code, 400, response.text)
            self.assertIn("文件内容与图片格式不符", response.json()["detail"])
        finally:
            if response.status_code == 200:
                (self.STATIC_DIR / response.json()["image_url"].rsplit("/", 1)[-1]).unlink(missing_ok=True)
                self._set_image_url(product_id, None)

    def test_deleting_image_never_removes_files_it_does_not_own(self):
        """image_url 指向别的产品的文件时，只清空记录，不删别人的文件。"""
        product_id = self._seeded_product_id()
        self.STATIC_DIR.mkdir(parents=True, exist_ok=True)
        victim = self.STATIC_DIR / "product_999_deadbeef.png"
        victim.write_bytes(self.PNG)
        self._set_image_url(product_id, f"/static/products/{victim.name}")
        try:
            response = self._request(
                "delete", f"/api/v1/products/{product_id}/image", headers=self._login("boss")
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(victim.exists())
            self.assertIsNone(self._image_url(product_id))
        finally:
            victim.unlink(missing_ok=True)
            self._set_image_url(product_id, None)

    def test_failed_image_save_keeps_the_old_image(self):
        """数据库保存失败时：旧图片不能先被删掉，新文件也不能留成孤儿。"""
        from sqlalchemy.exc import OperationalError

        product_id = self._seeded_product_id()
        admin = self._login("boss")
        self.STATIC_DIR.mkdir(parents=True, exist_ok=True)
        old_file = self.STATIC_DIR / f"product_{product_id}_00aa00aa.png"
        old_file.write_bytes(self.PNG)
        self._set_image_url(product_id, f"/static/products/{old_file.name}")
        files_before = set(self.STATIC_DIR.iterdir())
        try:
            with patch(
                "sqlalchemy.orm.Session.commit",
                side_effect=OperationalError("UPDATE products", {}, Exception("db down")),
            ):
                response = self._request(
                    "post",
                    f"/api/v1/products/{product_id}/image",
                    files={"file": ("a.png", self.PNG, "image/png")},
                    headers=admin,
                )
            self.assertEqual(response.status_code, 500, response.text)
            self.assertTrue(old_file.exists())
            self.assertEqual(set(self.STATIC_DIR.iterdir()), files_before)
            self.assertEqual(self._image_url(product_id), f"/static/products/{old_file.name}")
        finally:
            for leftover in set(self.STATIC_DIR.iterdir()) - files_before:
                leftover.unlink(missing_ok=True)
            old_file.unlink(missing_ok=True)
            self._set_image_url(product_id, None)

    # ---- 静态文件、头像、个人资料、密码（第二轮复核） ----

    AVATAR_DIR = BACKEND_PATH / "app" / "static" / "avatars"

    def test_static_serves_only_images_and_forbids_running_them(self):
        """旧版上传可能在 static 里留下 .html/.svg；/static 和前端同源，它们绝不能被当网页打开。"""
        self.STATIC_DIR.mkdir(parents=True, exist_ok=True)
        planted = {
            "legacy_page.html": b"<script>alert(localStorage.access_token)</script>",
            "legacy_upper.HTML": b"<script>alert(1)</script>",
            "legacy_page.htm": b"<script>alert(1)</script>",
            "legacy_icon.svg": b"<svg xmlns='http://www.w3.org/2000/svg' onload='alert(1)'/>",
            "legacy_script.js": b"alert(1)",
            "legacy_noext": b"<script>alert(1)</script>",
        }
        image = self.STATIC_DIR / "static_check.png"
        try:
            for name, body in planted.items():
                (self.STATIC_DIR / name).write_bytes(body)
            image.write_bytes(self.PNG)
            for name in planted:
                with self.subTest(name=name):
                    response = self._request("get", f"/static/products/{name}")
                    self.assertEqual(response.status_code, 404, response.text)

            response = self._request("get", f"/static/products/{image.name}")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["content-type"], "image/png")
            self.assertEqual(response.headers["x-content-type-options"], "nosniff")
            self.assertIn("sandbox", response.headers["content-security-policy"])
        finally:
            for name in planted:
                (self.STATIC_DIR / name).unlink(missing_ok=True)
            image.unlink(missing_ok=True)

    @staticmethod
    def _image_bytes(fmt: str, size=(32, 32), mode: str = "RGB") -> bytes:
        from io import BytesIO
        from PIL import Image

        buffer = BytesIO()
        Image.new(mode, size).save(buffer, fmt)
        return buffer.getvalue()

    def _my_id(self, headers: dict) -> int:
        return self._request("get", "/api/v1/users/me", headers=headers).json()["id"]

    def _avatar_files(self, user_id: int) -> set:
        return {path.name for path in self.AVATAR_DIR.glob(f"{user_id}_*")}

    def _remove_avatar_files(self, user_id: int) -> None:
        for name in self._avatar_files(user_id):
            (self.AVATAR_DIR / name).unlink(missing_ok=True)

    def _upload_avatar(self, headers: dict, content: bytes, content_type: str = "image/png"):
        return self._request(
            "post",
            "/api/v1/users/me/avatar",
            files={"file": ("a.png", content, content_type)},
            headers=headers,
        )

    def test_avatar_decodes_only_jpeg_png_webp(self):
        """content_type 是客户端填的：GIF/BMP/TIFF 冒充 image/png 也要拒绝。"""
        headers = self._register_and_login("avatarfmt")
        user_id = self._my_id(headers)
        try:
            for fmt in ("GIF", "BMP", "TIFF"):
                with self.subTest(fmt=fmt):
                    response = self._upload_avatar(headers, self._image_bytes(fmt))
                    self.assertEqual(response.status_code, 400, response.text)
            for fmt, content_type in (("PNG", "image/png"), ("JPEG", "image/jpeg"), ("WEBP", "image/webp")):
                with self.subTest(fmt=fmt):
                    response = self._upload_avatar(headers, self._image_bytes(fmt), content_type)
                    self.assertEqual(response.status_code, 200, response.text)
        finally:
            self._remove_avatar_files(user_id)

    def test_avatar_rejects_too_many_pixels_before_decoding(self):
        """几十 KB 的 PNG 能解出几千万像素：先看尺寸，超了直接 400。"""
        headers = self._register_and_login("avatarbomb")
        user_id = self._my_id(headers)
        bomb = self._image_bytes("PNG", size=(5000, 5000), mode="L")
        self.assertLess(len(bomb), 2 * 1024 * 1024)
        try:
            response = self._upload_avatar(headers, bomb)
            self.assertEqual(response.status_code, 400, response.text)
            self.assertIn("像素", response.json()["detail"])
            self.assertEqual(self._avatar_files(user_id), set())
        finally:
            self._remove_avatar_files(user_id)

    def test_avatar_rejects_very_long_or_wide_images(self):
        """只限宽 × 高不够：1 × 1600 万的细长 PNG 才几十 KB，像素数也不超，缩放时 Pillow
        却要先生成 200 × 1600 万的中间图（十几 GB）。宽和高要分别限制。"""
        headers = self._register_and_login("avatarlong")
        user_id = self._my_id(headers)
        try:
            for size in ((1, 5000), (5000, 1)):
                with self.subTest(size=size):
                    response = self._upload_avatar(headers, self._image_bytes("PNG", size=size, mode="L"))
                    self.assertEqual(response.status_code, 400, response.text)
                    self.assertIn("4096", response.json()["detail"])
            self.assertEqual(self._avatar_files(user_id), set())
            # 4096 以内的细长图照常处理
            response = self._upload_avatar(headers, self._image_bytes("PNG", size=(1, 4096), mode="L"))
            self.assertEqual(response.status_code, 200, response.text)
        finally:
            self._remove_avatar_files(user_id)

    def test_avatar_is_processed_off_the_event_loop(self):
        """解码、缩放是 CPU 活：在 async 接口里直接跑会卡住整个 worker。"""
        from app.api.v1 import users as users_api

        headers = self._register_and_login("avatarthread")
        user_id = self._my_id(headers)
        seen = {}
        original = users_api._save_avatar

        def spy(source, target):
            seen["thread"] = threading.current_thread()
            return original(source, target)

        try:
            with patch.object(users_api, "_save_avatar", side_effect=spy):
                response = self._upload_avatar(headers, self._image_bytes("PNG"))
            self.assertEqual(response.status_code, 200, response.text)
            self.assertIsNot(seen["thread"], threading.main_thread())
        finally:
            self._remove_avatar_files(user_id)

    def test_avatar_upload_frees_the_connection_and_commits_off_the_event_loop(self):
        """解码大图要好几秒：这期间不能占着鉴权时借的数据库连接（十几个并发上传就把连接池占满，
        其他人的请求全卡 30 秒）；提交也不能在事件循环线程上做（数据库被锁时整个 worker 停摆）。"""
        from app.api.v1 import users as users_api

        headers = self._register_and_login("avatarpool")
        user_id = self._my_id(headers)
        seen = {}
        original = users_api._save_avatar

        def spy(source, target):
            seen["held"] = database_module.engine.pool.checkedout()
            return original(source, target)

        def on_commit(_session):
            seen["commit_thread"] = threading.current_thread()

        event.listen(database_module.SessionLocal, "after_commit", on_commit)
        try:
            with patch.object(users_api, "_save_avatar", side_effect=spy):
                response = self._upload_avatar(headers, self._image_bytes("PNG"))
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(seen["held"], 0)
            self.assertIsNot(seen["commit_thread"], threading.main_thread())
        finally:
            event.remove(database_module.SessionLocal, "after_commit", on_commit)
            self._remove_avatar_files(user_id)

    def test_avatar_replaced_during_an_upload_is_not_left_behind(self):
        """解码期间这个用户在别的请求里已经换了一张头像：提交后要删的是那一张（最新提交的），
        而不是请求开始时读到的旧值——否则那张就成了没人引用、也没人删的孤儿文件。"""
        from app.api.v1 import users as users_api

        headers = self._register_and_login("avatarrace")
        user_id = self._my_id(headers)
        png = self._image_bytes("PNG")
        original = users_api._save_avatar
        try:
            self.assertEqual(self._upload_avatar(headers, png).status_code, 200)
            (first,) = self._avatar_files(user_id)

            def other_request_wins(source, target):
                # 模拟另一个上传请求在这期间完成：写了自己的文件、提交、删掉了 first
                other = f"{user_id}_0000beef.jpg"
                (self.AVATAR_DIR / other).write_bytes(b"other")
                session = SessionLocal()
                try:
                    row = session.get(User, user_id)
                    row.avatar_url = f"/static/avatars/{other}"
                    session.commit()
                finally:
                    session.close()
                (self.AVATAR_DIR / first).unlink()
                return original(source, target)

            with patch.object(users_api, "_save_avatar", side_effect=other_request_wins):
                response = self._upload_avatar(headers, png)
            self.assertEqual(response.status_code, 200, response.text)
            current = response.json()["avatar_url"].rsplit("/", 1)[-1]
            self.assertEqual(self._avatar_files(user_id), {current})
        finally:
            self._remove_avatar_files(user_id)

    def test_avatar_decoding_is_limited_to_a_few_at_a_time(self):
        """解码一张 4096×4096 的 PNG 要 100 多 MB 内存；线程池有 40 个线程，不限的话
        几十个并发上传就能把小服务器的内存吃光。同时解码的只能有几个，其余排队。"""
        from app.api.v1 import users as users_api

        headers = self._register_and_login("avatarslots")
        user_id = self._my_id(headers)
        png = self._image_bytes("PNG")
        lock = threading.Lock()
        state = {"now": 0, "peak": 0}
        original = users_api._save_avatar

        def slow(source, target):
            with lock:
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
            try:
                time.sleep(0.2)
                return original(source, target)
            finally:
                with lock:
                    state["now"] -= 1

        async def upload_many():
            async with AsyncClient(transport=self.transport, base_url=self.base_url) as client:
                return await asyncio.gather(*(
                    client.post(
                        "/api/v1/users/me/avatar",
                        files={"file": ("a.png", png, "image/png")},
                        headers=headers,
                    )
                    for _ in range(6)
                ))

        try:
            with patch.object(users_api, "_save_avatar", side_effect=slow):
                responses = asyncio.run(upload_many())
            self.assertEqual([r.status_code for r in responses], [200] * 6)
            self.assertLessEqual(state["peak"], users_api.AVATAR_DECODE_CONCURRENCY)
            self.assertGreater(state["peak"], 0)
        finally:
            self._remove_avatar_files(user_id)

    @staticmethod
    def _progressive_jpeg(extra_scans: int) -> bytes:
        """渐进式 JPEG；再把最后一个扫描段复制 extra_scans 份（每份解码时都要把整张图过一遍）。"""
        from io import BytesIO
        from PIL import Image

        buffer = BytesIO()
        Image.new("L", (64, 64), 128).save(buffer, "JPEG", progressive=True)
        data = buffer.getvalue()
        last_scan = data[data.rindex(b"\xff\xda"):-2]
        return data[:-2] + last_scan * extra_scans + b"\xff\xd9"

    def test_avatar_rejects_jpeg_with_too_many_scans(self):
        """像素数限得住内存，限不住渐进式 JPEG 的扫描段数：2 MB 里能塞几万个扫描段，
        4096×4096 的图每个扫描段都要整张过一遍，一张图就能让一个线程算一分钟。"""
        headers = self._register_and_login("avatarscans")
        user_id = self._my_id(headers)
        try:
            response = self._upload_avatar(headers, self._progressive_jpeg(0), "image/jpeg")
            self.assertEqual(response.status_code, 200, response.text)  # 普通渐进式 JPEG 照常接受

            response = self._upload_avatar(headers, self._progressive_jpeg(80), "image/jpeg")
            self.assertEqual(response.status_code, 400, response.text)
            self.assertIn("扫描", response.json()["detail"])
            self.assertEqual(len(self._avatar_files(user_id)), 1)
        finally:
            self._remove_avatar_files(user_id)

    @staticmethod
    def _lossless_jpeg(width: int, height: int, components: int = 3) -> bytes:
        """手工拼一张无损 JPEG（SOF3）：整张图都是 128，每个采样的差值都是 0，霍夫曼码只占 1 bit。

        cjpeg -lossless 做出来的文件也是这种帧头；Pillow 照样能打开，按比例缩小解码时却会写越界。
        """
        import struct

        frame = struct.pack(">BHHB", 8, height, width, components)
        frame += b"".join(bytes([c + 1, 0x11, 0]) for c in range(components))
        table = bytes([0x00]) + bytes([1] + [0] * 15) + bytes([0])
        scan = bytes([components]) + b"".join(bytes([c + 1, 0x00]) for c in range(components))
        scan += bytes([1, 0, 0])  # 预测器 1，无点变换
        return (
            b"\xff\xd8"
            + b"\xff\xc3" + struct.pack(">H", 2 + len(frame)) + frame
            + b"\xff\xc4" + struct.pack(">H", 2 + len(table)) + table
            + b"\xff\xda" + struct.pack(">H", 2 + len(scan)) + scan
            + bytes((width * height * components + 7) // 8)
            + b"\xff\xd9"
        )

    @staticmethod
    def _jpeg_segment(marker: int, payload: bytes) -> bytes:
        return bytes([0xFF, marker]) + (2 + len(payload)).to_bytes(2, "big") + payload

    def test_avatar_rejects_lossless_and_other_unusual_jpeg_before_decoding(self):
        """无损（SOF3）JPEG 按比例缩小解码时 libjpeg 会把整行写进按缩小尺寸分配的缓冲区：
        堆被写坏，worker 随后崩溃，返回 400 也挡不住。只放行基线、扩展顺序、渐进式三种帧头，
        而且要在解码之前拦下。"""
        from io import BytesIO
        from unittest.mock import MagicMock
        from PIL import Image
        from PIL.JpegImagePlugin import JpegImageFile

        headers = self._register_and_login("avatarsof")
        user_id = self._my_id(headers)
        buffer = BytesIO()
        Image.new("RGB", (64, 64), (200, 120, 40)).save(buffer, "JPEG")
        baseline = buffer.getvalue()
        self.assertEqual(baseline.count(b"\xff\xc0"), 1)
        lossless = self._lossless_jpeg(800, 800)
        fake_frame = b"\xff\xc0\x00\x11\x08\x00\x40\x00\x40\x03\x01\x11\x00\x02\x11\x00\x03\x11\x00"
        rejected = {
            "lossless": lossless,
            # APP1 里藏一个假的基线帧头：要按段长度跳过，不能被它骗过去
            "lossless behind fake frame": lossless[:2] + self._jpeg_segment(0xE1, b"Exif\x00\x00" + fake_frame) + lossless[2:],
            "two frames": lossless[:2] + fake_frame + lossless[2:],
        }
        for marker in (0xC3, 0xC5, 0xC7, 0xC9, 0xCA, 0xCB, 0xCF):
            rejected[f"SOF{marker - 0xC0}"] = baseline.replace(b"\xff\xc0", bytes([0xFF, marker]), 1)
        try:
            for name, content in rejected.items():
                with self.subTest(name=name):
                    decode = MagicMock(side_effect=AssertionError("不该解码"))
                    with patch.object(JpegImageFile, "load", decode):
                        response = self._upload_avatar(headers, content, "image/jpeg")
                    self.assertEqual(response.status_code, 400, response.text)
                    self.assertIn("JPEG 编码", response.json()["detail"])
                    decode.assert_not_called()
            self.assertEqual(self._avatar_files(user_id), set())

            # 帧头字节出现在注释、APP 段里不算数；SOF1（扩展顺序）和基线一样能正常解码
            commented = (
                baseline[:2]
                + self._jpeg_segment(0xFE, b"note \xff\xc3 not a frame")
                + self._jpeg_segment(0xE1, b"Exif\x00\x00" + b"\xff\xc3\x00\x0b")
                + baseline[2:]
            )
            extended = baseline.replace(b"\xff\xc0", b"\xff\xc1", 1)
            for name, content in (("comment", commented), ("SOF1", extended)):
                with self.subTest(name=name):
                    response = self._upload_avatar(headers, content, "image/jpeg")
                    self.assertEqual(response.status_code, 200, response.text)
        finally:
            self._remove_avatar_files(user_id)

    def test_avatar_lossless_jpeg_does_not_crash_the_worker(self):
        """在子进程里走真实的解码路径：修复前子进程会被 SIGSEGV/SIGTRAP 杀掉（或者只回一句"已损坏"）。"""
        import subprocess

        script = (
            "import sys\n"
            "from io import BytesIO\n"
            "from pathlib import Path\n"
            "from app.api.v1 import users\n"
            "data = sys.stdin.buffer.read()\n"
            "for _ in range(5):\n"
            "    try:\n"
            "        users._save_avatar(BytesIO(data), Path(sys.argv[1]))\n"
            "        print('accepted')\n"
            "    except users.AvatarRejected as exc:\n"
            "        print('rejected', exc)\n"
        )
        target = PROJECT_ROOT / "tests" / "_lossless_probe.jpg"
        env = dict(os.environ, PYTHONPATH=str(BACKEND_PATH), SECRET_KEY="probe-secret")
        try:
            result = subprocess.run(
                [sys.executable, "-c", script, str(target)],
                input=self._lossless_jpeg(800, 800),
                capture_output=True,
                env=env,
                cwd=str(PROJECT_ROOT),
                timeout=120,
            )
        finally:
            target.unlink(missing_ok=True)
        output = result.stdout.decode("utf-8", "replace")
        self.assertEqual(result.returncode, 0, output + result.stderr.decode("utf-8", "replace")[-2000:])
        lines = output.strip().splitlines()
        self.assertEqual(len(lines), 5, output)
        for line in lines:
            self.assertTrue(line.startswith("rejected") and "JPEG 编码" in line, output)
        self.assertFalse(target.exists())

    def test_avatar_limits_webp_to_a_smaller_size(self):
        """WEBP 要经过 libwebp 的动画解码器：4096×4096 一张就占 300 多 MB，是同尺寸 PNG 的两三倍，
        两个解码名额加 4 个 worker 能把 2 GB 的小服务器吃满。WEBP 每边最多 2048。"""
        headers = self._register_and_login("avatarwebp")
        user_id = self._my_id(headers)
        try:
            for size in ((2049, 1), (1, 2049)):
                with self.subTest(size=size):
                    response = self._upload_avatar(headers, self._image_bytes("WEBP", size=size), "image/webp")
                    self.assertEqual(response.status_code, 400, response.text)
                    self.assertIn("2048", response.json()["detail"])
            self.assertEqual(self._avatar_files(user_id), set())
            response = self._upload_avatar(headers, self._image_bytes("WEBP", size=(2048, 1)), "image/webp")
            self.assertEqual(response.status_code, 200, response.text)
            # PNG、JPEG 还是每边 4096
            response = self._upload_avatar(headers, self._image_bytes("JPEG", size=(4096, 8), mode="L"), "image/jpeg")
            self.assertEqual(response.status_code, 200, response.text)
        finally:
            self._remove_avatar_files(user_id)

    def test_new_avatar_replaces_old_file_and_failed_save_leaves_no_file(self):
        from sqlalchemy.exc import OperationalError

        headers = self._register_and_login("avatarswap")
        user_id = self._my_id(headers)
        png = self._image_bytes("PNG")
        try:
            self.assertEqual(self._upload_avatar(headers, png).status_code, 200)
            second = self._upload_avatar(headers, png)
            self.assertEqual(second.status_code, 200, second.text)
            second_name = second.json()["avatar_url"].rsplit("/", 1)[-1]
            # 换头像后旧文件要删掉，不然每上传一次就在磁盘上多留一个
            self.assertEqual(self._avatar_files(user_id), {second_name})

            with patch(
                "sqlalchemy.orm.Session.commit",
                side_effect=OperationalError("UPDATE users", {}, Exception("db down")),
            ):
                failed = self._upload_avatar(headers, png)
            self.assertEqual(failed.status_code, 500, failed.text)
            self.assertEqual(self._avatar_files(user_id), {second_name})
            me = self._request("get", "/api/v1/users/me", headers=headers).json()
            self.assertEqual(me["avatar_url"], f"/static/avatars/{second_name}")
        finally:
            self._remove_avatar_files(user_id)

    def _create_legacy_user(self, username: str, email: str) -> dict:
        """直接写库，模拟规则收紧之前注册的老账号。"""
        session = SessionLocal()
        try:
            session.add(
                User(
                    username=username,
                    email=email,
                    hashed_password=get_password_hash("secret"),
                    is_active=True,
                )
            )
            session.commit()
        finally:
            session.close()
        return self._login(username)

    def test_legacy_account_can_still_save_its_profile(self):
        """前端保存资料时总会带上没改的用户名和邮箱：老账号的它们不合新规则，也不能因此存不了。"""
        headers = self._create_legacy_user("lg", "lg@yikang.local")
        response = self._request(
            "put",
            "/api/v1/users/me",
            json={"username": "lg", "email": "lg@yikang.local", "full_name": "老用户", "language": "en-US"},
            headers=headers,
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["language"], "en-US")

    def test_profile_email_change_is_checked_like_registration(self):
        headers = self._register_and_login("mailchanger")
        bad_emails = {
            "格式错误": ("not-an-email", True),
            "保留域名": ("someone@foo.local", True),
            # 每一段都合法、但总长超过 users.email 的 100 列宽：MySQL 严格模式下会变成 500
            # （这一条在 pydantic 的 max_length 就被挡下，报错是 pydantic 的通用英文，不归 normalize_email 管）
            "超过 100 个字符": ("a" * 60 + "@" + "b" * 40 + ".example.com", False),
        }
        for case, (email, chinese_reason) in bad_emails.items():
            with self.subTest(case=case):
                response = self._request("put", "/api/v1/users/me", json={"email": email}, headers=headers)
                self.assertEqual(response.status_code, 422, response.text)
                if chinese_reason:
                    # 原因要是中文：前端会把 422 的 detail 原样显示（EmailStr 的报错是英文句子）
                    self.assertIn("邮箱", response.json()["detail"])
                    self.assertNotIn("valid email", response.text)

        response = self._request(
            "put", "/api/v1/users/me", json={"email": "Mail.Changer@Example.COM"}, headers=headers
        )
        self.assertEqual(response.status_code, 200, response.text)
        # 和注册时一样规范化：域名转小写
        self.assertEqual(response.json()["email"], "Mail.Changer@example.com")

    def test_profile_email_length_is_checked_after_normalization(self):
        """NFC 规范化会把一个字符展开成几个（U+FB2C → 3 个码位）：61 个字符的输入规范化后有 103 个，
        要按规范化之后、真正存进库的值检查 100 个字符的上限（和注册一样）。"""
        headers = self._register_and_login("mailexpand")
        email = "שּׁ" * 21 + "@" + "c" * 35 + ".com"
        self.assertLessEqual(len(email), 100)
        response = self._request("put", "/api/v1/users/me", json={"email": email}, headers=headers)
        self.assertEqual(response.status_code, 422, response.text)
        response = self._request(
            "post",
            "/api/v1/auth/register",
            json={"username": "mailexpand2", "email": email, "password": "longenough1"},
        )
        self.assertEqual(response.status_code, 422, response.text)

    def test_validation_errors_never_500_or_echo_the_input(self):
        """JSON 里的 \\ud800 解码成单独的代理项，编码不成 UTF-8：FastAPI 默认的 422 会回显 input，
        渲染时就炸成 500。422 不回显 input（里面可能是密码原文），也不因为这种字符变成 500。"""
        bodies = {
            "密码": '{"username": "surrogate1", "email": "s1@example.com", "password": "\\ud800abcdefgh"}',
            "用户名": '{"username": "\\ud800abc", "email": "s2@example.com", "password": "longenough1"}',
            "多余字段": '{"\\ud800": 1}',
        }
        for case, body in bodies.items():
            with self.subTest(case):
                response = self._request(
                    "post",
                    "/api/v1/auth/register",
                    content=body.encode("ascii"),
                    headers={"content-type": "application/json"},
                )
                self.assertEqual(response.status_code, 422, response.text)
                self.assertIsInstance(response.json()["detail"], list)

        response = self._request(
            "post",
            "/api/v1/auth/register",
            json={"username": "echo1", "email": "echo1@example.com", "password": "short"},
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertNotIn('"input"', response.text)
        self.assertTrue(all("msg" in error for error in response.json()["detail"]))

    def test_static_paths_that_cannot_exist_are_404_not_500(self):
        """路径里有 NUL、文件名超长：os.stat 直接抛错，Starlette 0.27 会把它变成 500。"""
        for path in ("/static/avatars/a%00.png", "/static/avatars/" + "a" * 300 + ".png"):
            with self.subTest(path=path[:40]):
                response = self._request("get", path)
                self.assertEqual(response.status_code, 404, response.text)

    def test_nul_byte_passwords_get_a_clear_error_not_a_500(self):
        """bcrypt 不接受 NUL 字节：注册、改密码应是 422，登录应是 401，而不是 500。"""
        response = self._request(
            "post",
            "/api/v1/auth/register",
            json={"username": "nulpw", "email": "nulpw@example.com", "password": "longenough\x00"},
        )
        self.assertEqual(response.status_code, 422, response.text)

        response = self._request(
            "post",
            "/api/v1/auth/login",
            data={"username": "manager", "password": "secret\x00"},
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(response.status_code, 401, response.text)

        headers = self._register_and_login("nulchanger")
        for method, path in (("post", "/api/v1/users/me/change-password"), ("put", "/api/v1/users/me/password")):
            with self.subTest(path=path):
                response = self._request(
                    method,
                    path,
                    json={"current_password": "longenough1", "new_password": "another\x00one"},
                    headers=headers,
                )
                self.assertEqual(response.status_code, 422, response.text)

        response = self._request(
            "post",
            "/api/v1/users/me/change-password",
            json={"current_password": "longenough1\x00", "new_password": "anotherone1"},
            headers=headers,
        )
        self.assertEqual(response.status_code, 400, response.text)

    def test_verify_password_answers_false_instead_of_raising(self):
        from app.core.security import verify_password

        stored = get_password_hash("secret")
        self.assertTrue(verify_password("secret", stored))
        self.assertFalse(verify_password("sec\x00ret", stored))
        # 库里的哈希损坏（不是 bcrypt 格式）时也只是"密码不对"
        self.assertFalse(verify_password("secret", "not-a-bcrypt-hash"))

    def test_product_categories_endpoint(self):
        response = self._request("get", "/api/v1/products/categories", headers=self.auth_headers)
        self.assertEqual(response.status_code, 200)
        categories = response.json()
        self.assertTrue(any(cat["name"] == "电子产品" for cat in categories))

    def test_inventory_endpoint(self):
        response = self._request("get", "/api/v1/inventory/items", headers=self.auth_headers)
        self.assertEqual(response.status_code, 200)
        items = response.json()
        self.assertTrue(any(item["quantity"] == 25 for item in items))

    def test_sales_distributors_endpoint(self):
        response = self._request("get", "/api/v1/sales/distributors", headers=self.auth_headers)
        self.assertEqual(response.status_code, 200)
        distributors = response.json()
        self.assertTrue(any(item["name"] == "环球科技供应商" for item in distributors))

    def test_rag_endpoint(self):
        payload = {"question": "库存安全库存应该怎么设置?"}
        response = self._request(
            "post",
            "/api/v1/ai/rag/query",
            json=payload,
            headers=self.auth_headers,
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn("answer", body)
        self.assertGreater(len(body.get("sources", [])), 0)

    def test_rag_query_unrelated_question_returns_no_sources(self):
        response = self._request(
            "post",
            "/api/v1/ai/rag/query",
            json={"question": "今天天气怎么样"},
            headers=self.auth_headers,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["sources"], [])

    def test_rag_status_endpoint(self):
        response = self._request("get", "/api/v1/ai/rag/status", headers=self.auth_headers)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertGreater(body["chunks"], 0)
        self.assertEqual(body["embedder"], "tfidf-local")

    def test_rag_reindex_is_forbidden_for_staff(self):
        response = self._request("post", "/api/v1/ai/rag/reindex", headers=self.auth_headers)
        self.assertEqual(response.status_code, 403)

    def test_rag_reindex_as_admin_returns_rebuilt_status(self):
        response = self._request("post", "/api/v1/ai/rag/reindex", headers=self._login("boss"))
        self.assertEqual(response.status_code, 200)
        self.assertGreater(response.json()["chunks"], 0)

    def test_rag_reindex_reports_bad_knowledge_file_as_422(self):
        with patch(
            "app.api.v1.ai.rag_service.reindex",
            side_effect=ValueError("gbk.txt 不是 UTF-8 编码"),
        ):
            response = self._request("post", "/api/v1/ai/rag/reindex", headers=self._login("boss"))
        self.assertEqual(response.status_code, 422)
        self.assertIn("gbk.txt", response.json()["detail"])

    def test_rag_status_and_query_report_broken_knowledge_base_as_503(self):
        broken = ValueError("warehouse_knowledge.json 不是合法 JSON（第 3 行）")
        with patch("app.api.v1.ai.rag_service.status", side_effect=broken):
            response = self._request("get", "/api/v1/ai/rag/status", headers=self.auth_headers)
        self.assertEqual(response.status_code, 503, response.text)
        self.assertIn("warehouse_knowledge.json", response.json()["detail"])

        with patch("app.api.v1.ai.rag_service.query", side_effect=broken):
            response = self._request(
                "post", "/api/v1/ai/rag/query", json={"question": "安全库存"}, headers=self.auth_headers
            )
        self.assertEqual(response.status_code, 503, response.text)

    def test_rag_reindex_failure_without_previous_index_says_none_is_available(self):
        from app.services.rag_service import rag_service

        with patch.object(rag_service, "_engine", None), patch(
            "app.api.v1.ai.rag_service.reindex", side_effect=ValueError("bad.json 不是合法 JSON")
        ):
            response = self._request("post", "/api/v1/ai/rag/reindex", headers=self._login("boss"))
        self.assertEqual(response.status_code, 422, response.text)
        detail = response.json()["detail"]
        self.assertIn("当前没有可用索引", detail)
        self.assertNotIn("已保留旧索引", detail)

    def test_rag_reindex_reports_unexpected_failure_as_503(self):
        with patch("app.api.v1.ai.rag_service.reindex", side_effect=RuntimeError("embedding API down")):
            response = self._request("post", "/api/v1/ai/rag/reindex", headers=self._login("boss"))
        self.assertEqual(response.status_code, 503, response.text)

    def test_rag_status_does_not_echo_raw_build_errors(self):
        """任何登录用户都能看 /rag/status：嵌入接口的原始报错（带密钥片段、服务器路径）不能原样给出，
        知识文件的问题（ValueError，写明是哪个文件）照常给出。"""
        from app.services import rag_service as rag_module

        warm = self._request("get", "/api/v1/ai/rag/status", headers=self.auth_headers)
        self.assertEqual(warm.status_code, 200, warm.text)
        failures = {
            "upstream": RuntimeError("Error code: 401 - Incorrect API key provided: sk-abc123 at /srv/app/docs"),
            "file": ValueError("bad.json 不是合法 JSON（第 3 行）"),
        }
        for label, error in failures.items():
            failure = rag_module._BuildFailure((), 0.0, error)
            with self.subTest(label), patch.object(rag_module.rag_service, "_last_failure", failure):
                response = self._request("get", "/api/v1/ai/rag/status", headers=self.auth_headers)
                self.assertEqual(response.status_code, 200, response.text)
                reported = response.json()["last_build_error"]
                if label == "file":
                    self.assertEqual(reported, "bad.json 不是合法 JSON（第 3 行）")
                else:
                    self.assertNotIn("sk-abc123", reported)
                    self.assertNotIn("/srv/app", reported)
                    self.assertIn("RuntimeError", reported)

    def test_chat_still_answers_when_live_data_or_forecast_fails(self):
        cases = {
            "库存情况怎么样": ("app.api.v1.ai.InventoryAnalyzer.query_by_intent", "实时业务数据本次获取失败"),
            "预测未来一周销量": ("app.api.v1.ai.sales_forecast_service.forecast", "销售预测本次不可用"),
        }
        for message, (target, notice) in cases.items():
            with self.subTest(message=message), patch(target, side_effect=RuntimeError("db hiccup")):
                response, context = self._chat(message)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIn(notice, context)

    def test_chat_runs_rag_retrieval_off_the_event_loop(self):
        """检索可能调用嵌入接口（网络请求），要放进线程池，不能卡住事件循环。"""
        seen = {}

        def fake_retrieve(question, top_k=3):
            seen["thread"] = threading.current_thread()
            return []

        with patch("app.api.v1.ai.rag_service.retrieve", side_effect=fake_retrieve):
            response, _context = self._chat("安全库存系数应该怎么设置")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNot(seen["thread"], threading.main_thread())

    def test_chat_still_answers_when_rag_retrieval_fails(self):
        with patch(
            "app.api.v1.ai.rag_service.retrieve",
            side_effect=ValueError("索引坏了"),
        ):
            response, _context = self._chat("安全库存系数应该怎么设置")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["sources"], [])

    def _fake_dify(self, captured: dict, generate_sql=None):
        """假的 Dify：截获我们注入给它的 context 和 user_id。"""

        async def default_generate_sql(**_kwargs):
            return "SELECT name, sku FROM products ORDER BY name"

        class FakeDify:
            async def chat(self, **kwargs):
                captured.update(kwargs)
                return {"answer": "好的", "conversation_id": "c1", "message_id": "m1"}

            async def chat_stream(self, **kwargs):
                captured.update(kwargs)
                yield '{"event": "message", "answer": "好的"}'

        fake = FakeDify()
        fake.generate_sql = generate_sql or default_generate_sql
        return fake

    def _chat(self, message: str, generate_sql=None, path: str = "/api/v1/ai/chat"):
        """调用 /ai/chat（或 /ai/chat/stream），返回响应和注入给 Dify 的 context。"""
        captured: dict = {}
        with patch("app.api.v1.ai.get_dify_service", return_value=self._fake_dify(captured, generate_sql)):
            response = self._request(
                "post",
                path,
                json={"message": message},
                headers=self.auth_headers,
            )
        self.last_dify_call = captured
        return response, captured.get("context") or ""

    def _staff_user_id(self) -> str:
        session = SessionLocal()
        try:
            return str(session.query(User).filter(User.username == "manager").one().id)
        finally:
            session.close()

    @contextmanager
    def _failing_sql(self, should_fail, *, disconnect: bool = False):
        """让 should_fail(小写 SQL) 为真的语句在驱动里执行失败；disconnect=True 时按断线处理
        （连接作废，会话回滚前再查库会报 PendingRollbackError，和真实断线一样）。"""

        def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
            if should_fail(statement.lower()):
                return "SELECT * FROM __database_is_unavailable__", parameters
            return statement, parameters

        def handle_error(context):
            context.is_disconnect = True

        event.listen(engine, "before_cursor_execute", before_cursor_execute, retval=True)
        if disconnect:
            event.listen(engine, "handle_error", handle_error)
        try:
            yield
        finally:
            event.remove(engine, "before_cursor_execute", before_cursor_execute)
            if disconnect:
                event.remove(engine, "handle_error", handle_error)

    def test_chat_does_not_reload_the_user_after_live_data_failure(self):
        """实时数据失败后会话被回滚、current_user 随之过期。数据库还没恢复时，
        不能为了取 user_id 再查一次库：/chat 会 500，/chat/stream 会返回空的 200。"""
        for path in ("/api/v1/ai/chat", "/api/v1/ai/chat/stream"):
            state = {"down": False}

            def live_data_fails(_analyzer, _message):
                state["down"] = True  # 从这里开始数据库"挂了"
                raise SQLAlchemyOperationalError("SELECT 1", {}, Exception("database is unavailable"))

            with self.subTest(path=path):
                with patch("app.api.v1.ai.InventoryAnalyzer.query_by_intent", live_data_fails), \
                        self._failing_sql(lambda _sql: state["down"]):
                    response, context = self._chat("库存情况怎么样", path=path)

                self.assertEqual(response.status_code, 200, response.text)
                self.assertIn("实时业务数据本次获取失败", context)
                self.assertEqual(self.last_dify_call.get("user_id"), self._staff_user_id())
                if path.endswith("stream"):
                    self.assertIn("data: ", response.text)

    def test_chat_stream_injects_live_context(self):
        response, context = self._chat("库存情况怎么样", path="/api/v1/ai/chat/stream")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("data: ", response.text)
        self.assertIn("实时业务数据（来自数据库）", context)

    def test_chat_recovers_the_session_after_live_data_disconnect(self):
        """概览查询断线：要回滚会话并注明"本次不可用"，同一请求里后面的销售预测照常能查。"""
        with self._failing_sql(lambda sql: "sum(inventories.quantity" in sql, disconnect=True):
            response, context = self._chat("预测未来一周库存销量")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("实时业务数据本次获取失败", context)
        self.assertNotIn("库存数据获取失败", context)
        self.assertIn("销售预测（", context)
        self.assertNotIn("销售预测本次不可用", context)

    def test_chat_still_answers_when_nl_to_sql_model_fails_or_hangs(self):
        async def fails(**_kwargs):
            raise RuntimeError("Dify NL-to-SQL 请求失败: ConnectTimeout")

        async def hangs(**_kwargs):
            await asyncio.sleep(5)
            return "SELECT name FROM products"

        for label, generate_sql in (("fails", fails), ("hangs", hangs)):
            with self.subTest(label), patch("app.api.v1.ai.NL_TO_SQL_CHAT_TIMEOUT_SECONDS", 0.2):
                response, context = self._chat("查询所有产品的数量", generate_sql=generate_sql)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIn("NL-to-SQL 查询本次不可用", context)

    def test_chat_timeout_never_abandons_a_query_that_is_running(self):
        """聊天里的超时只管"等模型生成 SQL"。SQL 已经在线程里执行时（它有自己的数据库级上限），
        不能丢下它先返回：请求结束会关闭数据库会话，而后台线程还在用这个会话。"""
        from app.services.nl_to_sql_service import NLToSQLService

        real_execute = NLToSQLService.execute_sql

        def slow_execute(db, sql, max_rows=100):
            time.sleep(0.6)
            return real_execute(db, sql, max_rows)

        with patch(
            "app.services.nl_to_sql_service.NLToSQLService.execute_sql", side_effect=slow_execute
        ), patch("app.api.v1.ai.NL_TO_SQL_CHAT_TIMEOUT_SECONDS", 0.2):
            response, context = self._chat("查询所有产品的数量")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn("本次不可用", context)
        self.assertIn("iPhone 14 Pro", context)

    def test_nl_to_sql_releases_the_request_connection_before_executing(self):
        """NL-to-SQL 用自己借的连接执行。请求会话手里那条要先还回连接池，否则每个请求同时占两条：
        十几个并发的分析类提问就会互相等，等到连接池超时（30 秒）。"""
        from app.services.nl_to_sql_service import NLToSQLService

        real_execute = NLToSQLService.execute_sql
        held = []

        def counting_execute(db, sql, max_rows=100):
            held.append(database_module.engine.pool.checkedout())
            return real_execute(db, sql, max_rows)

        class FakeDify:
            async def generate_sql(self, **_kwargs):
                return "SELECT name, sku FROM products ORDER BY name"

        with patch(
            "app.services.nl_to_sql_service.NLToSQLService.execute_sql", side_effect=counting_execute
        ):
            response, context = self._chat("查询所有产品的数量")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertIn("iPhone 14 Pro", context)

            with patch("app.api.v1.ai.get_dify_service", return_value=FakeDify()):
                response = self._request(
                    "post",
                    "/api/v1/ai/nl-to-sql",
                    json={"question": "列出所有产品", "max_rows": 10},
                    headers=self.auth_headers,
                )
            self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(held, [0, 0])

    def test_ai_endpoints_do_not_hold_a_connection_while_waiting_on_dify(self):
        """等 Dify 回答可能要几十秒：这期间请求不能一直占着鉴权时借的数据库连接，
        否则十几个人同时聊天就把连接池（默认 5 + 10 条）占满，别的页面全都卡住。"""
        held: dict = {}

        def note(key):
            held.setdefault(key, []).append(database_module.engine.pool.checkedout())

        class FakeDify:
            async def chat(self, **_kwargs):
                note("chat")
                return {"answer": "好的", "conversation_id": "c1", "message_id": "m1"}

            async def chat_stream(self, **_kwargs):
                note("stream")
                yield '{"event": "message", "answer": "好的"}'

            async def get_conversations(self, **_kwargs):
                note("conversations")
                return {"data": []}

            async def get_conversation_messages(self, **_kwargs):
                note("messages")
                return {"data": []}

        calls = [
            ("post", "/api/v1/ai/chat", {"message": "库存情况", "include_context": True}),
            ("post", "/api/v1/ai/chat", {"message": "你好", "include_context": False}),
            ("post", "/api/v1/ai/chat/stream", {"message": "库存情况"}),
            ("get", "/api/v1/ai/conversations", None),
            ("get", "/api/v1/ai/conversations/c1/messages", None),
        ]
        with patch("app.api.v1.ai.get_dify_service", return_value=FakeDify()):
            for method, url, body in calls:
                kwargs = {"json": body} if body is not None else {}
                response = self._request(method, url, headers=self.auth_headers, **kwargs)
                self.assertEqual(response.status_code, 200, f"{url}: {response.text}")
        self.assertEqual(
            held, {"chat": [0, 0], "stream": [0], "conversations": [0], "messages": [0]}
        )

    def test_rag_and_insight_endpoints_do_not_hold_a_connection_while_working(self):
        """知识库检索、重建索引可能要调嵌入接口，产品洞察要调 OpenAI，都可能要几十秒。
        这期间不能一直占着鉴权时借的数据库连接（连接池默认 5 + 10 条）。"""
        from app.api.v1 import ai as ai_api

        held: dict = {}

        def note(key, result):
            def record(*_args, **_kwargs):
                held.setdefault(key, []).append(database_module.engine.pool.checkedout())
                return result

            return record

        admin = self._login("boss")
        calls = [
            ("post", "/api/v1/ai/rag/query", {"question": "安全库存怎么定"}, self.auth_headers),
            ("get", "/api/v1/ai/rag/status", None, self.auth_headers),
            ("post", "/api/v1/ai/rag/reindex", None, admin),
            ("post", "/api/v1/ai/insights", {"product": {"name": "滤清器"}}, self.auth_headers),
        ]
        with patch.object(ai_api.rag_service, "query", note("query", {"answer": "", "sources": []})), patch.object(
            ai_api.rag_service, "status", note("status", {"chunks": 0})
        ), patch.object(ai_api.rag_service, "reindex", note("reindex", None)), patch.object(
            ai_api.ai_service, "generate_product_insights", note("insights", "ok")
        ):
            for method, url, body, headers in calls:
                kwargs = {"json": body} if body is not None else {}
                response = self._request(method, url, headers=headers, **kwargs)
                self.assertEqual(response.status_code, 200, f"{url}: {response.text}")
        # rag/reindex 重建完还会调一次 status
        self.assertEqual(held, {"query": [0], "status": [0, 0], "reindex": [0], "insights": [0]})

    def test_chat_errors_do_not_echo_upstream_details(self):
        """Dify 请求出错时只回通用提示：httpx 拒绝发送带非法字符的请求头时，报错里就是整个
        "Bearer 密钥"，原样返回的话任何登录用户都能在聊天框里看到 Dify 密钥。"""
        import httpx
        from app.services import dify_service as dify_module

        real_client = httpx.AsyncClient

        def leaky(request):
            raise httpx.LocalProtocolError(f"Illegal header value {request.headers['authorization']!r}")

        def client(**kwargs):
            return real_client(transport=httpx.MockTransport(leaky), **kwargs)

        service = dify_module.DifyService()
        service.api_key = "app-SECRET-KEY"
        with patch.object(dify_module.httpx, "AsyncClient", client), patch(
            "app.api.v1.ai.get_dify_service", return_value=service
        ):
            response = self._request(
                "post",
                "/api/v1/ai/chat",
                json={"message": "你好", "include_context": False},
                headers=self.auth_headers,
            )
        self.assertEqual(response.status_code, 502, response.text)
        self.assertNotIn("SECRET", response.text)
        self.assertIn("AI 服务暂时不可用", response.json()["detail"])

    @contextmanager
    def _dify_http(self, handler):
        """用真的 DifyService，但它发出的 HTTP 请求交给 handler(request)：返回 httpx.Response 或抛异常。"""
        import httpx
        from app.services import dify_service as dify_module

        real_client = httpx.AsyncClient

        def client(**kwargs):
            return real_client(transport=httpx.MockTransport(handler), **kwargs)

        service = dify_module.DifyService()
        service.api_key = "app-SECRET-KEY"
        with patch.object(dify_module.httpx, "AsyncClient", client), patch(
            "app.api.v1.ai.get_dify_service", return_value=service
        ):
            yield

    @staticmethod
    def _dify_failures():
        """Dify 出错的几种样子，每种都带着不该给用户看的 SECRET。"""
        import httpx

        def unauthorized(request):
            return httpx.Response(401, json={"code": "unauthorized", "message": "token SECRET invalid", "status": 401})

        def html_page(request):
            return httpx.Response(200, text="<html>nginx SECRET</html>")

        def not_an_object(request):
            return httpx.Response(200, json=["SECRET"])

        def refused(request):
            raise httpx.LocalProtocolError(f"Illegal header value {request.headers['authorization']!r}")

        def too_slow(request):
            raise httpx.ReadTimeout("SECRET timed out", request=request)

        return {
            "401": unauthorized,
            "html": html_page,
            "list": not_an_object,
            "refused": refused,
            "timeout": too_slow,
        }

    def test_chat_does_not_show_error_fields_from_dify(self):
        """Dify（或 DIFY_API_BASE 指向的代理）回 200 但带着 error 字段：只给固定提示。
        error 是 null 的正常回答照常返回；answer 是 null 时用兜底回答，不是 500。"""
        import httpx
        from app.services.dify_service import CHAT_UNAVAILABLE

        def reply(body):
            return lambda request: httpx.Response(200, json=body)

        chat = {"message": "你好", "include_context": False}
        with self._dify_http(reply({"error": "upstream SECRET detail", "answer": "SECRET"})):
            response = self._request("post", "/api/v1/ai/chat", json=chat, headers=self.auth_headers)
        self.assertEqual(response.status_code, 502, response.text)
        self.assertNotIn("SECRET", response.text)
        self.assertEqual(response.json()["detail"], CHAT_UNAVAILABLE)

        with self._dify_http(reply({"answer": "好的", "conversation_id": "c1", "error": None})):
            response = self._request("post", "/api/v1/ai/chat", json=chat, headers=self.auth_headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["answer"], "好的")

        with self._dify_http(reply({"answer": None, "conversation_id": None})):
            response = self._request("post", "/api/v1/ai/chat", json=chat, headers=self.auth_headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["answer"])
        self.assertEqual(response.json()["conversation_id"], "")

    def test_chat_stream_hides_upstream_error_details(self):
        """流式聊天出错也只给固定提示：Dify 流里的 error 事件（可能带模型厂商的报错、部分密钥）、
        非 200 响应、连不上、超时，都变成一条 event=error 的固定提示，然后结束。"""
        import json
        import httpx
        from app.services.dify_service import CHAT_TIMEOUT, CHAT_UNAVAILABLE

        def events(text):
            return [json.loads(line[5:]) for line in text.splitlines() if line.startswith("data:")]

        def stream_with_error(request):
            body = (
                'data: {"event": "message", "answer": "你好"}\n\n'
                "event: ping\n\n"
                'data: {"event": "error", "status": 400, "code": "x", "message": "bad key sk-SECRET"}\n\n'
            )
            return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

        failures = self._dify_failures()
        cases = {
            "error-event": (stream_with_error, CHAT_UNAVAILABLE, ["你好"]),
            "401": (failures["401"], CHAT_UNAVAILABLE, []),
            "refused": (failures["refused"], CHAT_UNAVAILABLE, []),
            "timeout": (failures["timeout"], CHAT_TIMEOUT, []),
        }
        chat = {"message": "你好", "include_context": False}
        for name, (handler, message, answers) in cases.items():
            with self.subTest(case=name), self._dify_http(handler):
                response = self._request("post", "/api/v1/ai/chat/stream", json=chat, headers=self.auth_headers)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertNotIn("SECRET", response.text)
                received = events(response.text)
                self.assertEqual([e["answer"] for e in received if e.get("event") == "message"], answers)
                self.assertEqual(received[-1]["event"], "error")
                self.assertEqual(received[-1]["message"], message)

    def test_conversation_routes_hide_upstream_errors(self):
        """对话列表/历史以前把 Dify 的响应原样转回：出错时状态码还是 200、内容是 Dify 的报错原文；
        连不上、超时直接 500。现在出错一律 502 + 固定提示。"""
        import httpx
        from app.services.dify_service import CHAT_TIMEOUT, CHAT_UNAVAILABLE

        listings = {
            "/api/v1/ai/conversations": {
                "limit": 20, "has_more": False, "data": [{"id": "c1", "name": "库存", "created_at": 1}],
            },
            "/api/v1/ai/conversations/c1/messages": {
                "limit": 20,
                "has_more": False,
                "data": [{"id": "m1", "conversation_id": "c1", "query": "库存？", "answer": "充足", "created_at": 1}],
            },
        }
        for url, listing in listings.items():
            with self.subTest(url=url, case="ok"), self._dify_http(
                lambda request, listing=listing: httpx.Response(200, json=listing)
            ):
                response = self._request("get", url, headers=self.auth_headers)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json(), listing)
            for name, handler in self._dify_failures().items():
                with self.subTest(url=url, case=name), self._dify_http(handler):
                    response = self._request("get", url, headers=self.auth_headers)
                    self.assertEqual(response.status_code, 502, response.text)
                    self.assertNotIn("SECRET", response.text)
                    expected = CHAT_TIMEOUT if name == "timeout" else CHAT_UNAVAILABLE
                    self.assertEqual(response.json()["detail"], expected)

    def test_dashboard_errors_do_not_expose_exception_text(self):
        """仪表板查询出错只回通用提示：SQLAlchemy 的报错里有 SQL 和参数，连不上 MySQL 时还有 RDS 地址。"""
        from app.services.dashboard_service import DashboardService

        routes = {
            "get_full_dashboard": "/api/v1/dashboard/",
            "get_dashboard_stats": "/api/v1/dashboard/stats",
            "get_stock_status": "/api/v1/dashboard/stock-status",
            "get_recent_activities": "/api/v1/dashboard/activities",
            "get_inventory_alerts": "/api/v1/dashboard/alerts",
            "get_top_products": "/api/v1/dashboard/top-products",
            "get_warehouse_utilization": "/api/v1/dashboard/warehouse-utilization",
            "get_order_status_distribution": "/api/v1/dashboard/order-status-distribution",
            "get_inventory_sales_trend": "/api/v1/dashboard/inventory-sales-trend",
            "get_product_movement": "/api/v1/dashboard/product-movement",
            "get_category_distribution": "/api/v1/dashboard/category-distribution",
        }
        leak = RuntimeError("(pymysql.err.OperationalError) Can't connect to MySQL server on 'rm-SECRET.mysql.rds.aliyuncs.com'")
        for method, url in routes.items():
            with self.subTest(route=url), patch.object(DashboardService, method, side_effect=leak):
                response = self._request("get", url, headers=self.auth_headers)
                self.assertEqual(response.status_code, 500, response.text)
                self.assertNotIn("SECRET", response.text)
                self.assertNotIn("pymysql", response.text)
                self.assertIn("请稍后重试", response.json()["detail"])

    @staticmethod
    def _sse(*events, content_type="text/event-stream"):
        """假的 Dify 流式响应：dict 发成一条 "data: JSON"，字符串原样发（自己写 event: 行、注释、空行）。"""
        import json
        import httpx

        body = "".join(
            event if isinstance(event, str) else f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
            for event in events
        )
        return lambda request: httpx.Response(200, text=body, headers={"content-type": content_type})

    def _chat_stream(self, handler, **extra):
        """用 handler 假扮 Dify 调 /ai/chat/stream，返回响应和前端收到的事件。"""
        import json

        chat = {"message": "你好", "include_context": False, **extra}
        with self._dify_http(handler):
            response = self._request("post", "/api/v1/ai/chat/stream", json=chat, headers=self.auth_headers)
        events = [json.loads(line[5:]) for line in response.text.split("\n") if line.startswith("data:")]
        return response, events

    def test_chat_stream_relays_only_answer_text(self):
        """流式聊天按白名单转发：Chatflow 的工作流/节点事件里有完整提示词（process_data）和输入，
        智能体的 agent_thought 里有工具返回的原文，message_end 里有知识库引用……这些都不转；
        回答文字和 message_end 也只带固定的几个字段（类型不对的不带）。message_end 之后的不再转。
        按 SSE 的规矩解析：一条消息到空行为止，多行 data: 连起来算一条。"""
        ids = {"message_id": "m1", "conversation_id": "c1"}
        upstream = self._sse(
            {"event": "workflow_started", "task_id": "t1", "data": {"inputs": {"sys.query": "SECRET prompt"}}},
            {"event": "node_finished", "data": {"status": "succeeded", "process_data": {"prompts": "SECRET prompt"}}},
            "event: ping\n\n",
            ": SECRET comment\n\n",
            {"event": "message", **ids, "answer": "库存", "created_at": 1, "task_id": "t1", "metadata": "SECRET"},
            {"event": "agent_thought", **ids, "thought": "SECRET", "observation": "SECRET tool output"},
            {"event": "agent_message", **ids, "answer": "充足", "created_at": 2},
            {"event": "message_file", "id": "f1", "url": "http://files.internal/SECRET"},
            {"event": "message", "message_id": 3, "conversation_id": None, "answer": "。", "created_at": True},
            {"event": "message", **ids, "answer": None, "error": "SECRET"},
            {"event": "message_replace", **ids, "answer": "（已替换）", "created_at": 4},
            'data: {"event": "message", "message_id": "m1",\n'
            'data: "conversation_id": "c1", "answer": "！", "created_at": 5}\n\n',
            {"event": "tts_message", **ids, "audio": "SECRET"},
            {"event": "iteration_completed", "data": {"outputs": "SECRET"}},
            {"event": "some_future_event", "answer": "SECRET"},
            {"event": "workflow_finished", "data": {"status": "succeeded", "outputs": {"answer": "SECRET"}}},
            {"event": "message_end", **ids, "metadata": {"retriever_resources": [{"content": "SECRET"}]}},
            {"event": "message", **ids, "answer": "SECRET after message_end"},
        )
        response, events = self._chat_stream(upstream)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn("SECRET", response.text)
        self.assertEqual(
            events,
            [
                {"event": "message", **ids, "answer": "库存", "created_at": 1},
                {"event": "agent_message", **ids, "answer": "充足", "created_at": 2},
                {"event": "message", "answer": "。"},
                {"event": "message_replace", **ids, "answer": "（已替换）", "created_at": 4},
                {"event": "message", **ids, "answer": "！", "created_at": 5},
                {"event": "message_end", **ids},
            ],
        )

    def test_chat_stream_upstream_failures_end_with_one_fixed_error(self):
        """出错时前端只收到一条固定提示的 error 事件，然后流结束：error 事件（包括只用 SSE 的 "event: error"
        行标出、data 里没有 event 键甚至不是 JSON 的，event: 行写在 data: 行前后都算）、失败的工作流
        （status 是 failed，data.error 是模型厂商的报错原文）、200 但不是 SSE、没有 message_end 流就断了。
        报错原文截断后只写进服务器日志。节点出错不结束流（Dify 可能按错误处理策略接着跑）：只记 warning，
        记的是 data.error，不是它前面很长的提示词。"""
        import httpx
        from app.services.dify_service import CHAT_UNAVAILABLE

        ids = {"message_id": "m1", "conversation_id": "c1"}
        hello = {"event": "message", **ids, "answer": "你好", "created_at": 1}
        end = {"event": "message_end", **ids}
        fixed_error = {"event": "error", "status": 502, "code": "upstream_error", "message": CHAT_UNAVAILABLE}
        leak = "Incorrect API key provided: sk-SECRET, base_url=http://llm.internal:8000/v1. " * 40
        # 字段顺序同 Dify：inputs、process_data（完整提示词）在 status、error 前面
        prompt = "SECRET prompt " * 100
        node_failed = {
            "node_type": "llm", "title": "LLM", "inputs": {"sys.query": prompt}, "process_data": {"prompts": prompt},
            "status": "failed", "error": leak,
        }
        failures = self._dify_failures()
        # 用例名: (假 Dify, 出错前转给前端的事件, 日志里应该有的 Dify 报错原文)
        cases = {
            "error-event": (
                self._sse(hello, {"event": "error", "status": 400, "message": leak}, end), [hello], "sk-SECRET"
            ),
            "workflow-failed": (
                self._sse(hello, {"event": "workflow_finished", "data": {"status": "failed", "error": leak}}, end),
                [hello],
                "sk-SECRET",
            ),
            "sse-error-field": (
                self._sse(hello, 'event: error\ndata: {"status": 500, "message": "%s"}\n\n' % leak, end),
                [hello],
                "sk-SECRET",
            ),
            "sse-error-field-after-data": (
                self._sse(hello, 'data: {"status": 500, "message": "%s"}\nevent: error\n\n' % leak, end),
                [hello],
                "sk-SECRET",
            ),
            "sse-error-field-not-json": (
                self._sse(hello, f"event:error\ndata: {leak}\n\n", end), [hello], "sk-SECRET"
            ),
            "no-message-end": (self._sse(hello), [hello], None),
            "empty-stream": (self._sse(), [], None),
            "html": (failures["html"], [], "nginx SECRET"),
            "json-list": (failures["list"], [], "SECRET"),
            "sse-sent-as-json": (self._sse(hello, end, content_type="application/json"), [], None),
        }
        for name, (handler, forwarded, upstream_text) in cases.items():
            with self.subTest(case=name):
                with self.assertLogs("app.services.dify_service", "ERROR") as logged:
                    response, events = self._chat_stream(handler)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertNotIn("SECRET", response.text)
                self.assertEqual(events, forwarded + [fixed_error])
                messages = [record.getMessage() for record in logged.records]
                self.assertTrue(all(len(message) < 1000 for message in messages), messages)
                if upstream_text:
                    self.assertTrue(any(upstream_text in message for message in messages), messages)

        # 节点出错（failed，或按错误处理策略接着跑的 exception）：回答和 message_end 照常转完，报错只记 warning
        node_errors = {"node-failed": node_failed, "node-error-text": {"status": "exception", "error": leak}}
        for name, node in node_errors.items():
            with self.subTest(case=name):
                with self.assertLogs("app.services.dify_service", "WARNING") as logged:
                    node_finished = {"event": "node_finished", "data": node}
                    response, events = self._chat_stream(self._sse(hello, node_finished, end))
                self.assertNotIn("SECRET", response.text)
                self.assertEqual(events, [hello, end])
                node_logs = [r.getMessage() for r in logged.records if "sk-SECRET" in r.getMessage()]
                self.assertEqual(len(node_logs), 1, node_logs)
                self.assertLess(len(node_logs[0]), 1000)
                self.assertNotIn("SECRET prompt", node_logs[0])

        # 嵌套极深的 JSON（解析时抛 RecursionError）同不是 JSON 的 data：跳过这一条，流照常转完
        deep = "data: " + "[" * 100_000 + "]" * 100_000 + "\n\n"
        response, events = self._chat_stream(self._sse(deep, hello, end))
        self.assertEqual(events, [hello, end])

        # 200 但不是 SSE 的响应只读开头写日志：很长（甚至不结束）的响应不等它读完，马上回固定提示
        pulled = []

        async def long_page():
            for _ in range(1000):
                pulled.append(1)
                yield b"<html>" + b"x" * 1000

        response, events = self._chat_stream(
            lambda request: httpx.Response(200, content=long_page(), headers={"content-type": "text/html"})
        )
        self.assertEqual(events, [fixed_error])
        self.assertLess(len(pulled), 10)

    def test_chat_starts_a_new_conversation_when_dify_does_not_know_the_stored_one(self):
        """浏览器里存着的 conversation_id 已被删除、或是上一个用户的：Dify 回 404 "Conversation Not Exists."，
        以前每次都 502，聊天框就再也用不了。现在去掉 conversation_id 重试一次（开新对话），回答里带着新的
        conversation_id（前端回答成功后照常存下）。别的状态码不重试；重试也只有这一次。"""
        import json
        import httpx
        from app.services.dify_service import CHAT_UNAVAILABLE

        def dify(status_with_stored_id, status_without=200):
            sent = []

            def handler(request):
                body = json.loads(request.content)
                sent.append(body.get("conversation_id"))
                status = status_with_stored_id if "conversation_id" in body else status_without
                if status != 200:
                    return httpx.Response(status, json={"code": "x", "message": "Conversation Not Exists. SECRET"})
                if body["response_mode"] == "streaming":
                    return self._sse(
                        {"event": "message", "message_id": "m2", "conversation_id": "new-c", "answer": "好的"},
                        {"event": "message_end", "message_id": "m2", "conversation_id": "new-c"},
                    )(request)
                return httpx.Response(200, json={"answer": "好的", "conversation_id": "new-c", "message_id": "m2"})

            return handler, sent

        def chat(handler, **extra):
            body = {"message": "你好", "include_context": False, **extra}
            with self._dify_http(handler):
                return self._request("post", "/api/v1/ai/chat", json=body, headers=self.auth_headers)

        handler, sent = dify(404)
        response = chat(handler, conversation_id="old-c")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["conversation_id"], "new-c")
        self.assertEqual(sent, ["old-c", None])

        handler, sent = dify(404)
        response, events = self._chat_stream(handler, conversation_id="old-c")
        self.assertEqual(
            events,
            [
                {"event": "message", "message_id": "m2", "conversation_id": "new-c", "answer": "好的"},
                {"event": "message_end", "message_id": "m2", "conversation_id": "new-c"},
            ],
        )
        self.assertEqual(sent, ["old-c", None])

        fixed_error = {"event": "error", "status": 502, "code": "upstream_error", "message": CHAT_UNAVAILABLE}
        for status_with_stored_id, status_without, expected_sent in (
            (400, 200, ["old-c"]),
            (500, 200, ["old-c"]),
            (404, 404, ["old-c", None]),
        ):
            with self.subTest(status=status_with_stored_id, retry_status=status_without):
                handler, sent = dify(status_with_stored_id, status_without)
                response = chat(handler, conversation_id="old-c")
                self.assertEqual(response.status_code, 502, response.text)
                self.assertEqual(response.json()["detail"], CHAT_UNAVAILABLE)
                self.assertEqual(sent, expected_sent)

                handler, sent = dify(status_with_stored_id, status_without)
                response, events = self._chat_stream(handler, conversation_id="old-c")
                self.assertNotIn("SECRET", response.text)
                self.assertEqual(events, [fixed_error])
                self.assertEqual(sent, expected_sent)

        # 没带 conversation_id 时的 404 不重试
        handler, sent = dify(200, status_without=404)
        response = chat(handler)
        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(sent, [None])

    def test_conversation_routes_return_only_allow_listed_fields(self):
        """对话列表/历史记录按白名单字段重建：Dify 的消息里有生成失败时模型厂商的报错原文（error）、
        智能体工具返回的原文（agent_thoughts[].observation）、知识库引用（retriever_resources）；
        query 是拼上背景信息的整段提示词，只显示用户的问题。格式不对的条目跳过。"""
        import httpx
        from app.services.dify_service import CHAT_UNAVAILABLE

        conversations = {
            "limit": 20,
            "has_more": True,
            "data": [
                {"id": "c1", "name": "库存", "created_at": 1, "inputs": {"x": "SECRET"}, "introduction": "SECRET"},
                "SECRET not an object",
                {"id": 7, "name": "SECRET id is not text", "created_at": 1},
                {"id": "c2", "name": "SECRET no created_at"},
                {"id": "c3", "name": "SECRET bool created_at", "created_at": True},
            ],
        }
        # 背景信息里碰巧也有 "[用户问题]" 这一行：按最后一个切，背景信息一点不露
        prompt = (
            "[系统提供的背景信息]\n【实时业务数据（来自数据库）】SECRET 库存 25 件"
            "\n\n[用户问题]\nSECRET 知识库原文\n\n[用户问题]\n现在库存多少？"
        )
        messages = {
            "limit": 20,
            "has_more": False,
            "data": [
                {
                    "id": "m1", "conversation_id": "c1", "query": prompt, "answer": "25 件", "created_at": 1,
                    "status": "normal", "error": None, "inputs": {"SECRET": 1},
                    "retriever_resources": [{"content": "SECRET knowledge"}],
                    "agent_thoughts": [{"tool": "http", "observation": "SECRET tool output"}],
                },
                {
                    "id": "m2", "conversation_id": "c1", "query": "你好", "answer": "SECRET partial", "created_at": 2,
                    "status": "error", "error": "[openai] Incorrect API key provided: sk-SECRET",
                },
                {
                    "id": "m3", "conversation_id": "c1", "query": "再试一次", "answer": "SECRET", "created_at": 3,
                    "status": "normal", "error": "SECRET provider error",
                },
                {"id": "m4", "conversation_id": "c1", "query": None, "answer": "SECRET", "created_at": 4},
                ["SECRET"],
            ],
        }
        cases = {
            "/api/v1/ai/conversations": (
                conversations,
                {"data": [{"id": "c1", "name": "库存", "created_at": 1}], "has_more": True, "limit": 20},
            ),
            "/api/v1/ai/conversations/c1/messages": (
                messages,
                {
                    "data": [
                        {"id": "m1", "conversation_id": "c1", "query": "现在库存多少？", "answer": "25 件",
                         "created_at": 1},
                        {"id": "m2", "conversation_id": "c1", "query": "你好", "answer": CHAT_UNAVAILABLE,
                         "created_at": 2},
                        {"id": "m3", "conversation_id": "c1", "query": "再试一次", "answer": CHAT_UNAVAILABLE,
                         "created_at": 3},
                    ],
                    "has_more": False,
                    "limit": 20,
                },
            ),
        }
        for url, (body, expected) in cases.items():
            with self.subTest(url=url), self._dify_http(lambda request, body=body: httpx.Response(200, json=body)):
                response = self._request("get", url, headers=self.auth_headers)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertNotIn("SECRET", response.text)
                self.assertEqual(response.json(), expected)

            # Dify 风格的报错、或者 data 不是列表，却是 HTTP 200：同出错，502 + 固定提示
            for bad in ({"code": "provider_not_initialize", "message": "SECRET", "status": 400}, {"data": "SECRET"}):
                with self.subTest(url=url, body=bad), self._dify_http(
                    lambda request, bad=bad: httpx.Response(200, json=bad)
                ):
                    response = self._request("get", url, headers=self.auth_headers)
                    self.assertEqual(response.status_code, 502, response.text)
                    self.assertNotIn("SECRET", response.text)
                    self.assertEqual(response.json()["detail"], CHAT_UNAVAILABLE)

    def test_very_deeply_nested_json_from_dify_is_treated_as_invalid(self):
        """嵌套极深的 JSON 解析时抛 RecursionError（不是 ValueError）：以前直接 500，现在同非法 JSON，502 + 固定提示。"""
        import httpx
        from app.services.dify_service import CHAT_UNAVAILABLE

        deep = ("[" * 100_000 + "]" * 100_000).encode()

        def handler(request):
            return httpx.Response(200, content=deep, headers={"content-type": "application/json"})

        calls = [
            ("post", "/api/v1/ai/chat", {"json": {"message": "你好", "include_context": False}}),
            ("get", "/api/v1/ai/conversations", {}),
            ("get", "/api/v1/ai/conversations/c1/messages", {}),
        ]
        for method, url, kwargs in calls:
            with self.subTest(url=url), self._dify_http(handler):
                response = self._request(method, url, headers=self.auth_headers, **kwargs)
                self.assertEqual(response.status_code, 502, response.text)
                self.assertEqual(response.json()["detail"], CHAT_UNAVAILABLE)

    def test_websocket_pong_carries_a_utc_timestamp_not_the_connection_object(self):
        """心跳回复以前是 str(websocket)：连接对象的 repr（类路径和内存地址）。现在是 UTC 的 ISO-8601 时间。"""
        from datetime import timedelta, timezone
        from starlette.testclient import TestClient
        from app.core.security import create_user_token

        session = SessionLocal()
        try:
            user_id = session.query(User).filter(User.username == "manager").one().id
        finally:
            session.close()

        client = TestClient(app)  # 不用 with：不触发启动事件（建表、启动定时任务）
        with client.websocket_connect(f"/api/v1/ws/notifications?token={create_user_token(user_id)}") as ws:
            ws.receive_json()
            ws.send_text("ping")
            pong = ws.receive_json()
        self.assertEqual(pong["type"], "pong")
        stamp = datetime.fromisoformat(pong["data"]["timestamp"])
        self.assertEqual(stamp.utcoffset(), timedelta(0))
        self.assertLess(abs(datetime.now(timezone.utc) - stamp), timedelta(minutes=1))

    def test_chat_stream_carries_on_past_node_errors_dify_handled(self):
        """节点出错、但 Dify 接着往下跑：节点的错误处理策略（默认值、异常分支）发的 node_finished 是 status
        "exception"，迭代设成"出错继续"时迭代里的节点是 "failed"；之后照常有回答、message_end，workflow_finished
        是 partial-succeeded / succeeded。以前第一条带 error 的 node_finished 就结束流，前端只收到固定提示，
        回答全丢了（同一个问题走阻塞的 /chat 是 200 + 回答）。现在节点的报错只记 warning，回答照常转完；
        没有错误处理的节点出错时 Dify 还会发 workflow_finished(failed) 和 error 事件，那时才给固定提示。"""
        import logging
        from app.services.dify_service import CHAT_UNAVAILABLE

        ids = {"message_id": "m1", "conversation_id": "c1"}
        answer = {"event": "message", **ids, "answer": "库存充足（用默认值回答）", "created_at": 1}
        end = {"event": "message_end", **ids}
        leak = "[openai] Rate limit reached for sk-SECRET, base_url=http://llm.internal:8000/v1. " * 40
        prompt = "SECRET prompt " * 100
        # 字段顺序同 Dify：inputs、process_data（完整提示词）在 status、error 前面
        llm = {"node_type": "llm", "title": "LLM", "inputs": {"sys.query": prompt}, "process_data": {"prompts": prompt}}

        def run(node_status, finished_status, **node_extra):
            finished = {"status": finished_status, "error": None, "exceptions_count": 1}
            return self._sse(
                {"event": "workflow_started", "data": {"id": "w1"}},
                {"event": "node_finished", "data": {**llm, **node_extra, "status": node_status, "error": leak}},
                answer,
                {"event": "workflow_finished", "data": finished},
                end,
            )

        handled = {
            "error-strategy": run("exception", "partial-succeeded"),
            "iteration-continue-on-error": run("failed", "succeeded", iteration_id="it1"),
        }
        for name, handler in handled.items():
            with self.subTest(case=name):
                with self.assertLogs("app.services.dify_service", "WARNING") as logged:
                    response, events = self._chat_stream(handler)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertNotIn("SECRET", response.text)
                self.assertEqual(events, [answer, end])
                self.assertEqual([r for r in logged.records if r.levelno >= logging.ERROR], [])
                node_logs = [r.getMessage() for r in logged.records if "sk-SECRET" in r.getMessage()]
                self.assertEqual(len(node_logs), 1, node_logs)
                self.assertNotIn("SECRET prompt", node_logs[0])  # 记的是 data.error，不是它前面很长的提示词
                self.assertLess(len(node_logs[0]), 1000)

        # 没有错误处理的节点出错：Dify 接着发 workflow_finished(failed) 和 error 事件，没有回答，也没有 message_end
        unhandled = self._sse(
            {"event": "node_finished", "data": {**llm, "status": "failed", "error": leak}},
            {"event": "workflow_finished", "data": {"status": "failed", "error": leak}},
            {"event": "error", "status": 500, "code": "internal_server_error", "message": f"Run failed: {leak}"},
        )
        with self.assertLogs("app.services.dify_service", "ERROR") as logged:
            response, events = self._chat_stream(unhandled)
        self.assertNotIn("SECRET", response.text)
        fixed_error = {"event": "error", "status": 502, "code": "upstream_error", "message": CHAT_UNAVAILABLE}
        self.assertEqual(events, [fixed_error])
        self.assertTrue(any("sk-SECRET" in r.getMessage() for r in logged.records))

    def test_chat_stream_splits_upstream_lines_only_at_cr_and_lf(self):
        """SSE 只在 CR、LF、CRLF 处换行。以前用 httpx 的 aiter_lines()，它按 str.splitlines() 分行：上游的 JSON
        不转义非 ASCII 时，字符串里原样的 U+2028、U+2029、U+0085（都是合法 JSON）把一条 data 切成两半——回答片段
        悄悄丢了；message_end 丢了的话，完整的回答后面还跟一条固定报错。现在按字节分行、每行按 UTF-8 解码：
        CRLF、多字节字符被分块切开也不要紧，CRLF 只算一个换行（不然多行 data 中间多出一个空行，这条消息就断了）。"""
        import json
        import httpx

        ids = {"message_id": "m1", "conversation_id": "c1"}
        answer = {"event": "message", **ids, "answer": "第一行 第二行 第三行\u0085。", "created_at": 1}
        end_with_source = {
            "event": "message_end", **ids, "metadata": {"retriever_resources": [{"content": "手册第3页\u0085第4页"}]},
        }

        def body(eol):
            raw = lambda event: json.dumps(event, ensure_ascii=False)  # noqa: E731  不转义非 ASCII，同某些代理/兼容服务
            return (
                f"data: {raw(answer)}{eol}{eol}"
                f'data: {{"event": "message", "message_id": "m1",{eol}'
                f'data: "conversation_id": "c1", "answer": "你好", "created_at": 2}}{eol}{eol}'
                f"data: {raw(end_with_source)}{eol}{eol}"
            ).encode()

        def chunks_after_cr(data):
            return [part + b"\r" for part in data.split(b"\r")[:-1]] + [data.split(b"\r")[-1]]

        def upstream(chunks):
            async def stream():
                for chunk in chunks:
                    yield chunk

            return lambda request: httpx.Response(200, content=stream(), headers={"content-type": "text/event-stream"})

        one_byte_each = lambda data: [data[i:i + 1] for i in range(len(data))]  # noqa: E731
        cases = {
            "lf": [body("\n")],
            "crlf-split-between-chunks": chunks_after_cr(body("\r\n")),
            "crlf-one-byte-per-chunk": one_byte_each(body("\r\n")),  # 每个多字节字符也被切开
            "cr-only-one-byte-per-chunk": one_byte_each(body("\r")),  # 最后的 CR 到流结束才知道是换行
        }
        expected = [
            answer,
            {"event": "message", **ids, "answer": "你好", "created_at": 2},
            {"event": "message_end", **ids},
        ]
        for name, chunks in cases.items():
            with self.subTest(case=name):
                response, events = self._chat_stream(upstream(chunks))
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(events, expected)

        # 不是合法 UTF-8 的字节换成 U+FFFD，不影响这一行别的内容和后面的消息
        broken = 'data: {"event": "message", "message_id": "m1", "conversation_id": "c1", "answer": "坏'.encode()
        end_line = f"data: {json.dumps(end_with_source)}\n\n".encode()
        response, events = self._chat_stream(upstream([broken + b'\xff"}\n\n', end_line]))
        self.assertEqual(events, [{"event": "message", **ids, "answer": "坏�"}, {"event": "message_end", **ids}])

    def test_chat_stream_stops_reading_an_upstream_message_that_never_ends(self):
        """上游一直不换行，或者一条消息一直没有空行：读到上限就不再往下读，以固定提示结束，内存不会一直涨。
        上限以内的长消息照常转发。"""
        import httpx
        from app.services import dify_service as dify_module
        from app.services.dify_service import CHAT_UNAVAILABLE

        fixed_error = {"event": "error", "status": 502, "code": "upstream_error", "message": CHAT_UNAVAILABLE}
        pulled = []

        def upstream(first, repeated, times=100_000):
            async def stream():
                yield first
                for _ in range(times):
                    pulled.append(1)
                    yield repeated

            return lambda request: httpx.Response(200, content=stream(), headers={"content-type": "text/event-stream"})

        with patch.object(dify_module, "_MAX_SSE_MESSAGE_BYTES", 10_000):
            for name, handler in {
                "line-without-newline": upstream(b'data: {"event": "message", "answer": "', b"x" * 100),
                "message-without-blank-line": upstream(b"", b'data: "' + b"x" * 91 + b'"\n'),  # 每行 100 字节
            }.items():
                pulled.clear()
                with self.subTest(case=name):
                    with self.assertLogs("app.services.dify_service", "ERROR"):
                        response, events = self._chat_stream(handler)
                    self.assertEqual(events, [fixed_error])
                    self.assertLess(len(pulled), 1000)

            ids = {"message_id": "m1", "conversation_id": "c1"}
            long_answer = {"event": "message", **ids, "answer": "长" * 2500, "created_at": 1}  # 7500 字节
            response, events = self._chat_stream(self._sse(long_answer, {"event": "message_end", **ids}))
            self.assertEqual(events, [long_answer, {"event": "message_end", **ids}])

    def test_api_keys_from_env_are_stripped(self):
        """.env、Docker/K8s 的密钥文件常带结尾换行：原样放进 Authorization 头，httpx 拒绝发送，
        报错信息里还带着整个密钥。"""
        with patch.dict(
            os.environ,
            {"DIFY_API_KEY": "app-abc\n", "DIFY_NL2SQL_API_KEY": "  ", "OPENAI_API_KEY": "sk-x\r\n"},
        ):
            fresh = config_module.Settings()
        self.assertEqual(fresh.DIFY_API_KEY, "app-abc")
        self.assertIsNone(fresh.DIFY_NL2SQL_API_KEY)
        self.assertEqual(fresh.OPENAI_API_KEY, "sk-x")

    def test_insights_fall_back_instead_of_echoing_openai_errors(self):
        from app.services import ai_service as ai_module

        class Completions:
            @staticmethod
            def create(**_kwargs):
                raise RuntimeError("Connection to https://internal-proxy:8443 failed (key sk-SECRET)")

        service = ai_module.AIService()
        service.client = type("Client", (), {"chat": type("Chat", (), {"completions": Completions})})()
        text = service.generate_product_insights({"name": "滤清器", "sku": "S-1", "price": 50, "inventory": 5})
        self.assertNotIn("SECRET", text)
        self.assertNotIn("internal-proxy", text)
        self.assertIn("S-1", text)  # 换成规则生成的建议

    def test_openai_client_gives_up_well_before_the_proxy_timeout(self):
        """OpenAI SDK 默认等 600 秒、失败再重试 2 次：一个洞察请求能占住一个线程半小时。"""
        import httpx
        from app.services import ai_service as ai_module

        with patch.object(ai_module.settings, "OPENAI_API_KEY", "sk-test"):
            client = ai_module.AIService().client
        timeout = client.timeout
        seconds = timeout.read if isinstance(timeout, httpx.Timeout) else timeout
        self.assertIsNotNone(seconds)
        self.assertLessEqual(seconds * (client.max_retries + 1), 60)

    def _generate_report(self, dify, **patches):
        from app.services import report_service as report_module

        with patch.object(report_module, "get_dify_service", return_value=dify):
            if patches:
                with patch.multiple(report_module.InventoryAnalyzer, **patches):
                    return self._request(
                        "post", "/api/v1/reports/generate", json={"query": "库存情况"}, headers=self.auth_headers
                    )
            return self._request(
                "post", "/api/v1/reports/generate", json={"query": "库存情况"}, headers=self.auth_headers
            )

    def test_report_generation_does_not_hold_a_connection_while_waiting_on_dify(self):
        """生成报告要等 Dify 几十秒：这期间不能占着数据库连接，查库也不能在事件循环上跑。"""
        from app.services.inventory_analyzer import InventoryAnalyzer

        held, seen = [], {}
        real_intent = InventoryAnalyzer.query_by_intent

        def intent(analyzer, message):
            seen["intent"] = threading.current_thread()
            return real_intent(analyzer, message)

        class FakeDify:
            async def chat(self, **_kwargs):
                held.append(database_module.engine.pool.checkedout())
                return {"answer": "# 库存报告\n库存整体正常", "conversation_id": "c1"}

        response = self._generate_report(FakeDify(), query_by_intent=intent)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "completed")
        self.assertEqual(response.json()["summary"], "库存整体正常")
        self.assertEqual(held, [0])
        self.assertIsNot(seen["intent"], threading.main_thread())

    def test_report_failures_are_recorded_without_internal_details(self):
        class FailingDify:
            async def chat(self, **_kwargs):
                return {"error": "AI 服务暂时不可用，请稍后重试"}

        response = self._generate_report(FailingDify())
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "failed")
        self.assertEqual(response.json()["error_message"], "AI 服务暂时不可用，请稍后重试")

        def broken(_analyzer, _message):
            raise SQLAlchemyOperationalError("SELECT secret_column FROM products", {}, Exception("db down"))

        response = self._generate_report(FailingDify(), query_by_intent=broken)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "failed")
        self.assertNotIn("secret_column", response.text)

    def test_report_with_empty_or_non_text_answer_is_marked_failed(self):
        """Dify 回 200 但 answer 不是文本（null、数字、对象）或是空的：以前提取摘要时直接 500，
        报告一直停在"生成中"。要记成失败，给用户一句固定的话。"""
        from app.services.report_service import REPORT_EMPTY_ANSWER

        for label, result in (
            ("object", {"answer": {"text": "x"}}),
            ("number", {"answer": 123}),
            ("null", {"answer": None}),
            ("blank", {"answer": "  \n "}),
            ("missing", {"conversation_id": "c1"}),
        ):
            class OddDify:
                async def chat(self, **_kwargs):
                    return result

            with self.subTest(label):
                response = self._generate_report(OddDify())
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["status"], "failed")
                self.assertEqual(response.json()["error_message"], REPORT_EMPTY_ANSWER)

    def test_cancelled_report_generation_is_marked_failed(self):
        """等 Dify 时请求被取消（比如服务重启）：报告不能一直停在"生成中"。"""
        from app.models.report import Report, ReportStatus
        from app.services import report_service as report_module

        started = asyncio.Event()
        user_id = self._my_id(self.auth_headers)

        class HangingDify:
            async def chat(self, **_kwargs):
                started.set()
                await asyncio.Event().wait()

        async def scenario():
            session = SessionLocal()
            try:
                with patch.object(report_module, "get_dify_service", return_value=HangingDify()):
                    service = report_module.ReportService(session)
                task = asyncio.create_task(service.generate_report(user_id=user_id, query="库存情况", title="取消测试"))
                await started.wait()
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            finally:
                session.close()

        asyncio.run(scenario())
        session = SessionLocal()
        try:
            report = session.query(Report).filter(Report.title == "取消测试").one()
            self.assertEqual(report.status, ReportStatus.FAILED)
            self.assertEqual(report.error_message, report_module.REPORT_INTERRUPTED)
        finally:
            session.close()

    def test_report_cancelled_while_its_record_is_being_created_is_marked_failed(self):
        """建报告记录时就被取消：建记录的线程停不下来，记录随后才写进库，也要记成失败。"""
        from app.models.report import Report, ReportStatus
        from app.services import report_service as report_module

        user_id = self._my_id(self.auth_headers)
        original = report_module.ReportService._create_report
        entered = threading.Event()
        interrupted = (ReportStatus.FAILED, report_module.REPORT_INTERRUPTED)

        def slow_create(service, *args):
            entered.set()
            time.sleep(0.3)
            return original(service, *args)

        def current_state():
            session = SessionLocal()
            try:
                report = session.query(Report).filter(Report.title == "建记录时取消").one_or_none()
                return report and (report.status, report.error_message)
            finally:
                session.close()

        class UnusedDify:
            async def chat(self, **_kwargs):
                raise AssertionError("取消之后不该再调 Dify")

        async def scenario():
            session = SessionLocal()
            try:
                with patch.object(report_module, "get_dify_service", return_value=UnusedDify()):
                    service = report_module.ReportService(session)
                with patch.object(report_module.ReportService, "_create_report", slow_create):
                    task = asyncio.create_task(
                        service.generate_report(user_id=user_id, query="库存情况", title="建记录时取消")
                    )
                    while not entered.is_set():
                        await asyncio.sleep(0.01)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                    for _ in range(100):  # 等建记录的线程写完、再被记成中断
                        if current_state() == interrupted:
                            break
                        await asyncio.sleep(0.05)
            finally:
                session.close()

        asyncio.run(scenario())
        self.assertEqual(current_state(), interrupted)

    def _add_report(self, **fields) -> int:
        """直接往库里写一条 manager 的报告，返回 id。"""
        from app.models.report import Report

        user_id = self._my_id(self.auth_headers)
        session = SessionLocal()
        try:
            report = Report(user_id=user_id, **fields)
            session.add(report)
            session.commit()
            return report.id
        finally:
            session.close()

    @staticmethod
    def _report_state(report_id=None, title=None):
        """按 id（或标题）读出报告的 (status, error_message)；没有这条记录时返回 None。"""
        from app.models.report import Report

        session = SessionLocal()
        try:
            condition = Report.id == report_id if report_id is not None else Report.title == title
            report = session.query(Report).filter(condition).one_or_none()
            return report and (report.status, report.error_message)
        finally:
            session.close()

    def test_report_generation_uses_its_own_sessions_not_the_requests(self):
        """建记录、查数据、写结果都在线程池里跑，各开各的会话。请求被取消时 FastAPI 会关掉请求的会话
        （可能就在事件循环线程上），线程还在用它的话：连接带着没跑完的语句还回连接池、被别的请求借走，
        写结果时报 "Instance is not persistent within this Session"，Dify 的回答就丢了。"""
        from sqlalchemy import inspect as sa_inspect
        from app.models.report import ReportStatus
        from app.services import report_service as report_module

        user_id = self._my_id(self.auth_headers)

        class RequestSession:
            """请求的会话：生成报告的哪一步都不该碰它。"""

            def __getattr__(self, name):
                raise AssertionError(f"生成报告用到了请求的会话（{name}）")

        class FakeDify:
            async def chat(self, **_kwargs):
                return {"answer": "# 周报\n库存整体正常", "conversation_id": "c1"}

        with patch.object(report_module, "get_dify_service", return_value=FakeDify()):
            service = report_module.ReportService(RequestSession())
        report = asyncio.run(service.generate_report(user_id=user_id, query="库存情况", title="独立会话"))

        # 返回的记录已经和会话脱离、列都读好了：路由在事件循环上直接拿它生成响应，不会再查库
        self.assertTrue(sa_inspect(report).detached)
        self.assertEqual(
            (report.status, report.summary, report.error_message), (ReportStatus.COMPLETED, "库存整体正常", None)
        )
        self.assertIsNotNone(report.created_at)
        self.assertEqual(database_module.engine.pool.checkedout(), 0)

    def test_report_abandoned_while_creating_at_shutdown_is_marked_failed(self):
        """服务退出（uvicorn 强制退出、asyncio.run 收尾）时还在建记录：asyncio.run 先取消所有任务，
        再等线程池里的线程跑完。线程随后才把记录写进库，也要记成中断，不能一直停在"生成中"。"""
        from app.models.report import ReportStatus
        from app.services import report_service as report_module

        user_id = self._my_id(self.auth_headers)
        original = report_module.ReportService._create_report
        real_mark = report_module._mark_failed
        entered = threading.Event()
        tasks, marks = [], []

        def slow_create(service, *args):
            entered.set()
            time.sleep(0.3)  # 代表很慢的 INSERT
            return original(service, *args)

        def counting_mark(report_id, message):
            marks.append(message)
            real_mark(report_id, message)

        class UnusedDify:
            async def chat(self, **_kwargs):
                raise AssertionError("退出之后不该再调 Dify")

        async def main():
            tasks.append(
                asyncio.create_task(service.generate_report(user_id=user_id, query="库存情况", title="退出时建记录"))
            )
            while not entered.is_set():
                await asyncio.sleep(0.01)
            # INSERT 还没跑完就返回：asyncio.run 收尾时取消这个任务，再等线程池里的线程跑完

        session = SessionLocal()
        try:
            with patch.object(report_module, "get_dify_service", return_value=UnusedDify()):
                service = report_module.ReportService(session)
            with patch.object(report_module.ReportService, "_create_report", slow_create), patch.object(
                report_module, "_mark_failed", counting_mark
            ):
                asyncio.run(main())
        finally:
            session.close()
        self.assertTrue(tasks[0].cancelled())
        self.assertEqual(marks, [report_module.REPORT_INTERRUPTED])  # 线程和协程只有一边去记
        self.assertEqual(
            self._report_state(title="退出时建记录"), (ReportStatus.FAILED, report_module.REPORT_INTERRUPTED)
        )

    def test_report_cancelled_right_after_its_record_is_written_is_marked_failed(self):
        """记录刚写进库、id 还没交回协程时被取消：线程已经登记了 id，就由协程记成中断（只记一次）。"""
        from app.models.report import ReportStatus
        from app.services import report_service as report_module

        user_id = self._my_id(self.auth_headers)
        original = report_module.ReportService._create_report
        real_mark = report_module._mark_failed
        written = threading.Event()
        marks = []

        def create_then_stall(service, *args):
            report_id = original(service, *args)
            written.set()
            time.sleep(0.3)  # 记录已经写进库，id 还没交回协程
            return report_id

        def counting_mark(report_id, message):
            marks.append(message)
            real_mark(report_id, message)

        class UnusedDify:
            async def chat(self, **_kwargs):
                raise AssertionError("取消之后不该再调 Dify")

        async def scenario():
            task = asyncio.create_task(
                service.generate_report(user_id=user_id, query="库存情况", title="写完记录就取消")
            )
            while not written.is_set():
                await asyncio.sleep(0.01)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        session = SessionLocal()
        try:
            with patch.object(report_module, "get_dify_service", return_value=UnusedDify()):
                service = report_module.ReportService(session)
            with patch.object(report_module.ReportService, "_create_report", create_then_stall), patch.object(
                report_module, "_mark_failed", counting_mark
            ):
                asyncio.run(scenario())
        finally:
            session.close()
        self.assertEqual(marks, [report_module.REPORT_INTERRUPTED])
        self.assertEqual(
            self._report_state(title="写完记录就取消"), (ReportStatus.FAILED, report_module.REPORT_INTERRUPTED)
        )

    def test_reports_stuck_generating_are_swept(self):
        """进程被杀、OOM、旧版本留下的"生成中"记录没人会再去改：定时把停了 15 分钟以上的记成中断。
        只动仍是"生成中"的旧记录；每个 worker 都会跑，跑几遍结果都一样。"""
        from datetime import timedelta
        from sqlalchemy import func, select
        from app.models.report import ReportStatus
        from app.services import report_service as report_module

        session = SessionLocal()
        try:
            # "一小时前"按数据库的时钟算：created_at 是数据库填的（SQLite 的 CURRENT_TIMESTAMP 是 UTC）
            hour_ago = session.scalar(select(func.now())) - timedelta(hours=1)
        finally:
            session.close()
        common = {"query": "库存", "created_at": hour_ago}
        stale = self._add_report(title="卡住的报告", status=ReportStatus.GENERATING, **common)
        fresh = self._add_report(title="刚开始生成的报告", query="库存", status=ReportStatus.GENERATING)
        completed = self._add_report(
            title="早就写完的报告", status=ReportStatus.COMPLETED, content="# 周报\n正常", **common
        )
        failed = self._add_report(
            title="早就失败的报告", status=ReportStatus.FAILED, error_message=report_module.REPORT_EMPTY_ANSWER, **common
        )

        self.assertGreaterEqual(report_module.mark_stale_reports(), 1)
        self.assertEqual(report_module.mark_stale_reports(), 0)
        self.assertEqual(self._report_state(stale), (ReportStatus.FAILED, report_module.REPORT_INTERRUPTED))
        self.assertEqual(self._report_state(fresh), (ReportStatus.GENERATING, None))
        self.assertEqual(self._report_state(completed), (ReportStatus.COMPLETED, None))
        self.assertEqual(self._report_state(failed), (ReportStatus.FAILED, report_module.REPORT_EMPTY_ANSWER))

    def test_stale_report_sweep_runs_at_startup_and_every_ten_minutes(self):
        """扫"卡住的报告"：启动时先跑一次（收拾上次进程被杀时留下的），之后每 10 分钟一次。
        启动后事件循环可能先忙上一阵（几个 worker 一起启动、机器负载高）：APScheduler 默认晚了 1 秒
        就把这次当作错过、直接跳过，卡住的报告就要再等 10 分钟。"""
        from datetime import timedelta
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        from sqlalchemy import func, select
        from app.core import scheduler as scheduler_module
        from app.models.report import ReportStatus
        from app.services import report_service as report_module

        session = SessionLocal()
        try:
            hour_ago = session.scalar(select(func.now())) - timedelta(hours=1)
        finally:
            session.close()
        stale = self._add_report(
            title="重启前卡住的报告", query="库存", status=ReportStatus.GENERATING, created_at=hour_ago
        )
        interrupted = (ReportStatus.FAILED, report_module.REPORT_INTERRUPTED)

        async def startup():
            scheduler_module.start_scheduler()
            time.sleep(1.2)  # 启动后事件循环被占住，扫描比计划晚了 1 秒多才轮到
            try:
                for _ in range(100):
                    if self._report_state(stale) == interrupted:
                        break
                    await asyncio.sleep(0.05)
                return scheduler_module.scheduler.get_job("sweep_stale_reports")
            finally:
                scheduler_module.shutdown_scheduler()

        # 用新的调度器实例真的启动一次：全局那个会记住第一次启动时的事件循环
        with patch.object(scheduler_module, "scheduler", AsyncIOScheduler()):
            job = asyncio.run(startup())
        self.assertEqual(self._report_state(stale), interrupted)
        self.assertEqual(job.trigger.interval, timedelta(minutes=10))

        # 查库出错只写日志，不往调度器的线程里抛
        with patch.object(scheduler_module, "mark_stale_reports", side_effect=RuntimeError("db down")), self.assertLogs(
            scheduler_module.logger, level="ERROR"
        ):
            scheduler_module.sweep_stale_reports()

    def test_finished_report_clears_an_interrupted_mark_committed_meanwhile(self):
        """请求被取消时，另一个线程可能正好在写结果的过程中提交了"中断"。以前写结果是先读出记录再改：
        读到的 error_message 是 None，再赋 None 不算变化，UPDATE 里就漏了这一列，
        记录成了"已完成"却带着"中断"。"""
        from app.models.report import Report, ReportStatus
        from app.services import report_service as report_module

        title = "写结果时被记成中断"
        original_summary = report_module.ReportService._extract_summary

        def summary_while_interrupted(service, content, *args, **kwargs):
            # 另一个线程把记录记成中断，正好在写结果的过程中提交
            session = SessionLocal()
            try:
                session.query(Report).filter(Report.title == title).update(
                    {Report.status: ReportStatus.FAILED, Report.error_message: report_module.REPORT_INTERRUPTED},
                    synchronize_session=False,
                )
                session.commit()
            finally:
                session.close()
            return original_summary(service, content, *args, **kwargs)

        class FakeDify:
            async def chat(self, **_kwargs):
                return {"answer": "# 周报\n库存整体正常", "conversation_id": "c1"}

        with patch.object(report_module, "get_dify_service", return_value=FakeDify()), patch.object(
            report_module.ReportService, "_extract_summary", summary_while_interrupted
        ):
            response = self._request(
                "post", "/api/v1/reports/generate", json={"query": "库存情况", "title": title}, headers=self.auth_headers
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((response.json()["status"], response.json()["error_message"]), ("completed", None))
        self.assertEqual(self._report_state(title=title), (ReportStatus.COMPLETED, None))

    def test_report_answer_with_unencodable_characters_is_saved(self):
        """Dify 的 JSON 里可以有单独的代理项（"\\ud800"）：这种字符编码不成 UTF-8，以前提交时报错、回 500。"""

        class SurrogateDify:
            async def chat(self, **_kwargs):
                return {"answer": "# 周报\n库存\ud800正常", "conversation_id": "c1"}

        response = self._generate_report(SurrogateDify())
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "completed")
        self.assertEqual(response.json()["summary"], "库存?正常")

    def test_report_request_with_unencodable_characters_is_rejected(self):
        """查询或标题里有单独的代理项（"\\ud800"）：存库时编码不成 UTF-8，以前建记录时报错、回 500。"""
        from app.services import report_service as report_module

        class UnusedDify:
            async def chat(self, **_kwargs):
                raise AssertionError("请求不合法，不该再调 Dify")

        cases = {"query": {"query": "库存\ud800"}, "title": {"query": "库存", "title": "周报\udfff"}}
        for field, payload in cases.items():
            with self.subTest(field=field), patch.object(report_module, "get_dify_service", return_value=UnusedDify()):
                response = self._request("post", "/api/v1/reports/generate", json=payload, headers=self.auth_headers)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(response.json()["detail"][0]["loc"], ["body", field])

    def test_unexpected_report_errors_are_recorded_as_failed(self):
        """生成时出了意料之外的错（不是被取消）：记成"生成失败"并写日志（带堆栈），不能说成"中断"。"""
        from app.models.report import ReportStatus
        from app.services import report_service as report_module

        class BrokenDify:
            async def chat(self, **_kwargs):
                raise RuntimeError("internal SECRET")

        title = "意外出错的报告"
        with patch.object(report_module, "get_dify_service", return_value=BrokenDify()), self.assertLogs(
            report_module.logger, level="ERROR"
        ) as logs:
            response = self._request(
                "post", "/api/v1/reports/generate", json={"query": "库存情况", "title": title}, headers=self.auth_headers
            )
        self.assertEqual(response.status_code, 500, response.text)
        self.assertNotIn("SECRET", response.text)
        self.assertTrue(any(record.exc_info for record in logs.records))
        self.assertEqual(self._report_state(title=title), (ReportStatus.FAILED, report_module.REPORT_FAILED))

    def test_report_html_escapes_model_output_and_title(self):
        """预览、导出的 HTML 和前端同源，登录 token 又在 localStorage 里：大模型写的正文、用户填的标题和
        查询里的 HTML 一律转义，javascript: 链接不生成；响应和 /static 一样带 nosniff、CSP sandbox。
        （以前用的 python-markdown 根本没装，每个已完成报告的预览、导出都 500；它还会原样放行 HTML。）"""
        from app.main import STATIC_SECURITY_HEADERS
        from app.models.report import ReportStatus

        report_id = self._add_report(
            title="周报</title><script>alert('title')</script>",
            query="库存<img src=x onerror=alert('query')>",
            content=(
                "# 库存周报\n\n<script>alert('content')</script>\n\n<img src=x onerror=alert('img')>\n\n"
                "[点我](javascript:alert('link'))\n\n| 产品 | 库存 |\n| --- | --- |\n| 滤清器 | 25 |\n"
            ),
            summary="库存周报",
            status=ReportStatus.COMPLETED,
        )
        generating_id = self._add_report(title="还在生成", query="库存", status=ReportStatus.GENERATING)
        failed_id = self._add_report(
            title="生成失败", query="库存", status=ReportStatus.FAILED, error_message="<script>alert('old')</script>"
        )
        urls = (
            f"/api/v1/reports/{report_id}/preview",
            f"/api/v1/reports/{report_id}/export/html",
            f"/api/v1/reports/{generating_id}/preview",
            f"/api/v1/reports/{failed_id}/preview",
        )
        for url in urls:
            with self.subTest(url=url):
                response = self._request("get", url, headers=self.auth_headers)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertNotIn("<script", response.text)
                self.assertNotIn("<img", response.text)
                self.assertNotIn('href="javascript', response.text)
                for name, value in STATIC_SECURITY_HEADERS.items():
                    self.assertEqual(response.headers.get(name), value)
        page = self._request("get", urls[0], headers=self.auth_headers).text
        self.assertIn("<title>周报&lt;/title&gt;&lt;script&gt;", page)
        self.assertIn("&lt;script&gt;alert(", page)
        self.assertIn("<td>滤清器</td>", page)  # 表格照常渲染

    def test_report_html_falls_back_to_escaped_text_without_markdown_it(self):
        """没装 markdown-it-py 时预览不能 500：原文转义后放进 <pre>。"""
        from app.models.report import ReportStatus

        report_id = self._add_report(
            title="周报", query="库存", content="# 库存周报\n<script>alert(1)</script>", status=ReportStatus.COMPLETED
        )
        saved = sys.modules.pop("markdown_it", None)
        sys.modules["markdown_it"] = None  # import markdown_it 会抛 ImportError，和没装一样
        try:
            response = self._request("get", f"/api/v1/reports/{report_id}/preview", headers=self.auth_headers)
        finally:
            del sys.modules["markdown_it"]
            if saved is not None:
                sys.modules["markdown_it"] = saved
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("<pre>", response.text)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", response.text)
        self.assertNotIn("<script", response.text)

    def test_markdown_export_of_a_chinese_title(self):
        """标题默认就是中文：Starlette 按 latin-1 编码响应头，以前导出 Markdown 一律 500。
        filename 给纯 ASCII 的兜底名；标题去掉回车、换行、引号后百分号编码，放进 filename*。"""
        from urllib.parse import quote
        from app.models.report import ReportStatus

        report_id = self._add_report(
            title="库存\"周报\"\r\n第1期'终版'", query="库存", content="# 库存周报\n正常", status=ReportStatus.COMPLETED
        )
        response = self._request("get", f"/api/v1/reports/{report_id}/export/markdown", headers=self.auth_headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.headers["content-disposition"],
            f"attachment; filename=\"report-{report_id}.md\"; filename*=UTF-8''{quote('库存周报第1期终版.md', safe='')}",
        )
        self.assertIn("# 库存周报", response.text)

    def test_report_title_and_query_have_length_limits(self):
        """标题、查询以前不限长度：SQLite 不管 String(200)，256 KB 的标题照样存进去，之后每次预览都要渲染几十秒；
        MySQL 上标题超过 200 字建记录时报错、回 500。标题最多 200 字（和列一样），查询最多 2000 字。"""
        from app.services import report_service as report_module

        class UnusedDify:
            async def chat(self, **_kwargs):
                raise AssertionError("请求不合法，不该再调 Dify")

        cases = {"title": {"query": "库存", "title": "*a_" * (256 * 1024 // 3)}, "query": {"query": "库" * 2001}}
        for field, payload in cases.items():
            with self.subTest(field=field), patch.object(report_module, "get_dify_service", return_value=UnusedDify()):
                response = self._request("post", "/api/v1/reports/generate", json=payload, headers=self.auth_headers)
                self.assertEqual(response.status_code, 422, response.text[:200])
                self.assertEqual(response.json()["detail"][0]["loc"], ["body", field])

        class FakeDify:
            async def chat(self, **_kwargs):
                return {"answer": "# 周报\n库存整体正常", "conversation_id": "c1"}

        # 正好到上限的照常生成
        payload = {"query": "库" * 2000, "title": "周" * 200}
        with patch.object(report_module, "get_dify_service", return_value=FakeDify()):
            response = self._request("post", "/api/v1/reports/generate", json=payload, headers=self.auth_headers)
        self.assertEqual(response.status_code, 200, response.text[:200])
        self.assertEqual((response.json()["status"], response.json()["title"]), ("completed", "周" * 200))

    def test_report_page_renders_only_the_content_as_markdown(self):
        """markdown-it 处理一长串 "*a_" 这类强调符号时，耗时随长度超线性增长（64 KB 约 0.4 秒，256 KB 要几十秒），
        预览、导出每次都要渲染。标题、生成时间、查询是普通文本，转义后直接放进页面；只有正文按 Markdown 渲染，
        超过 64 KB 的正文（旧记录，SQLite 不限列长）转义后放进 <pre>。"""
        import html
        from app.models.report import ReportStatus

        title = "周报 **加粗** <b>粗</b>"
        query = "库存 _斜体_ <i>斜</i> " + "*a_" * 22_000  # 66 KB：MySQL 的 TEXT 存得下这么长的旧查询
        content = "# 库存周报\n\n<script>alert(1)</script>\n\n" + "*a_" * 50_000  # 150 KB
        report_id = self._add_report(title=title, query=query, content=content, status=ReportStatus.COMPLETED)
        for url in (f"/api/v1/reports/{report_id}/preview", f"/api/v1/reports/{report_id}/export/html"):
            with self.subTest(url=url):
                started = time.perf_counter()
                response = self._request("get", url, headers=self.auth_headers)
                elapsed = time.perf_counter() - started
                self.assertEqual(response.status_code, 200)
                self.assertLess(elapsed, 1.0)
                page = response.text
                self.assertIn(f"<title>{html.escape(title)}</title>", page)
                self.assertIn(f"<h1>{html.escape(title)}</h1>", page)
                # 页面有 200 多 KB，不用 assertIn，免得失败时整页打出来
                self.assertTrue(html.escape(query) in page, "查询要转义后原样显示")
                self.assertTrue(f"<pre>{html.escape(content)}</pre>" in page, "超过 64 KB 的正文转义后放进 <pre>")
                self.assertEqual([tag for tag in ("<b>", "<i>", "<em>", "<strong>加粗", "<script") if tag in page], [])

    @contextmanager
    def _local_timezone(self, zone: str):
        """把本进程的本地时区（datetime.now() 用的）换成 zone，退出时换回来。"""
        saved = os.environ.get("TZ")
        os.environ["TZ"] = zone
        time.tzset()
        try:
            yield
        finally:
            if saved is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = saved
            time.tzset()

    # 东八区和西八区。POSIX 的时区写法符号和 UTC+8 相反：CST-8 就是 UTC+8
    _ZONES_FAR_FROM_UTC = ("CST-8", "PST8")

    @unittest.skipUnless(hasattr(time, "tzset"), "要用 time.tzset 换时区，只有 POSIX 系统有")
    def test_report_completed_at_uses_the_database_clock(self):
        """created_at 是数据库填的（SQLite 的 CURRENT_TIMESTAMP 是 UTC），completed_at 以前用应用服务器的本地时间：
        服务器在东八区时报告 8 小时后才"完成"，在西八区时"完成"比创建还早 8 小时。两个都按数据库的时钟算，
        返回给前端的是库里存的值。"""
        from datetime import timedelta
        from app.models.report import Report
        from app.services import report_service as report_module

        class FakeDify:
            async def chat(self, **_kwargs):
                return {"answer": "# 周报\n库存整体正常", "conversation_id": "c1"}

        for zone in self._ZONES_FAR_FROM_UTC:
            with self.subTest(zone=zone), self._local_timezone(zone), patch.object(
                report_module, "get_dify_service", return_value=FakeDify()
            ):
                response = self._request(
                    "post",
                    "/api/v1/reports/generate",
                    json={"query": "库存情况", "title": f"时区 {zone}"},
                    headers=self.auth_headers,
                )
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                created, completed = (datetime.fromisoformat(body[key]) for key in ("created_at", "completed_at"))
                self.assertGreaterEqual(completed, created)
                self.assertLess(completed - created, timedelta(minutes=1))
                session = SessionLocal()
                try:
                    self.assertEqual(session.get(Report, body["id"]).completed_at, completed)
                finally:
                    session.close()

    @unittest.skipUnless(hasattr(time, "tzset"), "要用 time.tzset 换时区，只有 POSIX 系统有")
    def test_weekly_report_count_uses_the_database_clock(self):
        """"本周报告数"拿 created_at（数据库的时钟）和 7 天前比：截止时间也要按数据库的时钟算，
        不然应用服务器和数据库差 8 小时，7 天前后那几个小时里的报告就算错。"""
        from datetime import timedelta
        from sqlalchemy import func, select
        from app.models.report import ReportStatus

        def weekly_reports():
            response = self._request("get", "/api/v1/reports/stats", headers=self.auth_headers)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()["weekly_reports"]

        common = {"query": "库存", "status": ReportStatus.COMPLETED, "content": "# 周报\n正常"}
        for zone in self._ZONES_FAR_FROM_UTC:
            with self.subTest(zone=zone), self._local_timezone(zone):
                session = SessionLocal()
                try:
                    week_ago = session.scalar(select(func.now())) - timedelta(days=7)
                finally:
                    session.close()
                before = weekly_reports()
                self._add_report(title="7 天内的报告", created_at=week_ago + timedelta(hours=1), **common)
                self._add_report(title="7 天前的报告", created_at=week_ago - timedelta(hours=1), **common)
                self.assertEqual(weekly_reports() - before, 1)

    def test_long_report_answer_is_truncated_to_fit_the_column(self):
        """Report.content 是 Text，MySQL 上最多 65,535 字节（2 万来个汉字）：更长的回答写结果时报错，报告成了
        "生成失败"。存库前截到 60,000 字节以内（截在字符边界上），后面加一句说明，并写警告日志。"""
        from app.models.report import Report
        from app.services import report_service as report_module

        # 开头 11 字节，后面每段 1,000 个汉字（3,002 字节），第 60,000 字节正好在一个汉字中间。
        # 分成段落：一行超过 4 KB 的正文不按 Markdown 渲染（见 test_report_markdown_limits_fall_back_to_escaped_text）
        answer = "# 周报 A\n" + ("库" * 1000 + "\n\n") * 100

        class LongDify:
            async def chat(self, **_kwargs):
                return {"answer": answer, "conversation_id": "c1"}

        with patch.object(report_module, "get_dify_service", return_value=LongDify()), self.assertLogs(
            report_module.logger, level="WARNING"
        ):
            response = self._request(
                "post", "/api/v1/reports/generate", json={"query": "库存情况", "title": "很长的报告"}, headers=self.auth_headers
            )
        self.assertEqual(response.status_code, 200, response.text[:200])
        self.assertEqual(response.json()["status"], "completed")
        session = SessionLocal()
        try:
            stored = session.get(Report, response.json()["id"]).content
        finally:
            session.close()
        note = report_module.REPORT_TRUNCATED_NOTE
        self.assertTrue(stored.endswith(note), "截断后要加一句说明")
        kept = stored[: -len(note)]
        self.assertTrue(answer.startswith(kept), "截掉的只是后面的部分")
        self.assertTrue(60_000 - 3 <= len(kept.encode("utf-8")) <= 60_000, len(kept.encode("utf-8")))
        self.assertEqual(response.json()["content"], stored)
        # 截断后的正文不到 64 KB，预览时照常按 Markdown 渲染，不会退回 <pre>
        page = self._request("get", f"/api/v1/reports/{response.json()['id']}/preview", headers=self.auth_headers).text
        self.assertTrue(note.strip() in page and "<pre>" not in page, "截断后的正文要照常渲染")

    @staticmethod
    def _table_chain(size: int) -> str:
        """一个接一个的表格，凑够 size 字节：每个表是 181 列的表头和分隔行，后面 365 行只有一个字（约 1.45 KB）。
        markdown-it 把每行补齐到表头的列数，每个表最多补 65,536 格。"""
        columns = 181
        table = "|a" * columns + "\n" + "|-" * columns + "\n" + "a\n" * (65_536 // (columns - 1) + 1)
        return table * max(1, size // len(table))

    def test_report_markdown_rendering_work_is_bounded(self):
        """64 KB 的上限只限了正文的字节数，没限住 markdown-it 的工作量，预览、导出每次都要重新渲染：
        表格接表格 14.6 KB 要 3.7 秒、多用 673 MB，59.7 KB 要 15 秒、2.75 GB；地址 30 KB 的引用式链接用上几千次，
        页面有 150 MB；一行 60 KB 的 "*a_" 多用 2 GB，拆成十几行 4 KB 的照样多用 150 MB；引用式链接的标题能跨行，
        每用一次复制一遍。这些现在都在 0.3 秒内转义后放进 <pre>，内存也涨不了多少。"""
        import html
        import tracemalloc
        from app.models.report import ReportStatus

        long_title = "\n".join(["t" * 4000] * 7)
        shapes = {
            "表格接表格 14.6 KB": self._table_chain(14_600),
            "表格接表格 59.7 KB": self._table_chain(59_700),
            "地址 30 KB 的引用式链接": "[a]: /" + "x" * 30_000 + "\n\n" + "[a]" * 9_997,
            "一行 *a_": "*a_" * 20_000,
            "十几行 *a_": "\n".join(["*a_" * 1333] * 15),
            "标题跨行的引用式链接": f'[a]: /u "{long_title}"\n\n' + ("[a]" * 1333 + "\n\n") * 7,
        }
        for name, content in shapes.items():
            with self.subTest(shape=name):
                self.assertLessEqual(len(content.encode("utf-8")), 60_000)  # 存库时不会被截断
                report_id = self._add_report(title=name, query="库存", content=content, status=ReportStatus.COMPLETED)
                url = f"/api/v1/reports/{report_id}/preview"
                started = time.perf_counter()
                response = self._request("get", url, headers=self.auth_headers)
                elapsed = time.perf_counter() - started
                self.assertEqual(response.status_code, 200)
                self.assertLess(elapsed, 0.3)
                # 页面有几十 KB，不用 assertIn，免得失败时整页打出来
                self.assertTrue(f"<pre>{html.escape(content)}</pre>" in response.text, "转义后放进 <pre>")
                tracemalloc.start()
                try:
                    self._request("get", url, headers=self.auth_headers)
                    peak = tracemalloc.get_traced_memory()[1]
                finally:
                    tracemalloc.stop()
                self.assertLess(peak, 40 * 2**20)

    def test_normal_report_renders_the_same_markdown_as_before(self):
        """上面的限制只拦病态的写法：正常的 16 KB 报告（标题、段落、引用、列表、代码、链接、300 行的表格）
        渲染出的 HTML 和以前（不加限制的 markdown-it）一字不差。"""
        from markdown_it import MarkdownIt
        from app.models.report import ReportStatus

        rows = "".join(
            f"| CUM-{i:04d} | 康明斯滤清器 {i} | {i * 3} | {'正常' if i % 5 else '_低库存_'} |\n" for i in range(300)
        )
        content = (
            "# 库存周报\n\n## 概览\n本周共有 **128** 个 SKU，库存总值 ¥1,234,567。详见 [库存页](https://wms.example.com/inventory)"
            "和[补货规则][规则]。\n\n> 注意：*CUM-0005* 已连续两周低于安全库存。\n\n"
            "库存明细：\n| SKU | 名称 | 库存 | 状态 |\n|:---|:---|---:|:---:|\n" + rows  # 表格紧跟在段落下面
            + "\n### 建议\n1. 补货 *CUM-0005*\n2. 检查 `CUM-0010` 的批次\n   - 先查 A 仓\n   - 再查 B 仓\n\n"
            "```sql\nSELECT sku, quantity FROM inventory WHERE quantity < 10;\n```\n\n---\n\n"
            '[规则]: https://wms.example.com/rules "补货规则"\n'
        )
        self.assertGreater(len(content.encode("utf-8")), 16 * 1024)
        before = MarkdownIt("commonmark", {"html": False}).enable("table").render(content)  # 以前就是这样渲染的
        report_id = self._add_report(title="周报", query="库存", content=content, status=ReportStatus.COMPLETED)
        for url in (f"/api/v1/reports/{report_id}/preview", f"/api/v1/reports/{report_id}/export/html"):
            with self.subTest(url=url):
                page = self._request("get", url, headers=self.auth_headers).text
                self.assertIn('<td style="text-align:left">CUM-0299</td>', page)
                self.assertTrue(f"<hr>\n{before}\n</body>" in page, "和以前渲染的一样")

    def test_report_markdown_limits_fall_back_to_escaped_text(self):
        """每道限制超了都退回转义后的 <pre>，正文里的 HTML 照样转义：一行超过 4 KB；一段超过 8 KB；
        表格生成的 token 超过预算；引用式链接复制出的地址、标题太多；渲染出的 HTML 太大。
        链接地址超过 1 KB 的只是不生成链接，其余照常渲染。"""
        import html
        from contextlib import nullcontext
        from app.models.report import ReportStatus
        from app.services import report_service as report_module

        script = "<script>alert(1)</script>"
        title = "\n".join(["t" * 3000] * 3)  # 引用式链接的标题能跨行，每行都不长
        cases = {
            "一行超过 4 KB": (nullcontext(), f"# 周报\n\n{script}" + "库" * 1400),
            "一段超过 8 KB": (nullcontext(), "# 周报\n\n" + "\n".join([script + "库" * 1200] * 3)),
            "表格太大": (nullcontext(), f"# 周报\n\n{script}\n\n" + self._table_chain(1)),
            "引用式链接复制太多": (nullcontext(), f'[a]: /u "{title}"\n\n{script}\n\n' + "[a]\n\n" * 250),
            "HTML 太大": (
                patch.object(report_module, "REPORT_HTML_MAX_OUTPUT_BYTES", 1000),
                f"# 周报\n\n{script}\n\n" + "库存正常。\n\n" * 100,
            ),
        }
        for name, (limit, content) in cases.items():
            with self.subTest(limit=name), limit:
                report_id = self._add_report(title=name, query="库存", content=content, status=ReportStatus.COMPLETED)
                page = self._request("get", f"/api/v1/reports/{report_id}/preview", headers=self.auth_headers).text
                self.assertTrue(f"<pre>{html.escape(content)}</pre>" in page, "转义后放进 <pre>")
                self.assertNotIn("<script", page)

        long_url = "https://example.com/" + "a" * 1100
        content = (
            f"# 周报\n\n[太长的链接]({long_url}) [正常的链接](https://example.com/ok)\n\n"
            f"[引用]: {long_url}\n\n" + "[引用] " * 100
        )
        report_id = self._add_report(title="长链接", query="库存", content=content, status=ReportStatus.COMPLETED)
        page = self._request("get", f"/api/v1/reports/{report_id}/preview", headers=self.auth_headers).text
        self.assertIn("<h1>周报</h1>", page)
        self.assertIn('<a href="https://example.com/ok">正常的链接</a>', page)
        self.assertEqual(page.count(long_url), 2, "长地址只是原样显示，引用用得再多也不复制它")

    def _preview_cost(self, title: str, content: str):
        """存一条已完成的报告，预览两次：返回页面、第一次用的秒数、第二次的 tracemalloc 峰值（字节）。"""
        import tracemalloc
        from app.models.report import ReportStatus

        self.assertLessEqual(len(content.encode("utf-8")), 60_000)  # 存库时不会被截断
        report_id = self._add_report(title=title, query="库存", content=content, status=ReportStatus.COMPLETED)
        url = f"/api/v1/reports/{report_id}/preview"
        started = time.perf_counter()
        response = self._request("get", url, headers=self.auth_headers)
        elapsed = time.perf_counter() - started
        self.assertEqual(response.status_code, 200)
        tracemalloc.start()
        try:
            self._request("get", url, headers=self.auth_headers)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        return response.text, elapsed, peak

    def test_report_markdown_memory_is_bounded_not_only_bytes(self):
        """上面的限制数的是字节和字符，不是内存。渲染时 " 转义成 6 个字符的 &quot;，整页只要有一个 emoji，CPython 就按
        4 字节一个字符存：标题是一个 emoji 加 4,000 个 " 的引用式链接用 522 次，6 KB 的正文原样数只有 209 万个字符，
        过得了渲染前的检查，渲染出 1,254 万个字符（48 MB）才被输出上限拦下，一次预览多用 100 MB；emoji 写成 &#128512;
        也一样。markdown-it 合并相邻文字时每个前缀都留着：一段两行 4 KB 的 "*a_"，开头有个 emoji 就多用 67 MB。
        这几种再加上 181 列的表格（每行都补齐成 545 个 token）拼成 56 KB，一次预览多用 120 MB；表格后面跟一长串
        "*a* "（一个字节一个 token）也要 31 MB。现在只有 "*a_" 那种照常渲染（和以前一字不差），别的都转义后放进
        <pre>，内存都涨不了多少。"""
        import html
        from markdown_it import MarkdownIt

        quotes = '"' * 4000
        uses = "[r] " * 400 + "\n" + "[r] " * 122 + "\n"  # 用 522 次；"[r][r]" 算一个链接，所以隔开
        line = "\U0001F600" + ("*a_" * 1400)[:4090]  # 4,094 字节：两行一段，正好在 8 KB 以内
        table = "|a" * 181 + "\n" + "|:-:" * 181 + "\n"  # 下面每行只写一格，也补齐到 181 格
        shapes = {
            "标题全是引号": (f"[r]: /u '\U0001F600{quotes}'\n\n{uses}", False),
            "实体写出的 emoji": (f"[r]: /u '&#128512;{quotes}'\n\n{uses}", False),
            "emoji 开头的 *a_": (f"{line}\n{line}\n", True),
            "拼在一起": (
                f"[r]: /u '\U0001F600{quotes}'\n\n" + f"{line}\n{line}\n\n" * 6 + table + "a\n" * 108 + "\n" + uses,
                False,
            ),
            "表格后面一长串 *a*": (self._paragraphs_of("*a* ", table + "a\n" * 80 + "\n"), False),
        }
        plain = MarkdownIt("commonmark", {"html": False}).enable("table")
        for name, (content, as_markdown) in shapes.items():
            with self.subTest(shape=name):
                page, elapsed, peak = self._preview_cost(name, content)
                # 页面有几十 KB，不用 assertIn，免得失败时整页打出来
                if as_markdown:
                    self.assertTrue(f"<hr>\n{plain.render(content)}\n</body>" in page, "照常按 Markdown 渲染")
                else:
                    self.assertTrue(f"<pre>{html.escape(content)}</pre>" in page, "转义后放进 <pre>")
                self.assertLess(elapsed, 0.3)
                self.assertLess(peak, 40 * 2**20)

    @staticmethod
    def _paragraphs_of(unit: str, head: str = "") -> str:
        """head 后面跟 unit 重复成的 4,000 字节的行，两行一段，凑到 60 KB 以内：每道字节限制都过得去。"""
        line = unit * (4000 // len(unit.encode("utf-8")))
        paragraph = f"{line}\n{line}\n\n"
        return head + paragraph * ((60_000 - len(head.encode("utf-8"))) // len(paragraph.encode("utf-8")))

    def test_report_markdown_cpu_work_is_bounded(self):
        """字节都没超，markdown-it 的工作量还可能很大：一长串配不上的 "![][" "![" "[" "[[[]"、套 20 层的括号、套 19 层的
        图片，找 ] 的时候每个位置都要往前看（skipToken），56 KB 要看十万到三百多万次（套着的图片每往前看一次还要规范化
        一遍地址），渲染 0.4 到 1 秒；一长串没写完的 "![](" 不用往前看，可每个都要往后找一百多个字符看地址在哪结束，
        0.6 秒；跨很多行的 [ 也要 0.3 秒；每行套 9 层的列表有 11 万个块级 token，0.33 秒、35 MB。预览、导出每次都要
        渲染，还能一起来。这些现在都在 0.3 秒内转义后放进 <pre>。"""
        import html

        reference = "[r]: /u\n\n"  # 有引用式链接的定义，"![][" 这类还要再查一遍引用
        shapes = {
            "![][": self._paragraphs_of("![][", reference),
            "![": self._paragraphs_of("![", reference),
            "[": self._paragraphs_of("[", reference),
            "[[[]": self._paragraphs_of("[[[]", reference),
            "套 20 层的括号": self._paragraphs_of("[" * 20 + "a" + "]" * 20 + " ", reference),
            "套 19 层的图片": self._paragraphs_of("![" * 19 + "[a](b)" + "](b)" * 19 + " ", reference),
            "没写完的 ![](": self._paragraphs_of("![](", reference),
            "跨很多行的 [": ("[" + "\na" * 2000 + "\n\n") * 14,
            "每行套 9 层的列表": ("- " * 9 + "a\n") * 3000,
        }
        for name, content in shapes.items():
            with self.subTest(shape=name):
                page, elapsed, peak = self._preview_cost(name, content)
                self.assertTrue(f"<pre>{html.escape(content)}</pre>" in page, "转义后放进 <pre>")
                self.assertLess(elapsed, 0.3)
                self.assertLess(peak, 40 * 2**20)

    def test_normal_report_with_many_links_and_long_lists_renders_the_same_markdown(self):
        """新加的工作量上限都留了很大的余量：链接、引用式链接和图片很多、列表又长又深（还有 emoji，整页 4 字节一个字符）、
        带 300 行表格的 60 KB 报告照常渲染，和以前（不加限制的 markdown-it）一字不差。"""
        from markdown_it import MarkdownIt
        from app.models.report import ReportStatus

        parts = [
            "# 补货建议 📦\n\n本周有 **120** 个 SKU 低于安全库存，见[补货规则][规则]和"
            "[库存页](https://wms.example.com/inventory?wh=A&type=low)。\n\n"
        ]
        for i in range(150):
            parts.append(
                f"{i + 1}. **CUM-{i:04d}** [详情](https://wms.example.com/p/CUM-{i:04d}?wh=A&batch=B{i:05d}) "
                f"建议补 `{i % 30 + 5}` 件\n"
                f"   - 当前库存 {i % 50} 件，见[补货规则][规则]和![库存趋势][趋势]\n"
                f"     - A 仓 {i % 7} 件，B 仓 {i % 5} 件 😀\n"
            )
        parts.append("\n| SKU | 名称 | 库存 | 链接 |\n|:---|:---|---:|:---:|\n")
        for i in range(300):
            parts.append(f"| CUM-{i:04d} | 康明斯滤清器 {i} | {i * 3} | [查看](https://wms.example.com/p/{i}) |\n")
        parts.append(
            "\n[规则]: https://wms.example.com/rules?a=1&b=2 '补货规则 & \"说明\"'\n"
            "[趋势]: https://wms.example.com/trend.png '库存趋势'\n"
        )
        content = "".join(parts)
        self.assertTrue(50_000 < len(content.encode("utf-8")) <= 60_000, len(content.encode("utf-8")))
        before = MarkdownIt("commonmark", {"html": False}).enable("table").render(content)  # 以前就是这样渲染的
        report_id = self._add_report(title="周报", query="库存", content=content, status=ReportStatus.COMPLETED)
        page = self._request("get", f"/api/v1/reports/{report_id}/preview", headers=self.auth_headers).text
        self.assertIn('<img src="https://wms.example.com/trend.png" alt="库存趋势" title="库存趋势" />', page)
        self.assertTrue(f"<hr>\n{before}\n</body>" in page, "和以前渲染的一样")

    def test_report_markdown_joins_text_like_markdown_it(self):
        """markdown-it 合并相邻文字（inline 的 fragments_join）时每个前缀都留着，换成了一串只拼一次的写法：
        强调符号很多的正文解析出的 token、渲染出的 HTML 都和 markdown-it 自己的一样。"""
        import random
        from markdown_it import MarkdownIt
        from app.services import report_service as report_module

        texts = [
            "*a_" * 1000,
            "\U0001F600" + ("*a_" * 1400)[:4090] + "\n" + ("_a*" * 1400)[:4090],
            "**粗体** 和 *斜体*，_下划线_ __加粗__ ***都有*** *a **b** c* **a *b* c** _a __b__ c_",
            "*a **a " * 50 + " a** a*" * 50,
            "a * b * c ** d __ e _ f *** g ___ h",
            "_" * 100 + "a" + "*" * 100 + " foo*bar*baz_qux_ 中文*强调*中文 snake_case_name 2*3*4",
            "`code *a*` *[链接*](https://x.y/*a*) ![*图*](/a.png \"*t*\") &amp;*&#42;*\\* <b>*x*</b>",
            "**a\nb** *c\nd*\n\n> *引用 **里的** 强调*\n\n- *a\n- b*\n  - **c**\n",
            "| *a* | **b_ |\n|---|---|\n| _c* | d |\n",
        ]
        rnd = random.Random(7)
        texts += ["".join(rnd.choice("*_a \n[]()`!&;#\\") for _ in range(rnd.randrange(80))) for _ in range(300)]
        plain = MarkdownIt("commonmark", {"html": False}).enable("table")
        joined = MarkdownIt("commonmark", {"html": False}).enable("table")
        joined.inline.ruler2.at("fragments_join", report_module._join_text_fragments)
        for text in texts:
            with self.subTest(text=text[:40]):
                self.assertEqual(joined.parse(text), plain.parse(text))
                self.assertEqual(report_module._render_report_markdown(text), plain.render(text))

    def test_report_error_messages_from_old_rows_are_not_shown(self):
        """以前的版本把异常原文（可能带 "Bearer 密钥"、SQL）存进 error_message：读出来时只给固定的话。"""
        from app.models.report import Report, ReportStatus
        from app.services.report_service import REPORT_FAILED

        user_id = self._my_id(self.auth_headers)
        session = SessionLocal()
        try:
            leaked = Report(
                user_id=user_id,
                title="旧报告",
                query="库存",
                status=ReportStatus.FAILED,
                error_message="Illegal header value b'Bearer app-SECRETKEY\\n'",
            )
            session.add(leaked)
            session.commit()
            report_id = leaked.id
        finally:
            session.close()

        detail = self._request("get", f"/api/v1/reports/{report_id}", headers=self.auth_headers)
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["error_message"], REPORT_FAILED)
        listing = self._request("get", "/api/v1/reports/list?limit=100", headers=self.auth_headers)
        preview = self._request("get", f"/api/v1/reports/{report_id}/preview", headers=self.auth_headers)
        for response in (detail, listing, preview):
            self.assertEqual(response.status_code, 200, response.text)
            self.assertNotIn("SECRETKEY", response.text)
        self.assertIn(REPORT_FAILED, preview.text)

    def test_inactive_users_cannot_use_report_routes(self):
        """停用的账号令牌还没过期：报告和洞察的接口也要拒绝（以前只有 generate 检查了）。"""
        headers = self._register_and_login("reportinactive")
        user_id = self._my_id(headers)
        session = SessionLocal()
        try:
            session.query(User).filter(User.id == user_id).update({"is_active": False})
            session.commit()
        finally:
            session.close()

        routes = (
            ("get", "/api/v1/reports/stats"),
            ("get", "/api/v1/reports/list"),
            ("get", "/api/v1/reports/1"),
            ("post", "/api/v1/reports/1/star"),
            ("delete", "/api/v1/reports/1"),
            ("get", "/api/v1/reports/1/export/markdown"),
            ("get", "/api/v1/reports/1/export/html"),
            ("get", "/api/v1/reports/1/preview"),
            ("get", "/api/v1/reports/insights/list"),
            ("post", "/api/v1/reports/insights/generate"),
            ("post", "/api/v1/reports/insights/1/handle"),
            ("post", "/api/v1/reports/generate"),
        )
        for method, path in routes:
            with self.subTest(path=path, method=method):
                kwargs = {"json": {"query": "库存"}} if path.endswith("/generate") and "insights" not in path else {}
                response = self._request(method, path, headers=headers, **kwargs)
                self.assertEqual(response.status_code, 400, response.text)
                self.assertEqual(response.json()["detail"], "账号已被停用，请联系管理员")

    def test_product_image_routes_do_not_run_database_work_on_the_event_loop(self):
        """上传/删除产品图片要查库、写文件、提交：写成 async def 就都在事件循环上跑。"""
        import inspect
        from app.api.v1 import products as products_api

        async_routes = sorted(
            route.name for route in products_api.router.routes if inspect.iscoroutinefunction(route.endpoint)
        )
        self.assertEqual(async_routes, [])

    def test_report_routes_do_not_run_database_work_on_the_event_loop(self):
        """报告接口都是同步查库：写成 async def 就在事件循环上跑，数据库一慢整个 worker 都停住。
        只有要等 Dify 的 generate 是 async（查库部分放进线程池）。"""
        import inspect
        from app.api.v1 import reports as reports_api

        async_routes = sorted(
            route.name for route in reports_api.router.routes if inspect.iscoroutinefunction(route.endpoint)
        )
        self.assertEqual(async_routes, ["generate_report"])

    def test_websocket_releases_its_connection_and_authenticates_off_the_event_loop(self):
        """通知 WebSocket 一连就是几个小时：鉴权查完用户就要把数据库连接还回去，否则每个开着
        页面的人都占着一条，十几个人就把连接池（默认 5 + 10 条）占满。查用户是同步查库，
        也不能在事件循环上跑。"""
        import base64
        from starlette.testclient import TestClient
        from starlette.websockets import WebSocketDisconnect
        from app.core.security import create_user_token
        from app.crud.user import user as user_crud

        session = SessionLocal()
        try:
            user_id = session.query(User).filter(User.username == "manager").one().id
        finally:
            session.close()

        seen = {}
        real_get = user_crud.get

        def get(db, id):
            try:
                asyncio.get_running_loop()
                seen["on_loop"] = True
            except RuntimeError:
                seen["on_loop"] = False
            return real_get(db, id=id)

        client = TestClient(app)  # 不用 with：不触发启动事件（建表、启动定时任务）
        with patch.object(user_crud, "get", get):
            with client.websocket_connect(f"/api/v1/ws/notifications?token={create_user_token(user_id)}") as ws:
                self.assertEqual(ws.receive_json()["data"]["status"], "connected")
                held = database_module.engine.pool.checkedout()
                ws.send_text("ping")
                self.assertEqual(ws.receive_json()["type"], "pong")
        self.assertEqual(held, 0)
        self.assertIs(seen["on_loop"], False)

        nested = base64.urlsafe_b64encode(b"[" * 10_000 + b"]" * 10_000).rstrip(b"=").decode()
        for label, token in (("garbage", "not-a-token"), ("nested-header", f"{nested}.e30.c2ln")):
            with self.subTest(label), self.assertRaises(WebSocketDisconnect) as closed:
                with client.websocket_connect(f"/api/v1/ws/notifications?token={token}") as ws:
                    ws.receive_json()
            self.assertEqual(closed.exception.code, 1008)

    def test_rag_reindex_still_requires_manager_role(self):
        response = self._request("post", "/api/v1/ai/rag/reindex", headers=self.auth_headers)
        self.assertEqual(response.status_code, 403, response.text)

    def test_malformed_tokens_are_401_not_500(self):
        """令牌头在验签之前就要解析：嵌套上万层的 JSON 头会让解析器递归溢出，
        python-jose 不把这个错误转成 JWTError，不处理就是 500。"""
        import base64

        def b64(raw: bytes) -> str:
            return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

        depth = 10_000
        tokens = {
            "nested-header": f"{b64(b'[' * depth + b']' * depth)}.{b64(b'{}')}.c2ln",
            "header-not-object": f"{b64(b'[]')}.{b64(b'{}')}.c2ln",
            "garbage": "not-a-token",
        }
        for label, token in tokens.items():
            for url in ("/api/v1/users/me", "/api/v1/ai/rag/status"):
                with self.subTest(label=label, url=url):
                    response = self._request("get", url, headers={"Authorization": f"Bearer {token}"})
                    self.assertEqual(response.status_code, 401, response.text[:200])

    def test_chat_runs_database_context_queries_off_the_event_loop(self):
        """实时数据和销售预测都是同步查库：数据库慢或被锁住时，不能卡住整个 worker 的事件循环。"""
        from app.api.v1 import ai as ai_api

        seen = {}
        real_live = ai_api.InventoryAnalyzer.query_by_intent
        real_forecast = ai_api.sales_forecast_service.forecast

        def live(analyzer, message):
            seen["live"] = threading.current_thread()
            return real_live(analyzer, message)

        def forecast(*args, **kwargs):
            seen["forecast"] = threading.current_thread()
            return real_forecast(*args, **kwargs)

        with patch("app.api.v1.ai.InventoryAnalyzer.query_by_intent", live), patch(
            "app.api.v1.ai.sales_forecast_service.forecast", side_effect=forecast
        ):
            response, context = self._chat("预测未来一周销量")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("销售预测（", context)
        self.assertIsNot(seen["live"], threading.main_thread())
        self.assertIsNot(seen["forecast"], threading.main_thread())

        # 调试用的库存上下文接口也是同步查库
        real_summary = ai_api.InventoryAnalyzer.get_context_summary

        def summary(analyzer):
            seen["summary"] = threading.current_thread()
            return real_summary(analyzer)

        with patch("app.api.v1.ai.InventoryAnalyzer.get_context_summary", summary):
            response = self._request("get", "/api/v1/ai/inventory/context", headers=self.auth_headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNot(seen["summary"], threading.main_thread())

    @staticmethod
    def _today_orders(summary: str) -> int:
        import re

        match = re.search(r"今日订单[^:：]*[:：]\s*(\d+)", summary)
        assert match, summary
        return int(match.group(1))

    def test_live_sales_figures_follow_order_date_and_skip_cancelled_orders(self):
        """注入给模型的"实时业务数据"要和仪表盘、销售预测同一口径：按订单日期，不算已取消的订单。
        补录的历史订单 created_at 是录入当天，按它算会把老订单算进"最近 7 天""今日订单"。"""
        from datetime import timedelta
        from app.services.inventory_analyzer import InventoryAnalyzer

        codes = ["SO-TREND-1", "SO-TREND-2", "SO-TREND-3", "SO-TODAY-1", "SO-TODAY-2"]
        session = SessionLocal()
        try:
            analyzer = InventoryAnalyzer(session)
            trend_before = analyzer.get_sales_trend(days=7)
            today_before = self._today_orders(analyzer._build_context_summary())

            product = session.query(Product).first()
            distributor = session.query(Distributor).first()
            now = datetime.now()
            rows = [
                ("SO-TREND-1", now - timedelta(days=2), 100.0, "completed"),
                ("SO-TREND-2", now - timedelta(days=2), 5000.0, "cancelled"),
                ("SO-TREND-3", now - timedelta(days=30), 70.0, "completed"),  # 今天补录的老订单
                ("SO-TODAY-1", now, 10.0, "completed"),
                ("SO-TODAY-2", now, 20.0, "cancelled"),
            ]
            for code, order_date, value, status in rows:
                session.add(
                    SalesOrder(
                        order_code=code,
                        distributor_id=distributor.id,
                        product_id=product.id,
                        product_name=product.name,
                        quantity=1,
                        unit_price=value,
                        total_value=value,
                        order_date=order_date,
                        status=status,
                    )
                )
            session.commit()

            trend_after = analyzer.get_sales_trend(days=7)
            today_after = self._today_orders(analyzer._build_context_summary())
        finally:
            session.rollback()
            session.query(SalesOrder).filter(SalesOrder.order_code.in_(codes)).delete(
                synchronize_session=False
            )
            session.commit()
            session.close()

        self.assertEqual(trend_after["total_orders"] - trend_before["total_orders"], 2)
        self.assertAlmostEqual(trend_after["total_revenue"] - trend_before["total_revenue"], 110.0)
        self.assertEqual(today_after - today_before, 1)

    def test_live_sales_trend_covers_whole_calendar_days(self):
        """"最近 7 天"按日历天算（今天全天 + 前 6 天），和仪表盘的日图一致。按"现在往前 168 小时"算，
        会多出第 8 天的半天，今天晚些时候的订单反而算不进来。"""
        from datetime import timedelta
        from app.services.inventory_analyzer import InventoryAnalyzer

        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        rows = [
            ("SO-CAL-IN", today + timedelta(days=1, seconds=-1), 7.0),  # 今天 23:59:59
            ("SO-CAL-OUT", today - timedelta(days=6, seconds=1), 900.0),  # 7 天窗口开始前 1 秒
        ]
        session = SessionLocal()
        try:
            analyzer = InventoryAnalyzer(session)
            before = analyzer.get_sales_trend(days=7)
            product = session.query(Product).first()
            distributor = session.query(Distributor).first()
            for code, order_date, value in rows:
                session.add(
                    SalesOrder(
                        order_code=code,
                        distributor_id=distributor.id,
                        product_id=product.id,
                        product_name=product.name,
                        quantity=1,
                        unit_price=value,
                        total_value=value,
                        order_date=order_date,
                        status="completed",
                    )
                )
            session.commit()
            after = analyzer.get_sales_trend(days=7)
        finally:
            session.rollback()
            session.query(SalesOrder).filter(SalesOrder.order_code.in_([r[0] for r in rows])).delete(
                synchronize_session=False
            )
            session.commit()
            session.close()

        self.assertAlmostEqual(after["total_revenue"] - before["total_revenue"], 7.0)
        first_day = (today - timedelta(days=6)).strftime("%Y-%m-%d")
        self.assertTrue(all(day["date"] >= first_day for day in after["daily_data"]), after["daily_data"])

    def test_live_inventory_value_matches_the_dashboard(self):
        """仪表盘的"库存总价值"是 数量 × 售价；注入给模型的同名数字要是同一个，
        按成本价算的另起一行叫"库存总成本"，否则 AI 和仪表盘报出两个不同的"库存总价值"。"""
        from app.services.dashboard_service import DashboardService
        from app.services.inventory_analyzer import InventoryAnalyzer

        session = SessionLocal()
        try:
            summary = InventoryAnalyzer(session)._build_context_summary()
            dashboard_value = DashboardService.get_dashboard_stats(session).total_inventory_value
        finally:
            session.close()
        self.assertIn(f"库存总价值（按售价，和仪表盘一致）: ¥{dashboard_value:,.2f}", summary)
        self.assertIn("库存总成本（按成本价）: ¥", summary)

    def test_live_inventory_value_says_when_costs_are_missing(self):
        """有库存的产品没填成本价时，库存总价值不能当成完整数字报给模型。"""
        from app.services.inventory_analyzer import InventoryAnalyzer

        session = SessionLocal()
        product_id = None
        try:
            product = Product(
                name="无成本价滤芯",
                sku="NOCOST-001",
                price=10.0,
                cost=None,
                category_id=session.query(ProductCategory).first().id,
            )
            session.add(product)
            session.flush()
            product_id = product.id
            session.add(
                Inventory(
                    product_id=product.id,
                    warehouse_id=session.query(Warehouse).first().id,
                    quantity=3,
                )
            )
            session.commit()
            summary = InventoryAnalyzer(session)._build_context_summary()
        finally:
            session.rollback()
            if product_id is not None:
                session.query(Inventory).filter(Inventory.product_id == product_id).delete(
                    synchronize_session=False
                )
                session.query(Product).filter(Product.id == product_id).delete(synchronize_session=False)
                session.commit()
            session.close()

        self.assertIn("1 种有库存的产品没填成本价", summary)

    def test_chat_greeting_gets_no_rag_knowledge_injected(self):
        response, context = self._chat("你好")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["sources"], [])
        self.assertNotIn("仓储制度参考资料", context)

    def test_chat_relevant_question_gets_matching_knowledge_injected(self):
        response, context = self._chat("安全库存系数应该怎么设置")

        self.assertEqual(response.status_code, 200)
        self.assertIn("inventory-strategy", [s["id"] for s in response.json()["sources"]])
        self.assertIn("库存安全库存策略", context)
        # 知识库资料必须标明"不是实时业务数据"，不能让模型当成事实数字引用
        self.assertIn("不是实时业务数据", context)

    def test_chat_knowledge_base_has_no_fabricated_sales_figures(self):
        response, context = self._chat("华北区销售趋势怎么样，复购率多少")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("sales-trend", [s["id"] for s in response.json()["sources"]])
        self.assertNotIn("复购率提升", context)

    def test_sales_forecast_endpoint(self):
        response = self._request(
            "get",
            "/api/v1/ai/sales-forecast?history_days=30&horizon_days=7",
            headers=self.auth_headers,
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["method"], "least_squares_linear_trend")
        self.assertEqual(len(body["forecast"]), 7)

    def test_nl_to_sql_endpoint(self):
        class FakeDify:
            async def generate_sql(self, **_kwargs):
                return "SELECT name, sku FROM products ORDER BY name"

        with patch("app.api.v1.ai.get_dify_service", return_value=FakeDify()):
            response = self._request(
                "post",
                "/api/v1/ai/nl-to-sql",
                json={"question": "列出所有产品", "max_rows": 10},
                headers=self.auth_headers,
            )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["row_count"], 1)
        self.assertEqual(body["rows"][0]["sku"], "APPL-IP14P-256")

    # --- 仪表盘趋势：SQLite 与 MySQL 通用的按期分桶 ---

    def _trend(self, url: str) -> dict:
        """调仪表盘趋势接口，断言 200 后返回 JSON（接口把异常兜成 500，所以 500 就是实现在方言上挂了）。"""
        response = self._request("get", url, headers=self.auth_headers)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    @staticmethod
    def _diff(after: list, before: list) -> list:
        """两次返回同一位置的差值：测试库里本来就有订单和流水，只断言自己插的那部分。"""
        return [a - b for a, b in zip(after, before)]

    def _add_sales_orders(self, session, rows) -> None:
        """按 (order_code, order_date, total_value, status) 插入销售订单并提交。"""
        product = session.query(Product).first()
        distributor = session.query(Distributor).first()
        for code, order_date, value, status in rows:
            session.add(
                SalesOrder(
                    order_code=code,
                    distributor_id=distributor.id,
                    product_id=product.id,
                    product_name=product.name,
                    quantity=1,
                    unit_price=value,
                    total_value=value,
                    order_date=order_date,
                    status=status,
                )
            )
        session.commit()

    @contextmanager
    def _frozen_dashboard_clock(self, moment: datetime):
        """把仪表盘服务里的 datetime.now() 钉在 moment。测试自己取一次"现在"、服务端每次请求再取一次，
        两边隔着午夜或月初时订单会落到不同的桶里，测试就会偶发失败；钉住之后两边用同一个时钟。"""

        class _Frozen(datetime):
            @classmethod
            def now(cls, tz=None):
                return moment if tz is None else moment.astimezone(tz)

        with patch("app.services.dashboard_service.datetime", _Frozen):
            yield

    def test_inventory_sales_trend_sums_orders_per_calendar_day(self):
        """日趋势按日历天汇总未取消的订单：今天 100、前天 70 各落到自己那一天；已取消的 5000 和
        40 天前（窗口外）的 999 都不算。MySQL 专有的 DATE_FORMAT 在 SQLite 上会让整个接口 500。"""
        from datetime import timedelta

        url = "/api/v1/dashboard/inventory-sales-trend?period=daily&days=7"
        now = datetime.now()
        rows = [
            ("SO-TRD-DAY-TODAY", now, 100.0, "completed"),
            ("SO-TRD-DAY-CANCEL", now, 5000.0, "cancelled"),
            ("SO-TRD-DAY-2AGO", now - timedelta(days=2), 70.0, "completed"),
            ("SO-TRD-DAY-OLD", now - timedelta(days=40), 999.0, "completed"),
        ]
        codes = [row[0] for row in rows]
        session = SessionLocal()
        try:
            with self._frozen_dashboard_clock(now):
                before = self._trend(url)
                self._add_sales_orders(session, rows)
                after = self._trend(url)
        finally:
            session.rollback()
            session.query(SalesOrder).filter(SalesOrder.order_code.in_(codes)).delete(
                synchronize_session=False
            )
            session.commit()
            session.close()

        self.assertEqual(len(after["labels"]), 7)
        self.assertEqual(after["labels"][-1], now.strftime("%m-%d"))
        diff = self._diff(after["sales_data"], before["sales_data"])
        expected = [0.0, 0.0, 0.0, 0.0, 70.0, 0.0, 100.0]
        for position, (got, want) in enumerate(zip(diff, expected)):
            with self.subTest(position=position, label=after["labels"][position]):
                self.assertAlmostEqual(got, want)
        self.assertEqual(len(after["inventory_levels"]), 7)
        self.assertTrue(all(isinstance(level, int) for level in after["inventory_levels"]))

    def test_inventory_sales_trend_monthly_uses_calendar_months(self):
        """月趋势按日历月分桶：本月 1 日 00:00:00 的订单归本月，上月最后一秒的订单归上月。
        labels 按 30 天一步往回算（既有行为，不改），月底那几天可能出现重复的月份标签、月初可能跳过上月，
        所以按标签而不是按固定位置核对，上月只在它出现在 labels 里时才断言。"""
        from datetime import timedelta

        url = "/api/v1/dashboard/inventory-sales-trend?period=monthly&days=180"
        now = datetime.now()
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        this_month = month_start.strftime("%Y-%m")
        prev_month = (month_start - timedelta(days=1)).strftime("%Y-%m")
        rows = [
            ("SO-TRD-MON-THIS", month_start, 11.0, "completed"),
            ("SO-TRD-MON-PREV", month_start - timedelta(seconds=1), 23.0, "completed"),
        ]
        codes = [row[0] for row in rows]
        session = SessionLocal()
        try:
            with self._frozen_dashboard_clock(now):
                before = self._trend(url)
                self._add_sales_orders(session, rows)
                after = self._trend(url)
        finally:
            session.rollback()
            session.query(SalesOrder).filter(SalesOrder.order_code.in_(codes)).delete(
                synchronize_session=False
            )
            session.commit()
            session.close()

        labels = after["labels"]
        self.assertEqual(len(labels), 6)
        self.assertEqual(labels[-1], this_month)
        diff = self._diff(after["sales_data"], before["sales_data"])
        self.assertAlmostEqual(diff[-1], 11.0)
        if prev_month in labels:
            self.assertAlmostEqual(diff[labels.index(prev_month)], 23.0)
        expected_by_label = {this_month: 11.0, prev_month: 23.0}
        for position, label in enumerate(labels):
            with self.subTest(position=position, label=label):
                self.assertAlmostEqual(diff[position], expected_by_label.get(label, 0.0))

    def test_trend_buckets_are_stable_across_the_year_boundary(self):
        """把服务端时钟钉在 2026-01-01 00:00:30：去年最后一秒的订单归 12-31 / 2025-12，新年第一秒的归 01-01 / 2026-01。
        日期全部写死，不管哪天跑结果都一样，专门盯跨年这个最容易分错桶的边界。"""
        frozen_now = datetime(2026, 1, 1, 0, 0, 30)
        rows = [
            ("SO-TRD-YEAR-OLD", datetime(2025, 12, 31, 23, 59, 59), 23.0, "completed"),
            ("SO-TRD-YEAR-NEW", datetime(2026, 1, 1, 0, 0, 0), 11.0, "completed"),
        ]
        codes = [row[0] for row in rows]
        daily_url = "/api/v1/dashboard/inventory-sales-trend?period=daily&days=7"
        monthly_url = "/api/v1/dashboard/inventory-sales-trend?period=monthly&days=180"
        session = SessionLocal()
        try:
            with self._frozen_dashboard_clock(frozen_now):
                daily_before, monthly_before = self._trend(daily_url), self._trend(monthly_url)
                self._add_sales_orders(session, rows)
                daily_after, monthly_after = self._trend(daily_url), self._trend(monthly_url)
        finally:
            session.rollback()
            session.query(SalesOrder).filter(SalesOrder.order_code.in_(codes)).delete(
                synchronize_session=False
            )
            session.commit()
            session.close()

        self.assertEqual(daily_after["labels"][-2:], ["12-31", "01-01"])
        self.assertEqual(self._diff(daily_after["sales_data"], daily_before["sales_data"])[-2:], [23.0, 11.0])
        self.assertEqual(monthly_after["labels"][-2:], ["2025-12", "2026-01"])
        self.assertEqual(self._diff(monthly_after["sales_data"], monthly_before["sales_data"])[-2:], [23.0, 11.0])

    def test_product_movement_splits_inbound_and_outbound_per_day(self):
        """产品动向按天分别汇总入库和出库：IN 按原值、OUT 按绝对值（历史数据里正负都有），ADJUST 不算；
        movement_data 是两者之和。"""
        from datetime import timedelta
        from app.models.inventory import InventoryTransaction

        url = "/api/v1/dashboard/product-movement?period=daily&days=7"
        now = datetime.now()
        rows = [
            ("IN", 5, now),
            ("OUT", -3, now),
            ("ADJUST", 100, now),
            ("IN", 7, now - timedelta(days=2)),
            ("OUT", 4, now - timedelta(days=2)),
        ]
        ids: list = []
        session = SessionLocal()
        try:
            with self._frozen_dashboard_clock(now):
                before = self._trend(url)
                product = session.query(Product).first()
                warehouse = session.query(Warehouse).first()
                transactions = [
                    InventoryTransaction(
                        product_id=product.id,
                        warehouse_id=warehouse.id,
                        transaction_type=transaction_type,
                        quantity=quantity,
                        created_at=created_at,
                        reference="TEST-TREND-MOVEMENT",
                    )
                    for transaction_type, quantity, created_at in rows
                ]
                session.add_all(transactions)
                session.flush()
                ids = [transaction.id for transaction in transactions]
                session.commit()
                after = self._trend(url)
        finally:
            session.rollback()
            if ids:
                session.query(InventoryTransaction).filter(InventoryTransaction.id.in_(ids)).delete(
                    synchronize_session=False
                )
                session.commit()
            session.close()

        self.assertEqual(len(after["labels"]), 7)
        inbound = self._diff(after["inbound_data"], before["inbound_data"])
        outbound = self._diff(after["outbound_data"], before["outbound_data"])
        self.assertEqual(inbound, [0, 0, 0, 0, 7, 0, 5])
        self.assertEqual(outbound, [0, 0, 0, 0, 4, 0, 3])
        self.assertEqual(
            after["movement_data"],
            [i + o for i, o in zip(after["inbound_data"], after["outbound_data"])],
        )

    def test_trend_services_work_on_an_empty_sqlite_database(self):
        """两个趋势函数在空的 SQLite 库上也能跑：日/周 7 个点、月 6 个点，数值全 0，键名不变。
        这里直接调服务层、不经过接口的 try/except 兜底，方言专有函数会原样抛 OperationalError。"""
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session
        from sqlalchemy.pool import StaticPool
        from app.services.dashboard_service import DashboardService

        memory_engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
        self.addCleanup(memory_engine.dispose)
        Base.metadata.create_all(bind=memory_engine)

        for period, points in (("daily", 7), ("weekly", 7), ("monthly", 6)):
            with self.subTest(period=period), Session(memory_engine) as db:
                trend = DashboardService.get_inventory_sales_trend(db, period, 30)
                self.assertEqual(set(trend), {"labels", "inventory_levels", "sales_data"})
                self.assertEqual(len(trend["labels"]), points)
                self.assertEqual(trend["inventory_levels"], [0] * points)
                self.assertEqual(trend["sales_data"], [0.0] * points)

                movement = DashboardService.get_product_movement(db, period, 30)
                self.assertEqual(set(movement), {"labels", "inbound_data", "outbound_data", "movement_data"})
                self.assertEqual(len(movement["labels"]), points)
                for key in ("inbound_data", "outbound_data", "movement_data"):
                    self.assertEqual(movement[key], [0] * points, key)

    def test_dashboard_service_has_no_dialect_specific_date_sql(self):
        """防回归护栏：仪表盘服务里不能再有 func.date_format(...)（MySQL 专有）或 func.strftime(...)（SQLite 专有）
        这样的 SQL 调用，否则另一种库上两个趋势接口又会 500。注释里提到这些函数名没关系，只拦真正的调用；
        按期分桶应在 Python 里做，SQLite 和 MySQL 都不用管。"""
        import inspect
        import re
        import app.services.dashboard_service as dashboard_service

        source = inspect.getsource(dashboard_service)
        for sql_function in ("date_format", "strftime"):
            with self.subTest(sql_function=sql_function):
                self.assertIsNone(re.search(r"func\." + sql_function + r"\s*\(", source, re.IGNORECASE))

    def _request(self, method: str, url: str, **kwargs):
        async def _do_request():
            async with AsyncClient(transport=self.transport, base_url=self.base_url) as client:
                return await client.request(method, url, follow_redirects=True, **kwargs)

        response = asyncio.run(_do_request())
        return response


if __name__ == "__main__":
    unittest.main()
