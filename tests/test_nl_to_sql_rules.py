"""NL-to-SQL 校验规则的补充测试。

覆盖第四轮复核的几处规则：LIKE 模式后面的 COLLATE、printf、IS [NOT] DISTINCT FROM、
|| 拼接的计数方式、MySQL 的 TRUNCATE / FIELD / SUBSTRING_INDEX。每处都有攻击写法和业务写法。
"""

import asyncio
import itertools
import os
import sqlite3
import sys
import time
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

BACKEND_PATH = Path(__file__).resolve().parents[1] / "src" / "Backend"
if str(BACKEND_PATH) not in sys.path:
    sys.path.insert(0, str(BACKEND_PATH))

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("SECRET_KEY", "test-secret-key")

from app.services.nl_to_sql_service import NLToSQLService, UnsafeSQLQueryError  # noqa: E402


def _validate(sql: str) -> str:
    return NLToSQLService.validate_sql(sql, max_rows=10)


class FakeDify:
    def __init__(self, answer: str):
        self.answer = answer

    async def generate_sql(self, **_: object) -> str:
        return self.answer


def _make_db() -> Session:
    """内存 SQLite：products / inventories。查询在线程池里执行，所以用 StaticPool 共用一个连接。"""
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE products (id INTEGER PRIMARY KEY, name TEXT, sku TEXT, price REAL)"))
        connection.execute(
            text("CREATE TABLE inventories (id INTEGER PRIMARY KEY, product_id INTEGER, quantity INTEGER)")
        )
        connection.execute(
            text(
                "INSERT INTO products (id, name, sku, price) VALUES "
                "(1, 'Oil Filter', 'OF-001', 85.0), (2, 'Fuel Filter', 'FF-001', 66.0), (3, 'Gasket', NULL, 230.0)"
            )
        )
        connection.execute(text("INSERT INTO inventories (product_id, quantity) VALUES (1, 5), (2, 0)"))
    return sessionmaker(bind=engine)()


def _run(sql: str):
    """走完整链路：校验 + 带 SQLite 执行期上限的执行。"""
    db = _make_db()
    try:
        return asyncio.run(
            NLToSQLService().query(
                question="帮我查一下", db=db, dify_service=FakeDify(sql), user_id="1", max_rows=10
            )
        )
    finally:
        db.close()


def _like_patterns(sql: str) -> set:
    """在内存 SQLite 上执行 sql，返回 SQLite 实际交给 like() 的全部模式（like() 换成只记录的函数）。"""
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("CREATE TABLE products (id INTEGER PRIMARY KEY, name TEXT, sku TEXT, price REAL)")
        connection.execute("INSERT INTO products VALUES (1, 'Filter-XYZ', 'Filter%', 1.0), (2, 'abc', 'a_c', 2.0)")
        seen = []
        connection.create_function("like", 2, lambda pattern, value: seen.append(pattern) or 0)
        connection.create_function("like", 3, lambda pattern, value, escape: seen.append(pattern) or 0)
        connection.execute(sql).fetchall()
        return set(seen)
    finally:
        connection.close()


def _fanout(levels: int, refs: int, leaf: str = "id") -> str:
    """每层把内层的列引用 refs 次再包一层派生表（SQLite 编译时按引用复制表达式）。"""
    sql = f"SELECT {leaf} AS c FROM products"
    for level in range(levels):
        sql = f"SELECT {' + '.join(['c'] * refs)} AS c FROM ({sql}) AS t{level}"
    return sql


# ==================== 1. LIKE 模式后面的 COLLATE ====================

_WHERE = "SELECT name FROM products WHERE "


