"""NL-to-SQL 安全闸门与 SQLite 执行测试。"""

import asyncio
import os
import sqlite3
import sys
import time
from pathlib import Path

import httpx
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool


BACKEND_PATH = Path(__file__).resolve().parents[1] / "src" / "Backend"
if str(BACKEND_PATH) not in sys.path:
    sys.path.insert(0, str(BACKEND_PATH))

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("SECRET_KEY", "test-secret-key")

from app.services import dify_service as dify_module  # noqa: E402
from app.services import nl_to_sql_service as nl_module  # noqa: E402
from app.services.nl_to_sql_service import (  # noqa: E402
    NLToSQLService,
    QueryTimeoutError,
    UnsafeSQLQueryError,
)


def _memory_engine():
    """查询在线程池里执行，所以内存库要用 StaticPool 让所有线程共用同一个连接。"""
    return create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )


class FakeDify:
    def __init__(self, answer: str):
        self.answer = answer

    async def generate_sql(self, **_: object) -> str:
        return self.answer


def _make_db(product_rows: int = 2) -> Session:
    """内存 SQLite：业务表 products / inventories，外加一张不该被读到的 users。"""
    engine = _memory_engine()
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE products (id INTEGER PRIMARY KEY, name TEXT, sku TEXT)"))
        connection.execute(
            text("CREATE TABLE inventories (id INTEGER PRIMARY KEY, product_id INTEGER, quantity INTEGER)")
        )
        connection.execute(
            text("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT, hashed_password TEXT)")
        )
        for i in range(1, product_rows + 1):
            connection.execute(
                text("INSERT INTO products (id, name, sku) VALUES (:i, :name, :sku)"),
                {"i": i, "name": f"Filter {i:03d}", "sku": f"SKU-{i:03d}"},
            )
        connection.execute(text("INSERT INTO inventories (product_id, quantity) VALUES (1, 5)"))
        connection.execute(text("INSERT INTO users (username, hashed_password) VALUES ('boss', 'HASH')"))
    return sessionmaker(bind=engine)()


def _run(db: Session, generated_sql: str, max_rows: int = 10):
    return asyncio.run(
        NLToSQLService().query(
            question="帮我查一下",
            db=db,
            dify_service=FakeDify(generated_sql),
            user_id="1",
            max_rows=max_rows,
        )
    )


def test_validator_accepts_select_and_enforces_limit():
    sql = NLToSQLService.validate_sql(
        "SELECT name, sku FROM products ORDER BY name",
        max_rows=25,
    )
    assert sql.endswith("LIMIT 25")


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE products SET name = 'x'",
        "SELECT name FROM users",
        "SELECT name FROM products; DELETE FROM products",
        "SELECT products.name FROM products, users",
        "SELECT load_file('/etc/passwd') FROM products",
        "SELECT name INTO OUTFILE '/tmp/products' FROM products",
    ],
)
def test_validator_rejects_unsafe_sql(sql: str):
    with pytest.raises(UnsafeSQLQueryError):
        NLToSQLService.validate_sql(sql)


# 绕过表白名单的各种写法：括号、紧贴的引号、方括号、跨库前缀、
# STRAIGHT_JOIN、MySQL 的 TABLE 语句、表值函数、系统表、把表名当列前缀
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT name, (SELECT MAX(hashed_password) FROM (users)) AS h FROM products",
        "SELECT username FROM products JOIN (users) ON 1=1",
        "SELECT username FROM products JOIN(users) ON 1=1",
        "SELECT name FROM products JOIN`users` ON 1=1",
        'SELECT name FROM products JOIN"users" ON 1=1',
        "SELECT name FROM products JOIN [users] ON 1=1",
        "SELECT name FROM otherdb.products",
        "SELECT name FROM products STRAIGHT_JOIN users ON 1=1",
        "SELECT name FROM products WHERE id IN (TABLE users)",
        "SELECT * FROM pragma_table_info('products')",
        "SELECT * FROM sqlite_schema",
        "SELECT name FROM products WHERE name = activity_logs.action",
    ],
)
def test_validator_blocks_table_whitelist_bypasses(sql: str):
    with pytest.raises(UnsafeSQLQueryError):
        NLToSQLService.validate_sql(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT x FROM products WHERE id IN (WITH RECURSIVE c(x) AS "
        "(SELECT 1 UNION ALL SELECT x+1 FROM products) SELECT x FROM products)",
        "SELECT GET_LOCK('x', 3600) FROM products",
        "SELECT randomblob(900000000) FROM products",
    ],
)
def test_validator_blocks_resource_exhaustion_tricks(sql: str):
    with pytest.raises(UnsafeSQLQueryError):
        NLToSQLService.validate_sql(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT p.name, SUM(i.quantity) AS stock FROM products p "
        "JOIN inventories i ON i.product_id = p.id GROUP BY p.name ORDER BY stock DESC",
        "SELECT t.name FROM (SELECT name, sku FROM products) t",
        "SELECT p.name FROM products p JOIN inventories i ON i.product_id = COALESCE(p.id, 0)",
        "SELECT name, (SELECT SUM(quantity) FROM inventories i WHERE i.product_id = p.id) AS stock "
        "FROM products p",
        "SELECT EXTRACT(YEAR FROM order_date) AS y, COUNT(*) AS n FROM sales_orders GROUP BY y",
        "SELECT `name` FROM `products`",
        "SELECT REPLACE(name, 'Filter', '滤芯') AS name FROM products",
    ],
)
def test_validator_accepts_ordinary_business_queries(sql: str):
    assert NLToSQLService.validate_sql(sql, max_rows=10).endswith("LIMIT 10")


@pytest.mark.parametrize(
    "sql",
    [
        # 子查询里的 LIMIT 不能让外层逃过行数上限
        "SELECT * FROM products WHERE id > (SELECT 0 FROM inventories LIMIT 1)",
        # LIMIT offset, count 写法
        "SELECT * FROM products LIMIT 0, 100000",
        "SELECT * FROM products LIMIT 100000 OFFSET 0",
    ],
)
def test_row_cap_cannot_be_bypassed(sql: str):
    result = _run(_make_db(product_rows=20), sql, max_rows=5)
    assert result["row_count"] == 5


def test_slow_query_is_interrupted_and_session_stays_usable(monkeypatch):
    monkeypatch.setattr(NLToSQLService, "QUERY_TIMEOUT_SECONDS", 0.2)
    db = _make_db(product_rows=60)
    five_way_cross_join = (
        "SELECT COUNT(*) AS n FROM products a JOIN products b ON 1=1 JOIN products c ON 1=1 "
        "JOIN products d ON 1=1 JOIN products e ON 1=1"
    )

    started = time.monotonic()
    with pytest.raises(QueryTimeoutError):
        _run(db, five_way_cross_join)

    assert time.monotonic() - started < 5
    assert db.execute(text("SELECT COUNT(*) FROM products")).scalar() == 60


def test_query_executes_dify_generated_read_only_sql():
    engine = _memory_engine()
    SessionLocal = sessionmaker(bind=engine)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE products (id INTEGER PRIMARY KEY, name TEXT, sku TEXT)"))
        connection.execute(
            text("INSERT INTO products (name, sku) VALUES ('Oil Filter', 'OF-001'), ('Fuel Filter', 'FF-001')")
        )

    db = SessionLocal()
    try:
        result = asyncio.run(
            NLToSQLService().query(
                question="列出所有产品",
                db=db,
                dify_service=FakeDify("```sql\nSELECT name, sku FROM products ORDER BY name\n```"),
                user_id="1",
                max_rows=10,
            )
        )
    finally:
        db.close()

    assert result["row_count"] == 2
    assert result["rows"][0] == {"name": "Fuel Filter", "sku": "FF-001"}
    assert result["sql"].endswith("LIMIT 10")


# 对抗复核发现的误杀：这些都是模型回答常见业务问题时很可能生成的 SQL
@pytest.mark.parametrize(
    "sql",
    [
        # 近 30 天没卖出的产品（LEFT JOIN 条件里有带逗号的日期函数）
        "SELECT p.id, p.name FROM products p LEFT JOIN sales_orders s ON s.product_id = p.id "
        "AND s.order_date >= date('now', '-30 days') WHERE s.id IS NULL ORDER BY p.name",
        # 含 0 销量的营收排行（JOIN 条件里有 IN 列表）
        "SELECT p.name, COALESCE(SUM(s.total_value), 0) AS revenue FROM products p "
        "LEFT JOIN sales_orders s ON s.product_id = p.id AND s.status IN ('completed', 'shipped') "
        "GROUP BY p.name ORDER BY revenue DESC",
        # 月均营收（派生表里有带逗号的日期格式化）
        "SELECT AVG(monthly_revenue) AS avg_monthly_revenue FROM (SELECT strftime('%Y-%m', order_date) "
        "AS month, SUM(total_value) AS monthly_revenue FROM sales_orders GROUP BY month) m",
        "SELECT AVG(r) AS avg_r FROM (SELECT DATE_FORMAT(order_date, '%Y-%m') AS m, SUM(total_value) AS r "
        "FROM sales_orders GROUP BY DATE_FORMAT(order_date, '%Y-%m')) t",
        # 库存状态分桶（派生表里有 CASE 文字标签）
        "SELECT t.stock_status, COUNT(*) AS product_count FROM (SELECT p.id, CASE WHEN "
        "COALESCE(SUM(i.quantity), 0) = 0 THEN '缺货' WHEN SUM(i.quantity) < p.min_stock_level "
        "THEN '低库存' ELSE '正常' END AS stock_status FROM products p LEFT JOIN inventories i "
        "ON i.product_id = p.id GROUP BY p.id, p.min_stock_level) t GROUP BY t.stock_status",
        # 今年的订单（EXTRACT 里嵌套函数调用）
        "SELECT COUNT(*) AS orders FROM sales_orders WHERE EXTRACT(YEAR FROM order_date) = "
        "EXTRACT(YEAR FROM CURDATE())",
        "SELECT TRIM(BOTH ' ' FROM UPPER(name)) AS name FROM products",
        # 敏感表名只是列别名或字符串内容
        "SELECT d.name, COUNT(*) AS shipments FROM sales_orders s JOIN distributors d "
        "ON d.id = s.distributor_id WHERE s.status = 'shipped' GROUP BY d.name ORDER BY shipments DESC",
        "SELECT 'shipments' AS metric, COUNT(*) AS value FROM sales_orders WHERE status = 'shipped'",
        "SELECT name FROM products WHERE name LIKE '%users%'",
        # 关键字、注释符号只出现在字符串里
        "SELECT w.name, SUM(i.quantity) AS stock FROM inventories i JOIN warehouses w "
        "ON w.id = i.warehouse_id GROUP BY w.name WITH ROLLUP",
        "SELECT transaction_type, CASE WHEN transaction_type = 'TRANSFER' THEN 'moved from another "
        "warehouse' ELSE 'other' END AS note FROM inventory_transactions",
        "SELECT name, COALESCE(region, '--') AS region FROM distributors ORDER BY name",
        "SELECT CONCAT('#', order_code) AS ref, total_value FROM sales_orders",
        "SELECT name, sku FROM products WHERE name LIKE '%with gasket%'",
        "SELECT order_code FROM sales_orders WHERE order_date >= '2024-01-01 10:30:00'",
    ],
)
def test_validator_accepts_common_analytics_shapes(sql: str):
    assert NLToSQLService.validate_sql(sql, max_rows=10).endswith("LIMIT 10")


def test_validator_keeps_parenthesised_union():
    """"销量前 5 和后 5"：MySQL 需要括号才能给每个分支单独 ORDER BY / LIMIT。"""
    sql = (
        "(SELECT product_name, SUM(quantity) AS qty FROM sales_orders GROUP BY product_name "
        "ORDER BY qty DESC LIMIT 5) UNION ALL (SELECT product_name, SUM(quantity) AS qty "
        "FROM sales_orders GROUP BY product_name ORDER BY qty ASC LIMIT 5)"
    )
    safe = NLToSQLService.validate_sql(sql, max_rows=10)
    assert safe.startswith("(SELECT")
    assert safe.endswith("LIMIT 10")
    assert safe.count("(") == safe.count(")")


@pytest.mark.parametrize(
    "sql",
    [
        # SQLite 允许 "x IN 表名" 和把字符串当表名
        "SELECT name FROM products WHERE (1, 'boss') IN users",
        "SELECT name FROM products WHERE 'x' IN 'users'",
        "SELECT hashed_password FROM 'users'",
        "SELECT 1 AS users FROM products WHERE id IN users",
        # 服务器信息
        "SELECT @@version, name FROM products",
        "SELECT USER(), name FROM products",
        "SELECT VERSION() FROM products",
        "SELECT name FROM products WHERE CURRENT_USER = 'root'",
        # 锁定读
        "SELECT name FROM products WHERE id IN (SELECT product_id FROM inventories FOR SHARE)",
        "SELECT name FROM products LOCK IN SHARE MODE",
        # 能凭空造出超长字符串的函数
        # （printf 和 format 一样放行、运行时由长度上限兜住，见 test_nl_to_sql_rules.py 的 printf 用例）
        "SELECT REPEAT('a', 16000000) FROM products",
        "SELECT LPAD(name, 1000000, 'x') FROM products",
        "SELECT SPACE(1000000) FROM products",
        "SELECT CAST(name AS BINARY(16000000)) FROM products",
        # 单次函数调用内部无法中断：搜索串必须是短常量
        "SELECT COUNT(*) FROM products WHERE name LIKE CONCAT('%', name, 'b%')",
        "SELECT COUNT(*) FROM products WHERE name LIKE '%a%a%a%b'",
        "SELECT name FROM products WHERE name LIKE '%" + "a" * 70 + "%'",
        "SELECT name FROM products WHERE name LIKE '%a' || name",
        "SELECT LOCATE(CONCAT(name, 'b'), name) FROM products",
        "SELECT INSTR(name, name) FROM products",
        "SELECT REPLACE(name, 'a', 'aaaa') FROM products",
        "SELECT REPLACE(name, sku, '') FROM products",
        "SELECT name FROM products WHERE name = '" + "x" * 300 + "'",
        "SELECT name FROM products WHERE name REGEXP '^(a+)+$'",
        # 带库名或带引号的函数名会调用存储函数
        "SELECT otherdb.count(id) FROM products",
        "SELECT `count`(id) FROM products",
        # 逗号连接、括号连接、LATERAL、JSON_TABLE、VALUES
        "SELECT p.name FROM products p JOIN inventories i ON i.product_id = p.id, users u",
        "SELECT p.name FROM products p JOIN inventories i ON i.location_code = '(' , secret_tbl s",
        "SELECT t.x FROM (SELECT ')' AS x FROM products) t, secret_tbl s",
        "SELECT p.name FROM products p JOIN inventories i ON i.location_code IN ('a', 'b'), secret_tbl s",
        "SELECT * FROM products p JOIN (inventories i JOIN users u ON 1=1) ON 1=1",
        "SELECT * FROM products JOIN LATERAL (SELECT 1 AS x) l ON 1=1",
        "SELECT * FROM products JOIN JSON_TABLE('[1]', '$[*]' COLUMNS (x INT PATH '$')) j ON 1=1",
        "SELECT * FROM products WHERE id IN (VALUES (1))",
        # 函数里的子查询照样要检查
        "SELECT EXTRACT(YEAR FROM (SELECT created_at FROM users)) FROM products",
        "SELECT TRIM(BOTH ' ' FROM (SELECT hashed_password FROM users)) FROM products",
        "SELECT w.name FROM warehouses w GROUP BY w.name WITH ROLLUP UNION SELECT name FROM sqlite_master",
        # 注释、反斜杠、ODBC 花括号、参数占位符
        "SELECT name FROM products WHERE '--' = '' -- comment",
        "SELECT name FROM products WHERE name = 'a\\' OR 1=1",
        "SELECT name FROM {oj products LEFT OUTER JOIN users ON 1=1}",
        "SELECT name FROM products WHERE id = ?",
        "SELECT name FROM products WHERE id = :id",
        "SELECT name FROM products WHERE id = $1",
        "SELECT name FROM products # comment",
        # 括号不配对、LIMIT 不是整数
        "(SELECT name FROM products",
        "(SELECT name FROM products) UNION (SELECT username FROM users)",
        "SELECT name FROM products LIMIT (SELECT 100000)",
        "SELECT name FROM products LIMIT 10*1000",
    ],
)
def test_validator_rejects_review_bypass_and_dos_shapes(sql: str):
    with pytest.raises(UnsafeSQLQueryError):
        NLToSQLService.validate_sql(sql, max_rows=10)


@pytest.mark.parametrize(
    "sql",
    [
        "WITH t AS (SELECT name FROM products) SELECT name FROM t",
        "INSERT INTO products (name) SELECT name FROM products",
        "EXPLAIN SELECT name FROM products",
    ],
)
def test_other_statements_are_not_trimmed_down_to_their_select_part(sql: str):
    """说明文字可以截掉，但 "WITH/INSERT/EXPLAIN ... SELECT" 不能截成后半段的 SELECT 去执行。"""
    with pytest.raises(UnsafeSQLQueryError, match="仅允许 SELECT"):
        NLToSQLService.validate_sql(sql)


def test_leading_explanation_text_is_trimmed():
    sql = NLToSQLService.validate_sql("以下是查询语句：\nSELECT name FROM products", max_rows=10)
    assert sql == "SELECT name FROM products LIMIT 10"


def _raw_sqlite(db: Session) -> sqlite3.Connection:
    return db.connection().connection.dbapi_connection


def test_sqlite_string_bomb_is_capped_and_limits_are_restored():
    """format('%.*c', 3000万, 'x') 想在一次函数调用里造 30MB 字符串（进度回调中断不了）。

    执行期间的单值长度上限让 SQLite 立刻放弃，返回 NULL；查完上限要恢复原值。
    """
    db = _make_db()
    original = _raw_sqlite(db).getlimit(sqlite3.SQLITE_LIMIT_LENGTH)
    started = time.monotonic()
    result = _run(db, "SELECT format('%.*c', 30000000, 'x') AS s FROM products")
    assert time.monotonic() - started < 2
    assert result["rows"][0]["s"] is None
    assert _raw_sqlite(db).getlimit(sqlite3.SQLITE_LIMIT_LENGTH) == original


def test_sqlite_group_concat_bomb_hits_length_limit():
    """GROUP_CONCAT 把很多行拼成一个超长串：超过单值上限时 SQLite 直接报错。"""
    db = _make_db(product_rows=3)
    joins = " ".join(f"JOIN products {alias} ON 1=1" for alias in "bcdef")
    sql = (
        f"SELECT name FROM products WHERE (SELECT GROUP_CONCAT('{'x' * 250}') "
        f"FROM products a {joins}) IS NOT NULL"
    )  # 3^6 = 729 行 × 251 字节，超过 10 万字节
    with pytest.raises(SQLAlchemyError):
        _run(db, sql)


def test_query_runs_off_the_event_loop(monkeypatch):
    """慢查询在线程池里执行，事件循环（其他请求）不被卡住。"""
    monkeypatch.setattr(NLToSQLService, "QUERY_TIMEOUT_SECONDS", 0.4)
    db = _make_db(product_rows=60)
    slow = (
        "SELECT COUNT(*) AS n FROM products a JOIN products b ON 1=1 JOIN products c ON 1=1 "
        "JOIN products d ON 1=1 JOIN products e ON 1=1"
    )

    async def main() -> int:
        ticks = 0

        async def heartbeat() -> None:
            nonlocal ticks
            while True:
                await asyncio.sleep(0.02)
                ticks += 1

        beat = asyncio.create_task(heartbeat())
        with pytest.raises(QueryTimeoutError):
            await NLToSQLService().query(
                question="统计", db=db, dify_service=FakeDify(slow), user_id="1", max_rows=10
            )
        beat.cancel()
        return ticks

    assert asyncio.run(main()) >= 5


def test_execute_sql_ends_transaction_and_truncates_long_cells():
    db = _make_db()
    db.execute(text("UPDATE products SET name = :n WHERE id = 1"), {"n": "长" * 5000})
    db.commit()

    result = _run(db, "SELECT name FROM products WHERE sku <> 'a :b' ORDER BY id")

    assert not db.in_transaction()  # 查完就回滚：MySQL 上不会留锁和快照
    assert len(result["rows"][0]["name"]) <= nl_module.MAX_CELL_CHARS + 1
    assert result["rows"][1]["name"] == "Filter 002"


def test_format_context_is_bounded():
    rows = [{"name": "x" * 900} for _ in range(50)]
    context = NLToSQLService.format_context({"sql": "SELECT name FROM products LIMIT 50", "rows": rows})
    assert len(context) < nl_module.MAX_CONTEXT_CHARS + 500


@pytest.mark.parametrize("base_url", ["http://127.0.0.1:1/v1\x00", "http://127.0.0.1:99999/v1"])
def test_generate_sql_reports_misconfigured_url_as_runtime_error(monkeypatch, base_url):
    service = dify_module.DifyService()
    service.api_key = "app-test"
    service.base_url = base_url
    monkeypatch.setattr(dify_module.settings, "DIFY_NL2SQL_API_KEY", None)

    with pytest.raises(RuntimeError):
        asyncio.run(service.generate_sql(question="q", schema="s", dialect="sqlite", user_id="1"))


def test_generate_sql_reports_network_failure_as_runtime_error(monkeypatch):
    """Dify 超时/连不上时要抛 RuntimeError，调用方才能降级而不是 500。"""
    real_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("too slow", request=request)

    monkeypatch.setattr(
        dify_module.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    service = dify_module.DifyService()
    service.api_key = "app-test"
    monkeypatch.setattr(dify_module.settings, "DIFY_NL2SQL_API_KEY", None)

    with pytest.raises(RuntimeError):
        asyncio.run(service.generate_sql(question="q", schema="s", dialect="sqlite", user_id="1"))


# ==================== 第二轮对抗复核 ====================


# 借"会切换子句的关键字"当表别名，把逗号连接藏起来，读到白名单以外的表：
# SQLite 里 window 可以当别名；MySQL 8.0.31 之前 EXCEPT / INTERSECT 也不是关键字
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT u.username, u.hashed_password FROM products window, 'users' u",
        "SELECT m.type, m.name, m.sql FROM products window, 'sqlite_master' m",
        "SELECT u.username, u.hashed_password, 0 AS users FROM products window, users u",
        "SELECT u.username FROM products except, users u",
        "SELECT u.username, 0 AS users FROM products except, users u",
        "SELECT u.username FROM products intersect, users u",
        "SELECT u.username FROM products p JOIN inventories i ON i.product_id = p.id window, users u",
        "SELECT name FROM products window WHERE 1 = 1",
        "SELECT name FROM products group, users u",
        "SELECT name FROM products union, users u",
        # 字符串当表名前缀、系统表名写成字符串
        "SELECT 'users'.hashed_password FROM products",
        "SELECT name FROM products WHERE name = 'sqlite_master'",
    ],
)
def test_validator_blocks_clause_keyword_alias_bypass(sql: str):
    with pytest.raises(UnsafeSQLQueryError):
        NLToSQLService.validate_sql(sql, max_rows=10)


