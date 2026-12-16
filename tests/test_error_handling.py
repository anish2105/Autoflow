"""Unit tests for shared graceful error formatting and LLM model fallback."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from agent.chatbot_graph import invoke_llm_with_retry
from utils.error_formatter import format_graceful_error


class TestErrorFormatter(unittest.TestCase):
    """Tests parsing and formatting of wrapped LLM and API errors."""

    def test_geo_location_failed_precondition_error(self):
        raw = (
            "Error calling model 'gemini-3.1-flash-lite' (Bad Request): 400 Bad Request. "
            "{'message': '{ \"error\": { \"code\": 400, \"message\": \"User location is not supported for the API use.\", "
            "\"status\": \"FAILED_PRECONDITION\" } }', 'status': 'Bad Request'}"
        )
        formatted = format_graceful_error(Exception(raw))
        self.assertIn("Gemini API Region Restriction (400)", formatted)
        self.assertIn("gemini-3.1-flash-lite", formatted)
        self.assertNotIn("{'message'", formatted)

    def test_rate_limit_error_extracts_retry_delay(self):
        raw = "429 RESOURCE_EXHAUSTED: Quota exceeded. Please retry in 24.5s."
        formatted = format_graceful_error(Exception(raw))
        self.assertIn("429", formatted)
        self.assertIn("24.5s", formatted)

    def test_http_exception_tier_limit(self):
        exc = HTTPException(status_code=429, detail="Daily message quota reached.")
        formatted = format_graceful_error(exc)
        self.assertEqual(formatted, "**Tier Limit:** Daily message quota reached.")

    def test_nested_unknown_error_unwraps_inner_message(self):
        raw = (
            "Error calling model 'gemini-2.5-flash': 400 Bad Request. "
            "{'message': '{ \"error\": { \"code\": 400, \"message\": \"Token count exceeds limit.\", "
            "\"status\": \"INVALID_ARGUMENT\" } }'}"
        )
        formatted = format_graceful_error(Exception(raw))
        self.assertIn("Invalid Request (400)", formatted)
        self.assertIn("Token count exceeds limit.", formatted)
        self.assertNotIn("{'message'", formatted)


class TestModelFallback(unittest.IsolatedAsyncioTestCase):
    """Tests automatic fallback to gemini-2.5-flash on geo/availability errors."""

    async def test_fallback_on_failed_precondition_non_25_model(self):
        primary_llm = SimpleNamespace(model="gemini-3.1-flash-lite", streaming=True)
        primary_llm.ainvoke = AsyncMock(
            side_effect=Exception(
                "Error calling model 'gemini-3.1-flash-lite': 400 Bad Request "
                "FAILED_PRECONDITION User location is not supported for the API use."
            )
        )
        fallback_llm = SimpleNamespace(model="gemini-2.5-flash", streaming=True)
        fallback_llm.ainvoke = AsyncMock(return_value=SimpleNamespace(content="Fallback OK"))

        with patch("agent.chatbot_graph.get_gemini_llm", return_value=fallback_llm) as mock_get:
            res = await invoke_llm_with_retry(primary_llm, [], max_retries=0)

        mock_get.assert_called_once_with(
            model_name="gemini-2.5-flash",
            temperature=0.2,
            streaming=True,
        )
        self.assertEqual(res.content, "Fallback OK")


if __name__ == "__main__":
    unittest.main()
