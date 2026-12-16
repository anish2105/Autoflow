# 🔄 AutoFlow Agents Flow & Reasoning Lifecycle

Comprehensive technical specification of the **AutoFlow LangGraph State Machine**, **Agent Decision & Synthesis Loop**, **Parallel Tool Dispatcher**, **Task Completeness Quality Gate**, and **Dynamic Conversation Summarizer**.

---

## 1. Graph State Model (`AgentState`)

AutoFlow manages state throughout multi-turn conversations using a strongly typed `AgentState` schema defined in `agent/state.py`.

```python
class AgentState(TypedDict):
    # 1. Conversation turns with LangGraph message reducer
    messages: Annotated[Sequence[BaseMessage], add_messages]
    
    # 2. Node & workflow tracking
    current_node: str
    status: str
    
    # 3. Research goal & accumulated evidence
    research_goal: Optional[str]
    evidence: List[Dict[str, Any]]
    
    # 4. Tool execution details
    last_tool_call: Optional[Dict[str, Any]]
    tool_results: List[Dict[str, Any]]
    
    # 5. Validation gate
    validation: ValidationResult
    
    # 6. Safety & loop bounds
    iteration_count: int
    max_iterations: int
    
    # 7. Step-by-step trace log with operator.add reducer
    execution_steps: Annotated[List[ExecutionStep], operator.add]

    # 8. Persistent conversation summary & condensation tracking
    summary: Optional[str]
    summarized_message_count: Optional[int]

    # 9. Dynamic tool enablement (filtered by user toggle preferences)
    enabled_tools: Optional[List[str]]

    # 10. Trusted Document RAG context (injected from chat state)
    selected_file_ids: Optional[List[str]]
    retrieved_chunks: Optional[List[Dict[str, Any]]]

    # 11. Custom workflow configuration (Agent Builder)
    system_prompt_prefix: Optional[str]

    # 12. Turn-scoped loop prevention & circuit breaker state
    attempted_tool_signatures: List[str]
    failed_tool_counts: Dict[str, int]
    disabled_turn_tools: List[str]
    total_tool_calls: int
```

### State Reducer Mechanics:
- **`add_messages`**: Automatically merges new `HumanMessage`, `AIMessage`, and `ToolMessage` instances while preserving previous turns and tool call associations.
- **`operator.add` for `execution_steps`**: Appends step-by-step telemetry objects (`ExecutionStep`) without overwriting previous steps, enabling a complete chronological audit trail.

---

## 2. LangGraph State Machine Topology

AutoFlow operates as a cyclical directed graph with unified decision-making, parallel tool execution, and an automated task completeness quality gate.

```mermaid
flowchart TD
    START([__start__\nUser Input Ingestion]) --> Agent[agent\nDecision Maker & Synthesizer]

    Agent -->|1 or more Tool Calls| Tools[tools\nParallel Tool Executor\nasyncio.gather]
    Tools -->|ToolMessage Output| Agent

    Agent -->|No Tool Calls\nFinal Markdown Ready| Validator[validator\nTask Completeness Controller\nGemini 2.5 Flash]

    Validator -->|Incomplete & iters < max| Agent
    Validator -->|Sufficient: Score >= 80% OR Max Iterations| END([__end__\nPersist State & Terminate])

    style START fill:#10b981,stroke:#059669,stroke-width:2px,color:#fff
    style Agent fill:#6366f1,stroke:#4f46e5,stroke-width:2px,color:#fff
    style Tools fill:#ec4899,stroke:#db2777,stroke-width:2px,color:#fff
    style Validator fill:#f59e0b,stroke:#d97706,stroke-width:2px,color:#fff
    style END fill:#10b981,stroke:#059669,stroke-width:2px,color:#fff
```

### Transition Logic:

```python
MAX_TOOL_CALLS_PER_TURN = 12
DEFAULT_RECURSION_LIMIT = 16

def should_continue_agent(state: AgentState) -> Literal["tools", "validator"]:
    """Routing from Agent: if tool calls are present within budget -> tools, else -> validator."""
    messages = state.get("messages", [])
    last_message = messages[-1] if messages else None
    total_tool_calls = int(state.get("total_tool_calls") or 0)
    iteration = int(state.get("iteration_count") or 0)

    if last_message and getattr(last_message, "tool_calls", None):
        if total_tool_calls >= MAX_TOOL_CALLS_PER_TURN or iteration >= 5:
            return "validator"
        return "tools"
    return "validator"


def should_continue_validator(state: AgentState) -> Literal["agent", "__end__"]:
    """Routing from Validator: if complete (>= 80% completeness) -> __end__, else -> agent."""
    validation = state.get("validation", {})
    iteration = state.get("iteration_count", 1)
    max_iters = state.get("max_iterations", 5)

    completeness = float(validation.get("completeness_score", 100.0 if validation.get("sufficient", False) else 0.0))
    is_sufficient = bool(validation.get("sufficient", False)) or (completeness >= 80.0)

    # 1. Complete -> Finished
    if is_sufficient:
        return "__end__"

    # 2. Safety cutoff: Allow up to 3 refinement iterations
    if iteration >= 3 or iteration >= max_iters:
        return "__end__"

    # 3. Incomplete (< 80%) -> Loop back to agent with critique
    return "agent"
```