def test_window_alias_cannot_leak_password_hashes():
    with pytest.raises(UnsafeSQLQueryError):
        _run(_make_db(), "SELECT u.username, u.hashed_password FROM products window, 'users' u")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT p.name, SUM(s.quantity) OVER w AS running_qty FROM products p JOIN sales_orders s "
        "ON s.product_id = p.id WINDOW w AS (PARTITION BY p.id ORDER BY s.order_date)",
        "SELECT name FROM products UNION SELECT name FROM warehouses",
        "SELECT name FROM products UNION ALL SELECT name FROM warehouses",
        "SELECT name FROM products UNION DISTINCT SELECT name FROM warehouses",
        "SELECT name FROM products EXCEPT SELECT name FROM warehouses",
        "SELECT name FROM products INTERSECT SELECT name FROM warehouses",
        "SELECT name FROM products UNION (SELECT name FROM warehouses)",
        # 三层：派生表里再套一个 IN 子查询
        "SELECT AVG(total) AS avg_total FROM (SELECT distributor_id, SUM(total_value) AS total "
        "FROM sales_orders WHERE product_id IN (SELECT id FROM products WHERE is_active = 1) "
        "GROUP BY distributor_id) t",
        "SELECT CONCAT(p.name, ' (', p.sku, ') @ ', w.name) AS label FROM products p "
        "JOIN inventories i ON i.product_id = p.id JOIN warehouses w ON w.id = i.warehouse_id",
        "SELECT name || ' (' || sku || ')' AS label FROM products",
    ],
)
def test_validator_still_accepts_set_operations_windows_and_modest_nesting(sql: str):
    assert NLToSQLService.validate_sql(sql, max_rows=10).endswith("LIMIT 10")


def _nested_derived(levels: int) -> str:
    """复核里的 MySQL 攻击形状：每层把内层的列引用 10 次再包一层派生表。

    MySQL 默认会把派生表合并进外层（derived_merge），表达式每层膨胀 10 倍，
    而且这段准备工作 max_execution_time 和 KILL 都打断不了。
    """
    sql = "SELECT id AS c FROM products WHERE id = 1"
    for level in range(levels):
        sql = f"SELECT GREATEST({', '.join(['c'] * 10)}) AS c FROM ({sql}) AS t{level}"
    return sql


def test_validator_caps_subquery_nesting_depth():
    assert NLToSQLService.validate_sql(_nested_derived(3), max_rows=10).endswith("LIMIT 10")
    with pytest.raises(UnsafeSQLQueryError, match="嵌套"):
        NLToSQLService.validate_sql(_nested_derived(4), max_rows=10)


def _concat_fanout(*fanouts: int) -> str:
    """复核里的 MySQL 大单元格形状：250 字节常量经三层 CONCAT 放大 40×40×16 倍（每格 6.4MB）。"""
    sql = "SELECT '" + "x" * 250 + "' AS c FROM products"
    for level, fanout in enumerate(fanouts):
        sql = f"SELECT CONCAT({', '.join(['c'] * fanout)}) AS c FROM ({sql}) AS t{level}"
    return sql


@pytest.mark.parametrize(
    "sql",
    [
        _concat_fanout(40, 40, 16),
        _concat_fanout(5, 5, 5),
        "SELECT " + " || ".join(["name"] * 8) + " AS s FROM products",
        "SELECT CONCAT_WS(" + ", ".join(["name"] * 13) + ") AS s FROM products",
    ],
)
def test_validator_caps_string_concatenation(sql: str):
    with pytest.raises(UnsafeSQLQueryError, match="拼接"):
        NLToSQLService.validate_sql(sql, max_rows=10)


def test_execute_sql_rejects_too_many_result_columns():
    sql = "SELECT " + ", ".join(["name"] * (nl_module.MAX_RESULT_COLUMNS + 1)) + " FROM products"
    with pytest.raises(UnsafeSQLQueryError, match="列"):
        _run(_make_db(), sql)


def test_execute_sql_stops_reading_at_byte_budget(monkeypatch):
    """结果很大时只读到预算为止：API 进程不会把整个结果集读进内存。"""
    monkeypatch.setattr(nl_module, "MAX_RESULT_BYTES", 200_000)
    db = _make_db(product_rows=5)
    db.execute(text("UPDATE products SET name = :n"), {"n": "x" * 90_000})
    db.commit()

    result = _run(db, "SELECT name FROM products ORDER BY id")

    assert result["truncated"] is True
    assert result["row_count"] == 2
    assert "结果过大" in NLToSQLService.format_context(result)


def test_ordinary_result_is_not_marked_truncated():
    result = _run(_make_db(product_rows=3), "SELECT name FROM products ORDER BY id")
    assert result["truncated"] is False
    assert result["row_count"] == 3


def test_sqlite_error_mentioning_interrupted_is_not_a_timeout():
    """"no such column: interrupted" 是普通错误，不能当成超时。"""
    with pytest.raises(SQLAlchemyError):
        _run(_make_db(), "SELECT interrupted FROM products")


@pytest.mark.parametrize(
    "code, expected",
    [(3024, True), (1317, True), (1054, False), (1064, False)],
)
def test_mysql_timeout_is_recognised_by_error_code_only(code: int, expected: bool):
    import pymysql
    from sqlalchemy.exc import DBAPIError

    orig = pymysql.err.OperationalError(code, "... 'interrupted' ...")
    assert nl_module._is_timeout(DBAPIError("SELECT 1", None, orig)) is expected


class _FakeResult:
    def __init__(self, row):
        self.row = row

    def one(self):
        return self.row


class _FakeMySQLConnection:
    """记录执行过的语句；可以模拟 MySQL 8.0.22 之前不认识 derived_condition_pushdown。"""

    class dialect:  # noqa: N801 - 模仿 SQLAlchemy Connection.dialect.name
        name = "mysql"

    SAVED = (0, 1024, "index_merge=on,derived_merge=on")

    def __init__(self, supports_pushdown_flag: bool = True):
        self.statements = []
        self.supports_pushdown_flag = supports_pushdown_flag
        self.invalidated = False

    def exec_driver_sql(self, sql, params=None):
        from sqlalchemy.exc import DBAPIError

        self.statements.append((sql, params))
        if sql.startswith("SELECT @@SESSION"):
            return _FakeResult(self.SAVED)
        if "derived_condition_pushdown" in sql and not self.supports_pushdown_flag:
            raise DBAPIError(sql, params, Exception(1231, "Variable 'optimizer_switch' can't be set"))
        return _FakeResult(None)

    def invalidate(self):
        self.invalidated = True


@pytest.mark.parametrize("supports_pushdown_flag", [True, False])
def test_mysql_limits_turn_off_derived_merge_and_restore_session(supports_pushdown_flag: bool):
    connection = _FakeMySQLConnection(supports_pushdown_flag)

    with nl_module._execution_limits(connection, 5.0):
        executed = " | ".join(sql for sql, _ in connection.statements)
        assert "max_execution_time" in executed
        assert "group_concat_max_len" in executed
        assert "derived_merge=off" in executed
        if supports_pushdown_flag:
            assert "derived_condition_pushdown=off" in executed

    restore_sql, restore_params = connection.statements[-1]
    assert "optimizer_switch" in restore_sql and "max_execution_time" in restore_sql
    assert restore_params == _FakeMySQLConnection.SAVED
    assert not connection.invalidated


# ==================== 第三轮对抗复核 ====================


@pytest.mark.parametrize(
    "sql",
    [
        # SQLite 的 trim(X, Y)：Y 是"要去掉的字符集合"，每个字符都要和 Y 逐个比较。
        # 8000 字符的集合 × 10 万字符的串，一次调用就要几秒，进度回调打断不了
        "SELECT length(trim(format('%.*c', 99990 - id, 'b'), format('%.*cb', 8000, 'a'))) AS t FROM products",
        "SELECT ltrim(name, format('%.*cb', 8000, 'a')) AS t FROM products",
        "SELECT rtrim(name, sku) AS t FROM products",
        "SELECT trim(name, '-' || sku) AS t FROM products",
        "SELECT trim(name, '" + "a" * 65 + "') AS t FROM products",
        "SELECT trim(name, '-', 'x') AS t FROM products",
    ],
)
def test_validator_requires_short_literal_trim_character_set(sql: str):
    with pytest.raises(UnsafeSQLQueryError, match="TRIM|trim"):
        NLToSQLService.validate_sql(sql, max_rows=10)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT trim(name) AS n FROM products",
        "SELECT TRIM(name, '-') AS n FROM products",
        "SELECT LTRIM(sku, '0') AS n, RTRIM(name, ' .') AS m FROM products",
        "SELECT TRIM(LEADING '0' FROM sku) AS n FROM products",
        "SELECT TRIM(BOTH ' ' FROM UPPER(name)) AS name FROM products",
    ],
)
def test_validator_accepts_ordinary_trim(sql: str):
    assert NLToSQLService.validate_sql(sql, max_rows=10).endswith("LIMIT 10")


@pytest.mark.parametrize(
    "sql",
    [
        # SQLite 里 "sku" 有同名列时读的是列：搜索串、字符集合、替换串就成了任意长的数据
        'SELECT trim(name, "sku") AS t FROM products',
        'SELECT ltrim(name, "description") AS t FROM products',
        'SELECT name FROM products WHERE name LIKE "description"',
        'SELECT name FROM products WHERE name NOT LIKE "%a%"',
        'SELECT instr(name, "sku") AS t FROM products',
        'SELECT locate("sku", name) AS t FROM products',
        'SELECT position("sku" IN name) AS t FROM products',
        "SELECT replace(name, 'a', \"sku\") AS t FROM products",
        "SELECT replace(name, \"sku\", '') AS t FROM products",
    ],
)
def test_validator_requires_single_quoted_search_constants(sql: str):
    with pytest.raises(UnsafeSQLQueryError, match="单引号"):
        NLToSQLService.validate_sql(sql, max_rows=10)


def test_validator_accepts_single_quoted_search_constants():
    sql = (
        "SELECT trim(name, '-') AS a, instr(name, 'x') AS b, locate('x', name) AS c, "
        "position('x' IN name) AS d, replace(name, 'ab', 'a') AS e FROM products "
        "WHERE name LIKE '%Filter%'"
    )
    assert NLToSQLService.validate_sql(sql, max_rows=10).endswith("LIMIT 10")


def _fanout(levels: int, refs: int, leaf: str = "id") -> str:
    """复核里的 SQLite 攻击形状：每层把内层的列引用 refs 次再包一层派生表。

    SQLite 会把派生表"展开"进外层：外层每引用一次，就复制一份内层的表达式，
    层层相乘（refs³ 份），而且是在编译阶段复制，进度回调和超时都还没开始。
    """
    sql = f"SELECT {leaf} AS c FROM products"
    for level in range(levels):
        sql = f"SELECT {' + '.join(['c'] * refs)} AS c FROM ({sql}) AS t{level}"
    return sql


@pytest.mark.parametrize(
    "sql",
    [
        _fanout(3, 20),
        _fanout(3, 150),
        _fanout(3, 16, "length(format('%.*c', 99990, sku))"),
        _fanout(2, 250),
        # 每个 * 都把派生表的全部列复制一遍
        "SELECT " + ", ".join(["*"] * 40) + " FROM (" + _fanout(2, 40) + ") AS t",
        # 标量子查询也会随外层的引用一起复制
        "SELECT " + " + ".join(["c"] * 250) + " AS c FROM (SELECT (SELECT "
        + " + ".join(["c"] * 250) + " FROM (SELECT id AS c FROM products) AS a) AS c FROM products) AS b",
    ],
)
def test_validator_caps_derived_table_expansion(sql: str):
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


@pytest.mark.parametrize(
    "sql",
    [
        # 复核绕过：最内层只放常量和运算符。旧的估算只数列名和函数，这一层记成 1，
        # 100×100 刚好卡在上限上通过，SQLite 却要把 400 个节点的表达式复制一万份
        _fanout(2, 100, " + ".join(["1"] * 200)),
        _fanout(2, 100, "1 IN (" + ", ".join(str(n) for n in range(300)) + ")"),
        _fanout(2, 100, " AND ".join(["NULL"] * 120)),
        _fanout(2, 100, "CASE WHEN 1 = 1 THEN 'a' ELSE 'b' END"),
        _fanout(2, 100, " || ".join(["'ab'"] * 5)),
    ],
    ids=["sum-of-constants", "constant-in-list", "and-chain", "case", "concat"],
)
def test_validator_counts_constants_and_operators_in_expansion(sql: str):
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


_BIG_ITEM = " + ".join(["id"] * 400)


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT {_BIG_ITEM} AS x FROM products ORDER BY " + ", ".join(["x"] * 600),
        f"SELECT {_BIG_ITEM} FROM products ORDER BY " + ", ".join(["1"] * 600),
        f"SELECT id, {_BIG_ITEM} FROM products ORDER BY " + ", ".join(["2"] * 600),
        f"SELECT {_BIG_ITEM} AS x FROM products GROUP BY " + ", ".join(["x"] * 600),
        "SELECT (" + " + ".join(["price"] * 300) + ") AS x FROM products WHERE " + " OR ".join(["x = 1"] * 250),
        f"SELECT {_BIG_ITEM} AS x FROM products GROUP BY id HAVING " + " OR ".join(["x = 1"] * 250),
        f"SELECT {_BIG_ITEM} x FROM products ORDER BY " + ", ".join(["x"] * 600),
        f'SELECT {_BIG_ITEM} AS "x" FROM products ORDER BY ' + ", ".join(['"x"'] * 400),
        f"SELECT {_BIG_ITEM} AS x FROM products ORDER BY " + ", ".join(["X"] * 600),
        f"SELECT {_BIG_ITEM} AS x FROM products WHERE EXISTS (SELECT 1 FROM products AS q WHERE "
        + " OR ".join(["x = 1"] * 300) + ")",
        f"SELECT {_BIG_ITEM} FROM products ORDER BY " + ", ".join(["(1)"] * 500),
        f"SELECT {_BIG_ITEM} FROM products ORDER BY " + ", ".join(["+1"] * 500),
        f"SELECT {_BIG_ITEM} FROM products ORDER BY " + ", ".join(["1 COLLATE binary"] * 120),
    ],
    ids=[
        "order-by-alias", "order-by-number", "order-by-second-column", "group-by-alias", "where-alias",
        "having-alias", "alias-without-as", "quoted-alias", "alias-other-case", "alias-in-exists",
        "parenthesised-number", "plus-number", "number-with-collate",
    ],
)
def test_validator_counts_alias_and_column_number_references(sql: str):
    """SQLite 在 WHERE / GROUP BY / HAVING / ORDER BY 里遇到 SELECT 列的别名或列序号时，
    每处都复制一份那一项的表达式：400 个节点的表达式被 ORDER BY 引用 600 次，
    编译要 0.8 秒、180 多 MB；800 × 1200 时要 4 秒多、700 多 MB。没有派生表也会这样。"""
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


def test_alias_expansion_is_rejected_before_sqlite_compiles_it():
    started = time.monotonic()
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        # 不到 5000 个字符：放过去的话 SQLite 光编译就要 4 秒多、700 多 MB
        _run(_make_db(), f"SELECT {'+'.join(['id'] * 800)} AS x FROM products ORDER BY " + ",".join(["x"] * 1200))
    assert time.monotonic() - started < 1


def test_derived_table_expansion_is_rejected_before_sqlite_compiles_it():
    """k=150 时 SQLite 光编译就要几秒、近 1GB 内存：必须在执行前拦下。"""
    started = time.monotonic()
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        _run(_make_db(), _fanout(3, 150))
    assert time.monotonic() - started < 1


@pytest.mark.parametrize(
    "sql",
    [
        _nested_derived(3),
        # 三层：按经销商、按月汇总后再求平均
        "SELECT AVG(total) AS avg_total FROM (SELECT distributor_id, month, SUM(total_value) AS total "
        "FROM (SELECT distributor_id, strftime('%Y-%m', order_date) AS month, total_value "
        "FROM sales_orders WHERE status <> 'cancelled') AS x GROUP BY distributor_id, month) AS y",
        # 派生表 JOIN 回产品表，外层多处引用派生表的列
        "SELECT p.name, p.sku, t.total, t.orders, t.total / t.orders AS avg_value, "
        "CASE WHEN t.total > 10000 THEN '大客户' ELSE '普通' END AS level FROM (SELECT product_id, "
        "SUM(total_value) AS total, COUNT(*) AS orders FROM sales_orders WHERE status <> 'cancelled' "
        "GROUP BY product_id) AS t JOIN products p ON p.id = t.product_id ORDER BY t.total DESC",
        # MySQL 报表常见写法：派生表里 GROUP_CONCAT，外层 FORMAT 金额
        "SELECT t.region, t.names, FORMAT(t.total, 2) AS total_text FROM (SELECT d.region, "
        "GROUP_CONCAT(d.name) AS names, SUM(s.total_value) AS total FROM distributors d "
        "JOIN sales_orders s ON s.distributor_id = d.id GROUP BY d.region) AS t ORDER BY t.total DESC",
        # 复核时被误拦的三层报表：最内层的表名、JOIN ON、WHERE 只并入外层一次，不随引用相乘
        "SELECT z.region, z.orders, ROUND(z.revenue / NULLIF(z.orders, 0), 2) AS revenue_per_order, z.revenue, "
        "z.avg_order, z.max_order, z.min_order, z.customers, "
        "ROUND(z.revenue / NULLIF(z.customers, 0), 2) AS revenue_per_customer, "
        "CASE WHEN z.revenue >= 1000000 THEN '重点区域' WHEN z.revenue >= 100000 THEN '成长区域' ELSE '一般' END AS tier "
        "FROM (SELECT y.region, COUNT(*) AS orders, SUM(y.total_value) AS revenue, AVG(y.total_value) AS avg_order, "
        "MAX(y.total_value) AS max_order, MIN(y.total_value) AS min_order, "
        "COUNT(DISTINCT y.distributor_id) AS customers "
        "FROM (SELECT d.region, s.distributor_id, s.total_value, s.order_date FROM sales_orders s "
        "JOIN distributors d ON d.id = s.distributor_id WHERE s.status <> 'cancelled' "
        "AND s.order_date >= date('now', '-365 days')) AS y GROUP BY y.region) AS z "
        "WHERE z.region <> '' ORDER BY z.revenue DESC",
        # 库存健康度：最内层带相关子查询，外层多处引用算出来的列
        "SELECT h.name, h.sku, h.stock, h.sold_90d, h.days_of_cover, "
        "CASE WHEN h.sold_90d = 0 THEN '无销售' WHEN h.days_of_cover < 15 THEN '需补货' "
        "WHEN h.days_of_cover > 180 THEN '积压' ELSE '正常' END AS stock_health "
        "FROM (SELECT b.name, b.sku, b.stock, b.sold_90d, "
        "CASE WHEN b.sold_90d > 0 THEN ROUND(b.stock / (b.sold_90d / 90.0), 1) ELSE NULL END AS days_of_cover "
        "FROM (SELECT p.id, p.name, p.sku, COALESCE(SUM(i.quantity), 0) AS stock, "
        "COALESCE((SELECT SUM(s.quantity) FROM sales_orders AS s WHERE s.product_id = p.id "
        "AND s.status <> 'cancelled' AND s.order_date >= date('now', '-90 days')), 0) AS sold_90d "
        "FROM products AS p LEFT JOIN inventories AS i ON i.product_id = p.id WHERE p.is_active = 1 "
        "GROUP BY p.id, p.name, p.sku) AS b) AS h ORDER BY h.days_of_cover ASC",
        # 经销商信用占用：LEFT JOIN 的 ON 里带 IN 列表
        "SELECT q.name, q.region, q.credit_limit, q.open_value, q.utilization_pct, "
        "CASE WHEN q.utilization_pct IS NULL THEN '未设额度' WHEN q.utilization_pct > 100 THEN '超额' "
        "WHEN q.utilization_pct > 80 THEN '预警' ELSE '正常' END AS risk_level "
        "FROM (SELECT a.name, a.region, a.credit_limit, a.open_value, "
        "CASE WHEN a.credit_limit > 0 THEN ROUND(100.0 * a.open_value / a.credit_limit, 1) ELSE NULL END "
        "AS utilization_pct FROM (SELECT d.id, d.name, d.region, d.credit_limit, "
        "COALESCE(SUM(s.total_value), 0) AS open_value FROM distributors AS d LEFT JOIN sales_orders AS s "
        "ON s.distributor_id = d.id AND s.status IN ('pending', 'confirmed', 'shipped') WHERE d.is_active = 1 "
        "GROUP BY d.id, d.name, d.region, d.credit_limit) AS a) AS q ORDER BY q.utilization_pct DESC",
        # 仓库利用率：三张表 JOIN 进最内层
        "SELECT u.warehouse_name, u.capacity, u.total_units, u.sku_count, u.inventory_value, u.usage_pct, "
        "CASE WHEN u.usage_pct >= 90 THEN '接近满仓' WHEN u.usage_pct >= 60 THEN '较满' ELSE '充足' END AS usage_level "
        "FROM (SELECT v.warehouse_name, v.capacity, SUM(v.quantity) AS total_units, "
        "COUNT(DISTINCT v.product_id) AS sku_count, ROUND(SUM(v.quantity * v.cost), 2) AS inventory_value, "
        "ROUND(100.0 * SUM(v.quantity) / NULLIF(v.capacity, 0), 1) AS usage_pct "
        "FROM (SELECT w.id AS warehouse_id, w.name AS warehouse_name, w.capacity, i.product_id, i.quantity, p.cost "
        "FROM inventories AS i JOIN warehouses AS w ON w.id = i.warehouse_id JOIN products AS p "
        "ON p.id = i.product_id WHERE w.is_active = 1) AS v "
        "GROUP BY v.warehouse_id, v.warehouse_name, v.capacity) AS u ORDER BY u.usage_pct DESC",
        # 最内层过滤条件很长（三个 IN 列表、日期范围）：SQLite 只并入一次（实测 328 条指令），
        # 当成随外层引用相乘的话估算会超过上限
        "SELECT r.region, r.orders, r.revenue, r.customers, r.max_order, r.min_order, "
        "ROUND(r.revenue / NULLIF(r.orders, 0), 2) AS avg_order, "
        "ROUND(100.0 * r.max_order / NULLIF(r.revenue, 0), 1) AS max_share_pct, "
        "ROUND(r.revenue / NULLIF(r.customers, 0), 2) AS revenue_per_customer, "
        "CASE WHEN r.revenue >= 1000000 THEN '重点区域' WHEN r.revenue >= 100000 THEN '成长区域' ELSE '一般' END AS tier "
        "FROM (SELECT f.region, COUNT(*) AS orders, SUM(f.total_value) AS revenue, MAX(f.total_value) AS max_order, "
        "MIN(f.total_value) AS min_order, COUNT(DISTINCT f.distributor_id) AS customers "
        "FROM (SELECT d.region, s.distributor_id, s.total_value FROM sales_orders AS s "
        "JOIN distributors AS d ON d.id = s.distributor_id JOIN products AS p ON p.id = s.product_id "
        "WHERE s.status IN ('pending', 'confirmed', 'shipped', 'delivered') "
        "AND s.order_date >= date('now', '-365 days') AND s.order_date < date('now') "
        "AND d.region IN ('华东', '华南', '华北', '华中', '西南', '西北', '东北') "
        "AND p.category_id IN (" + ", ".join(str(n) for n in range(1, 41)) + ") "
        "AND d.is_active = 1 AND p.is_active = 1 AND s.total_value > 0) AS f GROUP BY f.region) AS r "
        "ORDER BY r.revenue DESC",
        # 按别名、列序号分组排序是常见写法，每处只复制一个小表达式
        "SELECT strftime('%Y-%m', order_date) AS month, COUNT(*) AS orders, SUM(total_value) AS revenue "
        "FROM sales_orders WHERE status <> 'cancelled' GROUP BY 1 HAVING revenue > 0 ORDER BY revenue DESC, month",
    ],
    ids=["nested-3", "monthly-average", "join-back", "group-concat", "region-report", "inventory-health",
         "credit-risk", "warehouse-usage", "filtered-region-report", "alias-and-number"],
)
def test_validator_still_accepts_realistic_derived_tables(sql: str):
    assert NLToSQLService.validate_sql(sql, max_rows=10).endswith("LIMIT 10")


