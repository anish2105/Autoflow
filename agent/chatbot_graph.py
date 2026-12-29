import asyncio
import hashlib
import json
import re
import time
from datetime import datetime
from typing import Dict, Any, List, Literal, Optional, Sequence
from langchain_core.messages import AIMessage, ToolMessage, SystemMessage, HumanMessage, BaseMessage
from langgraph.graph import StateGraph, START, END
from langgraph.checkpoint.memory import MemorySaver

from config import settings
from db.chat_repository import ChatRepository
from llm.gemini import get_gemini_llm
from tools import ALL_TOOLS
from tools.rag_retrieval_tool import get_active_turn_files, set_active_turn_files
from agent.state import AgentState, ExecutionStep, ValidationResult, extract_text_content
from utils.rag_terminal_logger import RAGTerminalLogger

# Map tool names to tool instances for direct async parallel execution
TOOL_MAP = {t.name: t for t in ALL_TOOLS}

# Maximum parallel tools allowed per single turn to avoid quota explosion
MAX_PARALLEL_TOOLS_PER_TURN = 6
# Hard per-turn cap across all loop iterations to prevent runaway tool spend
MAX_TOOL_CALLS_PER_TURN = 12
# Trip per-tool circuit breaker after N consecutive failures or empty results in a turn
MAX_CONSECUTIVE_TOOL_FAILURES = 2
# 5 + 5 sliding window & 5,000 embedding-token compaction limits
MEMORY_TURN_WINDOW = 5
MEMORY_TOKEN_LIMIT = 5000

AVAILABLE_TOOL_DESCRIPTIONS = {
    "retrieve_document_context": (
        "- **retrieve_document_context**: Search and retrieve grounded factual evidence and paragraphs from user-selected uploaded documents (PDFs, DOCX, etc.) using Hybrid Search.\n"
        "  * DECISION RULE FOR DOCUMENT QUESTIONS: When the user asks about their uploaded documents, reports, contracts, policies, or files (e.g. 'Summarize this PDF', 'What does section 4 say about termination?', 'Compare these two selected contracts', 'What is the conclusion of my report?'), ALWAYS invoke `retrieve_document_context`.\n"
        "  * DECISION RULE FOR GENERAL QUESTIONS: If the question is general knowledge, concepts, coding, math, or conversation (e.g. 'Explain what RAG means', 'Write a quicksort in Python', 'Hello'), answer directly or use web/math tools. Do NOT invoke `retrieve_document_context`.\n"
        "  * DECISION RULE FOR NO SELECTED FILES: If the user asks about an uploaded document but NO files are selected or attached, do NOT search or hallucinate. Politely instruct: 'Please select one or more documents from the document selector above the chat input so I can examine them.'\n"
        "  * GROUNDED CITATION RULE: Ground your answers strictly on the retrieved document excerpts. Keep the response clean, natural, and readable using tables and bullet points. If referencing pages in your text, keep it simple and compact like `[p.1]`. Do NOT insert long quote strings or cumbersome text inside bracket tags."
    ),
    "web_search": "- **web_search**: Search current events, live news, and documentation across the web.",
    "web_scrape": "- **web_scrape**: Extract, scrape, and read full clean markdown content and text from a specific webpage URL or online PDF link via Firecrawl. Use when the user shares a link to read, summarize, or extract data from.",
    "calculate": "- **calculate**: Accurate mathematical computation.",
    "get_current_time": "- **get_current_time**: Current date, time, and timezone information.",
    "export_chat_pdf": "- **export_chat_pdf**: Generate a polished PDF document (with justified text, bold headers, and styled tables). ONLY invoke when user explicitly asks to export, generate, or download a PDF or report.",
    "export_chat_excel": "- **export_chat_excel**: Generate a clean Excel spreadsheet (with bold center-aligned headers, alternating rows, and gridlines removed). ONLY invoke when user explicitly asks to export, generate, or download an Excel file or spreadsheet.",
    "export_chat_docx": "- **export_chat_docx**: Generate a clean Microsoft Word (.docx) document (with styled headings, lists, inline formatting, and tables). ONLY invoke when user explicitly asks to export, generate, or download a Word document or DOCX file.",
    "export_chat_txt": "- **export_chat_txt**: Generate a plain text transcript dump. ONLY invoke when user explicitly asks to export, dump, or download as text or txt.",
    "process_image": "- **process_image**: Specialized image OCR/analysis tool. (Note: images in conversation history are perceived natively through vision).",
}

def build_agent_system_instruction(enabled_tools: Optional[List[str]] = None) -> str:
    """Build dynamic system prompt tailored strictly to active tools, avoiding hallucinated calls for disabled tools."""
    active_keys = enabled_tools if enabled_tools is not None else list(AVAILABLE_TOOL_DESCRIPTIONS.keys())
    tool_bullets = [AVAILABLE_TOOL_DESCRIPTIONS[k] for k in active_keys if k in AVAILABLE_TOOL_DESCRIPTIONS]
    tools_section = "\n".join(tool_bullets) if tool_bullets else "(No external tools currently active - answer directly using your knowledge)"

    return (
        "You are AutoFlow, an advanced AI Assistant powered by Google Gemini and LangGraph. "
        "You act as the primary Decision Maker and Synthesizer.\n\n"
        "Multimodal Vision Capability:\n"
        "- Images attached in user messages or conversation history are perceived natively through your vision system. "
        "You can directly view, inspect, describe, and answer questions about any images in the chat history without calling external tools.\n\n"
        f"Active Available Tools:\n{tools_section}\n\n"
        "CRITICAL TOOL RESTRICTION: Do NOT call export tools (export_chat_pdf, export_chat_excel, export_chat_docx, export_chat_txt) for ordinary questions. Only call them when the user explicitly requests an export or download in their message (e.g. 'export to docx', 'export to excel', 'download as pdf'). When the user asks to 'extract tables', 'show tables', or 'summarize data', ALWAYS format and render the tables directly in the chat using Markdown tables (| Header 1 | Header 2 |)!\n\n"
        "When tools are used, immediately synthesize the results into a complete, thorough, and structured response.\n\n"
        "Formatting & Presentation Standards:\n"
        "1. **Code Blocks**: Always enclose code in fenced code blocks with explicit language tags (e.g. ```python, ```javascript, ```json, ```sql, ```bash).\n"
        "2. **Math & Formulas**: Express formulas and equations clearly using standard LaTeX math notations (e.g. $E = mc^2$, $$\\int_0^\\infty e^{-x} dx = 1$$).\n"
        "3. **Tables**: Use Markdown tables (| Column 1 | Column 2 |) for summaries, comparisons, and structured answers.\n"
        "4. **Typography**: Use bold headers, bullet points, and numbered lists to structure complex answers.\n"
        "5. **Tools & Parallel Execution**: When research, email queries, or computation is needed, issue focused tool calls.\n"
        "6. **Citations**: When citing information from web_search, use bracketed numbers like `[1]`. When citing documents, keep inline page tags simple like `[p.1]`. The AutoFlow interface automatically displays the full list of retrieved document chunks and sources at the end of the answer.\n"
        "7. **Multi-Part Completeness**: If the user prompt contains multiple questions, sub-tasks, or conditions, answer every single part thoroughly."
    )

SYSTEM_INSTRUCTION = build_agent_system_instruction()

VALIDATOR_SYSTEM_PROMPT = (
    "You are a Task Completeness Validator in an autonomous reasoning workflow.\n"
    "Your SOLE purpose is to evaluate whether the assistant's generated response has adequately answered "
    "the user's questions, requests, and comparisons, or if core parts remain unaddressed.\n\n"
    "80% COMPLETENESS THRESHOLD RULE:\n"
    "- Calculate a `completeness_score` from 0 to 100 representing how thoroughly the user's core requests, queries, and comparisons have been answered.\n"
    "- If `completeness_score >= 80`, you MUST set `sufficient = true`. The task is considered complete and no further iterations are needed.\n"
    "- When substantive answers, data, tables, analyses, or generated content are provided in the chat response, secondary file/export formats (such as asking for a PDF/Word download or cosmetic nuances) DO NOT disqualify the response if the text is present. Mark completeness_score >= 80 and sufficient = true.\n"
    "- ONLY mark `sufficient = false` (completeness_score < 80) if major core questions, key comparisons, or fundamental sub-tasks were completely ignored or left unaddressed.\n\n"
    "CRITICAL RULES:\n"
    "1. DO NOT evaluate whether the facts, data, or search findings are true or false. You are NOT a fact-checker.\n"
    "2. If the user's query is simple, conversational (e.g. 'hello', 'thanks', 'explain X'), or standard Q&A, and the assistant answered, mark completeness_score = 100 and sufficient = true.\n"
    "3. For multi-part queries and comparisons, evaluate if at least 80% of the questions/comparisons were answered. If so, mark completeness_score >= 80 and sufficient = true.\n"
    "4. If the assistant provided a comprehensive solution, do NOT demand minor stylistic perfection or loop the agent unnecessarily.\n\n"
    "Respond ONLY with a valid JSON object matching this exact schema:\n"
    "{\n"
    '  "completeness_score": 0 to 100,\n'
    '  "sufficient": true/false,\n'
    '  "confidence": 0.0 to 1.0,\n'
    '  "missing_information": ["unanswered core question, missing comparison, or major omitted element", ...],\n'
    '  "issues": [],\n'
    '  "critique": "1-sentence summary of completeness and whether the 80% threshold is satisfied"\n'
    "}"
)


