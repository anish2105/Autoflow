"""
Asynchronous Post-Turn Evaluation Service.

Runs decoupled background quality audits after the user receives their response:
1. Deterministic Citation & Page-Tag Verification (`[p.X]`, `[N]`, URLs)
2. Single Batched LLM-as-a-Judge Audit:
   - Faithfulness / Hallucination Detection
   - RAG Context Relevance & Context Precision
3. Dual Telemetry Sink:
   - Langfuse trace scoring (`faithfulness`, `rag_context_relevance`,
     `rag_context_precision`, `citation_accuracy`)
   - Supabase `public.run_evaluations` persistence
   - Plain-ASCII ANSI terminal summary via `RAGTerminalLogger`
"""

import asyncio
import json
import re
import time
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

from langchain_core.messages import HumanMessage, SystemMessage

from agent.state import extract_text_content
from config import settings
from db.eval_repository import EvalRepository
from llm.gemini import get_gemini_llm
from services.langfuse_service import LangfuseService
from utils.rag_terminal_logger import RAGTerminalLogger

GROUNDING_TOOLS = {"retrieve_document_context", "web_search", "web_scrape"}
MAX_EVIDENCE_CHARS = 16000
MAX_RESPONSE_CHARS = 8000

# Bound concurrent background judge calls to protect Gemini rate limits
_EVAL_SEMAPHORE = asyncio.Semaphore(2)
_ACTIVE_EVAL_TASKS: Set[asyncio.Task] = set()

_JUDGE_MODEL_NAME = (
    getattr(settings, "VALIDATOR_MODEL", "gemini-2.5-flash") or "gemini-2.5-flash"
)
_judge_llm = get_gemini_llm(
    model_name=_JUDGE_MODEL_NAME,
    temperature=0.0,
    streaming=False,
)

EVAL_JUDGE_SYSTEM_PROMPT = (
    "You are an automated Post-Turn RAG & Groundedness Auditor.\n"
    "Given a User Query, the exact Retrieved Evidence returned by tools, and the Assistant Response, "
    "evaluate three metrics strictly based ONLY on the provided evidence:\n\n"
    "1. FAITHFULNESS / HALLUCINATION (`faithfulness_score`: 0-100):\n"
    "   - Extract key factual claims, numbers, entities, and quotes in the Assistant Response.\n"
    "   - Verify whether each factual claim is directly supported by the Retrieved Evidence.\n"
    "   - Score 90-100 if fully grounded; 70-89 if minor extrapolations; <70 if claims contradict or fabricate facts absent from evidence.\n"
    "   - Set `hallucination_detected = true` if any concrete factual claim, number, or attribution is unsupported or contradicted.\n"
    "   - List each unsupported/fabricated claim concisely in `unsupported_claims`.\n\n"
    "2. RAG CONTEXT RELEVANCE (`rag_context_relevance_score`: 0-100):\n"
    "   - How well do the retrieved chunks/sources match the intent and entities of the User Query?\n\n"
    "3. RAG CONTEXT PRECISION (`rag_context_precision_score`: 0-100):\n"
    "   - What percentage of retrieved sources/chunks actually contributed useful facts to answering the query vs. irrelevant noise?\n"
    "   - Populate `chunk_relevance_breakdown` with each source label, `relevant` (true/false), and a short reason.\n\n"
    "Respond ONLY with valid JSON matching this exact schema:\n"
    "{\n"
    '  "faithfulness_score": 0 to 100,\n'
    '  "hallucination_detected": true/false,\n'
    '  "unsupported_claims": ["..."],\n'
    '  "rag_context_relevance_score": 0 to 100,\n'
    '  "rag_context_precision_score": 0 to 100,\n'
    '  "chunk_relevance_breakdown": [\n'
    '    {"source": "Source 1 (Page X)", "relevant": true, "reason": "short reason"}\n'
    "  ],\n"
    '  "critique": "1-2 sentence objective audit summary"\n'
    "}"
)


def _clamp_score(value: Any, default: float = 0.0) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return round(max(0.0, min(100.0, num)), 1)


def _normalize_url(url: str) -> str:
    parsed = urlparse(url.strip())
    host = parsed.netloc.lower().removeprefix("www.")
    path = parsed.path.rstrip("/")
    return f"{host}{path}"


