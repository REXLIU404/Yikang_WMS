"""基于历史销售订单的可解释销售预测基线。"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.sales import SalesOrder

# 拟合天数少于一周时，在给模型的说明里注明"参考价值有限"
SHORT_HISTORY_DAYS = 7

class SalesForecastService:
    """使用最小二乘线性趋势预测未来销量和销售额。"""

    METHOD = "least_squares_linear_trend"

    @staticmethod
    def is_forecast_question(question: str) -> bool:
        normalized = question.lower()
        forecast_words = ("预测", "未来", "下周", "需求量", "forecast", "prediction")
        sales_words = ("销售", "销量", "订单", "需求", "sales", "demand", "order")
        return any(word in normalized for word in forecast_words) and any(
            word in normalized for word in sales_words
        )

    @staticmethod
    def _linear_forecast(values: Sequence[float], horizon_days: int) -> Tuple[List[float], float]:
        """返回非负预测值和样本内 R²；无方差时使用均值基线。"""
        if not values:
            return [0.0] * horizon_days, 0.0

        n = len(values)
        mean_y = sum(values) / n
        if n < 2:
            return [max(0.0, mean_y)] * horizon_days, 0.0

        mean_x = (n - 1) / 2
        denominator = sum((x - mean_x) ** 2 for x in range(n))
        slope = (
            sum((x - mean_x) * (value - mean_y) for x, value in enumerate(values))
            / denominator
            if denominator
            else 0.0
        )
        intercept = mean_y - slope * mean_x

        fitted = [intercept + slope * x for x in range(n)]
        total_variance = sum((value - mean_y) ** 2 for value in values)
        residual_variance = sum((value - estimate) ** 2 for value, estimate in zip(values, fitted))
        r_squared = 1 - residual_variance / total_variance if total_variance else 0.0

        predictions = [
            max(0.0, intercept + slope * (n + offset))
            for offset in range(horizon_days)
        ]
        return predictions, max(0.0, min(1.0, r_squared))

    def forecast(
        self,
        db: Session,
        *,
        history_days: int = 30,
        horizon_days: int = 7,
        product_id: Optional[int] = None,
        as_of: Optional[date] = None,
    ) -> Dict[str, Any]:
        if not 7 <= history_days <= 365:
            raise ValueError("history_days 必须在 7 到 365 之间")
        if not 1 <= horizon_days <= 30:
            raise ValueError("horizon_days 必须在 1 到 30 之间")

        # as_of 是"最后一个完整的日子"。默认用昨天：今天还没过完，
        # 把今天的半天销量当成一整天会把趋势往下拉。
        end_day = as_of or (date.today() - timedelta(days=1))
        start_day = end_day - timedelta(days=history_days - 1)
        start_at = datetime.combine(start_day, time.min)
        end_at = datetime.combine(end_day + timedelta(days=1), time.min)

        filters = [SalesOrder.status != "cancelled"]
        if product_id is not None:
            filters.append(SalesOrder.product_id == product_id)

        # 第一笔订单之前的日子（如新品上市前）不是"卖了 0 件"，而是还没开卖，不参与拟合
        first_order = db.query(func.min(SalesOrder.order_date)).filter(*filters).scalar()
        first_day = date.fromisoformat(str(first_order)[:10]) if first_order is not None else None

        query = db.query(
            func.date(SalesOrder.order_date).label("day"),
            func.sum(SalesOrder.quantity).label("quantity"),
            func.sum(SalesOrder.total_value).label("revenue"),
        ).filter(
            SalesOrder.order_date >= start_at,
            SalesOrder.order_date < end_at,
            *filters,
        )

        rows = query.group_by(func.date(SalesOrder.order_date)).order_by(
            func.date(SalesOrder.order_date)
        ).all()
        by_day = {
            str(row.day): {
                "quantity": float(row.quantity or 0),
                "revenue": float(row.revenue or 0),
            }
            for row in rows
        }

        history: List[Dict[str, Any]] = []
        quantities: List[float] = []
        revenues: List[float] = []
        for offset in range(history_days):
            day = start_day + timedelta(days=offset)
            values = by_day.get(day.isoformat(), {"quantity": 0.0, "revenue": 0.0})
            history.append({"date": day.isoformat(), **values})
            if first_day is not None and first_day <= day:
                quantities.append(values["quantity"])
                revenues.append(values["revenue"])

        quantity_forecast, quantity_r2 = self._linear_forecast(quantities, horizon_days)
        revenue_forecast, revenue_r2 = self._linear_forecast(revenues, horizon_days)
        forecast = [
            {
                "date": (end_day + timedelta(days=offset + 1)).isoformat(),
                "predicted_quantity": round(quantity_forecast[offset], 2),
                "predicted_revenue": round(revenue_forecast[offset], 2),
            }
            for offset in range(horizon_days)
        ]

        return {
            "method": self.METHOD,
            "product_id": product_id,
            "history_days": history_days,
            "horizon_days": horizon_days,
            "history": history,
            "forecast": forecast,
            # 窗口内一天完整的销售记录都没有：上面的预测只是占位的 0，不是真的"预计卖 0 件"
            "insufficient_history": len(quantities) == 0,
            "metrics": {
                "quantity_r_squared": round(quantity_r2, 4),
                "revenue_r_squared": round(revenue_r2, 4),
                "historical_order_days": len(rows),
                # 实际参与拟合的天数（从第一笔订单当天起算）
                "fitted_days": len(quantities),
            },
            "limitations": "线性趋势基线，未建模季节性、促销、缺货和外部需求变化。",
        }

    @staticmethod
    def format_context(result: Dict[str, Any]) -> str:
        # 写明范围：聊天里用的是全部产品合计，问某个零件时模型不能把总数当成这个零件的预测
        product_id = result.get("product_id")
        scope = "全部产品合计（不是单个产品的预测）" if product_id is None else f"产品 ID {product_id}"
        header = (
            f"销售预测（{scope}；方法: {result['method']}，未来 {result['horizon_days']} 天）"
        )
        # 没有历史时如果照样写"预计销量 0 件"，模型会把它当成事实转述给用户
        if result.get("insufficient_history"):
            return (
                f"{header}: 历史数据不足（还没有完整一天的销量记录），无法给出预测；"
                "不得编造预测数字。"
            )

        fitted_days = result.get("metrics", {}).get("fitted_days", result["history_days"])
        if fitted_days < SHORT_HISTORY_DAYS:
            header += f"（仅基于 {fitted_days} 天历史，参考价值有限）"
        points = "\n".join(
            f"  - {point['date']}: 预计销量 {point['predicted_quantity']} 件，"
            f"预计销售额 ¥{point['predicted_revenue']:,.2f}"
            for point in result["forecast"]
        )
        return f"{header}:\n{points}\n限制: {result['limitations']}"


sales_forecast_service = SalesForecastService()