# Base streaming LLM instance for dynamic tool binding
base_streaming_llm = get_gemini_llm(
    model_name=settings.GEMINI_MODEL,
    temperature=settings.GEMINI_TEMPERATURE,
    streaming=True,
)

# Initialize LLM with default all tools
model_with_tools = base_streaming_llm.bind_tools(ALL_TOOLS)

# Validator LLM instance: Dedicated gemini-2.5-flash model for high-precision completeness validation
VALIDATOR_MODEL_NAME = getattr(settings, "VALIDATOR_MODEL", "gemini-2.5-flash") or "gemini-2.5-flash"
validator_llm = get_gemini_llm(
    model_name=VALIDATOR_MODEL_NAME,
    temperature=0.1,
    streaming=False,
)

# Summarizer LLM instance (dedicated low temperature for high-retention condensation)
summarizer_llm = get_gemini_llm(
    model_name=settings.GEMINI_MODEL,
    temperature=0.2,
    streaming=False,
)

# Checkpointer for conversation state persistence
memory_checkpointer = MemorySaver()


# ==============================================================================
# Persistent Conversation Memory, Key-Value JSON Extraction & Summarization
# ==============================================================================
SUMMARIZER_SYSTEM_PROMPT = (
    "You are an expert conversation memory synthesizer and structured fact extractor.\n"
    "Your objective is to produce BOTH:\n"
    "1. A concise, high-retention narrative summary (`narrative_summary`) of the conversation turns.\n"
    "2. A structured key-value JSON dictionary (`key_value_facts`) storing critical durable facts "
    "that must remain permanently attached to the session regardless of token compaction.\n\n"
    "CRITICAL PRESERVATION RULES:\n"
    "- Extract `snake_case` key-value pairs for user names/roles, project/service names, budgets, "
    "exact numbers/metrics, deadlines/dates, tech stack/model selections, constraints, and explicit preferences.\n"
    "- Preserve and carry forward vital facts from any prior summary and prior key_value_facts.\n"
    "- Omit empty, null, or placeholder values (do not output 'unknown' or 'N/A').\n\n"
    "Respond ONLY with valid JSON matching this exact schema:\n"
    "{\n"
    '  "narrative_summary": "- bullet-point synthesis of goals, context, and conclusions...",\n'
    '  "key_value_facts": {\n'
    '    "example_key": "exact durable value"\n'
    "  }\n"
    "}"
)

_IGNORED_FACT_VALUES = {"", "none", "null", "n/a", "na", "unknown", "not specified", "unspecified"}


def _message_text_for_tokens(content: Any) -> str:
    """Extract text for embedding token counting, replacing inline base64 image payloads."""
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "image_url":
                parts.append("[image attachment]")
            else:
                parts.append(extract_text_content(item))
        return "\n".join(p for p in parts if p)
    return extract_text_content(content)