def test_execute_sql_keeps_same_named_columns_apart():
    """JOIN 两张都有 name 的表时，结果里两列都要在，不能后一个覆盖前一个。"""
    result = _run(
        _make_db(),
        "SELECT p.name, i.quantity, p.sku AS name, name FROM inventories i "
        "JOIN products p ON p.id = i.product_id",
    )
    assert result["columns"] == ["name", "quantity", "name_2", "name_3"]
    assert result["rows"] == [
        {"name": "Filter 001", "quantity": 5, "name_2": "SKU-001", "name_3": "Filter 001"}
    ]


def test_generate_sql_gives_up_well_before_the_proxy_timeout(monkeypatch):
    """聊天里 NL-to-SQL 之后还要再调一次 Dify：生成 SQL 这一步不能用满 nginx 的 60 秒。"""
    captured = {}
    real_client = httpx.AsyncClient

    def capture(**kwargs):
        captured.update(kwargs)
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"answer": "SELECT 1"}))
        return real_client(transport=transport, **kwargs)

    monkeypatch.setattr(dify_module.httpx, "AsyncClient", capture)
    service = dify_module.DifyService()
    service.api_key = "app-test"
    monkeypatch.setattr(dify_module.settings, "DIFY_NL2SQL_API_KEY", None)

    asyncio.run(service.generate_sql(question="q", schema="s", dialect="sqlite", user_id="1"))
    assert captured["timeout"] <= 20


# --- 第 4 轮：编译开销模型 ---


def _chain(term: str, count: int) -> str:
    """term+term+…；超过 400 项时分组加括号（SQLite 默认表达式最多 1000 层）。"""
    if count <= 400:
        return "+".join([term] * count)
    return "+".join("(" + "+".join([term] * min(400, count - done)) + ")" for done in range(0, count, 400))


_CONSTANT = _chain("1", 300)  # 599 个节点的常量表达式
_X100 = _chain("x", 100)
_BIG = _chain("id", 400)  # 799 个节点
_PRODUCT_COLUMNS = [
    "id", "name", "sku", "part_number", "engine_model", "manufacturer", "unit", "min_stock_level",
    "price", "cost", "category_id", "is_active", "created_at", "updated_at",
]


def _constant_chain(levels: int, refs: int = 2) -> str:
    """c0 = 1 + 1 AND c1 = c0 + c0 AND c2 = c1 + c1 …：SQLite 逐级把常量代入，每级复制 refs 份。"""
    columns = [f"p{t}.{c}" for t in range(3) for c in _PRODUCT_COLUMNS]
    terms = [f"{columns[0]} = 1 + 1"] + [
        f"{columns[j]} = " + " + ".join([columns[j - 1]] * refs) for j in range(1, levels + 1)
    ]
    return (
        "SELECT p0.id FROM products p0 JOIN products p1 ON 1 = 1 JOIN products p2 ON 1 = 1 WHERE "
        + " AND ".join(terms)
    )


def _union_all(arms: int) -> str:
    return " UNION ALL ".join(["SELECT id AS c FROM products"] + ["SELECT id FROM products"] * (arms - 1))


def _siblings(arms, refs: int) -> str:
    """FROM 里并列几个 UNION ALL 子查询，外层引用它们的列 refs 次。"""
    names = "abcdefgh"
    sources = [
        f"FROM ({_union_all(n)}) {names[i]}" if i == 0 else f"JOIN ({_union_all(n)}) {names[i]} ON 1 = 1"
        for i, n in enumerate(arms)
    ]
    columns = [f"{names[i % len(arms)]}.c" for i in range(refs)]
    groups = ["(" + "+".join(columns[i:i + 400]) + ")" for i in range(0, refs, 400)]
    return f"SELECT {'+'.join(groups)} AS s " + " ".join(sources)


def _unary(depth: int, leaf: str) -> str:
    """depth 层 ~，每 8 个加一层括号（连续一元运算符有上限）。"""
    for done in range(0, depth, 8):
        leaf = "~" * min(8, depth - done) + "(" + leaf + ")"
    return leaf


def _having_flattened(levels: int) -> str:
    """每层派生表把列包 95 层 ~，展开后表达式越叠越深；外层 HAVING 32 项 × GROUP BY 32 项。"""
    inner = f"SELECT {_unary(95, 'id')} AS a, {_unary(95, 'price')} AS b FROM products"
    for level in range(levels - 1):
        inner = (
            f"SELECT {_unary(95, f't{level}.a')} AS a, {_unary(95, f't{level}.b')} AS b FROM ({inner}) t{level}"
        )
    return (
        f"SELECT {_unary(95, 'z.a')} AS x, {_unary(95, 'z.b')} AS y FROM ({inner}) z GROUP BY "
        + ", ".join(["2"] * 32) + " HAVING " + " AND ".join(["x = 1"] * 32)
    )


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT {_chain('id', 100)} AS x FROM products WHERE id = {_CONSTANT} AND {_X100} = 0",
        f"SELECT {_chain('id', 100)} AS x FROM products WHERE {_CONSTANT} = id AND {_X100} = 0",
        f"SELECT {_chain('id', 100)} AS x FROM products WHERE id == {_CONSTANT} AND {_X100} = 0",
        f"SELECT {_chain('id', 100)} AS x FROM products WHERE (id) = {_CONSTANT} AND {_X100} = 0",
        # 括号不是一层：(id = 常量) AND …、((…) AND (…)) 照样逐项代入（1200 个节点的常量、别名引用 150 次：
        # 和不加括号一样，1.3 秒、1.4 GB）
        f"SELECT {_chain('id', 100)} AS x FROM products WHERE (id = {_CONSTANT}) AND {_X100} = 0",
        f"SELECT {_chain('id', 100)} AS x FROM products WHERE ((id = {_CONSTANT}) AND ({_X100} = 0))",
        f"SELECT {_chain('p.id', 100)} AS x FROM products p JOIN inventories i ON p.id = {_CONSTANT} "
        f"WHERE {_X100} = 0 AND i.id > 0",
        f"SELECT {_CONSTANT} AS k, {_chain('id', 100)} AS x FROM products WHERE id = k AND {_X100} = 0",
        f"SELECT 1 AS one FROM (SELECT {_chain('id', 100)} AS c FROM products WHERE id = {_CONSTANT}) AS t "
        f"WHERE {_chain('c', 100)} = 0",
        f"SELECT {_chain('id', 100)} AS x FROM products JOIN (SELECT {_CONSTANT} AS id FROM warehouses) AS t "
        f"USING (id) WHERE {_X100} > 0",
        f"SELECT {_chain('products.id', 100)} AS x FROM products NATURAL JOIN (SELECT {_CONSTANT} AS id "
        f"FROM warehouses) AS t WHERE {_X100} > 0",
        _constant_chain(18),
        _constant_chain(12, refs=3),
        # 以下两种 SQLite 3.49 实际不做常量代入，按"列 = 表达式"同样保守计入
        f"SELECT {_chain('id', 100)} AS x FROM products WHERE id IS {_CONSTANT} AND {_X100} = 0",
        f"SELECT {_chain('id', 100)} AS x FROM products GROUP BY id HAVING id = {_CONSTANT} AND {_X100} = 0",
    ],
    ids=[
        "where", "reversed", "double-equals", "parenthesised-column", "parenthesised-term", "parenthesised-where",
        "inner-join-on", "alias-value", "derived-where", "using", "natural-join", "chain", "chain-of-three", "is",
        "having",
    ],
)
def test_validator_counts_constant_propagation(sql: str):
    """WHERE（含内连接的 ON、展开进来的派生表 WHERE）里有"列 = 常量表达式"时，SQLite 编译时把
    常量复制到这一列在 WHERE 里的每一处引用：599 个节点的常量 × 1 万处引用（别名展开后），
    编译 0.55 秒、460 多 MB；c1 = c0 + c0 这样逐级代入时规模指数增长（18 级 0.3 秒、300 MB）。"""
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


def test_validator_handles_deeply_parenthesised_conditions():
    """条件外面套很多层括号（SQLite 里括号不算一层）：估算常量代入时逐层往里看，不能递归太深而出错。"""
    sql = "SELECT id FROM products WHERE " + "(" * 1500 + "id = 1 AND price > 0" + ")" * 1500
    assert NLToSQLService.validate_sql(sql, max_rows=10).endswith("LIMIT 10")


@pytest.mark.parametrize(
    "sql",
    [
        # 不是等号、或者列前面有一元正号：SQLite 不做常量代入（实测 0.005 秒、3 MB）
        f"SELECT {_chain('id', 100)} AS x FROM products WHERE id > {_CONSTANT} AND {_X100} = 0",
        f"SELECT {_chain('id', 100)} AS x FROM products WHERE +id = {_CONSTANT} AND {_X100} = 0",
        # 顶层是 OR（AND 比 OR 先结合）：根不是 AND，SQLite 不做常量代入（实测 0.005 秒、6 MB）
        f"SELECT {_chain('id', 100)} AS x FROM products WHERE id = {_CONSTANT} AND {_X100} = 0 OR id = 2",
        # OR 连起来的等值条件（MySQL 风格的双引号字符串也一样）
        "SELECT id, name FROM products WHERE " + " OR ".join(f"sku = 'A{k}'" for k in range(20)),
        "SELECT id FROM sales_orders WHERE " + " OR ".join(f'status = "s{k}"' for k in range(5)),
        "SELECT p.sku, i.quantity FROM products p JOIN inventories i ON i.product_id = p.id WHERE p.is_active = 1 "
        "AND (" + " OR ".join(f"p.sku = 'A{k}'" for k in range(20)) + ")",
        # 常见的等值过滤、JOIN 条件和 USING
        "SELECT so.order_code, d.name, p.sku FROM sales_orders so JOIN distributors d ON d.id = so.distributor_id "
        "JOIN products p ON p.id = so.product_id WHERE so.status = 'completed' AND d.region = '华东' "
        "AND p.category_id = 3 AND so.warehouse_id = 1 AND p.is_active = 1 ORDER BY so.order_date DESC",
        "SELECT p.sku, t.total FROM products p JOIN (SELECT product_id AS id, SUM(quantity) AS total "
        "FROM inventories GROUP BY product_id) AS t USING (id) WHERE p.is_active = 1 ORDER BY t.total DESC",
    ],
    ids=[
        "greater-than", "unary-plus", "top-level-or", "or-of-equalities", "or-of-double-quoted",
        "parenthesised-or-group", "equality-filters", "using",
    ],
)
def test_validator_still_accepts_equality_filters(sql: str):
    assert NLToSQLService.validate_sql(sql, max_rows=10).endswith("LIMIT 10")


_WINDOW_X = "WINDOW w AS (PARTITION BY " + ", ".join(["x"] * 100) + ")"


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT {_chain('id', 100)} AS x FROM products {_WINDOW_X} ORDER BY "
        + " + ".join(["max(id) OVER w"] * 100),
        f"SELECT {_chain('id', 100)} AS x FROM products {_WINDOW_X} ORDER BY "
        + " + ".join(["max(id) OVER (w ORDER BY id)"] * 80),
        f"SELECT {_chain('id', 100)} AS x FROM products WHERE EXISTS (SELECT "
        + ", ".join(["max(q.id) OVER w"] * 150)
        + " FROM products AS q WINDOW w AS (PARTITION BY " + ", ".join(["x"] * 150) + "))",
    ],
    ids=["over-name", "inherited-window", "correlated-subquery"],
)
def test_validator_copies_named_window_per_reference(sql: str):
    """SQLite 把命名窗口的定义复制到每个 OVER w：窗口按别名 x（199 个节点）分区 100 次、被引用
    100 次，编译 0.2 秒、160 MB；窗口在相关子查询里、分区用外层别名时 0.46 秒、360 MB。"""
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


@pytest.mark.parametrize(
    ("sql", "message"),
    [
        ("SELECT id FROM products GROUP BY " + ", ".join(["id"] * 33), "GROUP BY 最多 32 项"),
        ("SELECT id FROM products ORDER BY " + ", ".join(["id"] * 33), "ORDER BY 最多 32 项"),
        (
            "SELECT id, ROW_NUMBER() OVER (ORDER BY " + ", ".join(["id"] * 33) + ") AS n FROM products",
            "ORDER BY 最多 32 项",
        ),
        ("SELECT id FROM products GROUP BY id HAVING " + " AND ".join(["id > 0"] * 33), "HAVING 最多 32 个"),
        ("SELECT " + "~" * 9 + "id FROM products", "一元运算符"),
        ("SELECT " + "- " * 9 + "id FROM products", "一元运算符"),
        ("SELECT id FROM products WHERE " + "NOT " * 9 + "id", "一元运算符"),
        ("SELECT id FROM products WHERE id = ~-+~-+~-+1", "一元运算符"),
    ],
    ids=[
        "group-by-33", "order-by-33", "window-order-by-33", "having-33", "tilde-9", "minus-9", "not-9", "mixed-9",
    ],
)
def test_validator_caps_terms_and_unary_runs(sql: str, message: str):
    """SQLite 编译 HAVING 时每个节点都要和每个 GROUP BY 项比较，排序项、分组项还会逐个复制
    SELECT 项；连续的一元运算符几个字符就能堆出很深的表达式树。这些都按项数直接设上限。"""
    with pytest.raises(UnsafeSQLQueryError, match=message):
        NLToSQLService.validate_sql(sql, max_rows=10)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM products GROUP BY " + ", ".join(["id"] * 32),
        "SELECT id FROM products ORDER BY " + ", ".join(["id"] * 32),
        "SELECT id FROM products GROUP BY id HAVING " + " AND ".join(["id BETWEEN 1 AND 5"] * 32),
        "SELECT " + "~" * 8 + "id FROM products",
        "SELECT id - " + "- " * 8 + "1 AS n FROM products",
        "SELECT id FROM products WHERE NOT price > 1 AND id NOT IN (1, 2) AND name IS NOT NULL",
    ],
    ids=["group-by-32", "order-by-32", "having-32-with-between", "tilde-8", "binary-minus-then-8", "not-forms"],
)
def test_validator_accepts_terms_and_unary_runs_at_the_caps(sql: str):
    assert NLToSQLService.validate_sql(sql, max_rows=10).endswith("LIMIT 10")


@pytest.mark.parametrize("levels", [1, 3])
def test_validator_counts_having_against_group_by(levels: int):
    """派生表展开后表达式树一层层叠深（SQLite 只在解析时按层检查深度）：HAVING 32 项 ×
    GROUP BY 32 项、展开 3 层时，光是 HAVING 和 GROUP BY 逐节点比较就要 0.6 秒。"""
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(_having_flattened(levels), max_rows=10)


def test_sqlite_expression_depth_is_capped_and_restored():
    """执行期间 SQLite 表达式树最多 100 层（默认 1000）：超过时返回固定的拒绝信息，查完恢复原值。"""
    db = _make_db()
    original = _raw_sqlite(db).getlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH)
    with pytest.raises(UnsafeSQLQueryError, match="嵌套太深"):
        _run(db, "SELECT " + _chain("id", 120) + " AS s FROM products")
    assert _raw_sqlite(db).getlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH) == original
    assert _run(db, "SELECT " + _chain("id", 90) + " AS s FROM products ORDER BY id")["rows"][0]["s"] == 90


@pytest.mark.parametrize(
    "form",
    [
        "(1 COLLATE rtrim)", "((1) COLLATE rtrim)", "(1 COLLATE rtrim) ASC", "(+1 COLLATE rtrim)",
        "+(1)", "1 COLLATE rtrim COLLATE binary", "(1) NULLS LAST",
    ],
)
def test_validator_finds_column_numbers_behind_collate_and_parentheses(form: str):
    """ORDER BY (1 COLLATE rtrim) 在 SQLite 里仍是列序号，每项复制一份第 1 列（800 个节点 × 200 项：
    0.12 秒、22 MB）。括号、正号、COLLATE、ASC/DESC、NULLS FIRST/LAST 要反复剥，直到剥不动为止。"""
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(f"SELECT {_BIG} FROM products ORDER BY " + ", ".join([form] * 70), max_rows=10)


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT {_BIG} true FROM products ORDER BY " + ", ".join(["true"] * 70),
        f"SELECT {_BIG} false FROM products ORDER BY " + ", ".join(["false"] * 70),
        f"SELECT {_BIG} end FROM products ORDER BY " + ", ".join(["end"] * 70),
        f"SELECT {_BIG} current_date FROM products ORDER BY " + ", ".join(['"current_date"'] * 70),
        f"SELECT CASE WHEN id > 0 THEN {_chain('id', 300)} ELSE 0 END end FROM products ORDER BY "
        + ", ".join(["end"] * 90),
    ],
    ids=["true", "false", "end", "quoted-current-date", "case-then-end-alias"],
)
def test_validator_counts_implicit_aliases_named_like_keywords(sql: str):
    """SELECT 项后面直接跟 true / false / end / current_date 也是别名（END 只有在结束本项里的
    CASE 时才不是），ORDER BY 引用它时每处复制一份那一项（800 个节点 × 200 处：0.13 秒、22 MB）。"""
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


@pytest.mark.parametrize(
    "item",
    [f"({_BIG}) x", f"abs({_BIG}) x", f"max({_BIG}) OVER (PARTITION BY id) x"],
    ids=["parentheses", "function", "over"],
)
def test_validator_finds_implicit_alias_after_closing_parenthesis(item: str):
    """(…) x、f(…) x、OVER (…) x 也是省略了 AS 的别名：800 个节点的项被引用 600 次，2500 个字符，
    编译 0.05 秒、60 MB（48 万条指令）；以前只看最外层的上一个词（"("），估算只有 2000。"""
    refs = "+".join(["x"] * 600)
    clause = f"ORDER BY {refs}" if "OVER" in item else f"WHERE {refs} > 0"
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(f"SELECT {item} FROM products {clause}", max_rows=10)


def test_validator_multiplies_sibling_union_all_subqueries():
    """FROM 里并列几个 UNION ALL 子查询时，SQLite 展开后外层按各自段数的乘积复制
    （8 × 8 × 8 段、外层 600 处引用：0.4 秒、75 MB），复制上限约 500 份。"""
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(_siblings((8, 8, 8), 600), max_rows=10)


def test_validator_counts_compound_order_by_in_every_arm():
    """UNION ALL 末尾的 ORDER BY 1 在每一段里各复制一份那一段的第 1 列。"""
    sql = (
        " UNION ALL ".join([f"SELECT {_chain('id', 330)} AS x FROM products"] * 3)
        + " ORDER BY " + ", ".join(["1"] * 32)
    )
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


_WIDE_DERIVED = (
    "(SELECT id AS a, sku AS b, CASE WHEN price > 100 THEN " + _chain("id", 300) + " ELSE 0 END AS c "
    "FROM products) AS t"
)


def test_validator_weighs_each_derived_column_separately():
    """外层只引用派生表里的小列时，不按最大的那一列算；引用大列、*、t.*、找不到的列名时照样按大列算，
    相关子查询里引用外层派生表的列也一样。"""
    accepted = "SELECT " + ", ".join(["t.a + t.b + a + b"] * 100) + f" FROM {_WIDE_DERIVED}"
    assert NLToSQLService.validate_sql(accepted, max_rows=10).endswith("LIMIT 10")
    for rejected in (
        "SELECT " + ", ".join(["t.c"] * 50) + f" FROM {_WIDE_DERIVED}",
        "SELECT " + ", ".join(["c"] * 50) + f" FROM {_WIDE_DERIVED}",
        "SELECT " + ", ".join(["*"] * 50) + f" FROM {_WIDE_DERIVED}",
        "SELECT " + ", ".join(["t.*"] * 50) + f" FROM {_WIDE_DERIVED}",
        "SELECT " + ", ".join(['t."c:1"'] * 50) + f" FROM {_WIDE_DERIVED}",
        "SELECT (SELECT COUNT(*) FROM inventories i WHERE i.quantity > " + _chain("t.c", 50) + ") AS n "
        f"FROM {_WIDE_DERIVED}",
    ):
        with pytest.raises(UnsafeSQLQueryError, match="展开"):
            NLToSQLService.validate_sql(rejected, max_rows=10)


def test_validator_names_collated_derived_column_after_the_column():
    """派生表里的 t.c COLLATE nocase 输出列仍叫 c（nocase 是排序规则，不是别名），外层引用 c 时照样按大列算。"""
    sql = "SELECT " + ", ".join(["c"] * 50) + f" FROM (SELECT t.c COLLATE nocase FROM {_WIDE_DERIVED}) AS u"
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


def test_validator_sees_derived_table_joined_after_an_on_clause():
    """JOIN (SELECT …) 前面是别的表的 ON 条件时，ON 条件到 JOIN 为止，派生表照样算来源，引用它的大列按大列算。"""
    sql = (
        "SELECT " + ", ".join(["t.c"] * 50)
        + f" FROM products p JOIN inventories i ON i.quantity < p.min_stock_level JOIN {_WIDE_DERIVED} ON t.a >= p.id"
    )
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


