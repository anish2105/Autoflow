"""Unit tests for LangGraph loop safeguards: signature dedup, circuit breakers, tool budget, and recursion fallback."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from langchain_core.messages import AIMessage, HumanMessage

from agent.chatbot_graph import (
    MAX_TOOL_CALLS_PER_TURN,
    _compute_tool_signature,
    parallel_tools_node,
    should_continue_agent,
    synthesize_recursion_fallback,
)
from tools.rag_retrieval_tool import clear_active_turn_files, get_active_turn_files, set_active_turn_files


def _base_state(**overrides):
    state = {
        "messages": [HumanMessage(content="test")],
        "current_node": "agent",
        "status": "tools_requested",
        "research_goal": "test goal",
        "evidence": [],
        "last_tool_call": None,
        "tool_results": [],
        "validation": {},
        "iteration_count": 1,
        "max_iterations": 5,
        "execution_steps": [],
        "summary": None,
        "summarized_message_count": 0,
        "enabled_tools": None,
        "selected_file_ids": None,
        "retrieved_chunks": [],
        "system_prompt_prefix": None,
        "attempted_tool_signatures": [],
        "failed_tool_counts": {},
        "disabled_turn_tools": [],
        "total_tool_calls": 0,
    }
    state.update(overrides)
    return state


class TestGraphLoopGuards(unittest.IsolatedAsyncioTestCase):
    """Tests signature hashing, circuit breaker tripping, budget cap, and recursion fallback."""

    def tearDown(self):
        clear_active_turn_files()

    def test_signature_normalization_catches_case_and_whitespace(self):
        sig1 = _compute_tool_signature("web_search", {"query": "  LangGraph   Recursion  "})
        sig2 = _compute_tool_signature("web_search", {"query": "langgraph recursion"})
        sig3 = _compute_tool_signature("web_search", {"query": "different query"})
        self.assertEqual(sig1, sig2)
        self.assertNotEqual(sig1, sig3)

    async def test_duplicate_tool_call_blocked_intra_batch_and_cross_iteration(self):
        fake_tool = SimpleNamespace(name="web_search", ainvoke=AsyncMock(return_value="[1] **Result**"))
        ai_msg = AIMessage(
            content="",
            tool_calls=[
                {"id": "c1", "name": "web_search", "args": {"query": "LangGraph loops"}},
                {"id": "c2", "name": "web_search", "args": {"query": "  langgraph   loops "}},
            ],
        )
        state = _base_state(messages=[HumanMessage(content="q"), ai_msg])

        with patch.dict("agent.chatbot_graph.TOOL_MAP", {"web_search": fake_tool}, clear=False):
            out1 = await parallel_tools_node(state)

        self.assertEqual(fake_tool.ainvoke.await_count, 1)
        self.assertEqual(out1["total_tool_calls"], 1)
        self.assertIn("[Duplicate Call Blocked]", out1["messages"][1].content)

        # Second iteration trying the same signature again is also blocked
        ai_msg2 = AIMessage(
            content="",
            tool_calls=[{"id": "c3", "name": "web_search", "args": {"query": "LANGGRAPH LOOPS"}}],
        )
        state2 = _base_state(
            messages=[HumanMessage(content="q"), ai_msg2],
            evidence=out1["evidence"],
            attempted_tool_signatures=out1["attempted_tool_signatures"],
            total_tool_calls=out1["total_tool_calls"],
        )
        with patch.dict("agent.chatbot_graph.TOOL_MAP", {"web_search": fake_tool}, clear=False):
            out2 = await parallel_tools_node(state2)

        self.assertEqual(fake_tool.ainvoke.await_count, 1)
        self.assertIn("[Duplicate Call Blocked]", out2["messages"][0].content)

    async def test_circuit_breaker_trips_after_two_unproductive_calls(self):
        fake_scrape = SimpleNamespace(
            name="web_scrape",
            ainvoke=AsyncMock(return_value="Warning: No text or markdown content could be extracted from 'https://a.com'."),
        )
        ai_msg1 = AIMessage(
            content="",
            tool_calls=[
                {"id": "s1", "name": "web_scrape", "args": {"url": "https://a.com"}},
                {"id": "s2", "name": "web_scrape", "args": {"url": "https://b.com"}},
            ],
        )
        state = _base_state(messages=[HumanMessage(content="scrape"), ai_msg1])

        with patch.dict("agent.chatbot_graph.TOOL_MAP", {"web_scrape": fake_scrape}, clear=False):
            out1 = await parallel_tools_node(state)

        self.assertEqual(fake_scrape.ainvoke.await_count, 2)
        self.assertIn("web_scrape", out1["disabled_turn_tools"])

        # Third attempt should be blocked cleanly by the circuit breaker without calling tool
        ai_msg2 = AIMessage(
            content="",
            tool_calls=[{"id": "s3", "name": "web_scrape", "args": {"url": "https://c.com"}}],
        )
        state2 = _base_state(
            messages=[HumanMessage(content="scrape"), ai_msg2],
            attempted_tool_signatures=out1["attempted_tool_signatures"],
            failed_tool_counts=out1["failed_tool_counts"],
            disabled_turn_tools=out1["disabled_turn_tools"],
            total_tool_calls=out1["total_tool_calls"],
        )
        with patch.dict("agent.chatbot_graph.TOOL_MAP", {"web_scrape": fake_scrape}, clear=False):
            out2 = await parallel_tools_node(state2)

        self.assertEqual(fake_scrape.ainvoke.await_count, 2)
        self.assertIn("[Circuit Breaker]", out2["messages"][0].content)

    async def test_budget_exhausted_blocks_execution_and_router_redirects(self):
        fake_calc = SimpleNamespace(name="calculate", ainvoke=AsyncMock(return_value="42"))
        ai_msg = AIMessage(
            content="",
            tool_calls=[{"id": "m1", "name": "calculate", "args": {"expression": "6*7"}}],
        )
        state = _base_state(
            messages=[HumanMessage(content="calc"), ai_msg],
            total_tool_calls=MAX_TOOL_CALLS_PER_TURN,
        )

        # Router must send straight to validator when budget is exhausted
        self.assertEqual(should_continue_agent(state), "validator")

        with patch.dict("agent.chatbot_graph.TOOL_MAP", {"calculate": fake_calc}, clear=False):
            out = await parallel_tools_node(state)
        fake_calc.ainvoke.assert_not_called()
        self.assertIn("[Tool Budget Reached]", out["messages"][0].content)

    async def test_parallel_tools_preserves_active_user_id_for_rag(self):
        set_active_turn_files(["doc_1"], user_id="user_abc")
        fake_calc = SimpleNamespace(name="calculate", ainvoke=AsyncMock(return_value="4"))
        ai_msg = AIMessage(
            content="",
            tool_calls=[{"id": "m1", "name": "calculate", "args": {"expression": "2+2"}}],
        )
        state = _base_state(
            messages=[HumanMessage(content="calc"), ai_msg],
            selected_file_ids=["doc_1", "doc_2"],
        )
        with patch.dict("agent.chatbot_graph.TOOL_MAP", {"calculate": fake_calc}, clear=False):
            await parallel_tools_node(state)

        files, uid = get_active_turn_files()
        self.assertEqual(files, ["doc_1", "doc_2"])
        self.assertEqual(uid, "user_abc")

    async def test_recursion_fallback_synthesizes_from_evidence(self):
        with patch(
            "agent.chatbot_graph.invoke_llm_with_retry",
            new=AsyncMock(return_value=SimpleNamespace(content="Synthesized partial answer.")),
        ):
            text = await synthesize_recursion_fallback(
                research_goal="Summarize doc",
                state_values={"evidence": [{"tool": "web_search", "output": "Fact A"}]},
            )
        self.assertEqual(text, "Synthesized partial answer.")


if __name__ == "__main__":
    unittest.main()
