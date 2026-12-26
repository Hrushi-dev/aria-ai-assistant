import base64
import json
import asyncio
import logging
import os
import time
from pathlib import Path
import httpx
from dotenv import load_dotenv
import router

logger = logging.getLogger(__name__)
load_dotenv(Path(__file__).resolve().parent / ".env")

_VISION_DOWN: dict[str, float] = {}
_DOWN_FOR = 120  # seconds a failed model is skipped before retrying

# Ordered vision providers for set-of-marks tag reading (uses Aria's .env keys).
_VISION_PROVIDERS = [
    ("gemini", "GEMINI_API_KEY_1", "gemini-2.5-flash"),
    ("gemini", "GEMINI_API_KEY_2", "gemini-2.5-flash"),
    ("openai", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", "google/gemma-4-26b-a4b-it:free"),
    ("openai", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", "nvidia/nemotron-3.5-super-vl:free"),
    ("openai", "https://integrate.api.nvidia.com/v1", "NVIDIA_API_KEY", "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning"),
    ("openai", "https://integrate.api.nvidia.com/v1", "NVIDIA_API_KEY", "nvidia/nemotron-3.5-super-vl-120b-a12b"),
]


def _jpeg_b64(data_url: str) -> str:
    """Return bare base64 JPEG from a data URL or base64 string; raise ValueError if not JPEG."""
    raw = data_url.split(",", 1)[1] if data_url.startswith("data:") else data_url
    head = raw[:64]
    if not base64.b64decode(head + "=" * (-len(head) % 4)).startswith(b"\xff\xd8"):
        raise ValueError("not a JPEG")
    return raw


def locate_tag(image_b64: str, prompt: str, prefer: str = "", timeout: float = 15.0) -> str:
    """Ask a cloud vision model to read a numbered set-of-marks tag from a JPEG screenshot.

    Tries Aria's configured .env providers (Gemini first, then OpenRouter, then optional NVIDIA).
    Never logs API keys or image data. Returns empty string if all providers fail or are unconfigured.
    """
    b64 = _jpeg_b64(image_b64)
    load_dotenv(Path(__file__).resolve().parent / ".env")
    now = time.time()

    def _sort_key(item: tuple) -> int:
        model = item[-1]
        return 0 if (prefer and prefer.lower() in model.lower()) else 1

    for provider in sorted(_VISION_PROVIDERS, key=_sort_key):
        kind = provider[0]
        if kind == "gemini":
            _, key_name, model = provider
            cache_id = f"{key_name}:{model}"
            key = os.getenv(key_name, "").strip()
            if not key or now - _VISION_DOWN.get(cache_id, 0) < _DOWN_FOR:
                continue
            try:
                url = (
                    f"https://generativelanguage.googleapis.com/v1beta/models/"
                    f"{model}:generateContent?key={key}"
                )
                r = httpx.post(
                    url,
                    json={
                        "contents": [
                            {
                                "role": "user",
                                "parts": [
                                    {"text": prompt},
                                    {"inline_data": {"mime_type": "image/jpeg", "data": b64}},
                                ],
                            }
                        ],
                        "generationConfig": {"temperature": 0.0, "maxOutputTokens": 64},
                    },
                    timeout=timeout,
                )
                r.raise_for_status()
                parts = r.json()["candidates"][0]["content"]["parts"]
                out = " ".join(p.get("text", "") for p in parts).strip()
                if out:
                    return out
            except Exception as exc:
                _VISION_DOWN[cache_id] = time.time()
                logger.warning("Vision %s failed: %s", cache_id, type(exc).__name__)
        else:
            _, base_url, key_name, model = provider
            cache_id = f"{key_name}:{model}"
            key = os.getenv(key_name, "").strip()
            if not key or now - _VISION_DOWN.get(cache_id, 0) < _DOWN_FOR:
                continue
            try:
                r = httpx.post(
                    f"{base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {key}"},
                    json={
                        "model": model,
                        "max_tokens": 128,
                        "reasoning_effort": "none",
                        "messages": [
                            {
                                "role": "user",
                                "content": [
                                    {"type": "text", "text": prompt},
                                    {
                                        "type": "image_url",
                                        "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                                    },
                                ],
                            }
                        ],
                    },
                    timeout=timeout,
                )
                r.raise_for_status()
                out = (r.json()["choices"][0]["message"].get("content") or "").strip()
                if out:
                    return out
            except Exception as exc:
                _VISION_DOWN[cache_id] = time.time()
                logger.warning("Vision %s failed: %s", cache_id, type(exc).__name__)
    return ""

async def verify_screen_state(screenshot_path: str, expected_description: str, context: str = None) -> dict:
    """
    Calls the cloud vision model to verify if the screen state matches expectations.
    Returns: {"approved": bool, "reason": str, "next_action_hint": str}
    """
    if not Path(screenshot_path).exists():
        return {
            "approved": False,
            "reason": f"Screenshot file not found: {screenshot_path}",
            "next_action_hint": "Check screenshot capture logic."
        }
        
    prompt = f"""
You are an independent GUI verification system.
Your job is to look at the provided screenshot and determine if the current screen state matches the expected state.

EXPECTED STATE DESCRIPTION:
{expected_description}

CONTEXT:
{context or "No additional context provided."}

Analyze the screenshot carefully. Return exactly a JSON object (without markdown code blocks or extra text) with the following structure:
{{
    "approved": <true if the screen matches the expected state, false otherwise>,
    "reason": "<A brief, clear explanation of what you see and why it matches or fails>",
    "next_action_hint": "<If approved, state 'proceed'. If not approved, suggest how the user/system might fix it, e.g., 'Click the search bar', 'Wait for page to load'>"
}}
"""
    try:
        # Note: Engine override defaults to API1/API2 (Gemini) since Groq vision requires a valid key
        # and OpenRouter/Local models might not support vision or have keys configured for it.
        # Once Groq vision is validated and a real key is present, this can be updated or allowed to float.
        response_text = await router.generate(prompt, image_path=screenshot_path)
        
        # Strip markdown if present
        clean_json = response_text.strip()
        if clean_json.startswith("```json"):
            clean_json = clean_json[7:]
        elif clean_json.startswith("```"):
            clean_json = clean_json[3:]
        if clean_json.endswith("```"):
            clean_json = clean_json[:-3]
            
        result = json.loads(clean_json.strip())
        
        # Ensure schema
        return {
            "approved": bool(result.get("approved", False)),
            "reason": str(result.get("reason", "No reason provided.")),
            "next_action_hint": str(result.get("next_action_hint", "Unknown."))
        }
    except json.JSONDecodeError as e:
        return {
            "approved": False,
            "reason": f"Failed to parse vision model response. Raw: {response_text[:100]}...",
            "next_action_hint": "Retry verification."
        }
    except Exception as e:
        return {
            "approved": False,
            "reason": f"Vision verification failed with error: {str(e)}",
            "next_action_hint": "Check model API connectivity."
        }