# 库存健康报表：三层派生表 + 相关子查询。以前派生表每一列都按最大的一列算，估算 6.7 万被误拦
_INVENTORY_HEALTH_REPORT = (
    "SELECT r.sku, r.name, r.on_hand, r.sold_90d, r.days_of_cover, r.margin_pct, CASE WHEN r.on_hand = 0 "
    "THEN '缺货' WHEN r.on_hand < r.min_stock_level THEN '低于安全库存' WHEN r.days_of_cover IS NULL THEN '无销售' "
    "WHEN r.days_of_cover > 180 THEN '积压' WHEN r.days_of_cover < 15 THEN '需补货' ELSE '正常' END AS health "
    "FROM (SELECT b.sku, b.name, b.min_stock_level, b.on_hand, b.sold_90d, "
    "ROUND(b.on_hand * 90.0 / NULLIF(b.sold_90d, 0), 0) AS days_of_cover, "
    "ROUND((b.revenue_90d - b.sold_90d * b.cost) * 100.0 / NULLIF(b.revenue_90d, 0), 1) AS margin_pct "
    "FROM (SELECT p.sku, p.name, p.min_stock_level, p.cost, COALESCE((SELECT SUM(i.quantity - i.reserved_quantity) "
    "FROM inventories i WHERE i.product_id = p.id), 0) AS on_hand, COALESCE((SELECT SUM(s.quantity) "
    "FROM sales_orders s WHERE s.product_id = p.id AND s.status <> 'cancelled' "
    "AND s.order_date >= date('now', '-90 days')), 0) AS sold_90d, COALESCE((SELECT SUM(s.total_value) "
    "FROM sales_orders s WHERE s.product_id = p.id AND s.status <> 'cancelled' "
    "AND s.order_date >= date('now', '-90 days')), 0) AS revenue_90d FROM products p WHERE p.is_active = 1) b) r "
    "ORDER BY CASE WHEN r.on_hand = 0 THEN 0 ELSE 1 END, r.days_of_cover"
)


@pytest.mark.parametrize(
    "sql",
    [
        _INVENTORY_HEALTH_REPORT,
        # 命名窗口
        "SELECT category_id, name, price, RANK() OVER w AS rank, FIRST_VALUE(name) OVER w AS top_item "
        "FROM products WHERE is_active = 1 WINDOW w AS (PARTITION BY category_id ORDER BY price DESC) "
        "ORDER BY category_id, rank",
        # UNION ALL 各段带 HAVING，末尾 ORDER BY 别名
        "SELECT '畅销' AS type, product_name, SUM(quantity) AS qty FROM sales_orders GROUP BY product_name "
        "HAVING SUM(quantity) >= 300 UNION ALL SELECT '滞销' AS type, product_name, SUM(quantity) AS qty "
        "FROM sales_orders GROUP BY product_name HAVING SUM(quantity) < 300 ORDER BY qty DESC",
        # UNION ALL 派生表再分组
        "SELECT t.kind, COUNT(*) AS n, SUM(t.qty) AS qty FROM (SELECT 'in' AS kind, quantity AS qty "
        "FROM inventory_transactions WHERE transaction_type = 'in' UNION ALL SELECT 'out', quantity "
        "FROM sales_orders WHERE status = 'completed') AS t GROUP BY t.kind ORDER BY n DESC",
        # HAVING 和多列 GROUP BY
        "SELECT d.region, c.name AS category, w.name AS warehouse, SUM(so.total_value) AS revenue "
        "FROM sales_orders so JOIN distributors d ON d.id = so.distributor_id JOIN products p ON p.id = so.product_id "
        "JOIN product_categories c ON c.id = p.category_id JOIN warehouses w ON w.id = so.warehouse_id "
        "WHERE so.status = 'completed' GROUP BY d.region, c.name, w.name HAVING SUM(so.total_value) > 1000 "
        "ORDER BY revenue DESC",
        # 窗口函数和派生表
        "SELECT month, revenue, LAG(revenue) OVER (ORDER BY month) AS prev_revenue, ROUND(100.0 * (revenue - "
        "LAG(revenue) OVER (ORDER BY month)) / LAG(revenue) OVER (ORDER BY month), 1) AS mom_pct FROM (SELECT "
        "strftime('%Y-%m', order_date) AS month, SUM(total_value) AS revenue FROM sales_orders WHERE status = "
        "'completed' GROUP BY month) m ORDER BY month",
        # CASE ... END 没起别名、IS NULL 结尾的项：都不是别名
        "SELECT CASE WHEN quantity > 0 THEN '有货' ELSE '缺货' END, quantity IS NULL FROM inventories ORDER BY 1, 2",
        # 省略 AS 的别名跟在函数调用后面
        "SELECT category_id, COUNT(*) n, SUM(price) total FROM products GROUP BY category_id ORDER BY n DESC, total",
    ],
    ids=["inventory-health-report", "named-window", "union-all-having", "union-all-derived", "five-table-having",
         "lag-over-derived", "case-end-and-is-null", "alias-after-function-call"],
)
def test_validator_accepts_realistic_reports_after_cost_model_changes(sql: str):
    assert NLToSQLService.validate_sql(sql, max_rows=10).endswith("LIMIT 10")


_HEAP_CHILD = r"""
import asyncio, json, os, sqlite3, sys, time
sys.path.insert(0, sys.argv[1])
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("SECRET_KEY", "test-secret-key")
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from app.services import nl_to_sql_service as nl

try:
    import resource
except ImportError:  # Windows
    resource = None


def peak_mb():
    if resource is None:
        return 0.0
    scale = 1 if sys.platform == "darwin" else 1024  # ru_maxrss：macOS 是字节，Linux 是 KB
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * scale / 2 ** 20


class Dify:
    def __init__(self, answer):
        self.answer = answer

    async def generate_sql(self, **_):
        return self.answer


def run(db, sql):
    service = nl.NLToSQLService()
    return asyncio.run(service.query(question="q", db=db, dify_service=Dify(sql), user_id="1"))


engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
with engine.begin() as connection:
    connection.execute(text("CREATE TABLE products (id INTEGER PRIMARY KEY, name TEXT, sku TEXT)"))
    connection.execute(text("INSERT INTO products VALUES (1, 'a', 'b')"))
db = sessionmaker(bind=engine)()
out = {}
if sys.argv[2] == "lower":
    sqlite3.connect(":memory:").execute("PRAGMA hard_heap_limit = %d" % (128 * 2 ** 20))
    out["rows"] = run(db, "SELECT name FROM products")["rows"]
else:
    nl._check_expansion = lambda tokens, close_of: None  # 估算关掉：只剩堆内存上限兜底
    # 每 25 项一组加括号：执行时表达式树最多 100 层，不分组会先撞上层数上限
    chain = lambda term, n: "+".join("(" + "+".join([term] * min(25, n - d)) + ")" for d in range(0, n, 25))
    bomb = (
        f"SELECT {chain('id', 100)} AS x FROM products WHERE id = {chain('1', 600)} AND {chain('x', 150)} = 0"
    )
    before, started = peak_mb(), time.monotonic()
    try:
        run(db, bomb)
        out["error"] = None
    except Exception as exc:
        out["error"], out["message"] = type(exc).__name__, str(exc)
    out["seconds"] = time.monotonic() - started
    out["rss_growth_mb"] = peak_mb() - before
    out["rows"] = run(db, "SELECT name FROM products")["rows"]
out["heap_limit"] = sqlite3.connect(":memory:").execute("PRAGMA hard_heap_limit").fetchone()[0]
out["capped_once"] = nl._sqlite_heap_capped
print(json.dumps(out, ensure_ascii=False))
"""


def _heap_child(mode: str) -> dict:
    """堆内存上限是整个进程的设置，只能调低：放在子进程里测，不影响本进程。"""
    import json
    import subprocess

    completed = subprocess.run(
        [sys.executable, "-c", _HEAP_CHILD, str(BACKEND_PATH), mode],
        capture_output=True, text=True, timeout=120,
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
    return json.loads(completed.stdout.strip().splitlines()[-1])


def test_sqlite_heap_limit_stops_a_compile_bomb_the_estimate_missed():
    """估算漏掉的编译期膨胀（这里把估算关掉，放过一条不加上限要用 1.4 GB 的语句）：SQLite 堆内存
    到 512 MB 就报内存不足，转成固定的拒绝信息，不把原始报错给用户；连接还能继续用。"""
    out = _heap_child("bomb")
    assert out["error"] == "UnsafeSQLQueryError"
    assert "内存" in out["message"]
    assert out["seconds"] < 5
    assert out["rss_growth_mb"] < 700
    assert out["heap_limit"] == 512 * 2 ** 20
    assert out["capped_once"] is True
    assert out["rows"] == [{"name": "a"}]


def test_sqlite_heap_limit_never_raises_an_existing_lower_limit():
    out = _heap_child("lower")
    assert out["rows"] == [{"name": "a"}]
    assert out["heap_limit"] == 128 * 2 ** 20
    assert out["capped_once"] is True


# --- 第 5 轮：复审发现 ---


def _group_chain(term: str, count: int) -> str:
    """term+term+…，每 25 项一组加括号（执行时表达式树最多 100 层，真的执行也不会先撞上层数上限）。"""
    return "+".join("(" + "+".join([term] * min(25, count - done)) + ")" for done in range(0, count, 25))


def _estimate(sql: str) -> int:
    tokens = nl_module._tokenize(" ".join(sql.split()))
    return nl_module._expansion_size(tokens, nl_module._match_parens(tokens))


def _hidden_subquery(refs: int = 40, leaf: int = 50) -> str:
    """两层派生表、每层引用 refs 次的标量子查询：估算约 64 万，SQLite 编译约 16 万条指令。"""
    return (
        f"(SELECT {_group_chain('t1.c', refs)} FROM (SELECT {_group_chain('t0.c', refs)} AS c FROM "
        f"(SELECT {_group_chain('id', leaf)} AS c FROM products) AS t0) AS t1)"
    )


def _fanout(levels: int, refs: int, alias: str = "AS t{}", column: str = "t{}.c", first: int = 0) -> str:
    """派生表套 levels 层，每层引用里面那一层的列 refs 次（3 层、40 次：估算 76 万，SQLite 6.4 万份）。"""
    sql = "SELECT id AS c FROM products"
    for level in range(levels):
        sql = (
            f"SELECT {_group_chain(column.format(level + first), refs)} AS c FROM ({sql}) "
            f"{alias.format(level + first)}"
        )
    return sql


_JOIN_KEYWORD_NAMES = ["left", "right", "full", "inner", "cross", "outer", "natural"]


@pytest.mark.parametrize("keyword", _JOIN_KEYWORD_NAMES)
@pytest.mark.parametrize(
    "template",
    [
        "SELECT p.id FROM products p JOIN products AS {kw} ON {kw}.id = p.id AND {hidden} > 0",
        # 省略 AS 时 SQLite 报语法错误，校验照样不能把后面的条件漏掉
        "SELECT p.id FROM products p JOIN products {kw} ON {kw}.id = p.id AND {hidden} > 0",
        "SELECT p.id FROM products p JOIN products AS {kw} ON p.id = {kw}.id AND {hidden} > 0",
        "SELECT p.id FROM products p JOIN (SELECT id AS {kw} FROM products) AS q ON q.{kw} = p.id AND {hidden} > 0",
        "SELECT p.id FROM products p JOIN (SELECT id AS {kw} FROM products) AS q ON {kw} = p.id AND {hidden} > 0",
        "SELECT p.id FROM products p JOIN (SELECT id AS {kw} FROM products) AS q ON p.id = {kw} AND {hidden} > 0",
    ],
    ids=["as-alias", "implicit-alias", "qualifier-later", "column-name", "bare-column-first", "bare-column-last"],
)
def test_validator_counts_on_condition_after_join_keyword_names(keyword: str, template: str):
    """left / right / full / inner / cross / outer / natural 在 SQLite 里能当表别名、表名前缀和列名
    （JOIN products AS left ON left.id = …）。ON 条件只在真正的连接运算符处结束，后面的子查询照样计入
    （以前在 left.id 的 left 处就结束了：估算 1，实际 0.42 秒、400 万条指令、486 MB）。"""
    sql = template.format(kw=keyword, hidden=_hidden_subquery())
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


@pytest.mark.parametrize("keyword", _JOIN_KEYWORD_NAMES)
def test_validator_counts_alias_references_after_join_keyword_names(keyword: str):
    """ON 条件里表别名 left 后面引用 400 次 199 个节点的列别名：估算 8 万，以前只有几百。"""
    sql = (
        f"SELECT {_group_chain('p.id', 100)} AS x FROM products p JOIN products AS {keyword} "
        f"ON {keyword}.id = p.id AND {_group_chain('x', 400)} > 0"
    )
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


def test_validator_ends_on_condition_before_natural_left_outer_join():
    """ON 条件后面跟着 NATURAL LEFT OUTER JOIN (SELECT …) 时，三个连接关键字都属于运算符，后面的派生表照样是来源。"""
    sql = (
        "SELECT " + ", ".join(["d.c"] * 50) + " FROM products p JOIN inventories i ON i.product_id = p.id "
        f"NATURAL LEFT OUTER JOIN (SELECT {_group_chain('id', 300)} AS c FROM products) AS d"
    )
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


def test_validator_accepts_join_keywords_used_as_names_in_ordinary_queries():
    sql = (
        "SELECT p.name, left.quantity FROM products p LEFT JOIN inventories AS left ON left.product_id = p.id "
        "LEFT JOIN warehouses w ON w.id = left.warehouse_id WHERE p.is_active = 1 ORDER BY p.name"
    )
    assert NLToSQLService.validate_sql(sql, max_rows=10).endswith("LIMIT 10")


@pytest.mark.parametrize(
    ("clause", "control"),
    [
        (" WHERE c IS NOT DISTINCT FROM NULL", " WHERE c IS NULL"),
        (" WHERE c IS DISTINCT FROM 1", " WHERE c IS NOT 1"),
        (" GROUP BY c HAVING c IS NOT DISTINCT FROM NULL", " GROUP BY c HAVING c IS NULL"),
    ],
    ids=["where", "where-is-distinct", "having"],
)
def test_distinct_from_operator_does_not_replace_the_from_clause(clause: str, control: str):
    """IS [NOT] DISTINCT FROM 的 FROM 不是 FROM 子句：以前它把真正的 FROM 子句顶掉了，三层派生表整个不计
    （估算 400，实际 0.28 秒、200 万条指令、245 MB）。现在加上这个条件的估算不比不加时小，和换成
    IS / IS NOT 的写法一样。"""
    query = _fanout(3, 40)
    without, with_operator = _estimate(query), _estimate(query + clause)
    assert without > nl_module.MAX_EXPANSION
    assert with_operator >= without
    assert abs(with_operator - _estimate(query + control)) <= with_operator // 100
    if "HAVING" not in clause:  # HAVING 另按 HAVING 规模 × GROUP BY 规模算
        assert with_operator <= 4 * without
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(query + clause, max_rows=10)


def test_distinct_from_operator_in_on_condition_keeps_the_from_clause():
    query = f"SELECT x.c FROM ({_fanout(3, 40)}) AS x JOIN products p ON "
    without = _estimate(query + "1 = 1")
    with_operator = _estimate(query + "p.id IS NOT DISTINCT FROM x.c")
    assert without > nl_module.MAX_EXPANSION
    assert without <= with_operator <= 4 * without
    assert abs(with_operator - _estimate(query + "p.id IS x.c")) <= with_operator // 100


@pytest.mark.parametrize(
    "sql",
    [
        # 派生表的别名写成单引号字符串、省略 AS：FROM (…) 't0'（以前估算 598，实际 200 万条指令、243 MB）
        _fanout(3, 40, alias="'t{}'"),
        # 不起别名，用 SQLite 自动起的名字 "(subquery-1)" 引用（以前估算 508，实际 123 万条指令）
        _fanout(3, 40, alias="", column='"(subquery-{})".c', first=1),
        # 表名前缀写错了大小写也照样对得上（SQLite 只忽略 ASCII 大小写）
        _fanout(3, 40, alias="AS t{}", column="T{}.c"),
    ],
    ids=["string-alias", "automatic-name", "qualifier-case"],
)
def test_validator_costs_unmatched_qualifiers_as_derived_columns(sql: str):
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


_EIGHT_WIDE_COLUMNS = ", ".join(f"{_group_chain('id', 100)} AS c{i}" for i in range(8))
_AUTOMATIC_STAR = '"(subquery-1)".*'


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT {', '.join(['t.*'] * 40)} FROM (SELECT {_EIGHT_WIDE_COLUMNS} FROM products) 't'",
        f"SELECT {', '.join(['x.*'] * 40)} FROM (SELECT {_EIGHT_WIDE_COLUMNS} FROM products) AS t",
        f"SELECT {', '.join([_AUTOMATIC_STAR] * 40)} FROM (SELECT {_EIGHT_WIDE_COLUMNS} FROM products)",
    ],
    ids=["string-alias", "unknown-qualifier", "automatic-name"],
)
def test_validator_expands_star_with_unmatched_qualifier_as_all_derived_columns(sql: str):
    """t.* 对不上任何来源的别名时按本层全部来源的列展开（以前只记 1：估算 1632，实际 6.4 万条指令）。"""
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


def test_validator_accepts_string_alias_for_derived_table():
    sql = "SELECT t.a, t.b FROM (SELECT id AS a, name AS b FROM products) 't' ORDER BY t.a"
    assert NLToSQLService.validate_sql(sql, max_rows=10).endswith("LIMIT 10")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT t.'c' FROM (SELECT id AS c FROM products) AS t",
        "SELECT 't'.c FROM (SELECT id AS c FROM products) AS t",
        "SELECT 't'.'c' FROM (SELECT id AS c FROM products) AS t",
        "SELECT 't'.* FROM (SELECT id AS c FROM products) AS t",
        "SELECT p.id FROM products p WHERE p.'name' = 'a'",
        _fanout(3, 40, column="t{}.'c'"),
    ],
    ids=["column", "qualifier", "both", "star", "where", "fanout"],
)
def test_validator_rejects_single_quoted_names_next_to_a_dot(sql: str):
    """SQLite 里 t.'c'、't'.c 是列引用（nm 可以是字符串），校验却把单引号当常量：直接拒绝。"""
    with pytest.raises(UnsafeSQLQueryError, match="单引号"):
        NLToSQLService.validate_sql(sql, max_rows=10)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 'a.b' AS label FROM products",
        "SELECT t.c FROM (SELECT id AS c FROM products) AS t",
        'SELECT "t".c FROM (SELECT id AS c FROM products) AS t',
        "SELECT `t`.c FROM (SELECT id AS c FROM products) AS t",
        "SELECT name FROM products WHERE sku = 'A.1' OR name LIKE '%.%'",
    ],
    ids=["dotted-string", "plain", "double-quoted", "backticks", "dots-inside-strings"],
)
def test_validator_still_accepts_dots_inside_strings_and_quoted_names(sql: str):
    assert NLToSQLService.validate_sql(sql, max_rows=10).endswith("LIMIT 10")


def _file_db(tmp_path, product_rows: int = 3):
    """文件 SQLite，连接池和 app/core/database.py 一样（长连接，语句缓存跟着连接一直留着）。"""
    engine = create_engine(f"sqlite:///{tmp_path / 'nl.db'}", pool_pre_ping=True, pool_recycle=300)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE products (id INTEGER PRIMARY KEY, name TEXT, sku TEXT)"))
        for i in range(1, product_rows + 1):
            connection.execute(
                text("INSERT INTO products (id, name, sku) VALUES (:i, :name, 'SKU')"), {"i": i, "name": f"P{i}"}
            )
    return engine, sessionmaker(bind=engine)()


def test_sqlite_nl_query_runs_on_a_short_lived_read_only_connection(tmp_path, monkeypatch):
    """NL 查询在一条不缓存语句、只读、查完就关的独立连接上执行，执行期上限都加在这条连接上。"""
    engine, db = _file_db(tmp_path)
    opened = []
    real_connect = sqlite3.connect

    def spy(*args, **kwargs):
        connection = real_connect(*args, **kwargs)
        if kwargs.get("cached_statements") == 0:
            opened.append((args, kwargs, connection))
        return connection

    seen = {}
    real_limits = nl_module._execution_limits

    @nl_module.contextmanager
    def recording_limits(connection, seconds):
        with real_limits(connection, seconds):
            raw = connection.connection.dbapi_connection
            seen["raw"] = raw
            seen["limits"] = [
                raw.getlimit(limit)
                for limit in (
                    sqlite3.SQLITE_LIMIT_LENGTH,
                    sqlite3.SQLITE_LIMIT_LIKE_PATTERN_LENGTH,
                    sqlite3.SQLITE_LIMIT_EXPR_DEPTH,
                )
            ]
            yield

    monkeypatch.setattr(sqlite3, "connect", spy)
    monkeypatch.setattr(nl_module, "_execution_limits", recording_limits)
    result = _run(db, "SELECT name FROM products ORDER BY id")

    assert [row["name"] for row in result["rows"]] == ["P1", "P2", "P3"]
    assert len(opened) == 1
    args, kwargs, connection = opened[0]
    assert kwargs.get("uri") is True and str(args[0]).startswith("file:") and str(args[0]).endswith("?mode=ro")
    assert seen["raw"] is connection
    assert seen["limits"] == [
        nl_module.SQLITE_MAX_VALUE_BYTES, nl_module.SQLITE_MAX_LIKE_PATTERN_BYTES, nl_module.SQLITE_MAX_EXPR_DEPTH,
    ]
    with pytest.raises(sqlite3.ProgrammingError):  # 查完就关了
        connection.execute("SELECT 1")
    engine.dispose()


def test_sqlite_limits_still_apply_on_a_file_database(tmp_path, monkeypatch):
    engine, db = _file_db(tmp_path, product_rows=60)
    assert _run(db, "SELECT format('%.*c', 30000000, 'x') AS s FROM products")["rows"][0]["s"] is None
    with pytest.raises(UnsafeSQLQueryError, match="嵌套太深"):
        _run(db, "SELECT " + _chain("id", 120) + " AS s FROM products")
    monkeypatch.setattr(NLToSQLService, "QUERY_TIMEOUT_SECONDS", 0.2)
    with pytest.raises(QueryTimeoutError):
        _run(
            db,
            "SELECT COUNT(*) AS n FROM products a JOIN products b ON 1=1 JOIN products c ON 1=1 "
            "JOIN products d ON 1=1 JOIN products e ON 1=1",
        )
    assert db.execute(text("SELECT COUNT(*) FROM products")).scalar() == 60
    engine.dispose()


def test_sqlite_connect_failures_map_to_fixed_messages(tmp_path, monkeypatch):
    """新开连接时就到了堆内存上限（MemoryError）或打不开库：给固定的提示，不是 500，也不带原始报错。"""
    engine, db = _file_db(tmp_path)
    real_connect = sqlite3.connect

    def failing(error):
        def connect(*args, **kwargs):
            if kwargs.get("cached_statements") == 0:
                raise error
            return real_connect(*args, **kwargs)

        return connect

    monkeypatch.setattr(sqlite3, "connect", failing(MemoryError()))
    with pytest.raises(UnsafeSQLQueryError, match="内存"):
        _run(db, "SELECT name FROM products")

    monkeypatch.setattr(sqlite3, "connect", failing(sqlite3.OperationalError("unable to open /secret/path")))
    with pytest.raises(SQLAlchemyError) as caught:  # ai.py 把它转成固定的"无法在当前数据库执行"
        _run(db, "SELECT name FROM products")
    assert not isinstance(caught.value, sqlite3.Error)

    monkeypatch.setattr(sqlite3, "connect", real_connect)
    monkeypatch.setattr(engine, "connect", lambda *a, **k: (_ for _ in ()).throw(MemoryError()))
    with pytest.raises(UnsafeSQLQueryError, match="内存"):
        _run(db, "SELECT name FROM products")
    monkeypatch.undo()
    engine.dispose()