def audit_citations(
    response_text: str,
    evidence_items: List[Dict[str, Any]],
) -> Tuple[Optional[float], List[str]]:
    """
    Deterministically audit `[p.X]` page tags, `[N]` search indices, and markdown URLs
    in the assistant response against retrieved tool evidence.

    Returns `(citation_accuracy_score_or_none, mismatch_descriptions)`.
    """
    retrieved_pages: Set[int] = set()
    retrieved_search_indices: Set[int] = set()
    retrieved_urls: Set[str] = set()
    rag_ran = False
    web_ran = False

    for item in evidence_items or []:
        tool_name = str(item.get("tool", ""))
        output = str(item.get("output", "") or "")
        tool_input = item.get("input") or {}

        if tool_name == "retrieve_document_context":
            rag_ran = True
            for p_match in re.findall(r"\*\*Page\s+(\d+)\*\*", output, re.IGNORECASE):
                retrieved_pages.add(int(p_match))
        elif tool_name == "web_search":
            web_ran = True
            for idx_match in re.findall(r"^\[(\d+)\]\s+\*\*", output, re.MULTILINE):
                retrieved_search_indices.add(int(idx_match))
            for url_match in re.findall(r"https?://[^\s\)\]>]+", output):
                retrieved_urls.add(_normalize_url(url_match))
        elif tool_name == "web_scrape":
            web_ran = True
            if isinstance(tool_input, dict) and tool_input.get("url"):
                retrieved_urls.add(_normalize_url(str(tool_input["url"])))
            for url_match in re.findall(r"https?://[^\s\)\]>]+", output):
                retrieved_urls.add(_normalize_url(url_match))

    mismatches: List[str] = []
    total_checked = 0
    valid_count = 0

    # 1. Verify [p.X] / [p. 1, p. 2] page citations
    page_tag_groups = re.findall(r"\[([^\]]*\bp\.\s*\d+[^\]]*)\]", response_text, re.IGNORECASE)
    for group in page_tag_groups:
        pages_in_group = [int(p) for p in re.findall(r"\d+", group)]
        for page_num in pages_in_group:
            total_checked += 1
            if not rag_ran:
                mismatches.append(
                    f"Page tag [p.{page_num}] cited, but retrieve_document_context did not run."
                )
            elif page_num not in retrieved_pages:
                avail = sorted(retrieved_pages) if retrieved_pages else []
                mismatches.append(
                    f"Page tag [p.{page_num}] not in retrieved pages {avail}."
                )
            else:
                valid_count += 1

    # 2. Verify inline numeric [N] citations against web_search indices
    # Exclude markdown link prefixes [N](...) and code/array false positives preceded by alnum
    numeric_tags = re.findall(r"(?<![A-Za-z0-9_!])\[(\d+)\](?!\()", response_text)
    if web_ran or numeric_tags:
        for num_str in numeric_tags:
            idx_num = int(num_str)
            # Only audit reasonable citation indices (1..30) when web_search ran or tag looks like citation
            if not web_ran and idx_num > 20:
                continue
            total_checked += 1
            if not web_ran:
                mismatches.append(
                    f"Source tag [{idx_num}] cited, but web_search did not run."
                )
            elif idx_num not in retrieved_search_indices:
                avail = sorted(retrieved_search_indices) if retrieved_search_indices else []
                mismatches.append(
                    f"Source tag [{idx_num}] not in web_search indices {avail}."
                )
            else:
                valid_count += 1

    # 3. Verify explicit markdown hyperlinks [label](https://...) when grounding tools ran
    if web_ran:
        md_links = re.findall(r"\[[^\]]+\]\((https?://[^)\s]+)\)", response_text)
        for link in md_links:
            norm = _normalize_url(link)
            total_checked += 1
            if any(norm == u or norm.startswith(u) or u.startswith(norm) for u in retrieved_urls):
                valid_count += 1
            else:
                mismatches.append(f"URL '{link}' was not observed in web_search/web_scrape outputs.")

    if total_checked == 0:
        # No inline citation tags used; return 100.0 if retrieval ran cleanly, else None
        return (100.0 if (rag_ran or web_ran) else None), mismatches

    score = round((valid_count / total_checked) * 100.0, 1)
    return score, mismatches


