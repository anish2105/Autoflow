"""Unit tests for asynchronous post-turn evaluation, citation auditing, Langfuse, and terminal logging."""

import io
import json
import re
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from services.eval_service import EvalService, audit_citations, extract_grounding_sources


RAG_EVIDENCE = [
    {
        "tool": "retrieve_document_context",
        "input": {"query": "Q3 revenue and margin"},
        "output": (
            "**[Source 1]** Document: `Q3_Report.pdf` | **Page 2** (ID: `doc1_p2`, Score: 0.9120)\n"
            "```text\nQ3 revenue reached $48.2M, up 22% YoY with 64% gross margin.\n```\n\n"
            "**[Source 2]** Document: `Q3_Report.pdf` | **Page 5** (ID: `doc1_p5`, Score: 0.7410)\n"
            "```text\nEmployee headcount grew to 310 across engineering and sales.\n```"
        ),
    }
]

WEB_EVIDENCE = [
    {
        "tool": "web_search",
        "input": {"query": "LangGraph latest version"},
        "output": (
            "### Detailed Sources:\n"
            "[1] **LangGraph Documentation** (Relevance: 0.95)\n"
            "- **URL**: https://langchain-ai.github.io/langgraph/\n"
            "- **Snippet**: LangGraph supports stateful cyclic agent graphs.\n\n"
            "[2] **PyPI LangGraph** (Relevance: 0.89)\n"
            "- **URL**: https://pypi.org/project/langgraph/\n"
            "- **Snippet**: Install via pip install langgraph.\n"
        ),
    }
]


class TestCitationAudit(unittest.TestCase):
    """Tests deterministic citation and page-tag auditing."""

    def test_valid_rag_page_citations(self):
        answer = "Revenue reached $48.2M [p.2] and headcount reached 310 [p.5]."
        score, mismatches = audit_citations(answer, RAG_EVIDENCE)
        self.assertEqual(score, 100.0)
        self.assertEqual(mismatches, [])

    def test_invalid_rag_page_citation_flagged(self):
        answer = "Revenue reached $48.2M [p.2] and EBITDA was $12M [p.99]."
        score, mismatches = audit_citations(answer, RAG_EVIDENCE)
        self.assertEqual(score, 50.0)
        self.assertEqual(len(mismatches), 1)
        self.assertIn("[p.99]", mismatches[0])

    def test_valid_and_invalid_web_citations_and_urls(self):
        answer = (
            "LangGraph builds cyclic graphs [1] and [3]. "
            "See [Docs](https://langchain-ai.github.io/langgraph/) and "
            "[Fake](https://example.com/nonexistent)."
        )
        score, mismatches = audit_citations(answer, WEB_EVIDENCE)
        self.assertEqual(score, 50.0)
        self.assertEqual(len(mismatches), 2)

    def test_extract_grounding_sources_filters_non_grounding(self):
        mixed = RAG_EVIDENCE + [{"tool": "calculate", "input": {"expression": "2+2"}, "output": "4"}]
        block, tools = extract_grounding_sources(mixed)
        self.assertEqual(tools, ["retrieve_document_context"])
        self.assertIn("Q3 revenue reached $48.2M", block)
        self.assertNotIn("2+2", block)


class TestEvalServiceAsync(unittest.IsolatedAsyncioTestCase):
    """Tests end-to-end async evaluation, Langfuse sync, DB persistence, and emoji-free terminal logs."""

    async def test_evaluate_rag_run_success_and_no_emojis(self):
        judge_json = json.dumps(
            {
                "faithfulness_score": 96,
                "hallucination_detected": False,
                "unsupported_claims": [],
                "rag_context_relevance_score": 92,
                "rag_context_precision_score": 50,
                "chunk_relevance_breakdown": [
                    {"source": "Source 1 (Page 2)", "relevant": True, "reason": "Contains revenue"},
                    {"source": "Source 2 (Page 5)", "relevant": False, "reason": "Headcount unused"},
                ],
                "critique": "Answer is grounded on Page 2 revenue data.",
            }
        )
        buf = io.StringIO()
        with (
            patch("services.eval_service._judge_llm") as mock_llm,
            patch(
                "services.eval_service.EvalRepository.create_pending_evaluation",
                new=AsyncMock(return_value={"id": "eval-1"}),
            ),
            patch(
                "services.eval_service.EvalRepository.save_evaluation_result",
                new=AsyncMock(return_value=True),
            ) as mock_save,
            patch(
                "services.eval_service.LangfuseService.record_async_eval_scores",
                return_value=4,
            ) as mock_lf,
            redirect_stdout(buf),
        ):
            mock_llm.ainvoke = AsyncMock(return_value=SimpleNamespace(content=judge_json))
            result = await EvalService.evaluate_run_async(
                user_query="What was Q3 revenue?",
                response_text="Q3 revenue reached $48.2M with 64% gross margin [p.2].",
                evidence_items=RAG_EVIDENCE,
                run_id="11111111-1111-1111-1111-111111111111",
                trace_id="abcdef1234567890abcdef1234567890",
                session_id="thread-1",
            )

        output = buf.getvalue()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["faithfulness_score"], 96.0)
        self.assertEqual(result["rag_context_relevance_score"], 92.0)
        self.assertEqual(result["rag_context_precision_score"], 50.0)
        self.assertEqual(result["citation_accuracy_score"], 100.0)
        self.assertFalse(result["hallucination_detected"])
        self.assertTrue(result["langfuse_synced"])
        mock_lf.assert_called_once()
        mock_save.assert_awaited_once()
        self.assertIn("[ASYNC BACKGROUND EVALUATION]", output)
        self.assertIn("Faithfulness / Groundedness", output)
        # Ensure zero Unicode emoji codepoints appear in terminal output
        self.assertIsNone(re.search(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", output))

    async def test_evaluate_skips_llm_when_no_grounding_tools(self):
        buf = io.StringIO()
        with (
            patch("services.eval_service._judge_llm") as mock_llm,
            redirect_stdout(buf),
        ):
            mock_llm.ainvoke = AsyncMock()
            result = await EvalService.evaluate_run_async(
                user_query="What is 12 * 12?",
                response_text="12 * 12 is 144.",
                evidence_items=[{"tool": "calculate", "input": {"expression": "12*12"}, "output": "144"}],
                run_id=None,
                trace_id=None,
                session_id="thread-2",
            )

        output = buf.getvalue()
        mock_llm.ainvoke.assert_not_called()
        self.assertEqual(result["status"], "skipped")
        self.assertIsNone(result["faithfulness_score"])
        self.assertIn("SKIPPED", output)
        self.assertIsNone(re.search(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", output))

    async def test_schedule_background_eval_non_blocking(self):
        with patch(
            "services.eval_service.EvalService.evaluate_run_async",
            new=AsyncMock(return_value={"status": "skipped"}),
        ) as mock_eval:
            task = EvalService.schedule_background_eval(
                user_query="Hello",
                response_text="Hi there!",
                evidence_items=[],
            )
            self.assertIsNotNone(task)
            await EvalService.wait_for_pending_evals(timeout=2.0)
            mock_eval.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
