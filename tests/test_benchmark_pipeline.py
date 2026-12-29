"""Unit tests for the EnterpriseRAG-Bench conversion, metrics, BM25 isolation, and Excel/HTML reports."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import load_workbook

sys.path.insert(0, r"d:\Projects\LLM\AutoFlow_V1")

try:
    from benchmark.dataset_utils import (
        annotate_questions_with_coverage,
        convert_questions_to_excel,
        extract_dsid,
        filter_questions_by_coverage,
        load_questions_jsonl,
        scan_local_documents,
    )
    from benchmark.ingest_corpus import build_benchmark_chunks, write_bm25_corpus_jsonl
    from benchmark.metrics import aggregate_benchmark_results, compute_retrieval_metrics
    from benchmark.report_generator import generate_excel_report, generate_html_report
    _HAS_BENCHMARK = True
except ImportError:
    _HAS_BENCHMARK = False
from config import settings
from services.rag_service import RAGService
from tools.rag_retrieval_tool import _ACTIVE_TURN_RAG_NAMESPACE, clear_active_turn_files


class TestBenchmarkPipeline(unittest.TestCase):
    @unittest.skipUnless(_HAS_BENCHMARK, "benchmark package is gitignored")
    def test_dsid_extraction_and_coverage_excel_conversion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            q_path = root / "questions.jsonl"
            docs_dir = root / "documents"
            (docs_dir / "hubspot").mkdir(parents=True)
            (docs_dir / "fireflies").mkdir(parents=True)

            d1 = "dsid_11112222333344445555666677778888"
            d2 = "dsid_aaaa2222333344445555666677778888"
            d3 = "dsid_ffff2222333344445555666677778888"

            (docs_dir / "hubspot" / f"{d1}_deal_acme.txt").write_text("Acme Q3 deal $120k.", encoding="utf-8")
            (docs_dir / "fireflies" / f"{d2}_sync_call.txt").write_text("Call notes for Acme.", encoding="utf-8")

            rows = [
                {
                    "question_id": "q1",
                    "category": "Basic",
                    "question": "What is Acme deal value?",
                    "expected_answer": "$120k",
                    "document_ids": [d1],
                },
                {
                    "question_id": "q2",
                    "category": "Completeness",
                    "question": "Cross-source summary",
                    "expected_answer": "Requires hubspot and missing slack",
                    "document_ids": [d1, d3],
                },
                {
                    "question_id": "q3",
                    "category": "Info Not Found",
                    "question": "Who won the 2030 lottery?",
                    "expected_answer": "Not found in company records.",
                    "document_ids": [],
                },
            ]
            q_path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")

            out_xlsx = root / "questions.xlsx"
            saved_path, stats = convert_questions_to_excel(
                jsonl_path=q_path,
                docs_dir=docs_dir,
                output_path=out_xlsx,
            )
            self.assertTrue(saved_path.exists())
            self.assertEqual(stats["total_questions"], 3)
            self.assertEqual(stats["coverage_counts"]["FULL"], 1)
            self.assertEqual(stats["coverage_counts"]["PARTIAL"], 1)
            self.assertEqual(stats["coverage_counts"]["INFO_NOT_FOUND"], 1)

            wb = load_workbook(saved_path)
            self.assertIn("Summary", wb.sheetnames)
            self.assertIn("Questions", wb.sheetnames)
            self.assertEqual(wb["Questions"].cell(row=2, column=3).value, "FULL")

            doc_idx = scan_local_documents(docs_dir)
            annotated = annotate_questions_with_coverage(load_questions_jsonl(q_path), doc_idx)
            full_only = filter_questions_by_coverage(annotated, coverage_mode="full")
            self.assertEqual([q["question_id"] for q in full_only], ["q1", "q3"])
            self.assertEqual(extract_dsid(f"{d1}_page_0001_part02"), d1)

    @unittest.skipUnless(_HAS_BENCHMARK, "benchmark package is gitignored")
    def test_retrieval_metrics_and_reports_generation(self):
        d1 = "dsid_11112222333344445555666677778888"
        d2 = "dsid_22222222333344445555666677778888"
        d_noise = "dsid_99992222333344445555666677778888"

        retrieved = [
            {"rank": 1, "chunk_id": f"{d_noise}_page_0001", "dataset_doc_uuid": d_noise, "score": 0.03, "source_type": "hubspot", "file_name": "noise.txt", "text_snippet": "Noise snippet"},
            {"rank": 2, "chunk_id": f"{d1}_page_0001", "dataset_doc_uuid": d1, "score": 0.025, "source_type": "hubspot", "file_name": "deal.txt", "text_snippet": "Deal $120k"},
            {"rank": 3, "chunk_id": f"{d2}_page_0001", "dataset_doc_uuid": d2, "score": 0.02, "source_type": "fireflies", "file_name": "call.txt", "text_snippet": "Call signed"},
        ]
        m = compute_retrieval_metrics(retrieved, [d1, d2], ks=(5, 10, 20))
        self.assertEqual(m["recall@5"], 1.0)
        self.assertEqual(m["precision@5"], 0.4)
        self.assertEqual(m["mrr"], 0.5)

        rec = {
            "question_id": "q1",
            "category": "Basic",
            "question": "What is Acme deal value?",
            "expected_answer": "$120k signed on call.",
            "our_answer": "Acme deal is $120k [p.1].",
            "expected_doc_ids": [d1, d2],
            "retrieved_doc_ids_top10": [d_noise, d1, d2],
            "retrieved_chunks": retrieved,
            **m,
            "answer_correctness_score": 92.0,
            "correctness_verdict": "CORRECT",
            "correctness_critique": "Matched amount accurately.",
            "faithfulness_score": 100.0,
            "rag_context_relevance_score": 88.0,
            "rag_context_precision_score": 66.7,
            "citation_accuracy_score": 100.0,
            "hallucination_detected": False,
            "unsupported_claims": [],
            "eval_critique": "Grounded in retrieved docs.",
            "completeness_score": 95.0,
            "e2e_latency_ms": 1450.0,
            "dense_ms": 120.0,
            "bm25_ms": 15.0,
            "rerank_ms": 340.0,
            "eval_latency_ms": 410.0,
            "trace_id": "trace_abc123",
        }
        summary = aggregate_benchmark_results([rec])
        self.assertEqual(summary["overall"]["recall@10"], 1.0)
        self.assertEqual(summary["overall"]["p50_e2e_ms"], 1450.0)
        self.assertEqual(summary["overall"]["p95_e2e_ms"], 1450.0)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            xlsx_out = generate_excel_report([rec], summary, root / "eval.xlsx", session_id="enterprise-rag-bench-test")
            html_out = generate_html_report([rec], summary, root / "eval.html", session_id="enterprise-rag-bench-test")
            self.assertTrue(xlsx_out.exists())
            self.assertTrue(html_out.exists())

            html_text = html_out.read_text(encoding="utf-8")
            self.assertIn("[HIT]", html_text)
            self.assertIn("[MISS]", html_text)
            self.assertIn("enterprise-rag-bench-test", html_text)
            self.assertIn("Acme deal is $120k", html_text)
            self.assertIn("Metrics Guide", html_text)
            self.assertIn("Citations Used in Answer", html_text)

    @unittest.skipUnless(_HAS_BENCHMARK, "benchmark package is gitignored")
    def test_namespace_bm25_corpus_loading_and_scoring(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            docs_dir = root / "documents"
            (docs_dir / "hubspot").mkdir(parents=True)
            d1 = "dsid_11112222333344445555666677778888"
            d2 = "dsid_22222222333344445555666677778888"
            d3 = "dsid_33332222333344445555666677778888"
            (docs_dir / "hubspot" / f"{d1}_acme.txt").write_text(
                "Redwood Inference signed Project Helios with HubSpot ARR $950,000.",
                encoding="utf-8",
            )
            (docs_dir / "hubspot" / f"{d2}_other.txt").write_text(
                "Unrelated renewal note regarding office supplies and catering.",
                encoding="utf-8",
            )
            (docs_dir / "hubspot" / f"{d3}_other2.txt").write_text(
                "Quarterly travel reimbursement guidelines for engineering team.",
                encoding="utf-8",
            )
            chunks = build_benchmark_chunks(docs_dir=docs_dir)
            reports_dir = root / "benchmark_data" / "reports"
            write_bm25_corpus_jsonl(chunks, namespace="test-bench-ns", reports_dir=reports_dir)

            with patch.object(settings, "ROOT_DIR", root):
                RAGService._namespace_bm25_cache.clear()
                results = RAGService.search_bm25(
                    query="Project Helios ARR",
                    selected_file_ids=["*"],
                    top_k=5,
                    namespace="test-bench-ns",
                )
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]["metadata"]["dataset_doc_uuid"], d1)

    def test_rag_namespace_preserved_across_agent_and_parallel_tools(self):
        import asyncio
        import sys
        from langchain_core.messages import AIMessage, HumanMessage
        import agent.chatbot_graph  # noqa: F401
        cg = sys.modules["agent.chatbot_graph"]
        import tools.rag_retrieval_tool as rrt

        async def _run():
            clear_active_turn_files()
            captured_messages = []

            async def _fake_invoke(llm, msgs, **kwargs):
                captured_messages.append(msgs)
                return AIMessage(content="Found in namespace.")

            with patch.object(cg, "invoke_llm_with_retry", new=_fake_invoke):
                state = {
                    "messages": [HumanMessage(content="What happened in the GCP meeting?")],
                    "selected_file_ids": [],
                    "rag_namespace": "enterprise-rag-bench",
                    "enabled_tools": ["retrieve_document_context"],
                    "execution_steps": [],
                    "iteration_count": 0,
                }
                await cg.agent_node(state)
                self.assertTrue(captured_messages)
                sys_texts = "\n".join(str(m.content) for m in captured_messages[0])
                self.assertIn("enterprise-rag-bench", sys_texts)
                self.assertNotIn("No documents are currently selected", sys_texts)

                # Verify parallel_tools_node preserves rag_namespace
                rrt.set_active_turn_files([], user_id="u1", rag_namespace="enterprise-rag-bench")
                await cg.parallel_tools_node({
                    "messages": [AIMessage(content="")],
                    "selected_file_ids": [],
                    "rag_namespace": "enterprise-rag-bench",
                    "execution_steps": [],
                    "evidence": [],
                    "tool_results": [],
                    "attempted_tool_signatures": [],
                    "failed_tool_counts": {},
                    "disabled_turn_tools": [],
                    "total_tool_calls": 0,
                    "iteration_count": 1,
                })
                self.assertEqual(rrt._ACTIVE_TURN_RAG_NAMESPACE, "enterprise-rag-bench")
                clear_active_turn_files()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