def extract_grounding_sources(
    evidence_items: List[Dict[str, Any]],
) -> Tuple[str, List[str]]:
    """Filter and format retrieval/web tool evidence into a bounded prompt block."""
    blocks: List[str] = []
    tools_audited: List[str] = []
    total_chars = 0

    for idx, item in enumerate(evidence_items or [], start=1):
        tool_name = str(item.get("tool", ""))
        if tool_name not in GROUNDING_TOOLS:
            continue
        if tool_name not in tools_audited:
            tools_audited.append(tool_name)

        tool_input = item.get("input", {})
        output = str(item.get("output", "") or "").strip()
        header = f"=== EVIDENCE #{idx} (Tool: {tool_name}, Input: {tool_input}) ==="
        entry = f"{header}\n{output}\n"

        remaining = MAX_EVIDENCE_CHARS - total_chars
        if remaining <= 200:
            break
        if len(entry) > remaining:
            entry = entry[:remaining] + "\n...[truncated for judge context]"
        blocks.append(entry)
        total_chars += len(entry)

    return "\n".join(blocks), tools_audited


def _parse_judge_json(raw_text: str) -> Dict[str, Any]:
    """Parse JSON from LLM judge response, stripping optional markdown code fences."""
    cleaned = (raw_text or "").strip()
    if "```json" in cleaned:
        cleaned = cleaned.split("```json", maxsplit=1)[1].split("```", maxsplit=1)[0].strip()
    elif "```" in cleaned:
        cleaned = cleaned.split("```", maxsplit=1)[1].split("```", maxsplit=1)[0].strip()
    return json.loads(cleaned)