- **Hard Graph Safety & Fallback**: Graph runs configure `recursion_limit = 16`. If `GraphRecursionError` ever triggers, `synthesize_recursion_fallback()` synthesizes a best-effort answer from accumulated `state["evidence"]` rather than failing the request.

---

## 3. Node Execution Deep Dive

### 3.1 `agent` Node (Decision Maker + Synthesizer)
The `agent` node is the primary cognitive engine powered by **Google Gemini** (`gemini-2.5-flash` or `gemini-3.1-flash-lite`), wrapped in `invoke_llm_with_retry` with automatic fallback to `gemini-2.5-flash` on `503`, `NOT_FOUND`, or geo-restriction (`FAILED_PRECONDITION`) errors.

#### Responsibilities:
1. **Dynamic Tool Injection & Circuit-Breaker Filtering**: Inspects `enabled_tools` minus any `disabled_turn_tools` whose circuit breakers tripped, so the LLM never loops on disabled or broken tools.
2. **Budget & Iteration Synthesis Enforcement**: When `iteration >= 4` or `total_tool_calls >= 12`, unbinds tools and injects a synthesis directive so the agent outputs its final answer directly.
3. **Context Assembly**:
   - Re-injects the **Condensed Long-Term Summary** (if conversation exceeds sliding window limits).
   - Injects authorized document context (`selected_file_ids`).
   - Appends multimodal images directly for native vision inspection.
4. **Dual Execution Modes**:
   - **Mode A (Tool Needed)**: Emits one or more parallel tool calls (e.g. `retrieve_document_context`, `web_search`, `calculate`).
   - **Mode B (Synthesis)**: If tool results are present or no tools are needed, immediately synthesizes a structured Markdown response with LaTeX equations, tables, and citations.

---

### 3.2 `tools` Node (Guarded Parallel Tool Executor)
When the LLM requests external actions, `parallel_tools_node` pre-classifies all requested calls and executes valid ones **concurrently** via `asyncio.gather()`:

- **Parallel Cap**: Up to `MAX_PARALLEL_TOOLS_PER_TURN = 6` calls per step.
- **Per-Turn Tool Budget**: Caps total tool invocations per turn at `MAX_TOOL_CALLS_PER_TURN = 12` (`[Tool Budget Reached]`).
- **Signature Hashing & Deduplication**: `_compute_tool_signature(tool_name, normalized_args)` hashes `(tool_name, case/whitespace-normalized args)` to block intra-batch and cross-iteration repeats (`[Duplicate Call Blocked]`), returning a preview of the earlier result.
- **Per-Tool Failure Circuit Breaker**: Tracks consecutive runtime errors or empty/no-result sentinels (`failed_tool_counts`). After `MAX_CONSECUTIVE_TOOL_FAILURES = 2` unproductive calls, the tool is added to `disabled_turn_tools` (`[Circuit Breaker]`).

#### Available Registered Tools:
1. **`retrieve_document_context`**: Hybrid vector + lexical search across user-selected uploaded PDFs/DOCX files.
2. **`web_search`**: Live Tavily AI internet search with direct summaries and cited source links.
3. **`web_scrape`**: Firecrawl markdown extraction from any specified URL or online PDF link.
4. **`calculate`**: Safe AST mathematical evaluation (arithmetic, trigonometry, logarithms, powers).
5. **`get_current_time`**: Real-time IANA timezone resolver and clock lookups.
6. **`export_chat_pdf`**: On-the-fly PDF document generation with styled tables and headers.
7. **`export_chat_excel`**: Excel spreadsheet creation with zebra styling and auto-fitting columns.
8. **`export_chat_docx`**: Microsoft Word (.docx) generator with styled typography.
9. **`export_chat_txt`**: Raw formatted text dump generator.
10. **`process_image`**: Specialized image OCR/analysis utility.

---

### 3.3 `validator` Node (Task Completeness Quality Gate)
The `validator` node uses a dedicated low-temperature Gemini model (`gemini-2.5-flash` at `temperature=0.1`) to evaluate the assistant's generated output against the user's original multi-part query.

