"""培训出题与点评：JSON 校验、答案隔离和 LLM 降级。"""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from app.api import training


def _question():
    return {
        "stem": "请解释取消率并给出客服话术",
        "reference_answer": "先说明取消率口径，再给出合规话术",
        "rubric": ["口径准确", "话术合规"],
        "sample": None,
    }


def test_extract_json_from_markdown():
    payload = training._extract_json('```json\n{"questions": [{"stem": "x"}]}\n```')
    assert payload["questions"][0]["stem"] == "x"
    with pytest.raises(ValueError):
        training._extract_json("not json")


def test_quiz_does_not_leak_reference_answer():
    req = training.QuizRequest(role="客服", topic="取消率", count=1)
    with patch.object(training, "_training_material", new=AsyncMock(return_value=("", None))), \
         patch.object(training, "complete_chat", new=AsyncMock(side_effect=RuntimeError("LLM down"))):
        result = asyncio.run(training.create_quiz(req, {"tenant_id": "t"}))
    assert result["questions"][0]["stem"]
    assert "reference_answer" not in result["questions"][0]
    assert "rubric" not in result["questions"][0]
    stored = training._QUIZZES[result["quiz_id"]]
    assert stored["questions"][0]["reference_answer"]


def test_review_fallback_and_answer_count():
    quiz_id = "unit-test-quiz"
    training._QUIZZES[quiz_id] = {
        "expires_at": training.time.time() + 60,
        "questions": [_question()],
        "role": "客服",
    }
    with patch.object(training, "complete_chat", new=AsyncMock(side_effect=RuntimeError("LLM down"))):
        result = asyncio.run(training.review_quiz(
            training.ReviewRequest(quiz_id=quiz_id, answers=["口径准确，话术合规"]),
            {"tenant_id": "t"},
        ))
    assert result["score"] == 100
    assert result["reviews"][0]["degraded"] is True
    assert "智能点评暂不可用" in result["reviews"][0]["note"]

    with pytest.raises(HTTPException) as exc:
        asyncio.run(training.review_quiz(
            training.ReviewRequest(quiz_id=quiz_id, answers=["第一题", "多出的答案"]),
            {"tenant_id": "t"},
        ))
    assert exc.value.status_code == 400
    training._QUIZZES.pop(quiz_id, None)
    with pytest.raises(HTTPException) as expired:
        asyncio.run(training.review_quiz(
            training.ReviewRequest(quiz_id=quiz_id, answers=["x"]), {"tenant_id": "t"}
        ))
    assert expired.value.status_code == 404