class EvalService:
    """Orchestrates non-blocking post-turn evaluations with Langfuse and Supabase sync."""

    @staticmethod
    def schedule_background_eval(
        user_query: str,
        response_text: str,
        evidence_items: List[Dict[str, Any]],
        run_id: Optional[str] = None,
        trace_id: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> Optional[asyncio.Task]:
        """Schedule `evaluate_run_async` as a tracked background asyncio Task."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None

        task = loop.create_task(
            EvalService.evaluate_run_async(
                user_query=user_query,
                response_text=response_text,
                evidence_items=evidence_items,
                run_id=run_id,
                trace_id=trace_id,
                session_id=session_id,
            )
        )
        _ACTIVE_EVAL_TASKS.add(task)
        task.add_done_callback(_ACTIVE_EVAL_TASKS.discard)
        return task

    @staticmethod
    async def wait_for_pending_evals(timeout: float = 5.0) -> None:
        """Await any currently running background evaluation tasks up to `timeout` seconds."""
        if not _ACTIVE_EVAL_TASKS:
            return
        pending = list(_ACTIVE_EVAL_TASKS)
        try:
            await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=timeout)
        except asyncio.TimeoutError:
            pass

    @staticmethod
    async def evaluate_run_async(
        user_query: str,
        response_text: str,
        evidence_items: List[Dict[str, Any]],
        run_id: Optional[str] = None,
        trace_id: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Execute deterministic citation audit + batched LLM-as-a-Judge audit in background,
        push scores to Langfuse, persist to Supabase, and print plain-ASCII terminal summary.
        """
        start_perf = time.perf_counter()

        if run_id:
            await EvalRepository.create_pending_evaluation(run_id=run_id, trace_id=trace_id)

        citation_score, citation_mismatches = audit_citations(response_text, evidence_items)
        evidence_block, tools_audited = extract_grounding_sources(evidence_items)

        faithfulness_score: Optional[float] = None
        rag_relevance_score: Optional[float] = None
        rag_precision_score: Optional[float] = None
        hallucination_detected = False
        unsupported_claims: List[str] = []
        chunk_breakdown: List[Dict[str, Any]] = []
        critique = ""
        status = "completed"

        if not evidence_block.strip():
            # No retrieval/web grounding ran; skip LLM judge call to conserve quota
            status = "skipped"
            critique = (
                "No retrieval or web grounding tools invoked; LLM judge skipped."
                if not citation_mismatches
                else "No grounding tools invoked, but ungrounded citation tags were detected."
            )
            if citation_mismatches:
                hallucination_detected = True
                unsupported_claims = list(citation_mismatches)
        else:
            trimmed_response = (response_text or "")[:MAX_RESPONSE_CHARS]
            judge_prompt = (
                f"User Query:\n\"{user_query}\"\n\n"
                f"Retrieved Evidence:\n{evidence_block}\n\n"
                f"Assistant Response:\n{trimmed_response}"
            )
            messages = [
                SystemMessage(content=EVAL_JUDGE_SYSTEM_PROMPT),
                HumanMessage(content=judge_prompt),
            ]

            try:
                async with _EVAL_SEMAPHORE:
                    judge_resp = await _judge_llm.ainvoke(messages)
                parsed = _parse_judge_json(extract_text_content(judge_resp.content))

                faithfulness_score = _clamp_score(parsed.get("faithfulness_score"), 100.0)
                rag_relevance_score = _clamp_score(parsed.get("rag_context_relevance_score"), 100.0)
                rag_precision_score = _clamp_score(parsed.get("rag_context_precision_score"), 100.0)
                unsupported_claims = [
                    str(c) for c in (parsed.get("unsupported_claims") or []) if str(c).strip()
                ]
                hallucination_detected = bool(parsed.get("hallucination_detected", False)) or (
                    faithfulness_score < 70.0
                ) or bool(unsupported_claims)
                raw_breakdown = parsed.get("chunk_relevance_breakdown") or []
                if isinstance(raw_breakdown, list):
                    chunk_breakdown = [item for item in raw_breakdown if isinstance(item, dict)]
                critique = str(parsed.get("critique", "Asynchronous audit completed."))
            except Exception as exc:
                status = "failed"
                critique = f"Async judge error: {str(exc)[:200]}"
                print(f"[EvalService] Background LLM judge failed for run {run_id or 'guest'}: {exc}")

        eval_latency_ms = round((time.perf_counter() - start_perf) * 1000, 2)

        # Push scores to Langfuse on the existing trace_id
        langfuse_pushed = 0
        if trace_id:
            langfuse_pushed = LangfuseService.record_async_eval_scores(
                trace_id=trace_id,
                faithfulness_score=faithfulness_score,
                rag_context_relevance_score=rag_relevance_score,
                rag_context_precision_score=rag_precision_score,
                citation_accuracy_score=citation_score,
                hallucination_detected=hallucination_detected,
                unsupported_claims=unsupported_claims,
                citation_mismatches=citation_mismatches,
                critique=critique,
                session_id=session_id,
            )

        result_payload = {
            "trace_id": trace_id,
            "status": status,
            "faithfulness_score": faithfulness_score,
            "rag_context_relevance_score": rag_relevance_score,
            "rag_context_precision_score": rag_precision_score,
            "citation_accuracy_score": citation_score,
            "hallucination_detected": hallucination_detected,
            "unsupported_claims": unsupported_claims,
            "citation_mismatches": citation_mismatches,
            "chunk_relevance_breakdown": chunk_breakdown,
            "tools_audited": tools_audited,
            "critique": critique,
            "judge_model": _JUDGE_MODEL_NAME if evidence_block.strip() else "deterministic",
            "eval_latency_ms": int(eval_latency_ms),
            "langfuse_synced": langfuse_pushed > 0,
        }

        db_saved = False
        if run_id:
            db_saved = await EvalRepository.save_evaluation_result(run_id=run_id, result_data=result_payload)

        RAGTerminalLogger.log_async_evaluation(
            run_id=run_id,
            trace_id=trace_id,
            status=status,
            faithfulness_score=faithfulness_score,
            rag_context_relevance_score=rag_relevance_score,
            rag_context_precision_score=rag_precision_score,
            citation_accuracy_score=citation_score,
            hallucination_detected=hallucination_detected,
            unsupported_claims=unsupported_claims,
            citation_mismatches=citation_mismatches,
            chunk_relevance_breakdown=chunk_breakdown,
            tools_audited=tools_audited,
            judge_model=result_payload["judge_model"],
            critique=critique,
            langfuse_scores_pushed=langfuse_pushed,
            db_saved=db_saved,
            eval_latency_ms=eval_latency_ms,
        )

        return result_payload