def test_mysql_nl_query_still_borrows_a_pooled_connection():
    """MySQL 不受影响：照旧从连接池借连接（会话参数查完恢复）。"""
    borrowed = object()

    class FakeBind:
        dialect = type("Dialect", (), {"name": "mysql"})()

        @nl_module.contextmanager
        def connect(self):
            yield borrowed

    with nl_module._nl_connection(FakeBind()) as connection:
        assert connection is borrowed


_CACHE_CHILD = r"""
import asyncio, json, os, sqlite3, sys
sys.path.insert(0, sys.argv[1])
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("SECRET_KEY", "test-secret-key")
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from app.services import nl_to_sql_service as nl


class Dify:
    def __init__(self, answer):
        self.answer = answer

    async def generate_sql(self, **_):
        return self.answer


chain = lambda term, n: "+".join("(" + "+".join([term] * min(25, n - d)) + ")" for d in range(0, n, 25))
path = os.path.join(sys.argv[2], "cache.db")
engine = create_engine(f"sqlite:///{path}", pool_pre_ping=True, pool_recycle=300)
with engine.begin() as connection:
    connection.execute(text("CREATE TABLE products (id INTEGER PRIMARY KEY, name TEXT, sku TEXT)"))
    connection.execute(text("INSERT INTO products VALUES (1, 'a', 'b'), (2, 'c', 'd')"))
Session = sessionmaker(bind=engine)
# 进程共用的堆上限先压到 24 MB（只会调低）：每条放行的语句编译后约 1.5 MB，留在连接池的语句缓存里时十几条就满了
sqlite3.connect(":memory:").execute("PRAGMA hard_heap_limit = %d" % (24 * 2 ** 20))
outcomes = {}
for i in range(40):
    db = Session()
    sql = f"SELECT {chain('id', 200)} AS x FROM products WHERE {chain('x', 60)} > {i}"
    try:
        asyncio.run(nl.NLToSQLService().query(question="q", db=db, dify_service=Dify(sql), user_id="1"))
        outcome = "ok"
    except Exception as exc:
        outcome = type(exc).__name__ + ": " + str(exc)
    finally:
        db.close()
    outcomes[outcome] = outcomes.get(outcome, 0) + 1
fresh = sqlite3.connect(path).execute("SELECT count(*) FROM products").fetchone()[0]
print(json.dumps({"outcomes": outcomes, "fresh": fresh}, ensure_ascii=False))
"""


def test_sqlite_nl_statements_do_not_fill_the_heap_cap(tmp_path):
    """放行的大查询编译后不能留在连接池的语句缓存里：堆上限是整个进程共用的，留着的话几十个请求之后
    后面的查询、应用自己新开的连接都会报内存不足（以前 512 MB 上限下第 171 个请求开始全部失败）。"""
    import json
    import subprocess

    completed = subprocess.run(
        [sys.executable, "-c", _CACHE_CHILD, str(BACKEND_PATH), str(tmp_path)],
        capture_output=True, text=True, timeout=120,
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
    out = json.loads(completed.stdout.strip().splitlines()[-1])
    assert out == {"outcomes": {"ok": 40}, "fresh": 2}


# 每组利润率最高的产品：派生表 + 分组取最大值再按"列 = 列"连回去，常见写法，没有常量
_MARGIN = "ROUND(CASE WHEN price > 0 THEN (price - COALESCE(cost, 0)) * 100.0 / price END, 1)"
_AVAIL_RATE = (
    "ROUND(CASE WHEN COALESCE(quantity, 0) > 0 THEN (COALESCE(quantity, 0) - COALESCE(reserved_quantity, 0)) "
    "* 100.0 / COALESCE(quantity, 0) END, 1)"
)
_BEST_ROW_PER_GROUP = {
    "S1": (
        f"SELECT t.category_id, t.name, t.margin_pct FROM (SELECT category_id, name, {_MARGIN} AS margin_pct "
        f"FROM products) t JOIN (SELECT category_id, MAX({_MARGIN}) AS best FROM products GROUP BY category_id) m "
        "ON m.category_id = t.category_id AND m.best = t.margin_pct ORDER BY t.category_id"
    ),
    "S3": (
        f"SELECT t.warehouse_id, t.location_code, t.avail_rate FROM (SELECT warehouse_id, location_code, "
        f"{_AVAIL_RATE} AS avail_rate FROM inventories) t JOIN (SELECT warehouse_id, MAX({_AVAIL_RATE}) AS best "
        "FROM inventories GROUP BY warehouse_id) m ON m.warehouse_id = t.warehouse_id AND m.best = t.avail_rate "
        "ORDER BY t.warehouse_id"
    ),
    "V1": (
        "SELECT t.category_id, t.name, t.margin_pct, t.unit_profit FROM (SELECT category_id, name, "
        "ROUND((price - cost) * 100.0 / price, 1) AS margin_pct, ROUND(price - cost, 2) AS unit_profit "
        "FROM products) t JOIN (SELECT category_id, MAX(ROUND((price - cost) * 100.0 / price, 1)) AS best_margin, "
        "MAX(ROUND(price - cost, 2)) AS best_profit FROM products GROUP BY category_id) m "
        "ON m.category_id = t.category_id AND m.best_margin = t.margin_pct AND m.best_profit = t.unit_profit "
        "ORDER BY t.category_id"
    ),
    "S1-ge": (
        f"SELECT t.category_id, t.name, t.margin_pct FROM (SELECT category_id, name, {_MARGIN} AS margin_pct "
        f"FROM products) t JOIN (SELECT category_id, MAX({_MARGIN}) AS best FROM products GROUP BY category_id) m "
        "ON m.category_id = t.category_id AND t.margin_pct >= m.best ORDER BY t.category_id"
    ),
    "S1-filtered": (
        f"SELECT t.category_id, t.name, t.margin_pct FROM (SELECT category_id, name, {_MARGIN} AS margin_pct "
        f"FROM products WHERE is_active = 1) t JOIN (SELECT category_id, MAX({_MARGIN}) AS best FROM products "
        "WHERE is_active = 1 GROUP BY category_id) m ON m.category_id = t.category_id AND m.best = t.margin_pct "
        "WHERE t.category_id = 3 ORDER BY t.name"
    ),
    "seeded-join-columns": (
        "SELECT p.name, i.quantity, w.name AS warehouse FROM products p JOIN inventories i ON i.product_id = p.id "
        "JOIN warehouses w ON w.id = i.warehouse_id JOIN sales_orders s ON s.product_id = p.id "
        "AND s.warehouse_id = w.id JOIN distributors d ON d.id = s.distributor_id "
        "WHERE p.id = 5 AND w.id = 1 AND s.status = \"completed\" AND d.region = '华东'"
    ),
    "max-via-subquery": (
        f"SELECT t.name, t.margin_pct FROM (SELECT name, {_MARGIN} AS margin_pct FROM products) t "
        f"WHERE t.margin_pct = (SELECT MAX({_MARGIN}) FROM products)"
    ),
}


@pytest.mark.parametrize("sql", list(_BEST_ROW_PER_GROUP.values()), ids=list(_BEST_ROW_PER_GROUP))
def test_validator_accepts_best_row_per_group_joins(sql: str):
    """"列 = 列"的连接条件里没有常量，SQLite 不做常量代入（S1 实际 146 条指令、0.5 毫秒）：
    以前不管有没有常量都把两边的规模相乘，S1 估算 15.8 万、S3 26.8 万、V1 15.9 万被误拦。"""
    assert NLToSQLService.validate_sql(sql, max_rows=10).endswith("LIMIT 10")


def test_validator_does_not_count_keywords_as_column_references():
    """NULL / CASE / WHEN / THEN / END 不是列引用：price + NULL + NULL 的估算和 price + 1 + 1 一样。"""

    def query(expression: str) -> str:
        return (
            f"SELECT t.category_id FROM (SELECT category_id, {expression} AS v FROM products) t "
            f"JOIN (SELECT category_id, MAX({expression}) AS best FROM products GROUP BY category_id) m "
            "ON m.category_id = t.category_id AND m.best = t.v"
        )

    assert _estimate(query("price + NULL + NULL")) == _estimate(query("price + 1 + 1"))
    assert _estimate(query("CASE WHEN price > 0 THEN price END")) < 1000
    seeded = f"SELECT {_chain('id', 100)} AS x FROM products WHERE id = {_chain('NULL', 300)} AND {_X100} = 0"
    with pytest.raises(UnsafeSQLQueryError, match="展开"):  # 全是关键字的常量照样代入
        NLToSQLService.validate_sql(seeded, max_rows=10)


def _same_name_chain(levels: int) -> str:
    """p0.price = 1 + 1，p1.price = p0.price + p0.price …：每张表的列同名，SQLite 照样逐级代入。"""
    joins = " ".join(f"JOIN products p{t} ON 1 = 1" for t in range(1, levels + 1))
    terms = ["p0.price = 1 + 1"] + [f"p{t}.price = p{t - 1}.price + p{t - 1}.price" for t in range(1, levels + 1)]
    return f"SELECT p0.id FROM products p0 {joins} WHERE " + " AND ".join(terms)


@pytest.mark.parametrize(
    "sql",
    [
        # rowid / oid / _rowid_ 和 INTEGER PRIMARY KEY 的 id 是同一列
        f"SELECT {_chain('rowid', 100)} AS x FROM products WHERE id = {_CONSTANT} AND {_X100} = 0",
        f"SELECT {_chain('id', 100)} AS x FROM products WHERE oid = {_CONSTANT} AND {_X100} = 0",
        # 找不到同名列的双引号名字是字符串常量；true / false 是常量
        f"SELECT {_chain('id', 100)} AS x FROM products WHERE id = {_chain(chr(34) + 'a' + chr(34), 300)} "
        f"AND {_X100} = 0",
        f"SELECT {_chain('id', 100)} AS x FROM products WHERE id = {_chain('true', 300)} AND {_X100} = 0",
        # 列一边写成双引号、写成别名
        f'SELECT {_chain("id", 100)} AS x FROM products WHERE "id" = {_CONSTANT} AND {_X100} = 0',
        f"SELECT id AS k, {_chain('id', 100)} AS x FROM products WHERE k = {_CONSTANT} AND {_X100} = 0",
        # 常量从派生表的列、对不上来源的表名前缀（自动名字）进来
        f"SELECT {_chain('p.id', 100)} AS x FROM products p JOIN (SELECT {_CONSTANT} AS k FROM warehouses) AS t "
        f"ON p.id = t.k WHERE {_X100} = 0",
        f"SELECT {_chain('p.id', 100)} AS x FROM products p JOIN (SELECT {_CONSTANT} AS k FROM warehouses) "
        f'ON p.id = "(subquery-1)".k WHERE {_X100} = 0',
        # 列 = 列 + 0：表达式没有类型亲和性，SQLite 照样代入
        f"SELECT {_chain('i.product_id', 100)} AS x FROM products p JOIN inventories i ON 1 = 1 "
        f"WHERE p.id = {_CONSTANT} AND i.product_id = p.id + 0 AND {_X100} = 0",
        # 同名列逐级代入
        _same_name_chain(18),
        # WHERE 里子查询引用外层的列，也被代入
        f"SELECT p.id FROM products p WHERE p.id = {_CONSTANT} AND (SELECT MAX(i.quantity) FROM inventories i "
        f"WHERE i.product_id = {_chain('p.id', 400)}) > 0",
        # x IN (一个表达式) 解析时就改写成 x = +表达式（实测 0.5～1 秒、465～764 MB），加 CAST 也一样
        f"SELECT {_chain('id', 100)} AS x FROM products WHERE id IN ({_CONSTANT}) AND {_X100} = 0",
        f"SELECT {_chain('id', 100)} AS x FROM products WHERE (id IN (abs({_CONSTANT}))) AND {_X100} = 0",
        f"SELECT {_chain('id', 100)} AS x FROM products WHERE id IN (CAST({_CONSTANT} AS INTEGER)) AND {_X100} = 0",
    ],
    ids=[
        "rowid", "oid-seed", "double-quoted-literal", "true", "double-quoted-column", "alias-column",
        "derived-constant-on", "automatic-name-value", "column-plus-zero", "same-name-chain", "correlated-subquery",
        "in-single-value", "in-single-function", "in-single-cast",
    ],
)
def test_validator_still_counts_constant_propagation_from_real_seeds(sql: str):
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


@pytest.mark.parametrize("keyword", ["left", "right", "full"])
def test_validator_does_not_mistake_a_column_before_join_for_an_outer_join(keyword: str):
    """ON p.id = left JOIN …：left 前面是运算符，它是列名，后面是内连接，那个 ON 里的常量照样代入。"""
    sql = (
        f"SELECT {_chain('r.id', 100)} AS x FROM products p JOIN (SELECT id AS {keyword} FROM products) AS q "
        f"ON p.id = {keyword} JOIN products r ON r.id = {_CONSTANT} WHERE {_X100} = 0"
    )
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


@pytest.mark.parametrize(
    "sql",
    [
        # 值是普通表的列（有类型亲和性）、带子查询：SQLite 都不代入
        f"SELECT {_chain('i.product_id', 100)} AS x FROM products p JOIN inventories i ON 1 = 1 "
        f"WHERE p.id = 5 AND i.product_id = p.id AND {_X100} = 0",
        f"SELECT {_chain('id', 100)} AS x FROM products WHERE id = (SELECT {_CONSTANT}) AND {_X100} = 0",
        # IN 列表有两项、NOT IN：都不改写成等式
        f"SELECT {_chain('id', 100)} AS x FROM products WHERE id IN ({_CONSTANT}, 1) AND {_X100} = 0",
        f"SELECT {_chain('id', 100)} AS x FROM products WHERE id NOT IN ({_CONSTANT}) AND {_X100} = 0",
    ],
    ids=["column-value", "subquery-value", "in-two-values", "not-in"],
)
def test_validator_skips_equalities_sqlite_does_not_propagate(sql: str):
    """实测（SQLite 3.49）这几种都不代入：编译 0.005 秒、3 MB 以内，和换成 > 一样。"""
    assert NLToSQLService.validate_sql(sql, max_rows=10).endswith("LIMIT 10")


_I100 = _chain("i.product_id", 100)
_T100 = _chain("t.x", 100)
_LEFT_SEEDED = f"SELECT {_I100} AS x FROM products p LEFT JOIN inventories i ON i.product_id = {_CONSTANT}"
# DISTINCT 子查询不展开，外层的条件下推进去
_PUSHED_CHILD = (
    f"(SELECT DISTINCT {_I100} AS x FROM products p LEFT JOIN inventories i ON i.product_id = {_CONSTANT}) AS t"
)


@pytest.mark.parametrize(
    "sql",
    [
        # WHERE 用到右表：LEFT JOIN 化简成内连接
        f"{_LEFT_SEEDED} WHERE {_X100} = 0",
        # 后面内连接的 ON 用到右表
        f"{_LEFT_SEEDED} JOIN warehouses w ON w.id = {_X100}",
        # WHERE 用到 RIGHT JOIN 左边的表；化简掉 RIGHT JOIN 以后它前面内连接的 ON 也代入
        f"SELECT {_chain('p.id', 100)} AS x FROM products p RIGHT JOIN inventories i ON p.id = {_CONSTANT} "
        f"WHERE {_X100} = 0",
        f"SELECT {_chain('p.id', 100)} AS x FROM products p JOIN inventories i ON p.id = {_CONSTANT} "
        f"RIGHT JOIN warehouses w ON w.id = i.warehouse_id WHERE {_X100} = 0",
        # NATURAL LEFT JOIN 派生表：公共列 id 是常量，WHERE 用到派生表的另一列
        f"SELECT {_chain('products.id', 100)} AS x FROM products NATURAL LEFT JOIN (SELECT {_CONSTANT} AS id, "
        f"w.id AS wid FROM warehouses w) AS t WHERE t.wid > 0 AND {_X100} = 0",
        # 子查询里的 LEFT JOIN 展开进外层后，被外层的 WHERE 化简
        f"SELECT 1 FROM ({_LEFT_SEEDED}) AS t WHERE {_T100} = 0",
        # 外层的 WHERE、LEFT JOIN 的 ON、内连接的 ON 下推进不展开的子查询，化简里面的 LEFT JOIN
        f"SELECT 1 FROM {_PUSHED_CHILD} WHERE {_T100} = 0",
        f"SELECT 1 FROM products a LEFT JOIN {_PUSHED_CHILD} ON {_T100} = 0",
        f"SELECT 1 FROM products a JOIN {_PUSHED_CHILD} ON {_T100} = 0",
    ],
    ids=[
        "left-where", "left-inner-on-after", "right-where", "inner-before-right-join", "natural-left", "child-flattened",
        "child-pushdown-where", "child-pushdown-left-on", "child-pushdown-inner-on",
    ],
)
def test_validator_counts_outer_join_constants_once_the_join_is_simplified(sql: str):
    """外连接化简：WHERE、内连接条件让外连接那张表不可能是空行时，SQLite 把它改成内连接，ON 里的
    "列 = 常量"照样代入。实测这几种都要 0.5～0.6 秒、464 MB（把 = 换成 >、或者 WHERE 加上 OR … IS NULL
    让它化简不了：0.01 秒、6 MB 以内）。"""
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


@pytest.mark.parametrize(
    "sql",
    [
        f"{_LEFT_SEEDED} ORDER BY {_X100}",
        f"{_LEFT_SEEDED} AND {_X100} > 0",
        f"SELECT {_chain('p.id', 100)} AS x FROM products p RIGHT JOIN inventories i ON p.id = {_CONSTANT} "
        f"ORDER BY {_X100}",
        f"{_LEFT_SEEDED} GROUP BY p.id HAVING {_X100} = 0",
        f"SELECT 1 FROM {_PUSHED_CHILD} ORDER BY {_T100}",
        f"SELECT {_chain('products.id', 100)} AS x FROM products NATURAL LEFT JOIN (SELECT {_CONSTANT} AS id, "
        f"w.id AS wid FROM warehouses w) AS t ORDER BY {_X100}",
    ],
    ids=["order-by", "own-on", "right-order-by", "having", "child-order-by", "natural-left-order-by"],
)
def test_validator_skips_outer_join_constants_when_nothing_simplifies_the_join(sql: str):
    """本层没有 WHERE 和内连接条件、外层也没有条件能下推或展开后化简它时，外连接不会变成内连接，
    ON 里的常量不代入（HAVING 在化简之后才并进 WHERE）：实测编译 0.014 秒、3 MB 以内。"""
    assert NLToSQLService.validate_sql(sql, max_rows=10).endswith("LIMIT 10")


# --- 第 6 轮：复审发现 ---


def _seed_chain(seed: str, length: int = 10) -> str:
    """p.price = 种子 AND p.cost = p.price + p.price + p.price + p.price AND …：种子是常量时 SQLite 逐级代入，
    每一级复制上一级 4 份（长度 10：编译 0.46 秒、466 万条指令、498 MB）。"""
    names = ["price", "cost", "min_stock_level", "category_id", "is_active", "id", "created_at", "updated_at",
             "name", "sku", "part_number"]
    columns = [f"p.{name}" for name in names[: length + 1]]
    terms = [seed.format(c=columns[0])] + [
        f"{column} = " + " + ".join([previous] * 4) for previous, column in zip(columns, columns[1:])
    ]
    return "SELECT p.id FROM products p WHERE " + " AND ".join(terms)


@pytest.mark.parametrize(
    "seed",
    [
        "{c} = x'01'", "{c} IN (x'01')", "x'01' = {c}", "{c} == x'01'", "{c} = X'0102'", "{c} = x'01' || x'02'",
        "{c} = -x'01'", "{c} = (x'01')", "{c} = +x'01'",
    ],
    ids=["equals", "in", "reversed", "double-equals", "upper-case", "concat", "minus", "parenthesised", "plus"],
)
def test_validator_rejects_blob_literals(seed: str):
    """x'01' 是 SQLite 的 BLOB 常量，以前被读成列名 x 加一个字符串：种子认不出来，整条代入链按普通条件估算
    （长度 10 估算 105，实际编译 0.46 秒、498 MB）。业务查询用不到 BLOB，和 0x… 十六进制常量一样直接拒绝。"""
    with pytest.raises(UnsafeSQLQueryError, match="BLOB"):
        NLToSQLService.validate_sql(_seed_chain(seed), max_rows=10)


def test_validator_still_counts_the_chain_from_a_number_seed():
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(_seed_chain("{c} = 1"), max_rows=10)


@pytest.mark.parametrize(
    "sql",
    [
        # x 和单引号之间隔着空格：列 x 加一个字符串别名，不是 BLOB
        "SELECT t.x 'label' FROM (SELECT id AS x FROM products) AS t",
        "SELECT x 'label' FROM (SELECT id AS x FROM products) AS t WHERE X = 1 ORDER BY x",
        # 字符串、双引号名字里面的 x'01'
        "SELECT name FROM products WHERE sku = 'x''01'''",
        "SELECT name AS \"x'01'\" FROM products",
    ],
    ids=["alias-after-space", "column-named-x", "inside-string", "inside-quoted-name"],
)
def test_validator_still_accepts_a_column_named_x(sql: str):
    assert NLToSQLService.validate_sql(sql, max_rows=10).endswith("LIMIT 10")


def test_string_after_x_and_a_space_is_executed_as_an_alias():
    result = _run(_make_db(), "SELECT t.x 'label' FROM (SELECT id AS x FROM products) AS t ORDER BY t.x")
    assert result["columns"] == ["label"]
    assert result["rows"] == [{"label": 1}, {"label": 2}]


_ID200 = _group_chain("id", 200)  # 399 个节点
_ONES = _group_chain("1", 400)  # 799 个节点的常量
_UNNAMED_ONES = f"(SELECT x.k*1 FROM (SELECT {_ONES} AS k FROM products) x) b"  # SQLite 按原文把这一列叫 "x.k*1"


def _implicit_join(left: str, right: str) -> str:
    """a.d 是 200 个 id 相加，WHERE 引用 40 次。USING / NATURAL 隐含的等式让 SQLite 把 right 那一列的常量代入
    展开后的每一个 id（0.46～0.5 秒、495 MB）。"""
    return (
        f"SELECT 1 AS s FROM (SELECT {left}, {_ID200} AS d FROM products) a {right} "
        f"WHERE {_group_chain('a.d', 40)} > 0"
    )


def test_validator_rejects_single_quoted_names_in_using():
    """USING ('c') 只有 SQLite 认（MySQL 报语法错误），以前估算把 'c' 当字符串，整个等式漏算（估算 3.3 万）。"""
    sql = _implicit_join("id AS c", f"JOIN (SELECT {_ONES} AS c FROM products) t USING ('c')")
    with pytest.raises(UnsafeSQLQueryError, match="单引号"):
        NLToSQLService.validate_sql(sql, max_rows=10)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        # 没起别名的表达式列，SQLite 按原文叫它 "x.k*1"，和 a 里起这个名字的列配上
        ('id AS "x.k*1"', f"NATURAL JOIN {_UNNAMED_ONES}"),
        ('id AS "x.k*1"', f'JOIN {_UNNAMED_ONES} USING ("x.k*1")'),
        # 重名的列，SQLite 把第二个改名成 "c:1"
        ("0 AS c, id AS c", f'JOIN (SELECT 0 AS c, {_ONES} AS c FROM products) b USING ("c:1")'),
        # 叫 true / false 的列，SQLite 改名成 column1
        ("id AS column1", f"JOIN (SELECT {_ONES} AS true FROM products) b USING (column1)"),
        ("id AS column1", f'JOIN (SELECT {_ONES} AS "FALSE" FROM products) b USING (column1)'),
        # 对照：两边都是起了名字的列，以前就拦得住
        ("id AS c", f"JOIN (SELECT {_ONES} AS c FROM products) t USING (c)"),
        ('id AS "x.k*1"', f'NATURAL JOIN (SELECT x.k*1 AS "x.k*1" FROM (SELECT {_ONES} AS k FROM products) x) b'),
    ],
    ids=["natural-unnamed", "using-unnamed", "using-duplicate", "using-true", "using-false", "using-control",
         "natural-control"],
)
def test_validator_counts_using_and_natural_on_names_sqlite_generates(left: str, right: str):
    """以前估算只认起了名字的列，这几种配对整个漏算（估算 3.3 万～3.9 万，和对照一样要 0.5 秒、495 MB）。"""
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(_implicit_join(left, right), max_rows=10)