# COLLATE 比 || + - * / & | << < 都结合得紧：'' COLLATE binary || sku 的模式是 '' || sku（列数据）
@pytest.mark.parametrize(
    "sql",
    [
        _WHERE + "name LIKE '' COLLATE binary || sku",
        _WHERE + "name NOT LIKE '' COLLATE binary || sku",
        _WHERE + "name LIKE '%' COLLATE nocase || sku || '%'",
        _WHERE + "name LIKE '' COLLATE \"binary\" || sku",
        _WHERE + "name LIKE '' COLLATE 'binary' || sku",
        _WHERE + "name LIKE '' COLLATE `binary` || sku",
        _WHERE + "name LIKE '' COLLATE rtrim || (SELECT MAX(sku) FROM products)",
        _WHERE + "name LIKE '' COLLATE binary || CAST(id AS TEXT)",
        _WHERE + "name LIKE '' COLLATE binary COLLATE nocase || sku",
        _WHERE + "name LIKE 'it''s' COLLATE binary || sku",
        _WHERE + "name LIKE '1' COLLATE binary + id",
        _WHERE + "name LIKE 'a' COLLATE binary < sku",
        _WHERE + "name LIKE '0' COLLATE binary | id",
        _WHERE + "name LIKE '' COLLATE utf8mb4_bin || sku",
        # 绕过 2 个 % / 64 字节的上限：算出来的模式有 61 个 %
        _WHERE + "name LIKE '%' COLLATE binary || format('%.*c', 60, '%')",
        "SELECT CASE WHEN name LIKE '' COLLATE binary || sku THEN 1 ELSE 0 END AS m FROM products",
        "SELECT p.name FROM products p JOIN inventories i ON p.name LIKE '' COLLATE binary || p.sku",
        "SELECT sku FROM products GROUP BY sku HAVING MAX(name) LIKE '%' COLLATE binary || MAX(sku) || '%'",
        "SELECT name FROM products p WHERE EXISTS "
        "(SELECT 1 FROM products q WHERE q.name LIKE '' COLLATE nocase || p.sku)",
        "SELECT name LIKE '' COLLATE binary || sku AS m FROM products",
        # COLLATE 后面没有排序规则名：不是合法写法，也不能被当成"后面什么都没有"
        _WHERE + "name LIKE '' COLLATE (sku) || 'x'",
    ],
)
def test_like_pattern_cannot_be_extended_after_collate(sql: str):
    with pytest.raises(UnsafeSQLQueryError, match="LIKE 模式后面不能再拼接"):
        _validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        _WHERE + "name LIKE '%filter%' COLLATE NOCASE",
        _WHERE + "name LIKE '%filter%' COLLATE NOCASE AND id > 1",
        _WHERE + "(name LIKE 'a%' COLLATE binary) OR sku LIKE 'b%'",
        _WHERE + "name LIKE '%filter%' COLLATE nocase ESCAPE '!'",
        _WHERE + "name LIKE 'A!_%' ESCAPE '!' OR name LIKE 'A-0%'",
        "SELECT CASE WHEN name LIKE '%filter%' COLLATE nocase THEN '滤清器' ELSE '其他' END AS kind FROM products",
    ],
)
def test_like_with_collate_is_still_accepted_and_pattern_stays_the_literal(sql: str):
    safe = _validate(sql)
    literals = {"%filter%", "a%", "b%", "A!_%", "A-0%"}
    patterns = _like_patterns(safe)
    assert patterns and patterns <= literals


def test_like_with_collate_runs_end_to_end():
    result = _run("SELECT name FROM products WHERE name LIKE '%FILTER%' COLLATE NOCASE ORDER BY id")
    assert [row["name"] for row in result["rows"]] == ["Oil Filter", "Fuel Filter"]


_COLLATE_PARTS = ["", "COLLATE binary", "COLLATE nocase", 'COLLATE "rtrim"', "COLLATE 'binary'", "ESCAPE '!'"]
_OPERATOR_PARTS = ["", "||", "+", "-", "*", "/", "<", ">=", "|", "&", "<<", "=", "AND", "OR", "IS", "NOT"]
_OPERAND_PARTS = ["", "sku", "'x'", "1", "(sku)", "NULL", "CAST(id AS TEXT)"]


