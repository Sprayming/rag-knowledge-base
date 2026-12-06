"""数据问答：确定性解析、维度过滤、异常与聊天接入。"""

import asyncio
from datetime import date
from unittest.mock import AsyncMock, Mock, patch

from app.services import data_qa

TODAY = date(2026, 10, 8)
CATALOG = [
    {"id": "gmv", "name": "司机侧GMV", "unit": "元", "version": 2,
     "groups": ["day", "month", "city", "brand"], "definition": "司机侧成交额", "formula": "SUM(gmv)"},
    {"id": "avg_price", "name": "客单价", "unit": "元", "version": 2,
     "groups": ["day", "month", "city", "brand"], "definition": "GMV/完单量", "formula": "gmv/orders"},
    {"id": "cancel_rate", "name": "应答后取消率", "unit": "ratio", "version": 2,
     "groups": ["day", "month", "city", "brand"], "definition": "取消量/(完单+取消)", "formula": "cancel/all"},
    {"id": "coupon_redeem_rate", "name": "券核销率", "unit": "ratio", "version": 2,
     "groups": ["day", "month", "city", "brand"], "definition": "核销人数/购卡人数", "formula": "used/buyers"},
]


def test_parse_month_metric():
    parsed = data_qa.parse_question("2026 年 9 月成交额是多少", CATALOG, TODAY)
    assert parsed.metric_id == "gmv"
    assert (parsed.start.isoformat(), parsed.end.isoformat()) == ("2026-09-01", "2026-09-30")
    assert parsed.group_by == "month"


def test_parse_city_and_multi_month():
    city = data_qa.parse_question("临沂 9 月 GMV", CATALOG, TODAY)
    assert city.city == "临沂" and city.group_by == "city"
    months = data_qa.parse_question("8 到 10 月按月成交额", CATALOG, TODAY)
    assert months.start.isoformat() == "2026-08-01"
    assert months.end.isoformat() == "2026-10-31"


def test_relative_and_default_dates_use_business_today():
    recent = data_qa.parse_question("最近 7 天成交额", CATALOG, TODAY)
    assert recent.start.isoformat() == "2026-10-02"
    assert recent.end == TODAY
    default = data_qa.parse_question("成交额是多少", CATALOG, TODAY)
    assert default.default_range
    assert (default.start.isoformat(), default.end.isoformat()) == ("2026-09-01", "2026-09-30")


def test_definition_and_non_data_question():
    parsed = data_qa.parse_question("取消率口径", CATALOG, TODAY)
    assert parsed.definition_only and parsed.metric_id == "cancel_rate"
    assert data_qa.parse_question("如何申请赔付", CATALOG, TODAY) is None


def test_ratio_rendering_does_not_sum_rows():
    parsed = data_qa.parse_question("2026 年 9 月取消率", CATALOG, TODAY)
    payload = {"metric": CATALOG[2], "rows": [{"key": "2026-09", "label": None, "value": 0.125001}]}
    result = data_qa._render_query(parsed, payload)
    assert "12.50%" in result["answer"]
    assert result["data"]["rows"][0]["value"] == 0.125001


def test_metrics_api_failure_is_explicit():
    class BrokenClient:
        async def catalog(self):
            raise data_qa.MetricsAPIError("连接失败")

    with patch("app.services.data_qa.get_metrics_client", return_value=BrokenClient()):
        result = asyncio.run(data_qa.answer_message("9 月成交额"))
    assert result["context_mode"] == "metrics"
    assert "连接失败" in result["answer"]


def test_chat_data_answer_does_not_build_rag_pipeline():
    from fastapi.testclient import TestClient
    from app.api.auth import _create_token
    from app.main import app

    token = _create_token({"username": "u", "tenant_id": "t", "role": "user"})
    result = {"answer": "16,655,291.84 元", "citations": [], "token_usage": 0,
              "context_mode": "metrics", "data": {"rows": []}}
    with patch("app.api.chat.answer_data_question", new=AsyncMock(return_value=result)), \
         patch("app.api.chat._build_pipeline", new=Mock()) as build:
        response = TestClient(app).post(
            "/api/chat", json={"message": "9 月成交额", "stream": False},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert response.status_code == 200
    assert response.json()["context_mode"] == "metrics"
    build.assert_not_called()
