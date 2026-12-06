"""客服/运营培训：围绕制度知识与真实指标出题、点评。

题目参考答案只保存在带 TTL 的服务端内存中，不下发给前端。RAG 或指标样例失败时可降级；
LLM 输出必须通过 JSON 结构校验，点评失败时用评分点覆盖给出确定性反馈。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.api.auth import require_user
from app.core import config as cfg
from app.llm.client import complete_chat
from app.services.data_qa import answer_message

router = APIRouter(prefix="/api/training", tags=["training"])
_QUIZZES: dict[str, dict] = {}


class QuizRequest(BaseModel):
    role: Literal["客服", "运营"] = "客服"
    topic: str = Field(default="取消率", min_length=1, max_length=100)
    difficulty: Literal["初级", "中级", "高级"] = "初级"
    count: int = Field(default=1, ge=1, le=3)
    # 可指定“2026 年 9 月”等时间；不填时数据问答使用最近完整月
    period: str = ""


class ReviewRequest(BaseModel):
    quiz_id: str
    answers: list[str] = Field(min_length=1, max_length=3)


def _extract_json(raw: str) -> dict:
    """模型偶尔会在 JSON 外包一层 Markdown，这里只接受可解析的完整对象。"""
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        match = re.search(r"\{[\s\S]*\}", raw or "")
        if not match:
            raise ValueError("LLM 未返回 JSON")
        return json.loads(match.group(0))


def _cleanup_quizzes() -> None:
    now = time.time()
    for key in [key for key, value in _QUIZZES.items() if value["expires_at"] <= now]:
        _QUIZZES.pop(key, None)


async def _training_material(topic: str, period: str, tenant_id: str) -> tuple[str, dict | None]:
    """制度上下文与真实数据样例彼此独立，任何一路失败都不阻塞另一路。"""
    data_sample = None
    try:
        data_sample = await answer_message(f"{topic} {period}".strip())
    except Exception:  # noqa: BLE001
        data_sample = None

    knowledge = ""
    try:
        # 延迟导入，避免培训接口在未使用知识库时初始化整套嵌入模型。
        from app.api.chat import _build_pipeline, _retrieve_context, _try_wiki_context

        pipeline = _build_pipeline(tenant_id, f"training:{uuid.uuid4()}")
        if pipeline:
            knowledge = _try_wiki_context(topic, pipeline, []) or ""
            if not knowledge and pipeline.vector_store:
                knowledge = await asyncio.to_thread(
                    _retrieve_context, topic, pipeline, topic, [], tenant_id
                )
    except Exception:  # noqa: BLE001
        knowledge = ""
    return knowledge[:4000], data_sample


def _fallback_questions(req: QuizRequest, data_sample: dict | None) -> list[dict]:
    data = (data_sample or {}).get("data") or {}
    metric = data.get("metric") or {}
    rows = data.get("rows") or []
    value_text = f"；真实数据：{rows[0]['key']} = {rows[0]['value']}" if rows else ""
    definition = metric.get("definition") or "依据已审定制度说明处理边界"
    formula = metric.get("formula") or "先确认适用制度，再给出处理步骤"
    questions = []
    for idx in range(req.count):
        questions.append({
            "stem": f"作为{req.role}，请围绕「{req.topic}」完成{req.difficulty}演练："
                    f"说明口径/制度依据，并给出可执行的话术或运营动作{value_text}。",
            "reference_answer": f"口径/依据：{definition}；计算或处理规则：{formula}；"
                                f"回答需结合角色给出可执行步骤，不能编造制度或经营数字。",
            "rubric": ["口径或制度依据准确", "数据使用准确", "话术/动作可执行", "说明适用边界"],
            "sample": data or None,
        })
    return questions


async def _generate_questions(req: QuizRequest, knowledge: str, data_sample: dict | None) -> list[dict]:
    material = {
        "role": req.role,
        "topic": req.topic,
        "difficulty": req.difficulty,
        "count": req.count,
        "knowledge": knowledge,
        "real_data": (data_sample or {}).get("data"),
    }
    prompt = f"""你是客服/运营培训讲师。根据给定制度资料和真实数据出 {req.count} 道{req.difficulty}题。