def test_accepted_like_statements_never_hand_sqlite_a_computed_pattern():
    """小规模穷举：模式常量后面接 0~2 个 COLLATE/ESCAPE、一个运算符、一个操作数。

    凡是校验通过、SQLite 能执行的语句，SQLite 收到的模式都必须正好是那个常量。
    """
    contexts = [
        "SELECT id FROM products WHERE name LIKE '%a' {}",
        "SELECT CASE WHEN name NOT LIKE '%a' {} THEN 1 ELSE 0 END AS m FROM products",
    ]
    executed = 0
    for context, first, second, operator, operand in itertools.product(
        contexts, _COLLATE_PARTS, _COLLATE_PARTS, _OPERATOR_PARTS, _OPERAND_PARTS
    ):
        sql = context.format(" ".join(part for part in (first, second, operator, operand) if part))
        try:
            safe = _validate(sql)
        except UnsafeSQLQueryError:
            continue
        try:
            patterns = _like_patterns(safe)
        except sqlite3.Error:
            continue  # SQLite 自己就拒绝（语法错误、不存在的排序规则等）
        executed += 1
        assert patterns <= {"%a"}, (sql, patterns)
    assert executed > 1000  # COLLATE / ESCAPE / AND / OR 这些合法写法确实跑到了（现在是 2720 条）


# INSTR / LOCATE / POSITION / REPLACE / TRIM / SUBSTRING_INDEX 的常量参数要求整个参数只有一个
# 单引号常量，COLLATE 拼不进去（复核确认没有 LIKE 那样的漏洞，这里钉住）
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT instr(name, 'a' COLLATE binary || sku) AS t FROM products",
        "SELECT instr(name, 'a' COLLATE binary) AS t FROM products",
        "SELECT LOCATE('a' COLLATE utf8mb4_bin, name) AS t FROM products",
        "SELECT POSITION('a' COLLATE binary IN name) AS t FROM products",
        "SELECT REPLACE(name, 'a' COLLATE binary || sku, '') AS t FROM products",
        "SELECT REPLACE(name, 'a', '' COLLATE binary || sku) AS t FROM products",
        "SELECT ltrim(name, 'a' COLLATE binary || sku) AS t FROM products",
        "SELECT trim(name, '-' COLLATE nocase) AS t FROM products",
        "SELECT SUBSTRING_INDEX(name, '-' COLLATE utf8mb4_bin, 1) AS t FROM products",
    ],
)
def test_other_literal_arguments_cannot_be_extended_with_collate(sql: str):
    with pytest.raises(UnsafeSQLQueryError, match="单引号"):
        _validate(sql)


# ==================== 2. printf 和 format 是同一个函数 ====================

_Q29 = (
    "SELECT d.name, SUM(so.total_value) AS revenue, {f}('%.1f%%', 100.0 * SUM(so.total_value) / "
    "(SELECT SUM(total_value) FROM sales_orders)) AS share FROM sales_orders so JOIN distributors d "
    "ON d.id = so.distributor_id GROUP BY d.name ORDER BY revenue DESC"
)


@pytest.mark.parametrize(
    "template",
    [
        _Q29,
        "SELECT name, {f}('%05d', id) AS code FROM products",
        "SELECT {f}('%.*c', 300000000, 'x') AS s FROM products",
    ],
    ids=["share-percent", "zero-padded-code", "string-bomb"],
)
def test_printf_is_accepted_exactly_like_format(template: str):
    safe_format = _validate(template.format(f="format"))
    assert _validate(template.format(f="printf")) == safe_format.replace("format(", "printf(")


@pytest.mark.parametrize("refs", range(4, 17))
def test_printf_has_the_same_heavy_weight_as_format(refs: int):
    """三层派生表里每层引用 refs 次：printf 和 format 的结论（包括报错）必须完全一样。

    refs 取得密，是为了覆盖"算重函数就超限、不算就放行"的那一段（按现在的估算是 7~11）。
    """

    def verdict(function: str) -> str:
        try:
            _validate(_fanout(3, refs, f"length({function}('%.*c', 99990, sku))"))
            return "accepted"
        except UnsafeSQLQueryError as exc:
            return str(exc)

    assert verdict("printf") == verdict("format")


def test_printf_string_bomb_is_rejected_by_expansion_like_format():
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        _validate(_fanout(3, 16, "length(printf('%.*c', 99990, sku))"))


def test_printf_runs_and_its_string_bomb_is_capped_at_runtime():
    result = _run("SELECT name, printf('%05d', id) AS code FROM products ORDER BY id")
    assert [row["code"] for row in result["rows"]] == ["00001", "00002", "00003"]

    # 和 format 一样靠执行期的单值长度上限兜住：SQLite 立刻放弃，返回 NULL
    started = time.monotonic()
    result = _run("SELECT printf('%.*c', 300000000, 'x') AS s FROM products")
    assert time.monotonic() - started < 2
    assert result["rows"][0]["s"] is None