#### The 80% Completeness Threshold Rule:
- Calculates a quantitative `completeness_score` from $0$ to $100$.
- If `completeness_score >= 80`, the response is accepted and routed to `__end__`.
- If `completeness_score < 80`, it generates a list of `missing_information` and an actionable `critique`, routing back to the `agent` node for targeted refinement.
- **Safety Boundary**: The graph caps refinement loops at a maximum of 3 iterations to prevent infinite recursion and quota exhaustion.

#### Validator Output JSON Schema:
```json
{
  "completeness_score": 92.5,
  "sufficient": true,
  "confidence": 0.95,
  "missing_information": [],
  "issues": [],
  "critique": "All 3 comparison points and the mathematical formula were thoroughly addressed."
}
```

---

## 4. Conversation Memory & 5+5 / 5,000-Token Summarization

To support multi-hour conversations without breaching LLM context windows or losing critical facts via recursive summary drift, AutoFlow implements a **Two-Tier + Key-Value Memory Model**:

```mermaid
flowchart LR
    Turn1["Unsummarized Completed Turns"] --> Check{"Turns >= 5 (6th Turn)\nOR Embedding Tokens > 5,000?"}
    Check -->|No| KeepRaw["Serve Raw Unsummarized Turns\n+ Always-Appended memory_facts JSON"]
    Check -->|Yes| Condenser["Summarizer + KV Extractor\n(Gemini LLM)"]
    Condenser --> CondensedState["Updated narrative_summary\n+ Merged memory_facts JSON in Supabase"]
```

### Memory & Key-Value JSON Rules:
1. **Embedding-Model Token Counting**: `count_message_tokens` uses `settings.EMBEDDING_MODEL` (`models/gemini-embedding-2`) via `google.genai.Client.models.count_tokens`.
2. **Dual Compaction Triggers (`5 + 5` or `5,000` Tokens)**: Summarizes automatically at the **6th turn** (`num_unsummarized >= 5` completed turns) **OR** earlier whenever unsummarized history/responses exceed `5,000` embedding tokens.
3. **Supabase `memory_facts` Key-Value JSON**: Critical durable facts (names, budgets, deadlines, tech choices, constraints) are extracted into `public.conversations.memory_facts` (`JSONB`), merged deterministically without placeholder overwrites, and **always appended to the agent prompt irrespective of the 5,000-token compaction limit**.
4. **Multimodal & Tool Hygiene**: Past `ToolMessage`s and historical base64 `image_url` payloads are stripped from completed turns while keeping the active turn untouched.

---

## 5. Multimodal Vision Handling

AutoFlow natively processes user-attached images through Gemini's native vision encoder:
- Images uploaded by the user are encoded as base64 data URLs or binary buffers and injected into `HumanMessage.content` as image parts.
- The `agent` node inspects diagrams, schematics, screenshots, and visual tables directly without requiring external OCR tools.
- Specialized document OCR for complex multi-page PDFs is handled upstream by the **LlamaCloud OCR Service**.

---

## 6. Asynchronous Post-Turn Evaluation (`services/eval_service.py`)

While `validator` enforces completeness synchronously before `__end__`, deeper quality verification runs **asynchronously after the response is delivered** (`done` SSE event / `BackgroundTasks` on `/invoke`) so the user stays unblocked:

1. **Deterministic Citation Audit (`audit_citations`)**: Verifies `[p.X]` page tags against `retrieve_document_context` chunk metadata, `[N]` indices against `web_search` outputs, and Markdown URLs against retrieved/scraped URLs.
2. **Batched Groundedness & RAG Judge (`asyncio.Semaphore(2)`)**: When retrieval/web tools (`retrieve_document_context`, `web_search`, `web_scrape`) executed, a single structured JSON call evaluates:
   - **Faithfulness / Hallucination** (`faithfulness_score`, `hallucination_detected`, `unsupported_claims`)
   - **RAG Context Relevance** (`rag_context_relevance_score`)
   - **RAG Context Precision** (`rag_context_precision_score` + per-chunk `RELEVANT`/`NOISE` verdicts)
3. **Dual Telemetry & Plain-ASCII Terminal Output**: Persists results to Supabase `public.run_evaluations`, pushes 4 named scores onto the Langfuse `trace_id`, and logs a structured plain-ASCII summary via `RAGTerminalLogger.log_async_evaluation`.

---

## 7. Next Steps & Related Documentation
* 🏛️ **[System Architecture & Design](architecture.md)**: High-level topology and component diagrams.
* 📡 **[Full API Reference](apis.md)**: Endpoints, SSE streaming contracts, and schemas.
* 💾 **[Database Architecture](database.md)**: PostgreSQL schemas, tables, and Supabase RLS.
* 🌲 **[Vector DB & Hybrid RAG](vectordb.md)**: Pinecone indexing, BM25, and chunking algorithms.
* ⚙️ **[Configuration & Setup Guide](configuration.md)**: Environment keys, models, and setup runbook.
