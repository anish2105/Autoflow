"""Unit tests for 5+5 / 5000-token memory compaction, embedding token counter, and key-value JSON facts."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from agent.chatbot_graph import (
    MEMORY_TOKEN_LIMIT,
    MEMORY_TURN_WINDOW,
    _merge_memory_facts,
    count_message_tokens,
    extract_clean_conversation_history,
    manage_conversation_memory,
)
from config import settings


class TestMemoryManagement(unittest.IsolatedAsyncioTestCase):
    """Tests 5+5 window, >5k token early trigger, embedding token counting, and KV JSON merge."""

    def test_count_message_tokens_uses_embedding_model(self):
        mock_client = MagicMock()
        mock_client.models.count_tokens.return_value = SimpleNamespace(total_tokens=42)

        with patch("google.genai.Client", return_value=mock_client):
            tokens = count_message_tokens([HumanMessage(content="Hello world")])

        self.assertEqual(tokens, 42)
        mock_client.models.count_tokens.assert_called_once_with(
            model=settings.EMBEDDING_MODEL,
            contents="Hello world",
        )

    def test_extract_clean_history_strips_tools_and_old_base64_images(self):
        msgs = [
            HumanMessage(
                content=[
                    {"type": "text", "text": "Analyze this chart"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                ]
            ),
            AIMessage(content="", tool_calls=[{"id": "t1", "name": "calculate", "args": {"expression": "1+1"}}]),
            ToolMessage(content="2", tool_call_id="t1", name="calculate"),
            AIMessage(content="The chart shows 2."),
        ]
        cleaned = extract_clean_conversation_history(msgs)
        self.assertEqual(len(cleaned), 2)
        self.assertIsInstance(cleaned[0], HumanMessage)
        self.assertIn("[Image uploaded and analyzed in earlier turn]", cleaned[0].content)
        self.assertNotIn("base64,AAAA", str(cleaned[0].content))
        self.assertEqual(cleaned[1].content, "The chart shows 2.")

    def test_merge_memory_facts_preserves_prior_keys_against_placeholders(self):
        existing = {"user_name": "Anish", "budget": "$450/month"}
        new_facts = {"user_name": "N/A", "deadline": "March 15, 2027", "empty": ""}
        merged = _merge_memory_facts(existing, new_facts)
        self.assertEqual(merged["user_name"], "Anish")
        self.assertEqual(merged["budget"], "$450/month")
        self.assertEqual(merged["deadline"], "March 15, 2027")
        self.assertNotIn("empty", merged)

    async def test_triggers_summarization_on_sixth_turn_and_persists_to_supabase(self):
        # 5 completed turns + 6th active user query = 11 messages
        msgs = []
        for i in range(1, MEMORY_TURN_WINDOW + 1):
            msgs.append(HumanMessage(content=f"Turn {i} query"))
            msgs.append(AIMessage(content=f"Turn {i} answer"))
        msgs.append(HumanMessage(content="Turn 6 query"))

        judge_payload = json.dumps(
            {
                "narrative_summary": "- Summarized turns 1 to 5.",
                "key_value_facts": {"user_name": "Anish", "budget": "$450/month"},
            }
        )
        fake_llm = SimpleNamespace(ainvoke=AsyncMock(return_value=SimpleNamespace(content=judge_payload)))

        with (
            patch("agent.chatbot_graph.count_message_tokens_async", new=AsyncMock(return_value=800)),
            patch(
                "agent.chatbot_graph.ChatRepository.update_conversation_memory",
                new=AsyncMock(return_value=True),
            ) as mock_db_update,
        ):
            summary, facts, recent, new_cutoff, meta = await manage_conversation_memory(
                messages=msgs,
                existing_summary=None,
                existing_facts={},
                summarized_count=0,
                llm=fake_llm,
                conversation_id="11111111-1111-1111-1111-111111111111",
            )

        self.assertEqual(meta["trigger_reason"], "turn_limit_5_plus_5")
        self.assertEqual(meta["summarized_turns"], 5)
        self.assertEqual(summary, "- Summarized turns 1 to 5.")
        self.assertEqual(facts, {"user_name": "Anish", "budget": "$450/month"})
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0].content, "Turn 6 query")
        self.assertEqual(new_cutoff, 10)
        mock_db_update.assert_awaited_once()

    async def test_triggers_early_summarization_above_5000_tokens(self):
        # Only 2 completed turns + 3rd active turn, but embedding tokens > 5000
        msgs = [
            HumanMessage(content="Turn 1 query"),
            AIMessage(content="Long turn 1 answer"),
            HumanMessage(content="Turn 2 query"),
            AIMessage(content="Very long turn 2 answer"),
            HumanMessage(content="Turn 3 query"),
        ]
        judge_payload = json.dumps(
            {
                "narrative_summary": "- Summarized long early turns.",
                "key_value_facts": {"rag_chunk_cap": 10},
            }
        )
        fake_llm = SimpleNamespace(ainvoke=AsyncMock(return_value=SimpleNamespace(content=judge_payload)))

        with patch(
            "agent.chatbot_graph.count_message_tokens_async",
            new=AsyncMock(return_value=MEMORY_TOKEN_LIMIT + 450),
        ):
            summary, facts, recent, new_cutoff, meta = await manage_conversation_memory(
                messages=msgs,
                existing_summary="- Prior summary",
                existing_facts={"user_name": "Anish"},
                summarized_count=0,
                llm=fake_llm,
            )

        self.assertEqual(meta["trigger_reason"], "token_limit_5000")
        self.assertEqual(meta["summarized_turns"], 2)
        self.assertEqual(facts, {"user_name": "Anish", "rag_chunk_cap": 10})
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0].content, "Turn 3 query")
        self.assertEqual(new_cutoff, 4)


if __name__ == "__main__":
    unittest.main()