# ==================== 3. IS [NOT] DISTINCT FROM ====================

_Q39 = (
    "SELECT so.order_code, so.warehouse_id, i.warehouse_id AS stock_warehouse FROM sales_orders so "
    "JOIN inventories i ON i.product_id = so.product_id WHERE so.status = 'pending' "
    "AND so.warehouse_id IS DISTINCT FROM i.warehouse_id ORDER BY so.order_code"
)


@pytest.mark.parametrize(
    "sql",
    [
        _Q39,
        "SELECT name FROM products WHERE sku IS DISTINCT FROM 'OF-001'",
        "SELECT name FROM products WHERE sku IS NOT DISTINCT FROM NULL",
        "SELECT name FROM products WHERE price IS DISTINCT FROM 85.0 AND id > 1",
        "SELECT p.name FROM products p JOIN inventories i ON i.product_id IS NOT DISTINCT FROM p.id",
        "SELECT p.sku, COUNT(*) AS n FROM products p GROUP BY p.sku HAVING MAX(p.name) IS DISTINCT FROM 'x'",
        "SELECT p.name FROM products p ORDER BY p.sku IS DISTINCT FROM 'OF-001', p.name",
        "SELECT name FROM products p WHERE EXISTS (SELECT 1 FROM inventories i WHERE i.product_id = p.id "
        "AND i.quantity IS DISTINCT FROM 0)",
        # 加了括号的写法哪里都可以用，右边也可以是任意表达式
        "SELECT name, (sku IS DISTINCT FROM name) AS differs FROM products",
        "SELECT CASE WHEN (sku IS NOT DISTINCT FROM NULL) THEN '无 SKU' ELSE sku END AS s FROM products",
        "SELECT COALESCE(sku IS DISTINCT FROM UPPER(name), 0) AS f FROM products",
        "SELECT name FROM products WHERE NOT (sku IS DISTINCT FROM name || '')",
    ],
)
def test_is_distinct_from_is_accepted(sql: str):
    assert _validate(sql).endswith("LIMIT 10")


def test_is_distinct_from_runs_end_to_end():
    result = _run("SELECT name FROM products WHERE sku IS DISTINCT FROM 'OF-001' ORDER BY id")
    assert [row["name"] for row in result["rows"]] == ["Fuel Filter", "Gasket"]  # NULL 也算"不同"

    result = _run("SELECT p.name FROM products p JOIN inventories i ON i.product_id IS NOT DISTINCT FROM p.id")
    assert sorted(row["name"] for row in result["rows"]) == ["Fuel Filter", "Oil Filter"]


def _distinct_in_select_list(paren: bool) -> str:
    """SELECT 列表里不加括号的 IS DISTINCT FROM 会被展开估算当成 FROM 子句，后面那一列（800 个节点）
    不算进往外层复制的规模：两层各引用 50 次要复制 200 万个节点，估算只有 2 万（加括号时 790 万）。"""
    operator = "(1 IS DISTINCT FROM 1)" if paren else "1 IS DISTINCT FROM 1"
    inner = f"SELECT {operator} AS d, {'+'.join(['id'] * 400)} AS c FROM products"
    middle = f"SELECT {'+'.join(['c'] * 50)} AS c FROM ({inner}) AS t1"
    return f"SELECT {'+'.join(['c'] * 50)} AS c FROM ({middle}) AS t2"


def _distinct_hides_alias(paren: bool) -> str:
    """WHERE 里 FROM 后面的词会被展开估算当成表名不计数：在那里引用列别名 x（x 引用派生表的列 50 次），
    每处引用都要复制一份 x。45 处引用估算不到 4.8 万、在上限以内（加括号时 117 万）。"""
    operator = "(1 IS DISTINCT FROM x)" if paren else "1 IS DISTINCT FROM x"
    return (
        f"SELECT {'+'.join(['c'] * 50)} AS x FROM (SELECT {'+'.join(['id'] * 125)} AS c FROM products) t "
        "WHERE " + " OR ".join([operator] * 45)
    )