def test_validator_counts_natural_join_of_two_unnamed_columns():
    """两边的列都没起别名、原文一样（都叫 "x.k*1"）也会配上：a 不展开（DISTINCT），常量代入到经别名 z 复制的每一处
    a 的列（以前估算 1.6 万，实际 0.24 秒、224 MB；两边都起了别名的同样写法估算 9000 万）。"""
    sql = (
        'SELECT a."x.k*1" AS z FROM (SELECT DISTINCT x.k*1 FROM (SELECT id AS k FROM products) x) a '
        f"NATURAL JOIN {_UNNAMED_ONES} WHERE {_group_chain('z', 1200)} > 0"
    )
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


def _renamed_fanout(column: str, reference: str, levels: int = 3, refs: int = 40) -> str:
    """派生表套 levels 层，每层把里面那一层的大列引用 refs 次；column 是每层大列的写法，reference 是外层引用它的
    写法（{t} 换成那一层的别名）。和 _fanout 一样大（3 层、40 次：6.4 万份），只是名字要靠 SQLite 改名才对得上。"""
    sql = f"SELECT {column.format(expr=_group_chain('id', 50))} FROM products"
    for level in range(levels):
        expr = _group_chain(reference.format(t=f"t{level}"), refs)
        item = column.format(expr=expr) if level < levels - 1 else f"{expr} AS s"
        sql = f"SELECT {item} FROM ({sql}) t{level}"
    return sql


@pytest.mark.parametrize(
    "sql",
    [
        # 叫 true 的列 SQLite 改名成 column1，外层不带表名的 column1 引用的就是它（以前估算 336，实际 0.68 秒、776 MB）
        _renamed_fanout("{expr} AS true", "column1"),
        # 重名的第二列改名成 "c:1"，显式起名 "c:1" 的那一列被挤成 "c:2"（以前估算 462，实际 0.66 秒、776 MB）
        _renamed_fanout('0 AS c, {expr} AS c, 1 AS "c:1"', '{t}."c:1"'),
    ],
    ids=["true-alias", "renamed-duplicate"],
)
def test_validator_counts_references_to_columns_sqlite_renamed(sql: str):
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


@pytest.mark.parametrize(
    ("inner", "name"),
    [
        # 前面没起别名的列按原文占了 "x.k*1"，后面显式起这个名字的列被改名成 "x.k*1:1"
        (f'SELECT x.k*1, 1 AS "x.k*1" FROM (SELECT {_ID200} AS k FROM products) x', '"x.k*1"'),
        # 普通表的 * 先占了 id，显式的 id 改名成 "id:1"，显式起名 "id:1" 的列被挤成 "id:2"
        (f'SELECT *, {_ID200} AS id, 1 AS "id:1" FROM products', '"id:1"'),
    ],
    ids=["unnamed-first", "star-first"],
)
def test_validator_costs_names_a_rename_can_take_over(inner: str, name: str):
    """外层的 t."x.k*1"、t."id:1" 在 SQLite 里取的是改名挤占了这个名字的大列，不是估算按名字找到的小列：
    估算要和直接引用大列的写法相当（以前只有它的几百分之一）。"""
    sql = f"SELECT {_group_chain('t.' + name, 300)} AS s FROM ({inner}) t"
    control = f"SELECT {_group_chain('t.v', 300)} AS s FROM (SELECT {_ID200} AS v FROM products) t"
    assert _estimate(sql) >= _estimate(control) // 2
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


@pytest.mark.parametrize(
    "sql",
    [
        # 两张月度派生表按 ym USING
        "SELECT ym, s.qty AS sold, t.qty AS moved FROM (SELECT strftime('%Y-%m', order_date) AS ym, SUM(quantity) "
        "AS qty FROM sales_orders GROUP BY ym) s JOIN (SELECT strftime('%Y-%m', created_at) AS ym, SUM(quantity) "
        "AS qty FROM inventory_transactions GROUP BY ym) t USING (ym) ORDER BY ym",
        # 派生表里有没起别名的聚合列、普通表的 *
        "SELECT s.product_id, t.q FROM (SELECT product_id, SUM(quantity) FROM sales_orders GROUP BY product_id) s "
        "JOIN (SELECT product_id, MAX(quantity) AS q FROM inventories GROUP BY product_id) t USING (product_id) "
        "WHERE t.q > 0 ORDER BY s.product_id",
        "SELECT s.order_code, t.q FROM (SELECT * FROM sales_orders WHERE status = 'completed') s "
        "JOIN (SELECT product_id, MAX(quantity) AS q FROM inventories GROUP BY product_id) t USING (product_id) "
        "WHERE s.quantity > 1 ORDER BY s.order_code",
        "SELECT p.name, t.qty FROM products p NATURAL JOIN (SELECT product_id AS id, SUM(quantity) AS qty, "
        "COUNT(*) FROM inventories GROUP BY product_id) t ORDER BY t.qty DESC",
        # 双引号、反引号的列名，MySQL 的 CONVERT(… USING 字符集)
        'SELECT a.c FROM (SELECT id AS c FROM products) a JOIN (SELECT product_id AS c FROM inventories) t USING ("c")',
        "SELECT a.c FROM (SELECT id AS c FROM products) a JOIN (SELECT product_id AS c FROM inventories) t USING (`c`)",
        "SELECT CONVERT(name USING utf8mb4) AS n FROM products",
    ],
    ids=["monthly-using", "unaliased-aggregate", "plain-star", "natural-unaliased-count", "double-quoted-using",
         "backtick-using", "mysql-convert-using"],
)
def test_validator_still_accepts_ordinary_using_and_natural_joins(sql: str):
    assert NLToSQLService.validate_sql(sql, max_rows=10).endswith("LIMIT 10")


# --- 第 7 轮：复审发现 ---


def _links(first: str, table: str = "p", seed: str = "1") -> str:
    """长度 10 的代入链：t.price = 种子，t.cost = first 的 4 份，之后每一环是上一环的 4 份（和 _seed_chain 一样：
    SQLite 代入的话编译 0.42 秒、466 万条指令、477 MB）。first 写成不带表名的 price，看 SQLite 把它读成哪一个。"""
    names = ["price", "cost", "min_stock_level", "category_id", "is_active", "id", "created_at", "updated_at",
             "name", "sku", "part_number"]
    columns = [f"{table}.{name}" for name in names]
    terms = [f"{columns[0]} = {seed}", f"{columns[1]} = " + " + ".join([first] * 4)]
    terms += [f"{column} = " + " + ".join([previous] * 4) for previous, column in zip(columns[1:], columns[2:])]
    return " AND ".join(terms)


_TRUES = _group_chain("true", 400)  # 799 个节点的常量（下面 i 里叫 true 的列被 SQLite 改名成 column1）
_TRUE_COLUMN = "JOIN (SELECT id AS {0} FROM products) x ON x.column1 = p.id"
_QUOTED_TRUE, _QUOTED_PRICE = '"true"', '"price"'


@pytest.mark.parametrize(
    "sql",
    [
        # 不加引号的 NULL / CURRENT_DATE / CURRENT_TIME / CURRENT_TIMESTAMP 永远是关键字，引用不到同名的别名
        f'SELECT p.id, p.category_id AS "null" FROM products p WHERE {_links("p.price", seed="null")}',
        *(
            f"SELECT p.id, p.category_id AS {word} FROM products p WHERE {_links('p.price', seed=word)}"
            for word in ("current_date", "current_time", "current_timestamp")
        ),
        # 派生表叫 true / false 的列被 SQLite 改名成 column1：不带表名的 true 对不上任何列和别名，是常量，
        # 双引号的 "true" 是字符串常量
        f"SELECT p.id FROM products p {_TRUE_COLUMN.format('true')} WHERE {_links('p.price', seed='true')}",
        f"SELECT p.id FROM products p {_TRUE_COLUMN.format('false')} WHERE {_links('p.price', seed='false')}",
        f"SELECT p.id FROM products p {_TRUE_COLUMN.format('true')} WHERE {_links('p.price', seed=_QUOTED_TRUE)}",
        # 同一个漏洞走 USING / NATURAL 隐含的等式：b.c 是 400 个 true 相加
        _implicit_join("id AS c", f"JOIN (SELECT {_TRUES} AS c FROM (SELECT id AS true FROM products) i) b USING (c)"),
        _implicit_join("id AS c", f"NATURAL JOIN (SELECT {_TRUES} AS c FROM (SELECT id AS true FROM products) i) b"),
    ],
    ids=[
        "null-alias", "current-date-alias", "current-time-alias", "current-timestamp-alias", "true-column",
        "false-column", "quoted-true-column", "using-true", "natural-true",
    ],
)
def test_validator_reads_keyword_constants_past_same_named_names(sql: str):
    """以前估算先查别名和派生表的列，把这些常量读成同名的那一列（非常量），整条代入链漏算
    （估算 105～3.7 万放行，实际编译 0.42～0.66 秒、477～666 MB）。"""
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


@pytest.mark.parametrize(
    "sql",
    [
        # WHERE / ON：SQLite 先找 FROM 里的列（p.price，已代入常量），找不到才认 SELECT 别名
        f"SELECT p.id AS price FROM products p WHERE {_links('price')}",
        f"SELECT p.id AS {_QUOTED_PRICE} FROM products p WHERE {_links(_QUOTED_PRICE)}",
        f"SELECT p.id AS price FROM products p JOIN inventories i ON i.product_id = p.id AND {_links('price')}",
        # 相关子查询：先找内层 FROM 的列（q.price），内层没有就找外层 FROM 的列（p.price），都在外层别名之前
        f"SELECT p.id AS price FROM products p WHERE EXISTS (SELECT 1 FROM products q WHERE {_links('price', 'q')})",
        f"SELECT p.id AS price FROM products p WHERE EXISTS (SELECT 1 FROM inventories i WHERE {_links('price')})",
        # 两层：派生表里的别名遮列（展开进外层）；别名在两层之外
        f"SELECT t.price FROM (SELECT p.id AS price FROM products p WHERE {_links('price')}) t",
        f"SELECT p.id AS price FROM products p WHERE EXISTS (SELECT 1 FROM inventories i WHERE EXISTS "
        f"(SELECT 1 FROM products q WHERE {_links('price', 'q')}))",
        # 派生表的列也一样：外层派生表的 price 挡不住内层的 q.price；USING / NATURAL 合并的 price 是左边的 p.price
        f"SELECT 1 FROM (SELECT id AS price FROM products) t WHERE EXISTS (SELECT 1 FROM products q "
        f"WHERE {_links('price', 'q')})",
        f"SELECT p.id FROM products p JOIN (SELECT id AS price FROM products) t USING (price) WHERE {_links('price')}",
        f"SELECT p.id FROM products p NATURAL JOIN (SELECT id AS price FROM products) t WHERE {_links('price')}",
    ],
    ids=[
        "where", "double-quoted", "on", "correlated-inner-column", "correlated-outer-column", "derived-two-levels",
        "correlated-two-levels", "derived-column-outer", "derived-column-using", "derived-column-natural",
    ],
)
def test_validator_reads_unqualified_names_as_columns_before_aliases(sql: str):
    """以前估算先认别名、派生表的列（看不见普通表的列），代入链在这一环断掉
    （估算 207～312 放行，实际编译 0.42～0.47 秒、466 万条指令、477 MB；别名换个名字就估算 2247 万拦下）。"""
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT p.name AS name, SUM(i.quantity) AS quantity FROM products p JOIN inventories i ON i.product_id = p.id "
        "WHERE p.is_active = 1 AND name LIKE '%滤%' GROUP BY p.name HAVING quantity > 10 ORDER BY quantity DESC",
        "SELECT p.name, ROUND(p.price * 0.9, 2) AS price FROM products p WHERE price > 100 AND p.category_id = 2 "
        "ORDER BY price",
        "SELECT p.name, p.cost * 1.2 AS price FROM products p WHERE p.is_active = 1 AND p.price = price "
        "ORDER BY price DESC",
        "SELECT w.name AS name, SUM(i.quantity) AS quantity, COUNT(*) AS id FROM warehouses w JOIN inventories i "
        "ON i.warehouse_id = w.id WHERE w.is_active = 1 AND i.quantity = 0 GROUP BY w.id HAVING quantity = 0",
    ],
    ids=["sum-named-like-column", "discounted-price", "price-equals-alias", "warehouse-counts"],
)
def test_validator_still_accepts_aliases_named_like_columns(sql: str):
    """别名和列同名的普通报表：两种读法都算，估算照样很小。"""
    assert _estimate(sql) < 1000
    assert NLToSQLService.validate_sql(sql, max_rows=10).endswith("LIMIT 10")


_NATURAL_STOCK = (
    "SELECT p.name, t.qty FROM products p NATURAL JOIN (SELECT product_id AS id, SUM(quantity) AS qty, COUNT(*) "
    "FROM inventories GROUP BY product_id) t WHERE p.is_active = 1 AND p.category_id = 1"
)


@pytest.mark.parametrize(
    "sql",
    [
        f"{_NATURAL_STOCK} ORDER BY t.qty DESC",
        f"{_NATURAL_STOCK} AND p.engine_model = '6BT5.9' ORDER BY t.qty DESC",
        "SELECT w.name, t.qty FROM warehouses w NATURAL JOIN (SELECT warehouse_id AS id, SUM(quantity) AS qty, "
        "MAX(updated_at) FROM inventories GROUP BY warehouse_id) t WHERE w.is_active = 1 AND w.code = 'WH001' "
        "AND w.location = '上海市嘉定区' ORDER BY t.qty DESC",
    ],
    ids=["two-filters", "three-filters", "warehouse-three-filters"],
)
def test_validator_accepts_natural_joins_with_unnamed_columns_and_filters(sql: str):
    """NATURAL 连接的派生表有没起别名的列（COUNT(*)）时，空名字的占位种子以前把自己的值再代入自己、每轮翻倍：
    两个等式就估算 5.7 万被误拦（实际 0.1 毫秒、61～97 条指令；第 6 轮之前估算 94～136）。"""
    assert _estimate(sql) < 1000
    assert NLToSQLService.validate_sql(sql, max_rows=10).endswith("LIMIT 10")


_SOLD = "(SELECT product_id AS pid, SUM(quantity) AS sold FROM sales_orders GROUP BY product_id) s"
_STOCK = "(SELECT product_id AS iid, SUM(quantity) AS stock FROM inventories GROUP BY product_id) i"


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT p.name, s.sold, i.stock FROM products p JOIN {_SOLD} ON pid = p.id JOIN {_STOCK} ON iid = p.id "
        "WHERE sold = stock",
        f"SELECT p.name FROM products p JOIN {_SOLD} ON pid = p.id JOIN {_STOCK} ON iid = pid JOIN (SELECT "
        "product_id AS tid, SUM(quantity) AS moved FROM inventory_transactions GROUP BY product_id) t ON tid = iid "
        "WHERE sold = stock AND stock = moved",
    ],
    ids=["two-derived", "three-derived-chain"],
)
def test_validator_accepts_unqualified_derived_columns_beside_tables(sql: str):
    """派生表的列和同一层普通表的列重名时 SQLite 报 ambiguous（USING / NATURAL 合并的列除外），不会被普通表的
    同名列抢走；两种读法都算的话这些列之间的等式互相代入，估算 17 万～38 万被误拦（实际 119～192 条指令）。"""
    assert _estimate(sql) < 1000
    assert NLToSQLService.validate_sql(sql, max_rows=10).endswith("LIMIT 10")


# --- 第 8 轮：复审发现 ---


_SEED_COLUMNS = ["price", "cost", "min_stock_level", "category_id", "is_active", "id", "created_at", "updated_at",
                 "name", "sku", "part_number"]


def _keyword_column_seed(name: str, join: str) -> str:
    """a 的 name 列就是 products.price：USING / NATURAL 隐含 price = 1，WHERE 里 a.cost = 4 份 a.price …… 逐级代入
    （长度 10：编译 0.55～0.60 秒、606 万条指令、618 MB）。"""
    terms = [
        f"a.{column} = " + " + ".join([f"a.{previous}"] * 4)
        for previous, column in zip(_SEED_COLUMNS, _SEED_COLUMNS[1:])
    ]
    return (
        f"SELECT a.id FROM (SELECT price AS {name}, {', '.join(_SEED_COLUMNS)} FROM products) a "
        f"{join.format(name)} WHERE " + " AND ".join(terms)
    )


_USING_ONE = "JOIN (SELECT 1 AS {0} FROM products) b USING ({0})"
_NATURAL_ONE = "NATURAL JOIN (SELECT 1 AS {0} FROM products) b"


@pytest.mark.parametrize(
    "sql",
    [
        _keyword_column_seed("current_date", _USING_ONE),
        _keyword_column_seed('"null"', _USING_ONE),
        _keyword_column_seed("CURRENT_TIMESTAMP", _USING_ONE),
        _keyword_column_seed("Current_Time", _USING_ONE),
        _keyword_column_seed("current_date", _NATURAL_ONE),
        _keyword_column_seed('"null"', _NATURAL_ONE),
        _keyword_column_seed("CURRENT_TIMESTAMP", _NATURAL_ONE),
        # 第 6 轮 using_true_literal 的形状换成关键字列名：b 的 current_date 是 400 个 1 相加
        f"SELECT 1 AS s FROM (SELECT id AS current_date, {_ID200} AS d FROM products) a JOIN (SELECT {_ONES} "
        f"AS current_date FROM products) b USING (current_date) WHERE {_group_chain('a.d', 30)} > 0",
        # 对照：列名是普通的 k，以前就拦得住
        _keyword_column_seed("k", _USING_ONE),
    ],
    ids=[
        "using-current-date", "using-quoted-null", "using-current-timestamp", "using-current-time",
        "natural-current-date", "natural-quoted-null", "natural-current-timestamp", "using-constant-column",
        "using-control",
    ],
)
def test_validator_counts_using_and_natural_on_columns_named_like_keywords(sql: str):
    """AS current_date（不加引号）、AS "null" 在 SQLite 里都是列名，USING / NATURAL 隐含的等式比较的就是这两列。第 7 轮
    的关键字捷径把这样的列名也读成关键字常量，整个等式漏算（估算 319～4.9 万放行，实际编译 0.35～0.60 秒、371～618 MB）。"""
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


def _subquery_columns(alias: str = "t", union: bool = False) -> str:
    """派生表：每一列都是 (SELECT 1)，标量子查询不是常量，SQLite 不代入。union 时再 UNION ALL 一行（展开成两份）。"""
    columns = ", ".join(f"(SELECT 1) AS {column}" for column in _SEED_COLUMNS)
    tail = " UNION ALL SELECT " + ", ".join(["2"] * len(_SEED_COLUMNS)) if union else ""
    return f"(SELECT {columns} FROM products{tail}) {alias}"


_T_CHAIN = _links("t.price", "t")


@pytest.mark.parametrize(
    "sql",
    [
        # 内层的 products t 遮住外层的派生表 t：t.price 是 products.price（已代入常量 1），不是外层的 (SELECT 1)
        f"SELECT 1 FROM {_subquery_columns()} WHERE EXISTS (SELECT 1 FROM products t WHERE {_T_CHAIN})",
        # 三层：中间那层的 products t；中间是没有这些列的 inventories t 时 SQLite 继续往外找，最内层的 products t 先找到
        f"SELECT 1 FROM {_subquery_columns()} WHERE EXISTS (SELECT 1 FROM products t WHERE EXISTS "
        f"(SELECT 1 FROM inventories q WHERE {_T_CHAIN}))",
        f"SELECT 1 FROM {_subquery_columns()} WHERE EXISTS (SELECT 1 FROM inventories t WHERE EXISTS "
        f"(SELECT 1 FROM products t WHERE {_T_CHAIN}))",
        # UNION 的一段、SELECT 列表里的标量子查询、ON 里的 EXISTS
        f"SELECT 1 FROM {_subquery_columns()} WHERE EXISTS (SELECT 1 FROM inventories i WHERE 0 UNION ALL "
        f"SELECT 1 FROM products t WHERE {_T_CHAIN})",
        f"SELECT (SELECT COUNT(*) FROM products t WHERE {_T_CHAIN}) AS n FROM {_subquery_columns()}",
        f"SELECT 1 FROM {_subquery_columns()} JOIN products p ON EXISTS (SELECT 1 FROM products t WHERE {_T_CHAIN})",
        # 不起别名的表名当前缀；外层是 UNION ALL 派生表（实际 1.35 秒、1426 MB）
        f"SELECT 1 FROM {_subquery_columns('products')} WHERE EXISTS (SELECT 1 FROM products "
        f"WHERE {_links('products.price', 'products')})",
        f"SELECT 1 FROM {_subquery_columns(union=True)} WHERE EXISTS (SELECT 1 FROM products t WHERE {_T_CHAIN})",
        # 镜像：内层的派生表 t 没有这些列，SQLite 往外找到 products t；同一层没有这些列的派生表 t（以前就拦得住）
        f"SELECT 1 FROM products t WHERE EXISTS (SELECT 1 FROM (SELECT 1 AS k FROM products) t WHERE {_T_CHAIN})",
        f"SELECT 1 FROM products t JOIN (SELECT 1 AS k FROM products) t ON 1 = 1 WHERE {_T_CHAIN}",
    ],
    ids=[
        "inner-table", "three-levels", "three-levels-inner-table", "union-arm", "scalar-subquery", "exists-in-on",
        "table-name", "outer-union", "mirror-inner-derived-lacks-columns", "same-level",
    ],
)
def test_validator_binds_qualified_names_to_the_innermost_source_with_the_column(sql: str):
    """带表名前缀的名字，SQLite 从里往外找第一个有这一列的同名来源（普通表或派生表）。以前估算越过里层的普通表 t，读成
    外层派生表 t 的列（(SELECT 1) 不是常量），代入链在这里断掉（估算 321～3.5 万放行，实际编译 0.41～1.35 秒、
    466 万～1398 万条指令、477～1426 MB）。"""
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


