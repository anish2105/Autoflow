"""Shared backend exception parsing and user-friendly error formatting."""

import ast
import json
import re
from typing import Any, Dict, Optional, Tuple

from fastapi import HTTPException


def _extract_nested_error_details(err_str: str) -> Tuple[Optional[int], Optional[str], Optional[str], Optional[str]]:
    """
    Extract `(code, status, message, model_name)` from wrapped LangChain / Google GenAI
    exception strings such as:
    `Error calling model 'gemini-3.1-flash-lite' (Bad Request): 400 Bad Request.
     {'message': '{ "error": { "code": 400, "message": "...", "status": "FAILED_PRECONDITION" } }', ...}`
    """
    model_match = re.search(r"Error calling model ['\"]([^'\"]+)['\"]", err_str)
    model_name = model_match.group(1) if model_match else None

    code: Optional[int] = None
    status_str: Optional[str] = None
    inner_msg: Optional[str] = None

    # Attempt to parse embedded dict or JSON object inside the exception string
    dict_start = err_str.find("{")
    if dict_start != -1:
        candidate = err_str[dict_start:].strip()
        parsed_obj: Any = None
        for parser in (json.loads, ast.literal_eval):
            try:
                parsed_obj = parser(candidate)
                break
            except Exception:
                continue

        if isinstance(parsed_obj, dict):
            # Handle {'message': '{ "error": { ... } }', 'status': 'Bad Request'}
            nested_raw = parsed_obj.get("message")
            if isinstance(nested_raw, str) and nested_raw.strip().startswith("{"):
                try:
                    nested_json = json.loads(nested_raw)
                    if isinstance(nested_json, dict):
                        parsed_obj = nested_json
                except Exception:
                    pass

            err_body = parsed_obj.get("error") if isinstance(parsed_obj.get("error"), dict) else parsed_obj
            if isinstance(err_body, dict):
                raw_code = err_body.get("code")
                if isinstance(raw_code, int):
                    code = raw_code
                raw_status = err_body.get("status")
                if isinstance(raw_status, str):
                    status_str = raw_status
                raw_msg = err_body.get("message")
                if isinstance(raw_msg, str) and raw_msg.strip():
                    inner_msg = raw_msg.strip()

    # Regex fallback if dict parsing did not extract clean inner fields
    if not inner_msg:
        msg_match = re.search(r'"message"\s*:\s*"([^"]+)"', err_str)
        if msg_match:
            inner_msg = msg_match.group(1).strip()
    if not status_str:
        st_match = re.search(r'"status"\s*:\s*"([^"]+)"', err_str)
        if st_match:
            status_str = st_match.group(1).strip()
    if code is None:
        code_match = re.search(r'"code"\s*:\s*(\d{3})', err_str)
        if code_match:
            code = int(code_match.group(1))

    return code, status_str, inner_msg, model_name


def format_graceful_error(err: Exception | str) -> str:
    """Format technical backend exceptions into clean, actionable user guidance."""
    if isinstance(err, HTTPException):
        detail = str(err.detail or "Request rejected.")
        if err.status_code in (402, 403, 429) or "limit" in detail.lower() or "quota" in detail.lower():
            return f"**Tier Limit:** {detail}"
        return f"**Request Error ({err.status_code}):** {detail}"

    err_str = str(err or "").strip()
    if not err_str:
        return "**Execution Error:** An unexpected empty error occurred. Please try again."

    code, status_str, inner_msg, model_name = _extract_nested_error_details(err_str)
    searchable = f"{err_str} {status_str or ''} {inner_msg or ''}".lower()

    # 1. Geo / Region restriction (Google Gemini FAILED_PRECONDITION)
    if (
        "failed_precondition" in searchable
        or "user location is not supported" in searchable
        or "country, region, or territory is not supported" in searchable
    ):
        model_note = f" for `{model_name}`" if model_name else ""
        return (
            f"**Gemini API Region Restriction (400)**\n\n"
            f"Google Gemini rejected the request{model_note} from the server's current network region "
            f"(`User location is not supported for the API use`).\n\n"
            f"**How to resolve:**\n"
            f"- Disable any VPN or proxy routing traffic through an unsupported region.\n"
            f"- Or host the backend in a supported cloud region (e.g., US) or switch `GEMINI_MODEL` in `.env` (for example to `gemini-2.5-flash`)."
        )

    # 2. Rate limit / Quota exhausted (429)
    if any(k in searchable for k in ("429", "resource_exhausted", "quota", "rate limit")):
        retry_match = re.search(r"retry in ([\d\.]+s?)", err_str, re.IGNORECASE)
        delay_info = (
            f" (suggested wait: ~{retry_match.group(1)})"
            if retry_match
            else " (suggested wait: ~30 seconds)"
        )
        return (
            f"**Google Gemini Quota / Rate Limit Exceeded (429)**\n\n"
            f"The request temporarily exceeded the per-minute token or request limit{delay_info}. "
            f"Please wait a few moments before retrying or upgrade your Google AI Studio quota."
        )

    # 3. Authentication / API key / Permission errors (401 / 403)
    if any(k in searchable for k in ("api_key", "api key not valid", "invalid api key", "permission_denied", "401", "403")):
        return (
            "**API Authentication Error**\n\n"
            "The configured `GEMINI_API_KEY` (or downstream tool API key) is missing, invalid, or lacks permission for this model."
        )

    # 4. Model unavailable / deprecated (404)
    if code == 404 or "not_found" in searchable or "is not found for api version" in searchable:
        model_label = f"`{model_name}`" if model_name else "The configured model"
        return (
            f"**Model Unavailable (404)**\n\n"
            f"{model_label} is not available or has been deprecated. Switch `GEMINI_MODEL` in `.env` to a supported model such as `gemini-2.5-flash`."
        )

    # 5. Service unavailable / overloaded (503 / 502 / 504)
    if code in (500, 502, 503, 504) or any(
        k in searchable for k in ("unavailable", "high demand", "spikes in demand", "overloaded")
    ):
        return (
            f"**AI Service Temporarily Overloaded ({code or 503})**\n\n"
            "Google Gemini is experiencing temporary high demand. Please retry your message in a few seconds."
        )

    # 6. Network / DNS / Timeout failures
    if any(
        k in searchable
        for k in ("connecterror", "getaddrinfo failed", "readtimeout", "timed out", "connection refused", "connectionerror")
    ):
        return (
            "**Upstream Connection Error**\n\n"
            "Could not reach the AI or external tool service. Please check network connectivity and try again."
        )

    # 7. Token / payload / invalid argument (400)
    if code == 400 or "invalid_argument" in searchable or "token" in searchable and "exceed" in searchable:
        detail = inner_msg or err_str
        return f"**Invalid Request (400):** {detail}"

    # 8. Clean fallback when nested JSON message was extracted
    if inner_msg:
        prefix = f"**Request Failed ({code}):** " if code else "**Request Failed:** "
        return f"{prefix}{inner_msg}"

    # Avoid dumping giant multi-line Python dicts or tracebacks verbatim
    compact = " ".join(err_str.split())
    if len(compact) > 320:
        compact = compact[:317] + "..."
    return compact