@pytest.mark.parametrize(
    "sql",
    [
        _distinct_in_select_list(paren=False),
        _distinct_hides_alias(paren=False),
        "SELECT name, sku IS DISTINCT FROM name AS differs FROM products",
        "SELECT CASE WHEN sku IS DISTINCT FROM 'x' THEN 1 ELSE 0 END AS f FROM products",
        # 不加括号时右边只能是 表.列、常量或 NULL：列别名、括号表达式、函数、负号都可能藏东西
        "SELECT name FROM products WHERE id IS DISTINCT FROM (" + "+".join(["id"] * 200) + ")",
        "SELECT name FROM products WHERE sku IS DISTINCT FROM name",
        "SELECT name FROM products WHERE sku IS DISTINCT FROM UPPER(name)",
        "SELECT name FROM products WHERE id IS DISTINCT FROM -id",
        'SELECT name FROM products WHERE sku IS DISTINCT FROM "name"',
        "SELECT name FROM products WHERE sku IS NOT DISTINCT FROM (SELECT MAX(sku) FROM products)",
    ],
    ids=[
        "select-list-hides-derived-column", "where-hides-alias", "select-list", "select-list-case",
        "parenthesised-operand", "bare-column", "function", "unary-minus", "double-quoted", "subquery",
    ],
)
def test_bare_is_distinct_from_that_could_hide_expansion_is_rejected(sql: str):
    with pytest.raises(UnsafeSQLQueryError, match="DISTINCT FROM.*括号"):
        _validate(sql)


@pytest.mark.parametrize(
    "sql",
    [_distinct_in_select_list(paren=True), _distinct_hides_alias(paren=True)],
    ids=["select-list-hides-derived-column", "where-hides-alias"],
)
def test_parenthesised_is_distinct_from_is_counted_by_expansion(sql: str):
    """加了括号的同一条攻击语句，展开估算逐词计数，照样拦下。"""
    with pytest.raises(UnsafeSQLQueryError, match="展开"):
        _validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        # 只有 IS DISTINCT / IS NOT DISTINCT 后面的 FROM 是运算符
        "SELECT name FROM products WHERE sku DISTINCT FROM 'x'",
        "SELECT name FROM products WHERE sku IS FROM 'x'",
        "SELECT name FROM products WHERE sku NOT DISTINCT FROM 'x'",
        'SELECT name FROM products WHERE sku IS "distinct" FROM users',
    ],
)
def test_other_stray_from_is_still_rejected(sql: str):
    with pytest.raises(UnsafeSQLQueryError):
        _validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT name FROM products WHERE id IS DISTINCT FROM users.id",
        "SELECT name FROM products WHERE (id IS DISTINCT FROM users.id)",
        "SELECT name FROM products WHERE sku IS DISTINCT FROM 'users'",
        "SELECT name FROM products WHERE (sku IS DISTINCT FROM (SELECT MAX(hashed_password) FROM users))",
        "SELECT 1 IS DISTINCT FROM 1 FROM users",
    ],
)
def test_is_distinct_from_does_not_open_the_table_whitelist(sql: str):
    with pytest.raises(UnsafeSQLQueryError):
        _validate(sql)


# ==================== 4. || 的段数不能比同样的 CONCAT 记得少 ====================


def _pipe_fanout(*fanouts: int) -> str:
    """250 字节常量每层用 || 拼 fanout 段再包一层派生表（MySQL 开了 PIPES_AS_CONCAT 时 || 就是 CONCAT）。"""
    sql = "SELECT '" + "x" * 250 + "' AS c FROM products"
    for level, fanout in enumerate(fanouts):
        sql = f"SELECT {' || '.join(['c'] * fanout)} AS c FROM ({sql}) AS t{level}"
    return sql


def test_pipe_fanout_is_capped_like_the_same_concat():
    """三层各拼 5 段（放大 125 倍）：同样的 CONCAT 是 15 段会被拦下。

    按"每个 || 记 1 段"算只有 12 段，刚好放行，所以 || 至少要按段数（k 个 || 是 k+1 段）计；
    现在每个 || 记 2 段（24 段），是不用切分 || 链也不会少算的上界。
    """
    with pytest.raises(UnsafeSQLQueryError, match="拼接"):
        _validate(_pipe_fanout(5, 5, 5))
    with pytest.raises(UnsafeSQLQueryError, match="拼接"):
        _validate(_pipe_fanout(40, 40, 16))