def count_message_tokens(messages: Sequence[BaseMessage], llm=None) -> int:
    """
    Count tokens of messages using the configured Google Gemini embedding model
    (`settings.EMBEDDING_MODEL`) via `google.genai`, with graceful offline fallback.
    """
    if not messages:
        return 0
    combined_text = "\n".join(_message_text_for_tokens(m.content) for m in messages).strip()
    if not combined_text:
        return 0

    try:
        if settings.GEMINI_API_KEY:
            from google import genai

            client = genai.Client(api_key=settings.GEMINI_API_KEY)
            resp = client.models.count_tokens(
                model=settings.EMBEDDING_MODEL,
                contents=combined_text,
            )
            total = getattr(resp, "total_tokens", None)
            if total is not None:
                return int(total)
    except Exception:
        pass

    try:
        if llm and hasattr(llm, "get_num_tokens"):
            return int(llm.get_num_tokens(combined_text))
    except Exception:
        pass

    return max(1, len(combined_text) // 4)


async def count_message_tokens_async(messages: Sequence[BaseMessage], llm=None) -> int:
    """Non-blocking async wrapper for embedding-model token counting."""
    return await asyncio.to_thread(count_message_tokens, messages, llm)


def extract_clean_conversation_history(messages: Sequence[BaseMessage]) -> List[BaseMessage]:
    """
    Extracts clean conversation turns (User Input and AI Agent Final Response only).
    Excludes intermediate ToolMessages and strips bulky base64 images from completed turns.
    """
    clean_history: List[BaseMessage] = []
    for m in messages:
        if isinstance(m, HumanMessage):
            if isinstance(m.content, list):
                text_parts = []
                had_image = False
                for item in m.content:
                    if isinstance(item, dict) and item.get("type") == "image_url":
                        had_image = True
                    else:
                        txt = extract_text_content(item).strip()
                        if txt:
                            text_parts.append(txt)
                if had_image:
                    text_parts.append("[Image uploaded and analyzed in earlier turn]")
                clean_history.append(HumanMessage(content="\n".join(text_parts)))
            else:
                clean_history.append(m)
        elif isinstance(m, AIMessage):
            text = extract_text_content(m.content).strip()
            if text:
                clean_history.append(AIMessage(content=text))
    return clean_history


def format_messages_for_summary(messages: Sequence[BaseMessage]) -> str:
    """Format a sequence of clean user and assistant messages into a readable conversation transcript for the summarizer."""
    lines = []
    turn_idx = 1
    for m in messages:
        if isinstance(m, HumanMessage):
            content = extract_text_content(m.content).strip()
            lines.append(f"[User (Turn #{turn_idx})]: {content}")
        elif isinstance(m, AIMessage):
            content = extract_text_content(m.content).strip()
            if content:
                lines.append(f"[Assistant (Turn #{turn_idx})]: {content}")
                turn_idx += 1
    return "\n\n".join(lines)


def _merge_memory_facts(
    existing_facts: Optional[Dict[str, Any]],
    new_facts: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Deterministically merge key-value facts, preserving older keys against empty/placeholder overwrites."""
    merged: Dict[str, Any] = dict(existing_facts) if isinstance(existing_facts, dict) else {}
    if not isinstance(new_facts, dict):
        return merged

    for raw_k, raw_v in new_facts.items():
        key = re.sub(r"[^a-z0-9_]+", "_", str(raw_k).strip().lower()).strip("_")
        if not key or raw_v is None:
            continue
        if isinstance(raw_v, (list, dict)):
            if not raw_v:
                continue
            val = raw_v
        else:
            val_str = str(raw_v).strip()
            if val_str.lower() in _IGNORED_FACT_VALUES:
                continue
            val = raw_v if isinstance(raw_v, (bool, int, float)) else val_str
        merged[key] = val
    return merged


def _parse_memory_summary_response(raw_text: str) -> tuple[str, Dict[str, Any]]:
    """Parse structured JSON summary + key_value_facts with graceful plain-text fallback."""
    cleaned = (raw_text or "").strip()
    if "```json" in cleaned:
        cleaned = cleaned.split("```json", maxsplit=1)[1].split("```", maxsplit=1)[0].strip()
    elif "```" in cleaned:
        cleaned = cleaned.split("```", maxsplit=1)[1].split("```", maxsplit=1)[0].strip()

    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            narrative = str(parsed.get("narrative_summary") or parsed.get("summary") or "").strip()
            facts = parsed.get("key_value_facts") or parsed.get("facts") or {}
            return narrative, (facts if isinstance(facts, dict) else {})
    except Exception:
        pass
    return (raw_text or "").strip(), {}


async def manage_conversation_memory(
    messages: Sequence[BaseMessage],
    existing_summary: Optional[str] = None,
    existing_facts: Optional[Dict[str, Any]] = None,
    summarized_count: Optional[int] = 0,
    llm=None,
    conversation_id: Optional[str] = None,
) -> tuple[Optional[str], Dict[str, Any], List[BaseMessage], int, Dict[str, Any]]:
    """
    Manages chat history with a 5 + 5 sliding window AND 5,000-token embedding compaction:
    - Counts completed unsummarized history tokens using `settings.EMBEDDING_MODEL`.
    - Triggers summarization whenever EITHER:
      1. Turn window reached (`num_unsummarized >= 5`, i.e., on the 6th turn summarize turns 1-5;
         then turns 6-10 form the next 5-turn block, summarizing on the 11th turn, etc.), OR
      2. Token budget exceeded (`history_tokens > 5000` across completed unsummarized turns/responses).
    - Extracts BOTH a rolling `summary` and a structured `memory_facts` key-value JSON dictionary
      persisted to Supabase `public.conversations` and always appended irrespective of the 5k limit.
    - Active Turn Invariant: `messages[current_turn_start:]` is never modified or sliced.
    """
    summarized_count = summarized_count or 0
    current_facts: Dict[str, Any] = dict(existing_facts) if isinstance(existing_facts, dict) else {}

    user_indices = [idx for idx, m in enumerate(messages) if isinstance(m, HumanMessage)]
    total_user_inputs = len(user_indices)

    if not user_indices:
        return (
            existing_summary,
            current_facts,
            list(messages),
            summarized_count,
            {"trigger_reason": "none", "history_tokens": 0, "unsummarized_turns": 0, "summarized_turns": 0},
        )

    current_turn_start = user_indices[-1]
    completed_user_indices = user_indices[:-1]
    unsummarized_completed = [idx for idx in completed_user_indices if idx >= summarized_count]
    num_unsummarized = len(unsummarized_completed)

    clean_past = extract_clean_conversation_history(messages[summarized_count:current_turn_start])
    active_turn = list(messages[current_turn_start:])
    past_tokens = await count_message_tokens_async(clean_past) if clean_past else 0

    hit_turn_window = num_unsummarized >= MEMORY_TURN_WINDOW
    hit_token_limit = (num_unsummarized >= 1) and (past_tokens > MEMORY_TOKEN_LIMIT)

    if not hit_turn_window and not hit_token_limit:
        return (
            existing_summary,
            current_facts,
            clean_past + active_turn,
            summarized_count,
            {
                "trigger_reason": "none",
                "history_tokens": past_tokens,
                "unsummarized_turns": num_unsummarized,
                "summarized_turns": 0,
            },
        )

    if hit_turn_window and hit_token_limit:
        trigger_reason = "turn_and_token_limit"
    elif hit_token_limit:
        trigger_reason = "token_limit_5000"
    else:
        trigger_reason = "turn_limit_5_plus_5"

    # Summarize oldest 5 turns if >5 turns arrived under token limit, else summarize all completed unsummarized turns
    if hit_turn_window and not hit_token_limit and num_unsummarized > MEMORY_TURN_WINDOW:
        cutoff_idx = unsummarized_completed[MEMORY_TURN_WINDOW]
        turns_condensed = MEMORY_TURN_WINDOW
    else:
        cutoff_idx = current_turn_start
        turns_condensed = num_unsummarized

    msgs_to_summarize = messages[summarized_count:cutoff_idx]
    clean_to_summarize = extract_clean_conversation_history(msgs_to_summarize)
    new_summarized_count = cutoff_idx

    clean_recent_past = extract_clean_conversation_history(messages[cutoff_idx:current_turn_start])
    recent_messages = clean_recent_past + active_turn

    if not clean_to_summarize:
        return (
            existing_summary,
            current_facts,
            recent_messages,
            summarized_count,
            {
                "trigger_reason": "none",
                "history_tokens": past_tokens,
                "unsummarized_turns": num_unsummarized,
                "summarized_turns": 0,
            },
        )

    formatted_new_msgs = format_messages_for_summary(clean_to_summarize)
    prompt_parts = []
    if existing_summary:
        prompt_parts.append(
            f"### PRIOR PERSISTENT SUMMARY:\n{existing_summary}"
        )
    if current_facts:
        prompt_parts.append(
            f"### PRIOR KEY-VALUE MEMORY FACTS (JSON):\n{json.dumps(current_facts, indent=2)}"
        )
    prompt_parts.append(
        f"### COMPLETED CONVERSATION TURNS TO SUMMARIZE ({turns_condensed} turn(s)):\n{formatted_new_msgs}"
    )
    prompt_parts.append(
        "Produce the updated `narrative_summary` and `key_value_facts` JSON integrating all durable entities, "
        "dates, budgets, numbers, preferences, constraints, and decisions."
    )

    summary_prompt = "\n\n".join(prompt_parts)
    time_str = datetime.now().strftime("%H:%M:%S")

    try:
        print(
            f"[AutoFlow Graph] [{time_str}] Memory compaction triggered ({trigger_reason}): "
            f"summarizing {turns_condensed} turn(s), embedding_tokens={past_tokens}, total_user_inputs={total_user_inputs}..."
        )
        sum_messages = [
            SystemMessage(content=SUMMARIZER_SYSTEM_PROMPT),
            HumanMessage(content=summary_prompt),
        ]
        sum_response = await invoke_llm_with_retry(llm, sum_messages, max_retries=2, initial_delay=2.0)
        narrative_summary, new_facts = _parse_memory_summary_response(extract_text_content(sum_response.content))
        updated_summary = narrative_summary or existing_summary
        updated_facts = _merge_memory_facts(current_facts, new_facts)

        if conversation_id:
            await ChatRepository.update_conversation_memory(
                conversation_id=conversation_id,
                memory_summary=updated_summary,
                memory_facts=updated_facts,
                summarized_message_count=new_summarized_count,
            )

        print(
            f"[AutoFlow Graph] [{time_str}] -> Compaction complete: summary={len(updated_summary or '')} chars, "
            f"key_value_facts={len(updated_facts)} key(s)."
        )
        return (
            updated_summary,
            updated_facts,
            recent_messages,
            new_summarized_count,
            {
                "trigger_reason": trigger_reason,
                "history_tokens": past_tokens,
                "unsummarized_turns": num_unsummarized,
                "summarized_turns": turns_condensed,
            },
        )
    except Exception as err:
        print(f"[AutoFlow Graph] [{time_str}] Summarizer fallback error: {err}")
        return (
            existing_summary,
            current_facts,
            recent_messages,
            new_summarized_count,
            {
                "trigger_reason": f"{trigger_reason}_error",
                "history_tokens": past_tokens,
                "unsummarized_turns": num_unsummarized,
                "summarized_turns": turns_condensed,
            },
        )


def _resolve_llm_model_and_streaming(llm) -> tuple[str, bool]:
    """Inspect wrapped or bound LangChain LLM to determine model name and streaming flag."""
    target = getattr(llm, "bound", llm)
    model_name = str(getattr(target, "model", "") or settings.GEMINI_MODEL)
    streaming = bool(getattr(target, "streaming", True))
    return model_name, streaming


async def invoke_llm_with_retry(llm, messages, max_retries: int = 2, initial_delay: float = 1.5, timeout_seconds: float = 45.0):
    """Invoke LLM with timeout, graceful retry, exponential backoff, and model fallback on 503/geo/timeout errors."""
    for attempt in range(max_retries + 1):
        try:
            return await asyncio.wait_for(llm.ainvoke(messages), timeout=timeout_seconds)
        except Exception as e:
            err_msg = str(e)
            is_timeout = isinstance(e, asyncio.TimeoutError) or "TimeoutError" in type(e).__name__
            is_transient = is_timeout or any(
                k in err_msg
                for k in [
                    "429",
                    "RESOURCE_EXHAUSTED",
                    "quota",
                    "Rate limit",
                    "503",
                    "UNAVAILABLE",
                    "Service Unavailable",
                    "high demand",
                    "Spikes in demand",
                    "500",
                    "502",
                    "504",
                    "Overloaded",
                ]
            )
            if is_transient and attempt < max_retries:
                delay = initial_delay * (attempt + 1)
                print(f"[AutoFlow LLM] Transient error encountered ({type(e).__name__}: {err_msg[:60]}...). Retrying {attempt+1}/{max_retries} in {delay}s...")
                await asyncio.sleep(delay)
                continue

            current_model, is_streaming = _resolve_llm_model_and_streaming(llm)
            should_fallback = is_timeout or any(
                k in err_msg
                for k in [
                    "503",
                    "UNAVAILABLE",
                    "high demand",
                    "Spikes in demand",
                    "FAILED_PRECONDITION",
                    "User location is not supported",
                    "NOT_FOUND",
                    "is not found for API version",
                ]
            )
            if should_fallback and "gemini-2.5-flash" not in current_model.lower():
                try:
                    print(
                        f"[AutoFlow LLM] Model '{current_model}' unavailable ({err_msg[:80]}...). "
                        "Engaging automatic fallback to 'gemini-2.5-flash'..."
                    )
                    fallback_base = get_gemini_llm(
                        model_name="gemini-2.5-flash",
                        temperature=0.2,
                        streaming=is_streaming,
                    )
                    if hasattr(llm, "bound") and hasattr(llm, "kwargs") and llm.kwargs.get("tools"):
                        fallback_llm = fallback_base.bind_tools(llm.kwargs["tools"])
                    elif hasattr(llm, "bound") and hasattr(llm.bound, "tools"):
                        tools = getattr(llm.bound, "tools", None)
                        fallback_llm = fallback_base.bind_tools(tools) if tools else fallback_base
                    elif hasattr(llm, "tools"):
                        fallback_llm = fallback_base.bind_tools(llm.tools)
                    else:
                        fallback_llm = fallback_base
                    return await fallback_llm.ainvoke(messages)
                except Exception as fb_err:
                    print(f"[AutoFlow LLM] Fallback model invocation error: {fb_err}")
                    raise fb_err from e
            raise e


async def agent_node(state: AgentState) -> Dict[str, Any]:
    """Agent node: Evaluates user query and prior critique to emit direct answer or parallel tool calls."""
    start_time = time.perf_counter()
    messages = list(state.get("messages", []))
    iteration = state.get("iteration_count", 0) + 1
    step_num = len(state.get("execution_steps", [])) + 1
    time_str = datetime.now().strftime("%H:%M:%S")

    # Determine research goal from last user message if not set
    research_goal = state.get("research_goal")
    if not research_goal and messages:
        for msg in reversed(messages):
            if isinstance(msg, HumanMessage):
                research_goal = extract_text_content(msg.content)
                break

    # 1. Manage conversation history with 5 + 5 sliding window & 5,000 embedding-token compaction:
    # Retains only clean User & AI responses in past history (strips ToolMessages and old base64 images).
    # Summarizes when >= 5 completed unsummarized turns accumulate (6th turn) OR tokens > 5,000,
    # while persisting structured key-value JSON facts in Supabase that stay attached irrespective of 5k limits.
    summary, memory_facts, context_messages, count_summarized, _mem_meta = await manage_conversation_memory(
        messages=messages,
        existing_summary=state.get("summary"),
        existing_facts=state.get("memory_facts"),
        summarized_count=state.get("summarized_message_count", 0),
        llm=summarizer_llm,
        conversation_id=state.get("conversation_id"),
    )

    llm_messages = list(context_messages)

    # 2. If previous validation indicated incomplete coverage of user query (< 80%), inject targeted guidance
    validation = state.get("validation")
    is_followup = bool(validation and not validation.get("sufficient", True))
    missing_parts = validation.get("missing_information", []) if is_followup else None
    critique = validation.get("critique", "") if is_followup else None

    RAGTerminalLogger.log_agent_turn(
        iteration=iteration,
        research_goal=research_goal or "User query",
        is_followup=is_followup,
        missing_parts=missing_parts,
        critique=critique,
    )

    if validation and not validation.get("sufficient", True):
        missing_text = "; ".join(missing_parts) if missing_parts else "unaddressed aspects of the query"
        continuation_msg = (
            f"[Task Completeness Feedback - Iteration {iteration}]:\n"
            f"The previous output addressed part of the request, but the following specific questions, comparisons, or items were not yet completed (< 80%):\n"
            f"- Missing / Unaddressed parts: {missing_text}\n"
            f"- Completeness guidance: {critique}\n"
            f"CRITICAL INSTRUCTION: DO NOT repeat or apologize for the content already generated above. "
            f"Directly and concisely provide ONLY the missing answers, calculations, or comparisons requested."
        )
        llm_messages.append(HumanMessage(content=continuation_msg))

    # 3. Prepend dynamic system instruction tailored strictly to active tools, custom workflow prefix, and PERSISTENT SUMMARY
    enabled_tools = state.get("enabled_tools")
    prefix = state.get("system_prompt_prefix")
    base_instructions = build_agent_system_instruction(enabled_tools)
    if prefix and prefix.strip():
        full_system_text = f"## CUSTOM AGENT WORKFLOW SYSTEM PROMPT\n{prefix.strip()}\n\n---\n{base_instructions}"
    else:
        full_system_text = base_instructions
    system_messages = [SystemMessage(content=full_system_text)]
    if summary:
        summary_system_msg = SystemMessage(
            content=(
                "## PERSISTENT CONVERSATION MEMORY SUMMARY\n"
                "The following is an accumulated, verified summary of prior messages from earlier in this conversation. "
                "Use it as active context for user intentions, entities, dates, and previous conclusions:\n\n"
                f"{summary}\n"
                "---"
            )
        )
        system_messages.append(summary_system_msg)
    if memory_facts:
        facts_json_str = json.dumps(memory_facts, indent=2, ensure_ascii=False)
        system_messages.append(
            SystemMessage(
                content=(
                    "## PERSISTENT KEY-VALUE MEMORY FACTS (ALWAYS RETAINED)\n"
                    "These critical key-value facts from Supabase conversation memory are ALWAYS appended "
                    "to your context irrespective of the 5,000-token compaction limit:\n"
                    f"```json\n{facts_json_str}\n```"
                )
            )
        )

    # 4. Inject trusted Document RAG Scope into prompt
    selected_files = state.get("selected_file_ids")
    rag_namespace = state.get("rag_namespace")
    if selected_files or rag_namespace:
        scope_desc = (
            f"an isolated knowledge base namespace '{rag_namespace}'"
            if rag_namespace and not selected_files
            else f"{len(selected_files)} document(s) for this query: {selected_files}"
        )
        files_system_msg = SystemMessage(
            content=(
                f"## ATTACHED / SELECTED DOCUMENTS SCOPE\n"
                f"The user has attached {scope_desc}.\n"
                f"When answering questions about meetings, internal docs, or workspace knowledge, ALWAYS invoke the `retrieve_document_context` tool with a specific search query.\n"
                f"Ground your answer strictly on retrieved excerpts. Keep your response clean, natural, and well-structured using markdown tables and bullet points. Do not insert quote strings inside citation tags."
            )
        )
        system_messages.append(files_system_msg)
    else:
        files_system_msg = SystemMessage(
            content=(
                "## ATTACHED / SELECTED DOCUMENTS SCOPE\n"
                "No documents are currently selected. If the user asks about an uploaded document, report, or contract, "
                "do NOT guess or hallucinate. Politely instruct: 'Please select one or more documents from the document selector above the chat input so I can examine them.'"
            )
        )
        system_messages.append(files_system_msg)

    # 5. Dynamic Tool Binding, Circuit Breaker Filtering, & Disabled-Tool Out-of-Scope Guidance
    enabled_tools = state.get("enabled_tools")
    disabled_turn_tools = set(state.get("disabled_turn_tools") or [])
    total_tool_calls = int(state.get("total_tool_calls") or 0)

    if enabled_tools is not None:
        effective_enabled = [name for name in enabled_tools if name not in disabled_turn_tools]
        active_tool_instances = [t for t in ALL_TOOLS if getattr(t, "name", "") in effective_enabled]
        current_llm = base_streaming_llm.bind_tools(active_tool_instances) if active_tool_instances else base_streaming_llm

        disabled_tool_names = [getattr(t, "name", "") for t in ALL_TOOLS if getattr(t, "name", "") not in enabled_tools]
        if disabled_tool_names:
            tool_display_map = {
                "web_search": "Web Search (Tavily)",
                "web_scrape": "Web Scraper & Reader (Firecrawl)",
                "calculate": "Calculator & Math Engine",
                "get_current_time": "Date, Time & Timezones",
                "export_chat_pdf": "PDF Transcript Exporter",
                "export_chat_excel": "Excel Spreadsheet Exporter",
                "export_chat_docx": "Word Document Exporter (DOCX)",
                "export_chat_txt": "Plain Text Exporter",
                "retrieve_document_context": "Document Context Retrieval (RAG)",
                "process_image": "Multimodal Vision Analysis",
            }
            disabled_labels = [tool_display_map.get(name, name) for name in disabled_tool_names]

            tool_restriction_content = (
                f"## CURRENT USER TOOL PREFERENCES & OUT-OF-SCOPE CAPABILITIES\n"
                f"The user has explicitly TOGGLED OFF the following tool(s) in their Tools settings:\n"
                f"- Disabled Tool IDs: {', '.join(disabled_tool_names)}\n"
                f"- Disabled Tool Names: {', '.join(disabled_labels)}\n\n"
                f"CRITICAL BEHAVIORAL RULES FOR DISABLED TOOLS:\n"
                f"These disabled tools are STRICTLY OUT OF SCOPE. You have NOT been provided with tool-call schemas for them and CANNOT invoke them.\n\n"
                f"1. **LIVE WEB SEARCH (`web_search` toggled off)**:\n"
                f"   - When the user asks a question about current events, live news, or documentation, provide the most helpful, comprehensive answer you can using your internal parametric knowledge.\n"
                f"   - ALWAYS append a clear, polite notice at the bottom:\n"
                f"     '> *Note: Live Web Search is currently toggled off in your Tools settings. To search the live web and retrieve real-time sources, please enable **Web Search** in the Tools panel.*'\n\n"
                f"2. **EXPORT TOOLS (`export_chat_pdf`, `export_chat_excel`, `export_chat_docx`, `export_chat_txt` toggled off)**:\n"
                f"   - If the user explicitly asks to export, generate, or download a PDF, Word document, Excel spreadsheet, or text file and that tool is toggled off, DO NOT attempt to call the export tool.\n"
                f"   - Instead, solve the user's request completely by presenting all requested data, tables, and formatted content directly in the chat using standard Markdown tables (`| Col 1 | Col 2 |`) or formatted sections.\n"
                f"   - ALWAYS append a clear notice at the bottom:\n"
                f"     '> *Note: [Format] export is currently unavailable because the tool is toggled off in your Tools settings. Your data has been generated above in the chat. To download the file directly, please enable **[Tool Name]** in the Tools panel.*'\n\n"
                f"3. **WEB SCRAPER (`web_scrape` toggled off)**:\n"
                f"   - If the user provides a URL to scrape or inspect, explain what you know about the topic/site, and state:\n"
                f"     '> *Note: Web Scraper (Firecrawl) is currently toggled off. Please enable it in the Tools panel to inspect and extract live URL content.*'\n\n"
                f"4. **DOCUMENT RETRIEVAL (`retrieve_document_context` toggled off)**:\n"
                f"   - If the user asks about their uploaded documents, state:\n"
                f"     '> *Note: Document Retrieval is currently toggled off in your Tools settings. Please enable Document Retrieval in the Tools panel to query your files.*'\n\n"
                f"5. **CALCULATOR (`calculate` toggled off)**:\n"
                f"   - Perform the arithmetic or algebraic calculation manually in chat with step-by-step working, and note that the external calculation tool is currently toggled off.\n\n"
                f"6. **TIME & TIMEZONE (`get_current_time` toggled off)**:\n"
                f"   - If the user asks for exact current local/world time, note that the temporal clock tool is toggled off.\n\n"
                f"GENERAL INSTRUCTION: If the user directly insists on using a specific tool that is toggled off, politely inform the user that the tool is currently toggled off in their settings and guide them to toggle it back ON in the Tools panel on the left navigation."
            )
            system_messages.append(SystemMessage(content=tool_restriction_content))
    else:
        if disabled_turn_tools:
            active_tool_instances = [
                t for t in ALL_TOOLS if getattr(t, "name", "") not in disabled_turn_tools
            ]
            current_llm = (
                base_streaming_llm.bind_tools(active_tool_instances)
                if active_tool_instances
                else base_streaming_llm
            )
        else:
            current_llm = model_with_tools

    if disabled_turn_tools:
        system_messages.append(
            SystemMessage(
                content=(
                    "## CIRCUIT BREAKER NOTICE\n"
                    f"The following tool(s) failed or returned empty results repeatedly in this turn and have been paused: "
                    f"{', '.join(sorted(disabled_turn_tools))}.\n"
                    "Do NOT attempt to call them again. Answer using other tools or synthesize honestly from the evidence already gathered."
                )
            )
        )

    # Loop & Budget Protection: Enforce direct synthesis if iteration >= 4 or turn tool budget reached
    if iteration >= 4 or total_tool_calls >= MAX_TOOL_CALLS_PER_TURN:
        reason = (
            f"Iteration {iteration} reached"
            if iteration >= 4
            else f"Tool call budget ({total_tool_calls}/{MAX_TOOL_CALLS_PER_TURN}) reached"
        )
        print(f"[AutoFlow Graph] [{time_str}] -> {reason}: Enforcing direct synthesis (unbinding tools)")
        current_llm = base_streaming_llm
        system_messages.append(
            SystemMessage(
                content=(
                    "## SYNTHESIS DIRECTIVE\n"
                    "No additional tool calls are permitted for this turn. "
                    "Synthesize a complete, honest final answer immediately from the conversation and tool evidence already collected."
                )
            )
        )

    llm_messages = system_messages + llm_messages

    print(f"\n[AutoFlow Graph] [{time_str}] Step {step_num} -> Entering Node [agent] (Iteration {iteration})")
    print(f"[AutoFlow Graph] [{time_str}] -> Invoking LLM ({settings.GEMINI_MODEL}) with {len(llm_messages)} message(s) (summary_active={bool(summary)})...")

    response = await invoke_llm_with_retry(current_llm, llm_messages, max_retries=2, initial_delay=2.0)
    elapsed_ms = round((time.perf_counter() - start_time) * 1000, 2)

    has_tool_calls = bool(getattr(response, "tool_calls", None))
    tool_calls = getattr(response, "tool_calls", []) or []
    response_text = extract_text_content(response.content)

    RAGTerminalLogger.log_agent_actions(
        tool_calls=tool_calls,
        direct_response_preview=response_text if not tool_calls else None,
        elapsed_ms=elapsed_ms,
    )
    if not has_tool_calls and response_text:
        RAGTerminalLogger.log_workflow_agent_synthesis(
            evidence_count=len(state.get("evidence", [])),
            response_preview=response_text,
            elapsed_ms=elapsed_ms,
        )

    if has_tool_calls:
        tool_names = [tc["name"] for tc in response.tool_calls]
        action_desc = f"Emitted {len(response.tool_calls)} parallel tool call(s): {tool_names}"
    else:
        action_desc = "Synthesized response (Decision + Synthesizer)"
    preview = (response_text[:100] + "...") if len(response_text) > 100 else response_text

    new_step: ExecutionStep = {
        "step_id": step_num,
        "node": "agent",
        "type": "agent",
        "action": action_desc,
        "input": {
            "messages_count": len(llm_messages),
            "has_summary": bool(summary),
            "summarized_count": count_summarized,
        },
        "output": {
            "has_tool_calls": has_tool_calls,
            "tool_calls": getattr(response, "tool_calls", []),
            "response_preview": preview,
        },
        "status": "success",
        "latency_ms": elapsed_ms,
        "iteration": iteration,
        "parent_step_id": None,
        "timestamp": datetime.now().strftime("%H:%M:%S.%f")[:-3],
    }

    return {
        "messages": [response],
        "current_node": "agent",
        "research_goal": research_goal or "User query",
        "iteration_count": iteration,
        "execution_steps": [new_step],
        "last_tool_call": response.tool_calls[0] if has_tool_calls else None,
        "status": "tools_requested" if has_tool_calls else "completed",
        "summary": summary,
        "memory_facts": memory_facts,
        "summarized_message_count": count_summarized,
    }


def _normalize_for_hash(value: Any) -> Any:
    """Normalize tool arguments for duplicate-call hashing (case/whitespace-insensitive strings)."""
    if isinstance(value, str):
        return " ".join(value.strip().lower().split())
    if isinstance(value, dict):
        return {str(k): _normalize_for_hash(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_normalize_for_hash(item) for item in value]
    return value


def _compute_tool_signature(tool_name: str, tool_args: Any) -> str:
    """Compute a deterministic hash signature for `(tool_name, normalized_args)`."""
    normalized = _normalize_for_hash(tool_args if tool_args is not None else {})
    serialized = json.dumps(normalized, sort_keys=True, default=str)
    return hashlib.sha256(f"{tool_name}:{serialized}".encode("utf-8")).hexdigest()[:16]


def _is_tool_unproductive(output_text: str, status: str) -> bool:
    """Detect runtime errors or empty/no-result sentinel outputs for circuit-breaker tracking."""
    if status == "failed":
        return True
    cleaned = (output_text or "").strip()
    if not cleaned:
        return True
    unproductive_prefixes = (
        "Error:",
        "Error executing",
        "NO_FILES_SELECTED:",
        "No relevant excerpts found",
        "No search results found",
        "Warning: No text or markdown content could be extracted",
    )
    return any(cleaned.startswith(prefix) for prefix in unproductive_prefixes)


def _find_prior_evidence_preview(
    evidence_items: List[Dict[str, Any]],
    tool_name: str,
    target_sig: str,
) -> str:
    """Return a concise preview of a previously executed call with the same signature."""
    for item in reversed(evidence_items or []):
        if item.get("tool") == tool_name and _compute_tool_signature(tool_name, item.get("input")) == target_sig:
            raw = str(item.get("output", "")).strip().replace("\n", " ")
            return (raw[:280] + "...") if len(raw) > 280 else raw
    return "(previous result already in conversation context)"


async def parallel_tools_node(state: AgentState) -> Dict[str, Any]:
    """Parallel Tool Executor with signature deduplication, per-tool circuit breakers, and turn budget."""
    start_time = time.perf_counter()

    # Synchronize trusted runtime document scope while preserving active user_id and namespace
    selected_files = state.get("selected_file_ids")
    rag_namespace = state.get("rag_namespace")
    if selected_files is not None or rag_namespace is not None:
        current_files, current_uid = get_active_turn_files()
        set_active_turn_files(
            selected_files,
            user_id=current_uid,
            rag_namespace=rag_namespace,
        )

    messages = state.get("messages", [])
    last_msg = messages[-1] if messages else None
    raw_tool_calls = getattr(last_msg, "tool_calls", []) or []

    # Cap parallel tools per turn to avoid token limits
    if len(raw_tool_calls) > MAX_PARALLEL_TOOLS_PER_TURN:
        print(f"[AutoFlow Graph] Capping tool calls from {len(raw_tool_calls)} to {MAX_PARALLEL_TOOLS_PER_TURN} to conserve token budget.")
        tool_calls = raw_tool_calls[:MAX_PARALLEL_TOOLS_PER_TURN]
    else:
        tool_calls = raw_tool_calls

    iteration = state.get("iteration_count", 1)
    base_step_id = len(state.get("execution_steps", []))
    time_str = datetime.now().strftime("%H:%M:%S")

    existing_evidence = list(state.get("evidence", []))
    existing_tool_results = list(state.get("tool_results", []))
    attempted_sigs_list = list(state.get("attempted_tool_signatures") or [])
    attempted_sigs = set(attempted_sigs_list)
    failed_counts: Dict[str, int] = dict(state.get("failed_tool_counts") or {})
    disabled_tools_list = list(state.get("disabled_turn_tools") or [])
    disabled_tools_set = set(disabled_tools_list)
    total_calls_so_far = int(state.get("total_tool_calls") or 0)
    remaining_budget = max(0, MAX_TOOL_CALLS_PER_TURN - total_calls_so_far)

    # Pre-classify tool calls before asyncio.gather so intra-batch duplicates and budgets are enforced cleanly
    enabled_tool_list = state.get("enabled_tools")
    planned_calls: List[Dict[str, Any]] = []
    executed_count_delta = 0

    for idx, tc in enumerate(tool_calls):
        tool_name = tc.get("name", "")
        tool_args = tc.get("args", {})
        tool_call_id = tc.get("id", f"call_{idx}")
        sig = _compute_tool_signature(tool_name, tool_args)

        if enabled_tool_list is not None and tool_name not in enabled_tool_list:
            guard_reason = "disabled_by_user"
        elif tool_name in disabled_tools_set:
            guard_reason = "circuit_breaker"
        elif sig in attempted_sigs:
            guard_reason = "duplicate"
        elif remaining_budget <= 0:
            guard_reason = "budget_exhausted"
        else:
            guard_reason = "execute"
            attempted_sigs.add(sig)
            attempted_sigs_list.append(sig)
            remaining_budget -= 1
            executed_count_delta += 1

        planned_calls.append({
            "idx": idx,
            "tool_name": tool_name,
            "tool_args": tool_args,
            "tool_call_id": tool_call_id,
            "sig": sig,
            "guard_reason": guard_reason,
        })

    print(f"\n[AutoFlow Graph] [{time_str}] Step {base_step_id + 1} -> Entering Node [tools] (Parallel Executor)")
    print(
        f"[AutoFlow Graph] [{time_str}] -> Processing {len(planned_calls)} tool call(s) "
        f"(executing={executed_count_delta}, budget={total_calls_so_far + executed_count_delta}/{MAX_TOOL_CALLS_PER_TURN})..."
    )

    async def execute_single_tool(plan: Dict[str, Any]):
        idx = plan["idx"]
        tool_name = plan["tool_name"]
        tool_args = plan["tool_args"]
        tool_call_id = plan["tool_call_id"]
        sig = plan["sig"]
        guard_reason = plan["guard_reason"]
        t_start = time.perf_counter()
        track_for_breaker = False

        if guard_reason == "disabled_by_user":
            output_content = (
                f"Notice: The tool '{tool_name}' is currently disabled in the user's settings. "
                "Do NOT attempt to invoke this tool again. Please synthesize your response directly using your internal knowledge "
                "and politely inform the user that the tool is toggled off."
            )
            t_status = "success"
        elif guard_reason == "circuit_breaker":
            output_content = (
                f"[Circuit Breaker] The tool '{tool_name}' was paused for this turn after "
                f"{MAX_CONSECUTIVE_TOOL_FAILURES} consecutive failed or empty attempts. "
                "Do NOT call it again. Use an alternative tool or synthesize your answer from existing evidence."
            )
            t_status = "skipped"
        elif guard_reason == "duplicate":
            prior_preview = _find_prior_evidence_preview(existing_evidence, tool_name, sig)
            output_content = (
                f"[Duplicate Call Blocked] You already executed '{tool_name}' with equivalent arguments in this turn. "
                f"Prior result preview: {prior_preview}\n"
                "Do NOT repeat identical calls. Either reformulate with meaningfully different arguments or synthesize your final response."
            )
            t_status = "deduplicated"
        elif guard_reason == "budget_exhausted":
            output_content = (
                f"[Tool Budget Reached] Per-turn limit of {MAX_TOOL_CALLS_PER_TURN} tool calls reached. "
                "Synthesize your final response now using the evidence already collected."
            )
            t_status = "skipped"
        else:
            track_for_breaker = True
            try:
                tool_fn = TOOL_MAP.get(tool_name)
                if tool_fn:
                    output_content = await tool_fn.ainvoke(tool_args)
                    t_status = "success"
                else:
                    output_content = f"Error: Tool '{tool_name}' is not registered."
                    t_status = "failed"
            except Exception as err:
                output_content = f"Error executing tool '{tool_name}': {str(err)}"
                t_status = "failed"

        t_elapsed = round((time.perf_counter() - t_start) * 1000, 2)
        text_out = extract_text_content(output_content)
        preview = (text_out[:120] + "...") if len(text_out) > 120 else text_out
        print(f"[AutoFlow Graph] [{time_str}]    * Finished [{tool_name}] ({t_status}): {preview} (took {t_elapsed}ms)")
        RAGTerminalLogger.log_workflow_tool_flow(
            tool_name=tool_name,
            tool_input=tool_args,
            tool_output=text_out,
            elapsed_ms=t_elapsed,
        )

        tool_msg = ToolMessage(content=str(output_content), tool_call_id=tool_call_id, name=tool_name)

        step: ExecutionStep = {
            "step_id": base_step_id + idx + 1,
            "node": tool_name,
            "type": "tool",
            "action": f"Executed tool: {tool_name}" if track_for_breaker else f"Guarded tool ({guard_reason}): {tool_name}",
            "input": tool_args,
            "output": {"result": text_out},
            "status": t_status,
            "latency_ms": t_elapsed,
            "iteration": iteration,
            "parent_step_id": base_step_id,
            "timestamp": datetime.now().strftime("%H:%M:%S.%f")[:-3],
        }

        evidence_item = (
            {
                "tool": tool_name,
                "input": tool_args,
                "output": text_out,
                "timestamp": time_str,
                "iteration": iteration,
            }
            if track_for_breaker
            else None
        )

        return tool_msg, step, evidence_item, tool_name, t_status, text_out, track_for_breaker

    # Run planned tool calls concurrently
    results = await asyncio.gather(*[execute_single_tool(plan) for plan in planned_calls])

    total_elapsed_ms = round((time.perf_counter() - start_time) * 1000, 2)
    print(f"[AutoFlow Graph] [{time_str}] <- All parallel tools completed in {total_elapsed_ms}ms total")

    tool_messages = [r[0] for r in results]
    new_steps = [r[1] for r in results]
    new_evidence = [r[2] for r in results if r[2] is not None]

    # Update per-tool failure streaks & circuit breakers deterministically
    for _msg, _step, _ev, t_name, t_status, text_out, was_executed in results:
        if not was_executed:
            continue
        if _is_tool_unproductive(text_out, t_status):
            new_fail_count = failed_counts.get(t_name, 0) + 1
            failed_counts[t_name] = new_fail_count
            if new_fail_count >= MAX_CONSECUTIVE_TOOL_FAILURES and t_name not in disabled_tools_set:
                disabled_tools_set.add(t_name)
                disabled_tools_list.append(t_name)
                print(
                    f"[AutoFlow Graph] [{time_str}] ! Circuit breaker tripped for tool '{t_name}' "
                    f"after {new_fail_count} unproductive attempt(s)."
                )
        else:
            failed_counts[t_name] = 0

    return {
        "messages": tool_messages,
        "current_node": "tools",
        "evidence": existing_evidence + new_evidence,
        "tool_results": existing_tool_results + new_evidence,
        "execution_steps": new_steps,
        "attempted_tool_signatures": attempted_sigs_list,
        "failed_tool_counts": failed_counts,
        "disabled_turn_tools": disabled_tools_list,
        "total_tool_calls": total_calls_so_far + executed_count_delta,
        "status": "tools_executed",
    }


async def validator_node(state: AgentState) -> Dict[str, Any]:
    """Validator node: Evaluates task completeness to determine if user prompt is fully answered or requires more generation."""
    start_time = time.perf_counter()
    step_num = len(state.get("execution_steps", [])) + 1
    iteration = state.get("iteration_count", 1)
    time_str = datetime.now().strftime("%H:%M:%S")

    research_goal = state.get("research_goal", "Answer user query")
    messages = list(state.get("messages", []))

    # Collect assistant response text generated in this conversation
    assistant_texts = []
    for m in messages:
        if isinstance(m, AIMessage) and m.content:
            txt = extract_text_content(m.content).strip()
            # Only include actual synthesized content, skip raw tool call messages
            if txt and not getattr(m, "tool_calls", None):
                assistant_texts.append(txt)

    combined_response = "\n\n---\n\n".join(assistant_texts) if assistant_texts else "(No direct text response produced yet)"
    
    print(f"\n[AutoFlow Graph] [{time_str}] Step {step_num} -> Entering Node [validator] (Evaluating Task Completeness via {VALIDATOR_MODEL_NAME})")

    val_prompt = (
        f"Original User Request:\n\"{research_goal}\"\n\n"
        f"Assistant Response Provided:\n{combined_response}\n\n"
        f"Please evaluate strictly whether all parts, questions, calculations, and requirements in the user's request have been completely answered, "
        f"or if any sub-tasks, comparisons, or questions remain unfinished and require further generation from the assistant."
    )

    val_messages = [
        SystemMessage(content=VALIDATOR_SYSTEM_PROMPT),
        HumanMessage(content=val_prompt)
    ]

    try:
        val_response = await invoke_llm_with_retry(validator_llm, val_messages, max_retries=1, initial_delay=2.0)
        val_text = extract_text_content(val_response.content).strip()

        # Clean JSON markdown fences if present
        if "```json" in val_text:
            val_text = val_text.split("```json")[1].split("```")[0].strip()
        elif "```" in val_text:
            val_text = val_text.split("```")[1].split("```")[0].strip()

        val_data = json.loads(val_text)
        raw_sufficient = bool(val_data.get("sufficient", True))
        completeness_score = float(val_data.get("completeness_score", 100.0 if raw_sufficient else 60.0))
        confidence = float(val_data.get("confidence", 1.0))
        missing_info = list(val_data.get("missing_information", []))
        critique = str(val_data.get("critique", "Task completeness evaluation completed."))

        # 80% Completeness Threshold Enforcement:
        # If completeness_score >= 80%, the response is deemed sufficient and complete!
        is_sufficient = raw_sufficient or (completeness_score >= 80.0)
        if is_sufficient and completeness_score < 80.0:
            completeness_score = 80.0

        validation_result: ValidationResult = {
            "sufficient": is_sufficient,
            "completeness_score": completeness_score,
            "confidence": confidence,
            "missing_information": [] if is_sufficient else missing_info,
            "issues": list(val_data.get("issues", [])),
            "critique": critique,
        }
    except Exception as e:
        print(f"[AutoFlow Graph] [{time_str}] Validator fallback: {e}")
        validation_result: ValidationResult = {
            "sufficient": True,
            "completeness_score": 100.0,
            "confidence": 0.85,
            "missing_information": [],
            "issues": [],
            "critique": "Task considered complete (validator fallback).",
        }

    elapsed_ms = round((time.perf_counter() - start_time) * 1000, 2)
    status_str = "sufficient" if validation_result["sufficient"] else "insufficient"
    
    RAGTerminalLogger.log_validator_evaluation(
        iteration=iteration,
        completeness_score=validation_result.get("completeness_score", 0.0),
        is_sufficient=validation_result["sufficient"],
        missing_info=validation_result.get("missing_information", []),
        critique=validation_result.get("critique", ""),
        elapsed_ms=elapsed_ms,
    )

    new_step: ExecutionStep = {
        "step_id": step_num,
        "node": "validator",
        "type": "validator",
        "action": f"Completeness: {status_str} ({validation_result.get('completeness_score', 100):.0f}%, Confidence: {validation_result['confidence']:.2f})",
        "input": {"goal": research_goal},
        "output": validation_result,
        "status": status_str,
        "latency_ms": elapsed_ms,
        "iteration": iteration,
        "parent_step_id": step_num - 1,
        "timestamp": datetime.now().strftime("%H:%M:%S.%f")[:-3],
    }

    return {
        "current_node": "validator",
        "validation": validation_result,
        "execution_steps": [new_step],
        "status": f"validated_{status_str}",
    }


def should_continue_agent(state: AgentState) -> Literal["tools", "validator"]:
    """Routing from Agent (Decision + Synthesizer): if tool calls are present within budget -> tools, else -> validator."""
    messages = state.get("messages", [])
    last_message = messages[-1] if messages else None
    total_tool_calls = int(state.get("total_tool_calls") or 0)
    iteration = int(state.get("iteration_count") or 0)
    time_str = datetime.now().strftime("%H:%M:%S")

    if last_message and getattr(last_message, "tool_calls", None):
        if total_tool_calls >= MAX_TOOL_CALLS_PER_TURN or iteration >= 5:
            print(
                f"[AutoFlow Graph] [{time_str}] -> Routing: [agent] -> [validator] "
                f"(Tool budget {total_tool_calls}/{MAX_TOOL_CALLS_PER_TURN} or iter {iteration} reached)"
            )
            return "validator"
        print(f"[AutoFlow Graph] [{time_str}] -> Routing: [agent] -> [tools] (Needs Parallel Tool Execution)")
        return "tools"
    print(f"[AutoFlow Graph] [{time_str}] -> Routing: [agent] -> [validator] (Evaluating Task Completeness)")
    return "validator"


def should_continue_validator(state: AgentState) -> Literal["agent", "__end__"]:
    """Routing from Validator: if complete (>= 80% completeness) -> __end__, else -> agent to continue generating."""
    validation = state.get("validation", {})
    iteration = state.get("iteration_count", 1)
    max_iters = state.get("max_iterations", 5)
    time_str = datetime.now().strftime("%H:%M:%S")

    completeness = float(validation.get("completeness_score", 100.0 if validation.get("sufficient", False) else 0.0))
    is_sufficient = bool(validation.get("sufficient", False)) or (completeness >= 80.0)

    # 1. Complete -> Finished (only when output meets the >= 80% completeness threshold)
    if is_sufficient:
        print(f"[AutoFlow Graph] [{time_str}] -> Routing: [validator] -> [__end__] (Task Fully Completed - Completeness: {completeness:.1f}% >= 80%)")
        return "__end__"

    # 2. Safety cutoff: Allow up to 3 retrieval/refinement iterations for complex multi-part queries
    if iteration >= 3 or iteration >= max_iters:
        print(f"[AutoFlow Graph] [{time_str}] -> Routing: [validator] -> [__end__] (Iteration limit {iteration} reached - preventing excessive looping)")
        return "__end__"

    # 3. Incomplete (< 80%) -> Loop back to agent (Decision + Synthesizer) to continue generating missing parts
    print(f"[AutoFlow Graph] [{time_str}] -> Routing: [validator] -> [agent] (Completeness: {completeness:.1f}% < 80% - Continuing Generation for missing parts)")
    return "agent"


def build_chatbot_graph(checkpointer=memory_checkpointer):
    """Build and compile the Decision+Synthesizer + Parallel Tool Executor + Completeness Validator graph."""
    workflow = StateGraph(AgentState)

    # 1. Register Nodes (Synthesizer removed!)
    workflow.add_node("agent", agent_node)
    workflow.add_node("tools", parallel_tools_node)
    workflow.add_node("validator", validator_node)

    # 2. Set Entry Point
    workflow.add_edge(START, "agent")

    # 3. Conditional Edge from Agent: if tool calls -> tools, else -> validator
    workflow.add_conditional_edges(
        "agent",
        should_continue_agent,
        {
            "tools": "tools",
            "validator": "validator",
        }
    )

    # 4. Tools always flow back to Agent so Agent can synthesize the tool results into its response
    workflow.add_edge("tools", "agent")

    # 5. Conditional Edge from Validator: if complete -> END, else -> agent
    workflow.add_conditional_edges(
        "validator",
        should_continue_validator,
        {
            "agent": "agent",
            "__end__": END,
        }
    )

    return workflow.compile(checkpointer=checkpointer)


# Compiled Singleton Graph Instance with Memory Checkpointing
chatbot_graph = build_chatbot_graph()


async def synthesize_recursion_fallback(
    research_goal: str,
    state_values: Optional[Dict[str, Any]] = None,
    streamed_evidence: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """
    Gracefully synthesize a best-effort final response when LangGraph's recursion_limit
    is reached, using any already-synthesized AI text or accumulated tool evidence.
    """
    values = state_values or {}
    for msg in reversed(values.get("messages", []) or []):
        if isinstance(msg, AIMessage) and not getattr(msg, "tool_calls", None):
            text = extract_text_content(msg.content).strip()
            if text:
                return text

    evidence_items = list(values.get("evidence") or streamed_evidence or [])
    if not evidence_items:
        return (
            "I reached the maximum reasoning step limit before completing all sub-steps. "
            "Please try narrowing your request or breaking it into smaller questions."
        )

    snippets: List[str] = []
    for idx, item in enumerate(evidence_items[:8], start=1):
        tool_name = str(item.get("tool", "tool"))
        raw_out = str(item.get("output", "")).strip()
        if len(raw_out) > 1500:
            raw_out = raw_out[:1500] + "..."
        snippets.append(f"[{idx}] ({tool_name}):\n{raw_out}")

    evidence_summary = "\n\n".join(snippets)
    fallback_messages = [
        SystemMessage(
            content=(
                "The agent hit its maximum reasoning step limit before final synthesis. "
                "Synthesize a clear, honest response to the user's query using ONLY the gathered tool evidence below. "
                "Explicitly mention any parts that could not be completed."
            )
        ),
        HumanMessage(
            content=f"User Request:\n{research_goal}\n\nCollected Evidence:\n{evidence_summary}"
        ),
    ]
    try:
        resp = await invoke_llm_with_retry(summarizer_llm, fallback_messages, max_retries=0)
        synthesized = extract_text_content(resp.content).strip()
        if synthesized:
            return synthesized
    except Exception as exc:
        print(f"[AutoFlow Graph] Recursion fallback synthesis failed: {exc}")

    return (
        "Reached the maximum reasoning step limit. Here is a summary of the raw findings collected:\n\n"
        + "\n\n".join(snippets[:4])
    )


def get_graph_schema() -> Dict[str, Any]:
    """Return structured graph topology metadata for visual UI rendering."""
    return {
        "nodes": [
            {
                "id": "__start__",
                "label": "User Input",
                "type": "start",
                "description": "Ingests user prompt",
                "icon": "Play",
                "color": "#10b981",
            },
            {
                "id": "agent",
                "label": "AutoFlow Agent",
                "type": "llm",
                "description": "Gemini decides actions, dispatches parallel tools, handles automatic model fallback, and synthesizes answers directly.",
                "icon": "Brain",
                "color": "#6366f1",
            },
            {
                "id": "tools",
                "label": "Tool Dispatcher",
                "type": "tool",
                "description": "Parallel asyncio.gather executor guarded by signature deduplication, per-tool circuit breakers, and turn budget caps.",
                "icon": "Wrench",
                "color": "#ec4899",
            },
            {
                "id": "validator",
                "label": "Validator",
                "type": "validator",
                "description": "Evaluates task completeness (>= 80% threshold); loops back to agent if gaps remain.",
                "icon": "ShieldCheck",
                "color": "#f59e0b",
            },
            {
                "id": "__end__",
                "label": "Final Output",
                "type": "end",
                "description": "Delivers synthesized response immediately and triggers non-blocking async evaluation (faithfulness, RAG precision, citations).",
                "icon": "CheckCircle2",
                "color": "#14b8a6",
            },
        ],
        "edges": [
            {"from": "__start__", "to": "agent", "type": "direct", "label": "Invoke"},
            {"from": "agent", "to": "tools", "type": "conditional", "label": "Needs Tools (Parallel)"},
            {"from": "tools", "to": "agent", "type": "direct", "label": "Synthesize Tool Results"},
            {"from": "agent", "to": "validator", "type": "conditional", "label": "Evaluate Completeness"},
            {"from": "validator", "to": "agent", "type": "loop", "label": "Incomplete (Continue Generating)"},
            {"from": "validator", "to": "__end__", "type": "conditional", "label": "Task Fully Completed"},
        ],
        "tools": [
            {"name": "calculate", "description": "Safe mathematical expression evaluation"},
            {"name": "web_search", "description": "Live Tavily web search with AI summary & sources"},
            {"name": "web_scrape", "description": "Firecrawl web scrape & PDF reader extracting clean markdown from URLs"},
            {"name": "get_current_time", "description": "Accurate timezone and datetime information"},
            {"name": "process_image", "description": "Multimodal visual QA, OCR, and photo analysis (max 5 MB; PNG, JPEG, WEBP, HEIC, HEIF)"},
            {"name": "export_chat_pdf", "description": "Generate formatted PDF transcript documents with styled tables and headers"},
            {"name": "export_chat_excel", "description": "Generate clean Excel spreadsheets without gridlines and styled headers"},
            {"name": "export_chat_docx", "description": "Generate clean Microsoft Word documents (.docx) with styled headings and tables"},
            {"name": "export_chat_txt", "description": "Generate plain text conversation transcript dumps"},
            {"name": "retrieve_document_context", "description": "Hybrid RAG search (Dense + BM25 + RRF + Cross-Encoder reranking) over selected documents"},
        ],
        "model": settings.GEMINI_MODEL,
        "features": [
            "Unified Decision + Synthesizer Agent with Auto Model Fallback",
            "Parallel Async Tool Execution (asyncio.gather)",
            "Tool Signature Deduplication & Per-Tool Circuit Breakers",
            "Explicit recursion_limit (16) & Graceful Fallback Synthesis",
            "Multimodal Image Vision Analysis (5 MB limit)",
            "Hybrid Document RAG (Dense + BM25 + RRF + Reranker)",
            "Task Completeness Gate (>= 80% Threshold)",
            "Non-Blocking Async Post-Turn Evaluation (Faithfulness, RAG Relevance/Precision, Citations)",
            "Memory Checkpointer, Langfuse Tracing & Structured Error Handling"
        ]
    }