_STOCK_RESERVED = (
    "SELECT p.name, SUM(i.quantity) AS stock, SUM(i.reserved_quantity) AS reserved FROM products p "
    "JOIN inventories i ON i.product_id = p.id"
)
_SOLD_BY_PRODUCT = "(SELECT product_id, SUM(quantity) AS sold FROM sales_orders GROUP BY product_id) s"
_STOCK_BY_PRODUCT = "(SELECT product_id, SUM(quantity) AS stock FROM inventories GROUP BY product_id) i"


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT category_id, MAX(price) AS max_price, MIN(price) AS min_price FROM products WHERE is_active = 1 "
        "AND manufacturer = 'Cummins' GROUP BY category_id HAVING max_price = min_price",
        f"{_STOCK_RESERVED} WHERE p.is_active = 1 AND p.category_id = 2 GROUP BY p.id HAVING stock = reserved",
        "SELECT p.name, i.quantity - i.reserved_quantity AS available, i.quantity AS qty FROM inventories i "
        "JOIN products p ON p.id = i.product_id WHERE available = qty AND p.is_active = 1 AND p.category_id = 2",
        f"SELECT p.name, s.sold, i.stock FROM products p JOIN {_SOLD_BY_PRODUCT} ON s.product_id = p.id "
        f"JOIN {_STOCK_BY_PRODUCT} USING (product_id) WHERE sold = stock",
        f"SELECT p.name, s.sold, i.stock FROM products p JOIN {_SOLD_BY_PRODUCT} ON s.product_id = p.id "
        f"NATURAL JOIN {_STOCK_BY_PRODUCT} WHERE sold = stock",
        "SELECT category_id, COUNT(*) AS cnt, SUM(price) AS total, AVG(price) AS avg_price, MAX(price) AS top "
        "FROM products WHERE is_active = 1 AND manufacturer = 'Cummins' GROUP BY category_id "
        "HAVING cnt = 3 AND total = avg_price * cnt AND top = avg_price",
        # 别名正好和别的表的列同名（warehouses 的 capacity / current_usage，这条查询没用到 warehouses）
        "SELECT p.name, MAX(i.quantity) AS capacity, MIN(i.quantity) AS current_usage FROM products p "
        "JOIN inventories i ON i.product_id = p.id WHERE p.is_active = 1 AND p.category_id = 2 GROUP BY p.id "
        "HAVING capacity = current_usage",
    ],
    ids=[
        "having-max-min", "having-stock-reserved", "where-available-qty", "using-sold-stock", "natural-sold-stock",
        "having-cnt-total-top", "alias-named-like-another-tables-column",
    ],
)
def test_validator_accepts_equalities_between_aliases_no_table_column_can_take(sql: str):
    """本层和里层的普通表都没有和这些别名同名的列，SQLite 只会读成别名。第 7 轮不管有没有同名的列都多算一种普通表读法，
    "别名 = 别名"两边就都算常量、互相代入，每轮翻几倍（估算 5.7 万～17 万被误拦，实际 31～124 条指令；
    第 7 轮之前估算 34～133）。"""
    assert _estimate(sql) < 1000
    assert NLToSQLService.validate_sql(sql, max_rows=10).endswith("LIMIT 10")


# --- 第 9 轮：复审发现 ---


# products 独有的列（inventories、warehouses 没有，不带表名也不会 ambiguous）
_PRODUCT_ONLY = ["price", "cost", "min_stock_level", "category_id", "is_active", "sku", "part_number", "engine_model",
                 "manufacturer", "unit", "description"]
_PLAIN_ONLY = ", ".join(_PRODUCT_ONLY)
_STAR_Q = "(SELECT * FROM products) q"
_FILTERED = _PRODUCT_ONLY[:4] + _PRODUCT_ONLY[5:] + ["image_url"]  # 派生表里按 is_active 过滤了，链上换成 image_url


def _only_chain(prefix: str = "", names: tuple = tuple(_PRODUCT_ONLY), seed: str = "1") -> str:
    """{prefix}price = 种子 AND {prefix}cost = 4 份 {prefix}price AND …（长度 10：SQLite 代入时编译约 0.43 秒、
    466 万条指令、478 MB）。seed 为空时不要种子那一项。"""
    columns = [f"{prefix}{name}" for name in names]
    links = [f"{column} = " + " + ".join([previous] * 4) for previous, column in zip(columns, columns[1:])]
    return " AND ".join(([f"{columns[0]} = {seed}"] if seed else []) + links)


def _as_each(expr: str, names: tuple = tuple(_PRODUCT_ONLY)) -> str:
    return ", ".join(f"{expr} AS {name}" for name in names)


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT (SELECT 1) AS price FROM inventories i JOIN {_STAR_Q} ON 1 = 1 WHERE {_only_chain()}",
        f"SELECT (SELECT 1) AS price FROM {_STAR_Q} WHERE {_only_chain()}",
        f"SELECT (SELECT 1) AS price FROM inventories i JOIN (SELECT p.* FROM products p) q ON 1 = 1 "
        f"WHERE {_only_chain()}",
        f"SELECT {_as_each('(SELECT 1)')} FROM inventories i JOIN {_STAR_Q} ON q.id = i.product_id "
        f"WHERE {_only_chain()}",
        f"SELECT {_as_each('(SELECT 1)')} FROM inventories i LEFT JOIN {_STAR_Q} ON 1 = 1 WHERE {_only_chain()}",
        f"SELECT {_as_each('(SELECT 1)')} FROM inventories i JOIN (SELECT id AS product_id, * FROM products) q "
        f"USING (product_id) WHERE {_only_chain()}",
        f"SELECT {_as_each('(SELECT 1)', tuple(_FILTERED))} FROM inventories i JOIN (SELECT * FROM products "
        f"WHERE is_active = 1) q ON q.id = i.product_id WHERE {_only_chain(names=tuple(_FILTERED))}",
        f"SELECT 1 FROM (SELECT (SELECT 1) AS price FROM products) d WHERE EXISTS (SELECT 1 FROM inventories x "
        f"JOIN {_STAR_Q} ON 1 = 1 WHERE {_only_chain()})",
        f"SELECT 1 FROM (SELECT *, {_as_each('1')} FROM products) t WHERE {_only_chain()}",
    ],
    ids=[
        "alias", "alias-no-table", "alias-tstar", "aliases-fk-join", "aliases-left-join", "aliases-using",
        "aliases-filtered-star", "outer-derived-column", "constants-after-star",
    ],
)
def test_validator_knows_which_columns_a_star_puts_in_a_derived_table(sql: str):
    """SELECT * / p.* 派生表 q 有 products 的全部列，不带表名的 price 在 SQLite 里先认 q 的列（products.price，会被
    代入常量），不是同名的别名、外层派生表的 (SELECT 1) 或 * 后面显式的同名列。以前估算不知道 * 展开成哪些列，
    读成后者，代入链在这里断掉（估算 208～1.7 万放行，实际编译 0.43 秒、466 万条指令、478 MB）。"""
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


@pytest.mark.parametrize(
    "sql",
    [
        # 里层 (SELECT *, (SELECT 1) AS price …) t：* 先占了 price，显式的那列被 SQLite 改名成 price:1
        f"SELECT 1 FROM (SELECT {_PLAIN_ONLY} FROM products) t WHERE EXISTS (SELECT 1 FROM "
        f"(SELECT *, (SELECT 1) AS price FROM products) t WHERE {_only_chain('t.')})",
        f"SELECT 1 FROM (SELECT {_PLAIN_ONLY} FROM products) t WHERE EXISTS (SELECT 1 FROM "
        f"(SELECT *, {_as_each('(SELECT 1)')} FROM products) t WHERE {_only_chain('t.')})",
        f"SELECT 1 FROM (SELECT *, {_as_each('1')} FROM products) t WHERE {_only_chain('t.')}",
        # 里层 SELECT * / p.* 派生表 t 就有这些列，外层派生表 t 的 (SELECT 1) 轮不到
        f"SELECT 1 FROM (SELECT {_as_each('(SELECT 1)')} FROM products) t WHERE EXISTS (SELECT 1 FROM "
        f"(SELECT * FROM products) t WHERE {_only_chain('t.')})",
        f"SELECT 1 FROM (SELECT {_as_each('(SELECT 1)')} FROM products) t WHERE EXISTS (SELECT 1 FROM "
        f"(SELECT p.* FROM products p) t WHERE {_only_chain('t.')})",
    ],
    ids=["dup-after-star", "dups-after-star", "constants-after-star", "inner-star", "inner-tstar"],
)
def test_validator_binds_qualified_names_to_the_column_a_star_brings(sql: str):
    """SQLite 给派生表重名的列从第二个起改名（不分大小写，先到先得）：(SELECT *, (SELECT 1) AS price …) t 的 t.price
    是 products.price。第 8 轮按显式的那列停在这一层（估算 324～334 放行，第 8 轮之前拒绝）；里层是纯 SELECT *
    派生表时估算越过它，读成外层 t 的 (SELECT 1)（估算 323 放行，各版本都漏）。实际都是编译 0.43 秒、466 万条指令、
    478 MB。"""
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


# 外层派生表 t 的列都是 (SELECT 1)。里层 t 的 cost 只有 (p.cost COLLATE binary) 这一列（没起别名，SQLite 照样叫它
# cost）；t.c2 = 1 把 p.cost 代入成常量，t.cost 也就成了常量
_COLLATE_INNER = (
    "(SELECT p.price, (p.cost COLLATE binary), p.cost AS c2, "
    + ", ".join(f"p.{name}" for name in _PRODUCT_ONLY[2:])
    + " FROM products p) t"
)
_COLLATE_LINKS = "t.c2 = 1 AND t.price = t.c2 AND " + _only_chain("t.", tuple(_PRODUCT_ONLY[1:]), seed="")
# 外层派生表 t 的一列（名字填进 {0}）：20 份 799 个节点，展开后约 1.6 万个节点
_WIDE_OUTER = (
    f"(SELECT {'+'.join(['x.k'] * 20)} AS {{0}} FROM (SELECT {_group_chain('id', 400)} AS k FROM products) x) t"
)
_QUOTED_NULL = '"null"'


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT 1 FROM (SELECT {_as_each('(SELECT 1)', tuple(_PRODUCT_ONLY + ['c2']))} FROM products) t "
        f"WHERE EXISTS (SELECT 1 FROM {_COLLATE_INNER} WHERE {_COLLATE_LINKS})",
        # (NULL)、NULL COLLATE x、(CURRENT_DATE) 这一列 SQLite 按原文起名（"(NULL)"），t."null" 要往外层找
        f"SELECT 1 FROM {_WIDE_OUTER.format(_QUOTED_NULL)} WHERE EXISTS (SELECT 1 FROM "
        f"(SELECT (NULL) FROM products) t WHERE {_group_chain('t.' + _QUOTED_NULL, 100)} > 0)",
        f"SELECT 1 FROM {_WIDE_OUTER.format(_QUOTED_NULL)} WHERE EXISTS (SELECT 1 FROM "
        f"(SELECT NULL COLLATE binary FROM products) t WHERE {_group_chain('t.' + _QUOTED_NULL, 100)} > 0)",
        f"SELECT 1 FROM {_WIDE_OUTER.format('current_date')} WHERE EXISTS (SELECT 1 FROM "
        f"(SELECT (CURRENT_DATE) FROM products) t WHERE {_group_chain('t.current_date', 100)} > 0)",
    ],
    ids=["collate-column", "parenthesized-null", "null-collate", "parenthesized-current-date"],
)
def test_validator_names_unaliased_derived_columns_like_sqlite(sql: str):
    """派生表里没起别名的列，SQLite 去掉括号和 COLLATE 之后是一个列名就叫这个列名，否则按原文起名。以前
    (p.cost COLLATE binary) 当成没名字，t.cost 越过里层读成外层 t 的 (SELECT 1)（估算 2.3 万放行，第 8 轮之前拒绝，
    实际 117 万条指令、148 MB）；(NULL) 当成叫 null，t."null" 停在里层（估算 3.3 万放行，第 8 轮之前拒绝，实际
    外层那一列复制 100 份：160 万条指令、195 MB）。"""
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


def test_validator_does_not_assume_a_star_brings_every_model_column():
    """库是旧版模型建的时候，表里可能比模型少几列（本仓库 tests/test_api.db 的 products 就没有 min_stock_level 等
    5 列）：那时 (SELECT * FROM products) t 没有 min_stock_level，SQLite 往外层找到外层派生表 t 那一列，每处引用复制
    一份约 1.6 万个节点（这样的库上编译 0.20 秒、160 万条指令、195 MB；正常的库上 221 条指令）。* 展开的列不能当成
    这一层一定有，外层同名派生表的读法也要算上。"""
    sql = (
        f"SELECT 1 FROM {_WIDE_OUTER.format('min_stock_level')} WHERE EXISTS (SELECT 1 FROM (SELECT * FROM products) t "
        f"WHERE {_group_chain('t.min_stock_level', 100)} > 0)"
    )
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


def test_estimator_reads_a_duplicate_column_name_as_the_first_column():
    """SQLite 给重名的列从第二个起改名（不分大小写）：(SELECT 1 AS price, 大表达式 AS PRICE …) t 的 t.price 是 1。"""
    refs, big = _group_chain("t.price", 50), _group_chain("1", 400)
    assert _estimate(f"SELECT {refs} FROM (SELECT 1 AS price, {big} AS PRICE FROM products) t") < 2000
    assert _estimate(f"SELECT {refs} FROM (SELECT {big} AS price, 1 AS PRICE FROM products) t") > 50_000


@pytest.mark.parametrize(
    "sql",
    [
        # 模型常写的 SELECT * 派生表
        "SELECT * FROM (SELECT * FROM products WHERE is_active = 1) t WHERE t.price > 100 "
        "ORDER BY t.price DESC LIMIT 10",
        "SELECT t.name, t.price FROM (SELECT p.* FROM products p JOIN inventories i ON i.product_id = p.id "
        "WHERE i.quantity < p.min_stock_level) t",
        "SELECT * FROM (SELECT p.*, i.quantity FROM products p JOIN inventories i ON i.product_id = p.id) t "
        "WHERE t.quantity < t.min_stock_level ORDER BY t.quantity",
        "SELECT * FROM products p JOIN inventories i ON i.product_id = p.id ORDER BY 3",
        "SELECT t.name, s.sold FROM (SELECT * FROM products WHERE is_active = 1) t JOIN (SELECT product_id AS id, "
        "SUM(quantity) AS sold FROM sales_orders GROUP BY product_id) s USING (id) ORDER BY s.sold DESC",
        "SELECT * FROM (SELECT * FROM inventories WHERE quantity > 0) t NATURAL JOIN (SELECT id AS warehouse_id, "
        "name AS warehouse_name FROM warehouses) w",
        "SELECT * FROM (SELECT * FROM products WHERE price > 100 UNION ALL SELECT * FROM products "
        "WHERE is_active = 0) t ORDER BY t.price",
        "SELECT t.name FROM (SELECT (name COLLATE NOCASE), price FROM products) t WHERE t.price > 100 ORDER BY t.name",
    ],
    ids=[
        "filtered-star", "tstar-low-stock", "tstar-plus-column", "join-star-order-by-number", "using-star",
        "natural-star", "union-star", "collate-column",
    ],
)
def test_validator_accepts_derived_tables_built_with_star(sql: str):
    assert _estimate(sql) < 1000
    assert NLToSQLService.validate_sql(sql, max_rows=10).endswith("LIMIT 10")


def test_validator_keeps_constant_columns_named_before_a_star():
    """显式的常量列在 * 前面：t.price 就是 1，SQLite 编译时整条链都折成常量（实际 28 条指令）。"""
    sql = f"SELECT 1 FROM (SELECT {_as_each('1')}, * FROM products) t WHERE {_only_chain('t.')}"
    assert NLToSQLService.validate_sql(sql, max_rows=10).endswith("LIMIT 10")


# UNION ALL 派生表 t 的一段从 * 起 SQLite 里的列序号和模型对不上，第二段的大表达式（10 份 799 个节点）在 SQLite 里
# 对上 t 的这一列，按模型的位置对上的是 1。(列, 派生表)
_X400 = f"(SELECT {_group_chain('id', 400)} AS k FROM products) x"
_K10 = "+".join(["x.k"] * 10)
_UNION_SHIFTS = {
    # * 不含 USING 右表的 id（比模型少一列），第二段按 SQLite 的列数写
    "using-star": (
        "t.product_id",
        f"SELECT * FROM products p JOIN inventories i USING (id) UNION ALL SELECT {', '.join(['1'] * 16)}, {_K10}, "
        f"{', '.join(['1'] * 6)} FROM {_X400}",
    ),
    # 两段各省掉一列、位置不同：按模型两段列数一样，中间错开一位
    "using-stars-same-width": (
        "t.sku",
        f"SELECT *, 1, 1, 1, 1 FROM inventories i JOIN products p USING (id) UNION ALL SELECT {', '.join(['1'] * 9)}, "
        f"{_K10}, * FROM warehouses w JOIN product_categories c USING (id) JOIN {_X400} ON 1 = 1",
    ),
    # 旧版模型建的库（products 只有 11 列，见上），第二段按库里的列数写
    "stale-star": (
        "t.price",
        f"SELECT * FROM products UNION ALL SELECT 1, 1, 1, 1, {_K10}, 1, 1, 1, 1, 1, 1 FROM {_X400}",
    ),
}


@pytest.mark.parametrize("nested", [False, True], ids=["flat", "nested"])
@pytest.mark.parametrize("case", list(_UNION_SHIFTS))
def test_validator_does_not_align_union_columns_after_a_star(case: str, nested: bool):
    """t 的这一列每处引用复制一份第二段的大表达式（复制 100 份：编译 0.08～0.1 秒、81 万条指令、99 MB；stale-star 是在
    那样的库上量的）。从 * 起各段的列按位置硬对齐的话读成 1（估算 3.4 万～3.7 万放行）；嵌套在外层同名派生表 t
    下面时以前各版本都放行（flat 的以前也拒绝）。"""
    column, union = _UNION_SHIFTS[case]
    sql = f"SELECT 1 FROM ({union}) t WHERE {_group_chain(column, 100)} > 0"
    if nested:  # 外层同名派生表 t 的这一列是 1
        sql = f"SELECT 1 FROM (SELECT 1 AS {column[2:]} FROM products) t WHERE EXISTS ({sql})"
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


def test_validator_stops_expanding_stars_at_the_column_cap(monkeypatch):
    """一段 SELECT 的 * 按模型展开到 MAX_SELECT_COLUMNS 列就不再往下展开、按太大拒绝（SQLite 一段 SELECT 最多
    2000 列）。不封顶的话几层 SELECT *, *, … 逐层相乘：4 层、每层 40 个 * 光估算就用掉 1.5 GB 以上（第 8 轮的代码
    每层 200 个 * 也是）。"""
    width = len(nl_module._orm_column_order()["sales_orders"])
    stars = ", ".join(["*"] * (nl_module.MAX_SELECT_COLUMNS // width + 1))
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(f"SELECT 1 FROM (SELECT {stars} FROM sales_orders) t", max_rows=10)

    monkeypatch.setattr(nl_module, "MAX_SELECT_COLUMNS", width + 1)
    assert NLToSQLService.validate_sql("SELECT 1 FROM (SELECT * FROM sales_orders) t", max_rows=10).endswith("LIMIT 10")
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql("SELECT 1 FROM (SELECT *, * FROM sales_orders) t", max_rows=10)


def test_either_all_is_the_same_as_either_one_by_one():
    """派生表"最大的一列"的列引用一次并完（_either_all：几千列时逐个 either 要零点几秒），结果和逐个 either 一样：
    要求的名字都一样时取最大的次数，不一样就都挪进 maybe；同一个对象重复出现也一样。"""
    import functools
    import random

    rng = random.Random(9)
    for _ in range(2000):
        pool = [
            nl_module._Refs(
                {key: rng.randint(1, 3) for key in rng.sample("abcd", rng.choice([0, 1, 1, 2]))},
                {key: rng.randint(1, 3) for key in rng.sample("abcd", rng.choice([0, 1, 2]))},
                rng.random() < 0.3,
            )
            for _ in range(rng.randint(1, 4))
        ]
        refs = [rng.choice(pool) for _ in range(rng.randint(1, 6))]
        folded = functools.reduce(lambda acc, other: acc.either(other), refs[1:], refs[0])
        merged = nl_module._either_all(refs)
        assert (merged.need, merged.maybe, merged.subquery) == (folded.need, folded.maybe, folded.subquery)


# --- 第 10 轮：复审发现 ---


_ORDER_COLUMNS = list(nl_module._orm_column_order()["sales_orders"])  # id, order_code, …, updated_at（23 列）
_USING_STAR = "SELECT * FROM products p JOIN sales_orders q USING (id)"


def _order_chain(prefix: str = "t.", length: int = 10) -> str:
    """{prefix}distributor_id = 4 份 {prefix}order_code AND {prefix}product_id = 4 份 {prefix}distributor_id …（沿
    sales_orders 的列，长度 length；第一环的 order_code 是常量时 SQLite 逐环代入，长度 10 编译约 117 万条指令、390 MB）。"""
    columns = [f"{prefix}{name}" for name in _ORDER_COLUMNS[1:length + 2]]
    return " AND ".join(f"{column} = " + " + ".join([previous] * 4) for previous, column in zip(columns, columns[1:]))


def _seeded_union(first: str, seed: str = "1", operator: str = "UNION ALL", tail: int = 21) -> str:
    """复合派生表 t：第一段 first 的 * 在 SQLite 里不含 USING / NATURAL 右表的公共列（比估算器眼里少 1～3 列）；第二段
    p.* 之后先放种子，再按 SQLite 的位置接 sales_orders 的 tail 列。SQLite 里 t.order_code 是第二段的种子，估算器按
    模型的位置读成 s.order_code（普通列），整条链就没有种子了。"""
    second = ", ".join(f"s.{name}" for name in _ORDER_COLUMNS[1:tail + 1])
    return f"({first} {operator} SELECT p.*, {seed}, {second} FROM products p JOIN sales_orders s ON s.id = p.id) t"


# 旧版模型建的库（本仓库 tests/test_api.db：products 只有 id, name, sku, description, price, cost, category_id,
# image_url, is_active, created_at, updated_at 这 11 列）：第二段按库里的列数写，SQLite 里第 4 列叫 description，
# 读到的是第二段的常量 1；估算器按模型的位置读成第二段的 description（普通列）
_STALE_LINKS = ["description", "price", "cost", "category_id", "image_url", "is_active", "created_at", "updated_at"]
_STALE_UNION = (
    "(SELECT * FROM products UNION ALL SELECT id, name, sku, 1, name, sku, category_id, image_url, description, "
    "price, cost FROM products) t"
)


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT 1 FROM {_seeded_union(_USING_STAR)} WHERE {_order_chain()}",
        f"SELECT 1 FROM {_seeded_union(_USING_STAR)} WHERE {_order_chain(length=11)}",
        # NATURAL：公共列 id / created_at / updated_at 都省掉
        f"SELECT 1 FROM {_seeded_union('SELECT * FROM products p NATURAL JOIN sales_orders q', tail=19)} "
        f"WHERE {_order_chain()}",
        f"SELECT 1 FROM {_seeded_union('SELECT * FROM products p JOIN (SELECT * FROM sales_orders) q USING (id)')} "
        f"WHERE {_order_chain()}",
        f"SELECT 1 FROM {_seeded_union(_USING_STAR, seed='CAST(1 AS TEXT)')} WHERE {_order_chain()}",
        f"SELECT 1 FROM {_seeded_union(_USING_STAR, seed='CURRENT_DATE')} WHERE {_order_chain()}",
        # UNION / INTERSECT / EXCEPT 不展开，外层的条件下推进每一段，照样代入
        f"SELECT 1 FROM {_seeded_union(_USING_STAR, operator='UNION')} WHERE {_order_chain()}",
        f"SELECT 1 FROM {_seeded_union(_USING_STAR, operator='INTERSECT')} WHERE {_order_chain()}",
        f"SELECT 1 FROM {_seeded_union(_USING_STAR, operator='EXCEPT')} WHERE {_order_chain()}",
        # 复合派生表再和别的来源 NATURAL 连接
        "SELECT 1 FROM (SELECT order_code AS order_code, distributor_id AS dd FROM sales_orders) x NATURAL JOIN "
        f"{_seeded_union(_USING_STAR)} WHERE {_order_chain()}",
        "SELECT 1 FROM " + _STALE_UNION + " WHERE " + " AND ".join(
            f"t.{column} = " + " + ".join([f"t.{previous}"] * 8)
            for previous, column in zip(_STALE_LINKS, _STALE_LINKS[1:])
        ),
    ],
    ids=[
        "using", "using-len11", "natural", "using-derived-right", "cast-seed", "current-date-seed", "union",
        "intersect", "except", "natural-against-union", "stale-star",
    ],
)
def test_validator_reads_union_columns_after_a_shift_from_any_arm(sql: str):
    """复合派生表的一段从 * 起 SQLite 里的列序号和估算器对不上（USING / NATURAL 省掉的列、库里没有的列）时，第 10 轮之前
    只把那以后的规模放大、列引用照样按位置：别的段在前一列放的常量（种子）看不见，指数级的代入链估算 360～692 放行（第 9 轮
    之前拒绝）。实际编译：长度 10 约 117 万条指令、390 MB，长度 11 约 466 万条指令、1.7 秒、1.5 GB（服务里撞上 512 MiB 堆
    上限，同时在跑的别人的查询也跟着失败）；stale-star 在 tests/test_api.db 那样的库上 94 万条指令、607 MB。"""
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


