"""销售预测算法与 SQLAlchemy 数据聚合测试。"""

import os
import sys
from datetime import date, timedelta
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker


BACKEND_PATH = Path(__file__).resolve().parents[1] / "src" / "Backend"
if str(BACKEND_PATH) not in sys.path:
    sys.path.insert(0, str(BACKEND_PATH))

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("SECRET_KEY", "test-secret-key")

from app.services.sales_forecast_service import SalesForecastService  # noqa: E402


def test_linear_forecast_preserves_upward_trend():
    predictions, r_squared = SalesForecastService._linear_forecast([1, 2, 3, 4, 5], 3)
    assert predictions == [6.0, 7.0, 8.0]
    assert r_squared == 1.0


def test_forecast_aggregates_orders_and_excludes_cancelled():
    engine = create_engine("sqlite:///:memory:")
    SessionLocal = sessionmaker(bind=engine)
    with engine.begin() as connection:
        connection.execute(text("""
            CREATE TABLE sales_orders (
                id INTEGER PRIMARY KEY,
                product_id INTEGER NOT NULL,
                quantity INTEGER NOT NULL,
                total_value REAL NOT NULL,
                status TEXT NOT NULL,
                order_date DATETIME NOT NULL
            )
        """))
        connection.execute(text("""
            INSERT INTO sales_orders
                (product_id, quantity, total_value, status, order_date)
            VALUES
                (1, 2, 20, 'completed', '2026-06-27 10:00:00'),
                (1, 4, 40, 'completed', '2026-06-28 10:00:00'),
                (1, 6, 60, 'completed', '2026-06-29 10:00:00'),
                (1, 1000, 10000, 'cancelled', '2026-06-29 11:00:00')
        """))

    db = SessionLocal()
    try:
        result = SalesForecastService().forecast(
            db,
            history_days=7,
            horizon_days=3,
            product_id=1,
            as_of=date(2026, 6, 29),
        )
    finally:
        db.close()

    assert result["metrics"]["historical_order_days"] == 3
    assert result["history"][-1]["quantity"] == 6.0
    assert len(result["forecast"]) == 3
    assert result["forecast"][0]["date"] == "2026-06-30"
    assert result["method"] == "least_squares_linear_trend"


def _orders_db(rows):
    """rows: [(day, quantity)]，每单单价 10。"""
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("""
            CREATE TABLE sales_orders (
                id INTEGER PRIMARY KEY,
                product_id INTEGER NOT NULL,
                quantity INTEGER NOT NULL,
                total_value REAL NOT NULL,
                status TEXT NOT NULL,
                order_date DATETIME NOT NULL
            )
        """))
        for day, quantity in rows:
            connection.execute(
                text(
                    "INSERT INTO sales_orders (product_id, quantity, total_value, status, order_date) "
                    "VALUES (1, :q, :v, 'completed', :d)"
                ),
                {"q": quantity, "v": quantity * 10, "d": f"{day.isoformat()} 10:00:00"},
            )
    return sessionmaker(bind=engine)()


def test_forecast_history_ends_yesterday_by_default():
    """今天还没过完，今天的半天销量不能当成一整天的数据点，否则趋势被压低。"""
    today = date.today()
    yesterday = today - timedelta(days=1)
    db = _orders_db([(yesterday - timedelta(days=d), 10) for d in range(10)] + [(today, 1)])
    try:
        result = SalesForecastService().forecast(db, history_days=10, horizon_days=2)
    finally:
        db.close()

    assert result["history"][-1]["date"] == yesterday.isoformat()
    assert all(point["date"] != today.isoformat() for point in result["history"])
    assert result["forecast"][0]["date"] == today.isoformat()
    assert result["forecast"][0]["predicted_quantity"] == 10.0


def test_forecast_ignores_days_before_first_sale():
    """新品上市 3 天、每天卖 10 件：上市前的 0 不能被当成"销量从 0 涨到 10"的趋势。"""
    as_of = date(2026, 6, 29)
    db = _orders_db([(as_of - timedelta(days=d), 10) for d in range(3)])
    try:
        result = SalesForecastService().forecast(db, history_days=30, horizon_days=3, as_of=as_of)
    finally:
        db.close()

    assert [p["predicted_quantity"] for p in result["forecast"]] == [10.0, 10.0, 10.0]
    assert result["metrics"]["fitted_days"] == 3
    assert len(result["history"]) == 30


def test_forecast_without_any_orders_predicts_zero():
    db = _orders_db([])
    try:
        result = SalesForecastService().forecast(db, history_days=7, horizon_days=2, as_of=date(2026, 6, 29))
    finally:
        db.close()

    assert [p["predicted_quantity"] for p in result["forecast"]] == [0.0, 0.0]
    assert result["metrics"]["fitted_days"] == 0


def test_forecast_context_admits_missing_history_instead_of_predicting_zero():
    """一笔订单都没有时，"预计销量 0 件"会被模型当成事实转述；要明说数据不足。"""
    db = _orders_db([])
    try:
        result = SalesForecastService().forecast(db, history_days=7, horizon_days=2, as_of=date(2026, 6, 29))
    finally:
        db.close()

    assert result["insufficient_history"] is True
    context = SalesForecastService.format_context(result)
    assert "历史数据不足" in context
    assert "预计销量" not in context


def test_forecast_context_flags_short_history():
    as_of = date(2026, 6, 29)
    db = _orders_db([(as_of - timedelta(days=d), 10) for d in range(3)])
    try:
        result = SalesForecastService().forecast(db, history_days=30, horizon_days=3, as_of=as_of)
    finally:
        db.close()

    assert result["insufficient_history"] is False
    assert "仅基于 3 天历史" in SalesForecastService.format_context(result)


def test_forecast_context_says_whether_it_is_store_wide_or_one_product():
    """聊天里的预测是全部产品合计：要写明，否则问某个零件时模型会把总数当成这个零件的预测。"""
    as_of = date(2026, 6, 29)
    db = _orders_db([(as_of - timedelta(days=d), 10) for d in range(10)])
    try:
        total = SalesForecastService().forecast(db, history_days=10, horizon_days=2, as_of=as_of)
        single = SalesForecastService().forecast(db, history_days=10, horizon_days=2, as_of=as_of, product_id=1)
    finally:
        db.close()

    assert "全部产品合计" in SalesForecastService.format_context(total)
    single_context = SalesForecastService.format_context(single)
    assert "产品 ID 1" in single_context
    assert "全部产品合计" not in single_context