只输出 JSON，不要 Markdown：{{"questions":[{{"stem":"题干","reference_answer":"参考答案","rubric":["评分点1","评分点2"]}}]}}。
要求：制度结论只能来自资料，数字只能来自真实数据；题目要考察口径解释、客服话术或运营动作。
输入：{json.dumps(material, ensure_ascii=False)}"""
    try:
        raw = await complete_chat([{"role": "user", "content": prompt}], temperature=0.2, max_tokens=1800)
        payload = _extract_json(raw)
        questions = payload["questions"]
        if not isinstance(questions, list) or not questions:
            raise ValueError("questions 为空")
        validated = []
        for item in questions[:req.count]:
            if not item.get("stem") or not item.get("reference_answer") or not item.get("rubric"):
                raise ValueError("题目缺少题干、参考答案或评分点")
            validated.append({
                "stem": str(item["stem"]),
                "reference_answer": str(item["reference_answer"]),
                "rubric": [str(point) for point in item["rubric"]],
                "sample": (data_sample or {}).get("data"),
            })
        if len(validated) != req.count:
            raise ValueError("题目数量不足")
        return validated
    except Exception:  # noqa: BLE001
        return _fallback_questions(req, data_sample)


@router.post("/quiz")
async def create_quiz(req: QuizRequest, user: dict = Depends(require_user)):
    if not cfg.TRAINING_ENABLED:
        raise HTTPException(status_code=503, detail="培训功能未启用")
    _cleanup_quizzes()
    knowledge, data_sample = await _training_material(req.topic, req.period, user["tenant_id"])
    questions = await _generate_questions(req, knowledge, data_sample)
    quiz_id = uuid.uuid4().hex
    expires_at = time.time() + cfg.TRAINING_QUIZ_TTL_SECONDS
    _QUIZZES[quiz_id] = {"expires_at": expires_at, "questions": questions, "role": req.role}
    return {
        "quiz_id": quiz_id,
        "role": req.role,
        "topic": req.topic,
        "difficulty": req.difficulty,
        "expires_in": cfg.TRAINING_QUIZ_TTL_SECONDS,
        # 只下发题干和公开数据样例；reference_answer/rubric 留在服务端
        "questions": [{"id": str(idx + 1), "stem": q["stem"], "sample": q.get("sample")}
                      for idx, q in enumerate(questions)],
    }


def _fallback_review(question: dict, answer: str) -> dict:
    covered, missing = [], []
    for point in question["rubric"]:
        # 确定性降级：评分点原文或其中连续四字出现在答案里即视为覆盖。
        tokens = [point] + [point[i:i + 4] for i in range(0, max(0, len(point) - 3))]
        (covered if any(token and token in answer for token in tokens) else missing).append(point)
    score = round(100 * len(covered) / len(question["rubric"])) if question["rubric"] else 0
    return {
        "score": score,
        "strengths": covered,
        "improvements": missing,
        "model_answer": question["reference_answer"],
        "degraded": True,
        "note": "智能点评暂不可用，本次按评分点覆盖进行反馈。",
    }


async def _review_one(question: dict, answer: str) -> dict:
    prompt = f"""你是客服/运营培训评委。按评分点给学员答案打分，只输出 JSON：
{{"score":0到100的整数,"strengths":["优点"],"improvements":["缺口"],"model_answer":"建议答案"}}。
题目：{question['stem']}
参考答案：{question['reference_answer']}
评分点：{json.dumps(question['rubric'], ensure_ascii=False)}
学员答案：{answer}"""
    try:
        raw = await complete_chat([{"role": "user", "content": prompt}], temperature=0.1, max_tokens=1000)
        result = _extract_json(raw)
        return {
            "score": max(0, min(100, int(result["score"]))),
            "strengths": [str(x) for x in result.get("strengths", [])],
            "improvements": [str(x) for x in result.get("improvements", [])],
            "model_answer": str(result.get("model_answer") or question["reference_answer"]),
            "degraded": False,
        }
    except Exception:  # noqa: BLE001
        return _fallback_review(question, answer)


@router.post("/review")
async def review_quiz(req: ReviewRequest, user: dict = Depends(require_user)):
    _cleanup_quizzes()
    quiz = _QUIZZES.get(req.quiz_id)
    if not quiz:
        raise HTTPException(status_code=404, detail="题目不存在或已过期，请重新出题")
    questions = quiz["questions"]
    if len(req.answers) != len(questions):
        raise HTTPException(status_code=400, detail=f"需要 {len(questions)} 个答案")
    reviews = []
    for question, answer in zip(questions, req.answers):
        result = await _review_one(question, answer)
        result["id"] = str(len(reviews) + 1)
        reviews.append(result)
    return {
        "quiz_id": req.quiz_id,
        "score": round(sum(item["score"] for item in reviews) / len(reviews)),
        "reviews": reviews,
    }