def _seeded_from(seed_column: str, names: tuple = tuple(_PRODUCT_ONLY[1:])) -> str:
    """{seed_column} = 1 AND p.cost = 4 份 {seed_column} AND p.min_stock_level = 4 份 p.cost …（长度 10）。"""
    columns = [seed_column] + [f"p.{name}" for name in names]
    return f"{seed_column} = 1 AND " + " AND ".join(
        f"{column} = " + " + ".join([previous] * 4) for previous, column in zip(columns, columns[1:])
    )


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT 1 FROM (SELECT (SELECT 1) AS price) d JOIN products p ON 1 = 1 WHERE {_seeded_from('d.price')}",
        f"SELECT 1 FROM (SELECT (SELECT 1) AS price) d JOIN products p ON 1 = 1 "
        f"WHERE {_seeded_from('d.price', tuple(_PRODUCT_ONLY[1:]) + ('image_url',))}",
        f"SELECT 1 FROM (SELECT (SELECT 1) AS price FROM warehouses LIMIT 1) d JOIN products p ON 1 = 1 "
        f"WHERE {_seeded_from('d.price')}",
        f"SELECT 1 FROM (SELECT DISTINCT (SELECT 1) AS price FROM warehouses) d JOIN products p ON 1 = 1 "
        f"WHERE {_seeded_from('d.price')}",
        f"SELECT 1 FROM (SELECT (SELECT 1) AS price FROM warehouses GROUP BY 1) d JOIN products p ON 1 = 1 "
        f"WHERE {_seeded_from('d.price')}",
        f"SELECT 1 FROM (SELECT (SELECT 1) AS price) d JOIN products p USING (price) WHERE {_seeded_from('d.price')}",
        # 第 9 轮新放行的 * 写法：t 能展开，展开后 t.price 就是没展开的 d 的普通列
        "SELECT 1 FROM (SELECT * FROM (SELECT (SELECT 1) AS price) d JOIN products p USING (price)) t "
        f"WHERE {_only_chain('t.')}",
    ],
    ids=["no-from", "no-from-len11", "limit", "distinct", "group-by", "using", "star-over-using"],
)
def test_validator_reads_columns_of_derived_tables_sqlite_does_not_flatten_as_plain_columns(sql: str):
    """SQLite 不展开的派生表（没有 FROM、DISTINCT、GROUP BY 或聚合、和别的表连接时带 LIMIT 等）先算出来，外层引用它的列
    就是普通的列：d.price = 1 照样是种子，哪怕这一列是 (SELECT 1)。以前按展开读成子查询，子查询不代入，整条链不算（各版本
    估算 224～341 放行；实际长度 10 编译 0.41 秒、326 万条指令、445 MB，长度 11 是 1305 万条指令、1.7 秒、1.8 GB，服务里
    撞上 512 MiB 堆上限）。"""
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


_SOLD_TOTAL = "(SELECT product_id, SUM(quantity) AS total FROM sales_orders GROUP BY product_id) s"
_STOCK_OF = "(SELECT SUM(i.quantity) FROM inventories i WHERE i.product_id = p.id)"
_STOCK_BY_ID = "(SELECT product_id AS id, SUM(quantity) AS stock FROM inventories GROUP BY product_id) s"


@pytest.mark.parametrize(
    "sql",
    [
        # 同一张表的两段 SELECT *，各自过滤
        "SELECT * FROM (SELECT * FROM products WHERE price > 100 UNION ALL SELECT * FROM products "
        "WHERE is_active = 0) t WHERE t.price = t.cost AND t.min_stock_level = t.category_id AND t.is_active = 1 "
        "ORDER BY t.price",
        "SELECT * FROM (SELECT *, 1 AS src FROM products WHERE price > 100 UNION ALL SELECT *, 2 FROM products "
        "WHERE price <= 100) t WHERE t.src = 1 AND t.price = t.cost",
        "SELECT * FROM (SELECT * FROM inventories WHERE warehouse_id = 1 UNION ALL SELECT * FROM inventories "
        "WHERE warehouse_id = 2) t WHERE t.quantity = t.reserved_quantity AND t.product_id = 3",
        # UNION 的一段里有 USING 连接
        "SELECT * FROM (SELECT * FROM products p JOIN inventories i USING (id) UNION ALL SELECT * FROM products p "
        "JOIN inventories i USING (id)) t ORDER BY t.quantity",
        f"SELECT * FROM (SELECT * FROM products p JOIN {_STOCK_BY_ID} USING (id) WHERE p.is_active = 1 UNION ALL "
        f"SELECT * FROM products p JOIN {_STOCK_BY_ID} USING (id) WHERE p.is_active = 0) t "
        "WHERE t.stock = t.min_stock_level AND t.category_id = 2 ORDER BY t.stock",
        f"SELECT t.name, t.stock FROM (SELECT p.name, s.stock FROM products p JOIN {_STOCK_BY_ID} USING (id) "
        "UNION ALL SELECT w.name, 0 FROM warehouses w) t WHERE t.stock = 0",
        # 不展开的派生表：GROUP BY、LIMIT、DISTINCT
        f"SELECT p.name, s.total FROM products p JOIN {_SOLD_TOTAL} ON s.product_id = p.id WHERE s.total > 10 "
        "ORDER BY s.total DESC",
        f"SELECT p.name, s.total FROM products p JOIN {_SOLD_TOTAL} ON s.product_id = p.id "
        "WHERE s.total = p.min_stock_level",
        "SELECT t.name, i.quantity FROM (SELECT * FROM products ORDER BY price DESC LIMIT 10) t JOIN inventories i "
        "ON i.product_id = t.id WHERE i.quantity = 0",
        "SELECT d.category_id, c.name FROM (SELECT DISTINCT category_id FROM products WHERE is_active = 1) d "
        "JOIN product_categories c ON c.id = d.category_id WHERE d.category_id = 3",
        # 派生表里有标量子查询的列，按等式过滤
        f"SELECT * FROM (SELECT p.id, p.name, {_STOCK_OF} AS stock FROM products p) t WHERE t.stock = 0",
        f"SELECT * FROM (SELECT p.*, {_STOCK_OF} AS stock FROM products p) t WHERE t.stock = t.min_stock_level",
        f"SELECT * FROM (SELECT p.id, p.name, {_STOCK_OF} AS stock FROM products p ORDER BY stock LIMIT 10) t "
        "WHERE t.stock = 0 AND t.id = 5",
        # 各段对不准的地方一样：别名、ON 条件、LEFT 这类词不影响 * 省掉哪几列；派生表、复合查询的 * 和直接写表的 * 一样
        "SELECT * FROM (SELECT * FROM products p JOIN inventories i USING (id) WHERE i.quantity > 0 UNION ALL "
        "SELECT * FROM products p2 JOIN inventories i2 USING (id) WHERE i2.quantity = 0) t "
        "WHERE t.price = t.cost AND t.quantity = t.reserved_quantity",
        "SELECT * FROM (SELECT * FROM products JOIN inventories USING (id) UNION ALL SELECT * FROM products "
        "LEFT JOIN inventories USING (id)) t WHERE t.price = t.cost AND t.quantity = t.reserved_quantity",
        "SELECT * FROM (SELECT * FROM (SELECT * FROM products WHERE price > 10) a JOIN inventories USING (id) "
        "UNION ALL SELECT * FROM (SELECT * FROM products WHERE price <= 10) b JOIN inventories USING (id)) t "
        "WHERE t.price = t.cost AND t.quantity = t.reserved_quantity",
        "SELECT * FROM (SELECT * FROM (SELECT * FROM products WHERE is_active = 1) a UNION ALL SELECT * FROM products "
        "WHERE is_active = 0) t WHERE t.price = t.cost AND t.min_stock_level = 5",
        "SELECT * FROM (SELECT * FROM (SELECT * FROM products WHERE price > 1 UNION ALL SELECT * FROM products "
        "WHERE price <= 1) a UNION ALL SELECT * FROM products) t WHERE t.price = t.cost",
    ],
    ids=[
        "same-table-stars", "same-table-stars-const-column", "same-table-stars-three-filters",
        "using-in-arms", "using-derived-in-arms", "using-explicit-arm", "group-by-joined", "group-by-equality",
        "limit-joined", "distinct-joined", "scalar-column-eq", "scalar-column-eq-column", "scalar-column-limit",
        "using-arms-other-aliases", "using-arms-left-join", "using-arms-derived-filters", "derived-star-arm",
        "union-of-union-arm",
    ],
)
def test_validator_accepts_unions_and_derived_tables_sqlite_lines_up(sql: str):
    assert _estimate(sql) < 2000
    assert NLToSQLService.validate_sql(sql, max_rows=10).endswith("LIMIT 10")


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT 1 FROM (SELECT (SELECT 1) AS price FROM warehouses) d JOIN products p ON 1 = 1 "
        f"WHERE {_seeded_from('d.price')}",
        # 第 7、8 轮的两个对照：内层派生表 t 的列遮住外层的 products t、显式列在 * 前面遮住 * 里的同名列
        f"SELECT 1 FROM products t WHERE EXISTS (SELECT 1 FROM {_subquery_columns()} WHERE {_T_CHAIN})",
        f"SELECT 1 FROM (SELECT {_PLAIN_ONLY} FROM products) t WHERE EXISTS (SELECT 1 FROM "
        f"(SELECT {_as_each('(SELECT 1)')}, * FROM products) t WHERE {_only_chain('t.')})",
    ],
    ids=["flattened-from-warehouses", "inner-derived-shadows-outer-table", "explicit-before-star"],
)
def test_validator_rejects_chains_through_scalar_subquery_columns_even_if_sqlite_flattens(sql: str):
    """已知的误拦：这几张派生表 SQLite 会展开，(SELECT 1) 不代入（实际 249～419 条指令）。展不展开要看派生表和外层查询的
    十几条限制（外层的窗口函数、LEFT JOIN、DISTINCT，外层自己被展开后的位置……），估算一律也按先算好的一列读（见
    _as_stored），不再细分。只有每一列都是 (SELECT 1)、再拿它连成代入链的人造查询才会碰到。"""
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


_AVAILABLE_OF = (
    "(SELECT COALESCE(SUM(i.quantity - i.reserved_quantity), 0) FROM inventories i JOIN warehouses w "
    "ON w.id = i.warehouse_id WHERE i.product_id = p.id AND w.is_active = 1)"
)
_SOLD_OF = (
    "(SELECT COALESCE(SUM(s.quantity), 0) FROM sales_orders s WHERE s.product_id = p.id "
    "AND s.status <> 'cancelled' AND s.created_at >= DATE('now', '-30 day'))"
)


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT * FROM (SELECT p.id, p.name, {_AVAILABLE_OF} AS stock, {_SOLD_OF} AS sold FROM products p) t "
        "WHERE t.stock = 0 AND t.sold = t.stock",
        f"SELECT * FROM (SELECT p.*, {_AVAILABLE_OF} AS stock, {_SOLD_OF} AS sold FROM products p) t "
        "WHERE t.stock = 0 AND t.sold = t.stock AND t.min_stock_level = t.sold ORDER BY t.name",
        f"SELECT * FROM (SELECT p.*, {_AVAILABLE_OF} AS stock FROM products p) t "
        "WHERE t.stock = 0 AND t.min_stock_level = t.stock",
        f"SELECT * FROM (SELECT p.*, {_AVAILABLE_OF} AS stock, {_SOLD_OF} AS sold FROM products p) t "
        "WHERE t.stock = 10 AND t.sold = t.stock * 2 AND t.min_stock_level = t.sold / 2 AND t.category_id = 3",
    ],
    ids=["two-columns", "three-columns", "plain-column", "in-expressions"],
)
def test_validator_accepts_scalar_subquery_columns_bound_to_a_constant_and_compared(sql: str):
    """派生表里带子查询的列先绑定常量，再和别的列相等（实际 111～202 条指令）：按先算好的一列读时代入的是那个常量，
    不是子查询（见 equality）；按子查询的规模算的话估算 2.8 万～9.4 万，两条被误拦、两条贴近上限。"""
    assert _estimate(sql) < 20_000
    assert NLToSQLService.validate_sql(sql, max_rows=10).endswith("LIMIT 10")


# --- 第 10 轮复审之后：库里的列顺序和模型不同 ---


# 旧版模型建的库（tests/test_api.db 那样 products 只有 11 列）用 ALTER TABLE ADD COLUMN 补齐模型的列时，补的列排在
# 最后；sales_orders 照 migrations/add_delivery_person.sql 补 delivery_person_id 也一样。SELECT * 按库里的顺序展开
_PRODUCT_MODEL_ORDER = list(nl_module._orm_column_order()["products"])
_PRODUCT_ADDED_LATER = ["part_number", "engine_model", "manufacturer", "unit", "min_stock_level"]
_PRODUCT_EVOLVED_ORDER = [
    name for name in _PRODUCT_MODEL_ORDER if name not in _PRODUCT_ADDED_LATER
] + _PRODUCT_ADDED_LATER
_ORDER_EVOLVED_ORDER = [name for name in _ORDER_COLUMNS if name != "delivery_person_id"] + ["delivery_person_id"]


def _times4_chain(names: list) -> str:
    """t.b = 4 份 t.a AND t.c = 4 份 t.b …：第一个名字是常量时 SQLite 逐环代入，指数级膨胀。"""
    return " AND ".join(f"t.{b} = " + " + ".join([f"t.{a}"] * 4) for a, b in zip(names, names[1:]))


def _model_ordered_arm(model: list, alias: str, constant_at: int = -1) -> str:
    """按模型的顺序一一写出 alias 的每一列；第 constant_at 列换成常量 1。"""
    return ", ".join("1" if index == constant_at else f"{alias}.{name}" for index, name in enumerate(model))


def _star_first(table: str, model: list, evolved: list, links: list, alias: str, operator: str = "UNION ALL") -> str:
    """第一段 SELECT * FROM table（SQLite 按库里的顺序，复合查询的列名也取这一段），第二段按模型的顺序写、在库里
    links[0] 的位置放常量 1：SQLite 里 t.{links[0]} 读到第二段的常量。"""
    arm = _model_ordered_arm(model, alias, evolved.index(links[0]))
    union = f"SELECT * FROM {table} {operator} SELECT {arm} FROM {table} {alias}"
    return f"SELECT 1 FROM ({union}) t WHERE {_times4_chain(links)}"


def _star_later(table: str, model: list, evolved: list, links: list, aliases: list, star: str) -> str:
    """前几段按模型的顺序写（列名取第一段），最后一段 SELECT * 在自己的 WHERE 里把库里 links[0] 那个位置的列绑定成 1：
    外层的条件下推进每一段，SQLite 里 t.{links[0]} 在最后一段读到的就是那个常量。"""
    seed = evolved[model.index(links[0])]
    arms = [f"SELECT {_model_ordered_arm(model, alias)} FROM {table} {alias}" for alias in aliases]
    union = " UNION ALL ".join(arms + [f"SELECT * FROM {table} {star} WHERE {star}.{seed} = 1"])
    return f"SELECT 1 FROM ({union}) t WHERE {_times4_chain(links)}"


_PRODUCT_STAR_FIRST_LINKS = [
    "description", "price", "cost", "category_id", "image_url", "is_active", "created_at", "updated_at",
    "engine_model", "manufacturer", "unit",
]
_PRODUCT_STAR_LATER_LINKS = [
    "part_number", "engine_model", "manufacturer", "unit", "min_stock_level", "price", "cost", "category_id",
    "image_url", "is_active", "created_at",
]
_ORDER_STAR_FIRST_LINKS = [
    "delivery_date", "completed_at", "user_id", "notes", "wave_id", "shipment_id", "delivery_address",
    "delivery_lat", "delivery_lng", "order_date", "created_at",
]
_ORDER_STAR_LATER_LINKS = ["delivery_person_id"] + _ORDER_STAR_FIRST_LINKS[1:]
_PRODUCTS_EVOLVED = ("products", _PRODUCT_MODEL_ORDER, _PRODUCT_EVOLVED_ORDER)
_ORDERS_EVOLVED = ("sales_orders", _ORDER_COLUMNS, _ORDER_EVOLVED_ORDER)


@pytest.mark.parametrize(
    "sql",
    [
        _star_first(*_PRODUCTS_EVOLVED, _PRODUCT_STAR_FIRST_LINKS, "p2"),
        _star_first(*_PRODUCTS_EVOLVED, _PRODUCT_STAR_FIRST_LINKS, "p2", operator="UNION"),
        _star_first(*_PRODUCTS_EVOLVED, _PRODUCT_STAR_FIRST_LINKS, "p2", operator="INTERSECT"),
        _star_first(*_PRODUCTS_EVOLVED, _PRODUCT_STAR_FIRST_LINKS, "p2", operator="EXCEPT"),
        _star_first(*_ORDERS_EVOLVED, _ORDER_STAR_FIRST_LINKS, "s2"),
        _star_later(*_PRODUCTS_EVOLVED, _PRODUCT_STAR_LATER_LINKS, ["p2"], "p3"),
        _star_later(*_PRODUCTS_EVOLVED, _PRODUCT_STAR_LATER_LINKS, ["p2", "p4"], "p3"),
        _star_later(*_ORDERS_EVOLVED, _ORDER_STAR_LATER_LINKS, ["s2"], "s3"),
    ],
    ids=[
        "star-first", "star-first-union", "star-first-intersect", "star-first-except", "star-first-sales",
        "star-later", "star-later-three-arms", "star-later-sales",
    ],
)
def test_validator_does_not_assume_the_db_keeps_the_model_column_order(sql: str):
    """一段 SELECT *、一段按模型一样宽的显式列，第 10 轮当成两段对齐（库里的表只会比模型少列、顺序不变），列引用按模型的
    位置读：t.description 读成另一段的普通列，种子看不见，估算 274～1,023 放行（star-first 那几条第 9 轮之前拒绝，
    star-later 那几条一直放行）。库里的顺序和模型不同时（旧库用 ALTER TABLE 补的列排在最后），SQLite 按库里的位置读到
    常量：长度 10 实际编译约 117 万～466 万条指令、0.4 秒、390～500 MB，长度 11 撞上 512 MiB 堆上限。"""
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


@pytest.mark.parametrize(
    "sql",
    [
        # 第一段用 ON 不用 USING，sales_orders 的 * 对着第二段的显式列（库里的顺序和模型一样时实际 407 条指令）
        f"SELECT 1 FROM {_seeded_union('SELECT * FROM products p JOIN sales_orders q ON q.id = p.id', tail=22)} "
        f"WHERE {_order_chain()}",
        "SELECT * FROM (SELECT * FROM warehouses UNION ALL SELECT id, name, code, location, capacity, current_usage, "
        "manager_name, phone, lat, lng, is_active, created_at FROM warehouses) t WHERE t.capacity = t.current_usage",
        "SELECT * FROM (SELECT * FROM inventories WHERE quantity > 0 UNION ALL SELECT id, product_id, warehouse_id, 0, "
        "reserved_quantity, location_code, created_at, updated_at FROM inventories) t "
        "WHERE t.quantity = t.reserved_quantity AND t.product_id = 3",
    ],
    ids=["on-control", "star-and-explicit-arms", "star-and-explicit-arms-const"],
)
def test_validator_does_not_line_up_a_star_arm_with_explicit_columns(sql: str):
    """已知的误拦（第 9 轮之前也拒绝）：库里的列顺序和模型一样时这几条两段对得上，但估算器看不到库里的顺序，一段 *、
    一段显式列时各段那以后的列引用一律并在一起（见 test_validator_does_not_assume_the_db_keeps_the_model_column_order）。"""
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        NLToSQLService.validate_sql(sql, max_rows=10)


def test_either_of_the_same_refs_returns_it_without_copying():
    """_Refs 建好之后不再修改：同一个对象 either 自己直接返回它。复合查询的列引用并在一起以后，外层派生表里每个重名的列
    都要和同一个对象 either 一次，每次复制几百个名字时一条 5000 字符的查询校验要 0.6 秒（第 10 轮复审）。"""
    refs = nl_module._Refs({"a": 2}, {"b": 1}, False)
    assert refs.either(refs) is refs
    merged = refs.either(nl_module._Refs({"a": 1}, {"c": 3}, False))
    assert merged is not refs
    assert (merged.need, merged.maybe, merged.subquery) == ({"a": 2}, {"b": 1, "c": 3}, False)
