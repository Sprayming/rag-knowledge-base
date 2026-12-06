"""只跑节点级 trace 的 RAG 冒烟脚本。

用与评测相同的检索/生成链路口径跑少量问题，把 query_rewrite / retrieve / generate
三个 span 写入 memory_db/query_traces.db，供评测中台展示节点级证据。

不跑 RAGAS、不覆盖 evaluation_report.json，避免影响既有质量指标。
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

from app.core.trace_store import save_query_trace  # noqa: E402
from app.evaluation.evaluator import TEST_QUESTIONS, generate_answer  # noqa: E402
from app.observability.tracker import TraceContext  # noqa: E402
from app.retrieval.query_rewriter import QueryRewriter  # noqa: E402


def _build_retriever(corpus: str, k: int = 3):
    """用项目实际的本地 BGE-M3 建一个内存检索器。"""

    from langchain_chroma import Chroma
    from langchain_huggingface import HuggingFaceEmbeddings
    from langchain_text_splitters import RecursiveCharacterTextSplitter

    from app.core import config

    splitter = RecursiveCharacterTextSplitter(
        chunk_size=500,
        chunk_overlap=50,
        separators=["\n\n", "\n", "。", "；", "，"],
    )
    chunks = splitter.split_text(corpus)
    embedder = HuggingFaceEmbeddings(
        model_name=config.HF_MODEL_NAME,
        cache_folder=config.HF_CACHE_DIR,
        model_kwargs={"local_files_only": True},
    )
    store = Chroma.from_texts(texts=chunks, embedding=embedder)
    return store.as_retriever(search_kwargs={"k": k})


def _wiki_corpus(db_path: Path) -> tuple[str, list[str]]:
    """把 wiki_pages 拼成检索语料，并用每页首个小标题作为冒烟问题。"""

    import json
    import sqlite3

    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT title, summary, sections FROM wiki_pages ORDER BY id"
        ).fetchall()
    finally:
        conn.close()

    parts: list[str] = []
    questions: list[str] = []
    for title, summary, raw_sections in rows:
        try:
            sections = json.loads(raw_sections or "[]")
        except (TypeError, json.JSONDecodeError):
            sections = []
        parts.append(
            f"# {title}\n{summary or ''}\n"
            + "\n".join(
                f"## {section.get('heading', '')}\n{section.get('body', '')}"
                for section in sections
            )
        )
        heading = sections[0].get("heading") if sections else ""
        questions.append(heading or title)
    return "\n\n".join(parts), questions


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RAG 节点级 trace 冒烟")
    parser.add_argument("--limit", type=int, default=3, help="跑前 N 个问题")
    parser.add_argument(
        "--data",
        default=None,
        help="检索语料路径；缺省从 data/wiki.db 构造",
    )
    args = parser.parse_args(argv)
    if args.limit < 1:
        parser.error("--limit 必须大于等于 1")

    if args.data:
        corpus = Path(args.data).read_text(encoding="utf-8")
        questions = [item["question"] for item in TEST_QUESTIONS]
    else:
        corpus, questions = _wiki_corpus(ROOT / "data" / "wiki.db")

    retriever = _build_retriever(corpus)
    rewriter = QueryRewriter()
    failures = 0
    for question in questions[: args.limit]:
        trace = TraceContext()
        started = time.perf_counter()

        trace.begin_span("query_rewrite")
        try:
            variants = rewriter.rewrite(question, num_variants=1)
            rewritten = variants[1] if len(variants) > 1 else question
            trace.set_output(rewritten)
        except Exception as exc:  # noqa: BLE001 —— 改写失败仍继续检索
            trace.set_error(str(exc))
            rewritten = question
        trace.end_span()

        trace.begin_span("retrieve")
        try:
            docs = retriever.invoke(rewritten)
            contexts = [doc.page_content for doc in docs]
            trace.set_output(f"{len(contexts)} docs")
        except Exception as exc:  # noqa: BLE001
            trace.set_error(str(exc))
            contexts = []
        trace.end_span()

        trace.begin_span("generate")
        try:
            answer = generate_answer(question, contexts)
            if answer.startswith("[API Error]") or answer.startswith("[Error"):
                trace.set_error(answer)
            trace.set_output(answer[:100])
        except Exception as exc:  # noqa: BLE001
            trace.set_error(str(exc))
            answer = ""
        trace.end_span()

        duration_ms = round((time.perf_counter() - started) * 1000, 2)
        success = not any(span.error for span in trace.spans)
        if not success:
            failures += 1
        save_query_trace(
            tenant_id="eval-trace",
            query=question,
            answer=answer,
            duration_ms=duration_ms,
            provider="rag-eval",
            success=success,
            trace_json=trace.to_dict(),
        )
        print(f"[{'ok' if success else 'warn'}] {question[:36]} · {duration_ms}ms")

    print(f"完成 {len(questions[: args.limit])} 条，失败 {failures} 条，已写入 memory_db/query_traces.db")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