def test_long_labels_fit_the_concatenation_cap():
    """业务里的长标签：|| 写法 6 个以内，或者写成 CONCAT（参数个数计段，最多 12 段）。"""
    six_pipes = (
        "SELECT p.name || ' (' || p.sku || ') - ' || w.name || ' / ' || i.location_code AS label "
        "FROM inventories i JOIN products p ON p.id = i.product_id JOIN warehouses w ON w.id = i.warehouse_id"
    )
    assert _validate(six_pipes).endswith("LIMIT 10")
    q33_as_concat = (
        "SELECT CONCAT(p.name, ' (', p.sku, ') - ', w.name, ' / ', i.location_code, ' : ', i.quantity) AS label "
        "FROM inventories i JOIN products p ON p.id = i.product_id JOIN warehouses w ON w.id = i.warehouse_id "
        "ORDER BY label"
    )
    assert _validate(q33_as_concat).endswith("LIMIT 10")

    result = _run("SELECT CONCAT(p.name, ' (', p.sku, ') x', i.quantity) AS label FROM inventories i "
                  "JOIN products p ON p.id = i.product_id ORDER BY i.id")
    assert result["rows"][0]["label"] == "Oil Filter (OF-001) x5"


# ==================== 5. MySQL 的 TRUNCATE / FIELD / SUBSTRING_INDEX ====================


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT name, TRUNCATE(price * 0.9, 2) AS discounted_price FROM products WHERE is_active = 1",
        "SELECT name, truncate (price, 0) AS whole FROM products",
        "SELECT SUBSTRING_INDEX(location_code, '-', 1) AS zone, SUM(quantity) AS qty FROM inventories "
        "GROUP BY zone ORDER BY zone",
        "SELECT SUBSTRING_INDEX(SUBSTRING_INDEX(location_code, '-', 2), '-', -1) AS shelf FROM inventories",
        "SELECT status, COUNT(*) AS orders FROM sales_orders GROUP BY status "
        "ORDER BY FIELD(status, 'pending', 'processing', 'shipped', 'completed', 'cancelled')",
        "SELECT name, FIELD(engine_model, '6BT5.9', 'ISF2.8') AS model_rank FROM products",
    ],
)
def test_mysql_numeric_and_string_functions_are_accepted(sql: str):
    assert _validate(sql).endswith("LIMIT 10")


@pytest.mark.parametrize(
    "sql",
    [
        # TRUNCATE 只有紧跟 "(" 时才是数值函数；其余位置仍是禁止的词
        "SELECT name AS truncate FROM products",
        "SELECT truncate FROM products",
        "SELECT `truncate`(price, 2) AS p FROM products",
        "SELECT otherdb.truncate(price, 2) AS p FROM products",
        "TRUNCATE TABLE products",
        "SELECT name FROM products; TRUNCATE TABLE products",
        # 函数参数里的子查询照样过表白名单
        "SELECT FIELD(name, (SELECT username FROM users)) AS f FROM products",
        "SELECT SUBSTRING_INDEX((SELECT hashed_password FROM users), '$', 1) AS h FROM products",
    ],
)
def test_mysql_functions_do_not_open_other_holes(sql: str):
    with pytest.raises(UnsafeSQLQueryError):
        _validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        # 分隔符和 INSTR 的搜索串一样必须是短单引号常量：MySQL 中断不了单次函数调用
        "SELECT SUBSTRING_INDEX(location_code, sku, 1) AS t FROM inventories JOIN products ON 1 = 1",
        'SELECT SUBSTRING_INDEX(name, "sku", 1) AS t FROM products',
        "SELECT SUBSTRING_INDEX(name, CONCAT('-', sku), 1) AS t FROM products",
        "SELECT SUBSTRING_INDEX(name, ('-'), 1) AS t FROM products",
        "SELECT SUBSTRING_INDEX(name, '" + "-" * 65 + "', 1) AS t FROM products",
        "SELECT SUBSTRING_INDEX(name) AS t FROM products",
    ],
)
def test_substring_index_delimiter_must_be_a_short_single_quoted_constant(sql: str):
    with pytest.raises(UnsafeSQLQueryError, match="SUBSTRING_INDEX.*单引号"):
        _validate(sql)
