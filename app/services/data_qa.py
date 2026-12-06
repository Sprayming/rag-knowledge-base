"""把自然语言经营问题映射到中台已登记指标。

这里只做确定性解析与结果解读：指标、日期、分组和维度过滤都有明确规则；
识别不了就交还 Wiki/RAG，不让模型自由生成 SQL，也不对比率指标二次求和。
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date, timedelta

from app.core import config as cfg
from app.services.metrics_client import MetricsAPIError, get_metrics_client

# 别名只用于快速判断“是不是数据问题”；真正的指标定义和可分组维度以 API 目录为准。
_METRIC_ALIASES = {
    "completed_orders": ["完单量", "完成订单数", "订单量"],
    "gmv": ["司机侧gmv", "成交额", "gmv", "总流水"],
    "avg_price": ["客单价", "单均价"],
    "platform_take": ["平台抽成"],
    "tr_rate": ["平台抽成率", "抽成率", "tr"],
    "completed_drivers": ["完单司机人次"],
    "online_drivers": ["在线司机人次"],
    "coupon_redeem_orders": ["券核销订单数"],
    "coupon_redeem_rate": ["券核销率", "卡券核销率", "核销率"],
    "coupon_redeem_share": ["券核销gmv占比"],
    "passenger_receivable": ["乘客应收金额", "乘客应收"],
    "net_revenue": ["核心客运收入"],
    "request_cnt": ["乘客发单量", "发单量"],
    "answer_rate": ["应答率"],
    "deal_rate": ["成交率"],
    "cancel_rate": ["应答后取消率", "取消率"],
    "complete_rate": ["应答后完单率"],
    "driver_coupon_cnt": ["司机购卡笔数"],
    "driver_redeem_orders": ["司机券核销订单数"],
    "driver_redeem_gmv": ["司机券核销流水"],
    "driver_refund": ["司机券退款金额"],
    "active_coupon_drivers": ["购卡司机数"],
    "driver_online_hours": ["司机在线时长"],
    "marketing_reward": ["营销奖励金额", "营销奖励"],
    "marketing_gmv": ["营销活动订单gmv", "活动gmv"],
    "marketing_subsidy_rate": ["营销补贴率"],
    "card_sale_revenue": ["卖卡收入", "售卡收入"],
    "card_subsidy": ["卖卡补贴", "售卡补贴"],
    "card_net_revenue": ["卖卡净收入", "售卡净收入"],
    "card_net_margin": ["卖卡净利率", "售卡净利率"],
    "card_buyers": ["卖卡购买人数", "购卡人数"],
    "card_redeem_orders": ["卖卡核销订单数"],
}

_CITIES = [
    "临沂", "呼和浩特", "哈尔滨", "唐山", "大同", "天津", "太原", "威海",
    "成都", "承德", "枣庄", "柳州", "梅州", "梧州", "楚雄彝族自治州", "沈阳",
    "洛阳", "济宁", "清远", "温州", "滨州", "潍坊", "烟台", "福州", "聊城",
    "肇庆", "莆田", "赤峰", "遵义", "重庆", "金华", "韶关", "龙岩",
]
_BRANDS = ["相安优行", "相安出行", "木丁出行", "易达出行"]
_GROUP_LABELS = {"day": "按日", "month": "按月", "city": "按城市", "brand": "按品牌",
                 "coupon_type": "按券类型", "driver_level": "按司机分层"}


class DataQuestionError(Exception):
    """已识别为数据问题，但查询条件需要澄清或当前不支持。"""


@dataclass
class ParsedQuestion:
    metric_id: str
    start: date
    end: date
    group_by: str
    city: str | None = None
    brand: str | None = None
    definition_only: bool = False
    default_range: bool = False


def _quick_metric_id(text: str) -> str | None:
    lowered = text.lower()
    candidates = []
    for metric_id, aliases in _METRIC_ALIASES.items():
        for alias in aliases + [metric_id]:
            if alias.lower() in lowered:
                candidates.append((len(alias), metric_id))
    return max(candidates)[1] if candidates else None


def _month_range(year: int, month: int) -> tuple[date, date]:
    last = calendar.monthrange(year, month)[1]
    return date(year, month, 1), date(year, month, last)


def _parse_dates(text: str, today: date) -> tuple[date, date, bool]:
    compact = re.sub(r"\s+", "", text)

    # 完整日期或日期区间
    iso = re.findall(r"(20\d{2})-(\d{1,2})-(\d{1,2})", compact)
    if iso:
        first = date(*map(int, iso[0]))
        second = date(*map(int, iso[1])) if len(iso) > 1 else first
        return min(first, second), max(first, second), False

    # 8 到 10 月 / 2026 年 8 月至 10 月
    match = re.search(
        r"(?:(20\d{2})年)?(\d{1,2})月?(?:到|至|~|—|-)(?:(20\d{2})年)?(\d{1,2})月",
        compact,
    )
    if match:
        year1 = int(match.group(1) or match.group(3) or today.year)
        year2 = int(match.group(3) or match.group(1) or today.year)
        start, _ = _month_range(year1, int(match.group(2)))
        _, end = _month_range(year2, int(match.group(4)))
        return start, end, False

    # 9 月 3 日 / 2026 年 9 月 3 日
    match = re.search(r"(?:(20\d{2})年)?(\d{1,2})月(\d{1,2})[日号]", compact)
    if match:
        day = date(int(match.group(1) or today.year), int(match.group(2)), int(match.group(3)))
        return day, day, False

    if "昨天" in compact:
        day = today - timedelta(days=1)
        return day, day, False
    if "今天" in compact or "今日" in compact:
        return today, today, False
    match = re.search(r"(?:最近|近)(\d{1,3})天", compact)
    if match:
        days = int(match.group(1))
        return today - timedelta(days=days - 1), today, False
    if "上月" in compact:
        year, month = (today.year - 1, 12) if today.month == 1 else (today.year, today.month - 1)
        start, end = _month_range(year, month)
        return start, end, False
    if "本月" in compact or "这个月" in compact:
        return date(today.year, today.month, 1), today, False

    match = re.search(r"(?:(20\d{2})年)?(\d{1,2})月", compact)
    if match:
        start, end = _month_range(int(match.group(1) or today.year), int(match.group(2)))
        return start, end, False

    # 真实业务数据尚未覆盖机器当前月，因此默认取业务日期的上一个完整月。
    year, month = (today.year - 1, 12) if today.month == 1 else (today.year, today.month - 1)
    start, end = _month_range(year, month)
    return start, end, True


def parse_question(text: str, metrics: list[dict], today: date) -> ParsedQuestion | None:
    metric_id = _quick_metric_id(text)
    if not metric_id:
        # 支持目录里未登记别名的新指标，但仍需名字在问题中明确出现。
        lowered = text.lower()
        matches = [m for m in metrics if m["id"].lower() in lowered or m["name"] in text]
        if len(matches) == 1:
            metric_id = matches[0]["id"]
    if not metric_id:
        return None

    by_id = {m["id"]: m for m in metrics}
    if metric_id not in by_id:
        raise DataQuestionError(f"指标目录中未找到 {metric_id}，请检查中台指标注册表。")
    metric = by_id[metric_id]
    start, end, default_range = _parse_dates(text, today)
    definition_only = any(word in text for word in ("口径", "定义", "公式", "怎么算", "如何计算"))

    city = next((name for name in _CITIES if name in text), None)
    brand = next((name for name in _BRANDS if name in text), None)
    if city and brand:
        raise DataQuestionError("暂不支持同时按城市和品牌过滤，请拆开提问。")

    if city:
        group_by = "city"
    elif brand:
        group_by = "brand"
    elif any(word in text for word in ("按城市", "分城市", "各城市", "城市排行", "哪个城市")):
        group_by = "city"
    elif any(word in text for word in ("按品牌", "分品牌", "各品牌")):
        group_by = "brand"
    elif "券类型" in text:
        group_by = "coupon_type"
    elif "司机等级" in text or "司机分层" in text:
        group_by = "driver_level"
    elif any(word in text for word in ("按天", "按日", "每天", "趋势")):
        group_by = "day"
    else:
        group_by = "month"

    if not definition_only and group_by not in metric.get("groups", []):
        raise DataQuestionError(
            f"「{metric['name']}」不支持{_GROUP_LABELS.get(group_by, group_by)}，"
            f"可选分组：{', '.join(metric.get('groups', []))}。"
        )
    return ParsedQuestion(metric_id, start, end, group_by, city, brand,
                          definition_only, default_range)


def _format_value(value, unit: str) -> str:
    if value is None:
        return "—"
    if unit == "ratio":
        return f"{float(value):.2%}"
    if unit == "元":
        return f"{float(value):,.2f} 元"
    if unit in ("单", "人", "人次", "笔"):
        return f"{float(value):,.0f} {unit}"
    return f"{float(value):,.4f} {unit or ''}".rstrip()


def _definition_answer(metric: dict) -> dict:
    answer = (f"**{metric['name']}**（`{metric['id']}`）\n\n"
              f"- 口径：{metric.get('definition', '未登记')}\n"
              f"- 公式：`{metric.get('formula', '未登记')}`\n"
              f"- 单位：{metric.get('unit', '未登记')}；指标版本：v{metric.get('version', '?')}")
    return {"answer": answer, "citations": [], "token_usage": 0,
            "context_mode": "metrics", "data": {"metric": metric, "definition_only": True}}


def _render_query(parsed: ParsedQuestion, payload: dict) -> dict:
    metric = payload["metric"]
    rows = payload.get("rows", [])
    filters = {}
    if parsed.city:
        filters["city"] = parsed.city
        rows = [r for r in rows if (r.get("label") or r.get("key")) in (parsed.city, parsed.city + "市")]
    if parsed.brand:
        filters["brand"] = parsed.brand
        rows = [r for r in rows if (r.get("label") or r.get("key")) == parsed.brand]

    range_text = f"{parsed.start.isoformat()} 至 {parsed.end.isoformat()}"
    prefix = f"{parsed.city or parsed.brand or ''}{range_text}的{metric['name']}"
    if not rows:
        answer = f"{prefix}没有查到数据。请检查城市/品牌名称或更换统计区间。"
    elif len(rows) == 1:
        answer = f"{prefix}为 **{_format_value(rows[0]['value'], metric['unit'])}**。"
    else:
        lines = [f"{prefix}共 {len(rows)} 组：", "", "| 维度 | 数值 |", "|---|---:|"]
        for row in rows[:40]:
            label = row.get("label") or row.get("key")
            lines.append(f"| {label} | {_format_value(row['value'], metric['unit'])} |")
        if len(rows) > 40:
            lines.append(f"| … | 其余 {len(rows) - 40} 组略 |")
        answer = "\n".join(lines)

    notes = [f"统计区间：{range_text}", f"分组：{_GROUP_LABELS.get(parsed.group_by, parsed.group_by)}",
             f"口径：{metric.get('definition', '未登记')}", "来源：网约车数据中台 · 指标服务"]
    if parsed.default_range:
        notes.insert(0, "未指定时间，默认使用最近完整月")
    answer += "\n\n" + "；".join(notes) + "。"
    return {
        "answer": answer,
        "citations": [],
        "token_usage": 0,
        "context_mode": "metrics",
        "data": {
            "metric": metric,
            "range": {"start": parsed.start.isoformat(), "end": parsed.end.isoformat(),
                      "group_by": parsed.group_by},
            "filters": filters,
            "rows": rows,
        },
    }


async def answer_message(message: str) -> dict | None:
    """命中经营问数则返回统一响应；未命中返回 None，交还 Wiki/RAG。"""
    if not cfg.DATA_QA_ENABLED or not _quick_metric_id(message or ""):
        return None
    client = get_metrics_client()
    try:
        metrics = await client.catalog()
        today = await client.business_today()
        parsed = parse_question(message, metrics, today)
        if not parsed:
            return None
        metric = next(m for m in metrics if m["id"] == parsed.metric_id)
        if parsed.definition_only:
            return _definition_answer(metric)
        payload = await client.query(parsed.metric_id, parsed.start.isoformat(),
                                     parsed.end.isoformat(), parsed.group_by)
        return _render_query(parsed, payload)
    except (MetricsAPIError, DataQuestionError) as exc:
        return {"answer": f"数据问题已识别，但暂时无法完成查询：{exc}",
                "citations": [], "token_usage": 0, "context_mode": "metrics",
                "data": {"error": str(exc)}}
