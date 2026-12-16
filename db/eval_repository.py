"""Database repository for asynchronous post-turn LLM evaluation metrics."""

from typing import Any, Dict, Optional

from db.chat_repository import get_supabase_client, is_valid_uuid, sanitize_for_json


class EvalRepository:
    """Manages persistence of asynchronous run evaluation results in Supabase."""

    @staticmethod
    async def create_pending_evaluation(
        run_id: str,
        trace_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Insert or reset a pending evaluation row for a run."""
        client = get_supabase_client()
        if not client or not run_id or not is_valid_uuid(run_id):
            return None
        try:
            payload = {
                "run_id": run_id,
                "trace_id": trace_id,
                "status": "pending",
                "updated_at": "now()",
            }
            res = (
                client.table("run_evaluations")
                .upsert(payload, on_conflict="run_id")
                .execute()
            )
            return res.data[0] if res.data else None
        except Exception as exc:
            print(f"[EvalRepo] Error creating pending evaluation: {exc}")
            return None

    @staticmethod
    async def save_evaluation_result(
        run_id: str,
        result_data: Dict[str, Any],
    ) -> bool:
        """Persist completed, skipped, or failed evaluation metrics for a run."""
        client = get_supabase_client()
        if not client or not run_id or not is_valid_uuid(run_id):
            return False
        try:
            row = {
                "run_id": run_id,
                "trace_id": result_data.get("trace_id"),
                "status": result_data.get("status", "completed"),
                "faithfulness_score": result_data.get("faithfulness_score"),
                "rag_context_relevance_score": result_data.get("rag_context_relevance_score"),
                "rag_context_precision_score": result_data.get("rag_context_precision_score"),
                "citation_accuracy_score": result_data.get("citation_accuracy_score"),
                "hallucination_detected": bool(result_data.get("hallucination_detected", False)),
                "unsupported_claims": sanitize_for_json(result_data.get("unsupported_claims", [])),
                "citation_mismatches": sanitize_for_json(result_data.get("citation_mismatches", [])),
                "chunk_relevance_breakdown": sanitize_for_json(
                    result_data.get("chunk_relevance_breakdown", [])
                ),
                "tools_audited": sanitize_for_json(result_data.get("tools_audited", [])),
                "critique": str(result_data.get("critique", "")),
                "judge_model": str(result_data.get("judge_model", "")),
                "eval_latency_ms": result_data.get("eval_latency_ms"),
                "langfuse_synced": bool(result_data.get("langfuse_synced", False)),
                "updated_at": "now()",
            }
            client.table("run_evaluations").upsert(row, on_conflict="run_id").execute()
            return True
        except Exception as exc:
            print(f"[EvalRepo] Error saving evaluation result: {exc}")
            return False

    @staticmethod
    async def get_evaluation_by_run(
        run_id: str,
        user_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Retrieve stored evaluation metrics for a run, scoped to user_id if provided."""
        client = get_supabase_client()
        if not client or not run_id or not is_valid_uuid(run_id):
            return None
        try:
            if user_id:
                run_res = (
                    client.table("runs")
                    .select("id, conversation_id")
                    .eq("id", run_id)
                    .limit(1)
                    .execute()
                )
                if not run_res.data:
                    return None
                conv_id = run_res.data[0].get("conversation_id")
                conv_res = (
                    client.table("conversations")
                    .select("id")
                    .eq("id", conv_id)
                    .eq("user_id", user_id)
                    .limit(1)
                    .execute()
                )
                if not conv_res.data:
                    return None

            res = (
                client.table("run_evaluations")
                .select("*")
                .eq("run_id", run_id)
                .limit(1)
                .execute()
            )
            return res.data[0] if res.data else None
        except Exception as exc:
            print(f"[EvalRepo] Error fetching evaluation: {exc}")
            return None
