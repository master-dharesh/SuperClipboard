# -*- coding: UTF-8 -*-
# Super Clipboard -- Gemini AI chatbot client using Python's built-in urllib and json (no third-party packages
# required, so it works directly inside NVDA's bundled Python runtime).
# Author: dharesh

import json
import random
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_MODEL = "gemini-4-hydrogen"
MODELS = (
    "gemini-4-hydrogen",
    "gemini-4-neon",
    "gemini-4-carbon",
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
)
FALLBACK_MODELS = (
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
    "gemini-4-neon",
    "gemini-2.5-flash",
)
TRANSIENT_HTTP_CODES = (500, 502, 503, 504)
DEFAULT_MAX_RETRIES = 2
DEFAULT_RETRY_BASE_SECONDS = 1.0

ENDPOINT_TEMPLATE = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

DEFAULT_SYSTEM_INSTRUCTION = (
    "You are a helpful assistant integrated into Super Clipboard for NVDA screen reader users. "
    "Give clear, accurate, concise answers in plain text without unnecessary markdown symbols or decorative formatting."
)

QUICK_PROMPTS = {
    "summarize": "Summarize the following clipboard content clearly and concisely:",
    "explain": "Explain the following clipboard content in clear, simple terms:",
    "translate": "Translate the following clipboard content into clear English:",
    "fixGrammar": "Fix any grammar, spelling, and punctuation errors in the following text, keeping its original meaning:",
}


class GeminiError(Exception):
    """Raised when a Gemini API request cannot be completed."""


def sanitize_model(model):
    name = (model or "").strip()
    if name.startswith("models/"):
        name = name[7:]
    return name or DEFAULT_MODEL


def build_payload(messages, system_instruction=None):
    """Builds the JSON request body for Gemini generateContent."""
    contents = []
    for role, text in messages:
        if not text:
            continue
        api_role = "model" if role == "model" else "user"
        contents.append({"role": api_role, "parts": [{"text": text}]})
    if not contents:
        raise GeminiError("Please enter a message first.")
    payload = {"contents": contents}
    sys_text = (system_instruction or "").strip() or DEFAULT_SYSTEM_INSTRUCTION
    payload["systemInstruction"] = {"parts": [{"text": sys_text}]}
    return payload


def extract_reply(data):
    """Extracts the assistant's text reply from a Gemini generateContent JSON response."""
    if not isinstance(data, dict):
        raise GeminiError("Unexpected response format from Gemini.")
    if "error" in data and isinstance(data["error"], dict):
        msg = data["error"].get("message") or "Gemini returned an error."
        raise GeminiError(msg)
    candidates = data.get("candidates") or []
    if not candidates:
        feedback = data.get("promptFeedback") or {}
        reason = feedback.get("blockReason")
        if reason:
            raise GeminiError("Gemini could not answer this request (%s)." % reason)
        raise GeminiError("Gemini returned no response.")
    first = candidates[0]
    content = first.get("content") or {}
    parts = content.get("parts") or []
    texts = [p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text")]
    reply = "\n".join(texts).strip()
    if not reply:
        reason = first.get("finishReason")
        if reason and reason != "STOP":
            raise GeminiError("Gemini stopped without text (%s)." % reason)
        raise GeminiError("Gemini returned an empty response.")
    return reply


def _format_http_error(err):
    status = getattr(err, "code", 0)
    detail = ""
    try:
        raw = err.read().decode("utf-8", errors="replace")
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
            detail = parsed["error"].get("message", "")
    except Exception:
        pass
    finally:
        try:
            err.close()
        except Exception:
            pass
    if status in (400, 401, 403) and ("API key" in detail or "API_KEY" in detail or status == 401):
        return "Your Gemini API key was rejected. Check it in Super Clipboard settings."
    if status == 429:
        return "Gemini rate limit or quota exceeded. Please try again later."
    if status == 503:
        return "Gemini is temporarily busy or overloaded (error 503). Please try again in a moment."
    if detail:
        return "Gemini error (%d): %s" % (status, detail)
    return "Gemini request failed with HTTP error %d." % status


class GeminiClient:
    """Synchronous REST client for the Gemini generateContent API with 503 backoff retries and model fallback."""

    def __init__(self, opener=None, sleep=time.sleep, rand=random.uniform):
        self._opener = opener or urllib.request.urlopen
        self._sleep = sleep
        self._rand = rand

    def _sleep_cancelable(self, seconds, should_cancel=None):
        if seconds <= 0:
            return False
        if should_cancel is None:
            self._sleep(seconds)
            return False
        remaining = seconds
        while remaining > 0:
            if should_cancel():
                return True
            step = min(0.2, remaining)
            self._sleep(step)
            remaining -= step
        return bool(should_cancel())

    def _send_once(self, model_name, body, key, timeout):
        url = ENDPOINT_TEMPLATE.format(model=urllib.parse.quote(model_name, safe=".-_"))
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": key,
            },
            method="POST",
        )
        with self._opener(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw)
        except ValueError:
            raise GeminiError("Received invalid JSON from Gemini.")
        return extract_reply(data)

    def _models_to_try(self, primary_model, fallback=True):
        primary = sanitize_model(primary_model)
        models = [primary]
        if fallback:
            for m in FALLBACK_MODELS:
                if m not in models:
                    models.append(m)
        return models

    def ask(self, messages, api_key, model=DEFAULT_MODEL, system_instruction=None, timeout=60,
            max_retries=DEFAULT_MAX_RETRIES, fallback=True, should_cancel=None):
        key = (api_key or "").strip()
        if not key:
            raise GeminiError("No Gemini API key is set. Open NVDA Settings, Super Clipboard to enter your API key.")
        body = json.dumps(build_payload(messages, system_instruction=system_instruction)).encode("utf-8")
        models = self._models_to_try(model, fallback=fallback)
        last_error = None
        for model_index, model_name in enumerate(models):
            attempts = max(1, int(max_retries) + 1) if model_index == 0 else 2
            for attempt in range(attempts):
                if should_cancel and should_cancel():
                    raise GeminiError("Gemini request cancelled.")
                try:
                    return self._send_once(model_name, body, key, timeout)
                except urllib.error.HTTPError as e:
                    code = getattr(e, "code", 0)
                    err = GeminiError(_format_http_error(e))
                    if code not in TRANSIENT_HTTP_CODES:
                        if model_index > 0 and code == 404:
                            break
                        raise err
                    last_error = err
                    if attempt + 1 < attempts:
                        delay = DEFAULT_RETRY_BASE_SECONDS * (2 ** attempt) + self._rand(0.0, 0.5)
                        if self._sleep_cancelable(delay, should_cancel):
                            raise GeminiError("Gemini request cancelled.")
                except urllib.error.URLError as e:
                    raise GeminiError("Could not connect to Gemini: %s" % e.reason)
                except OSError as e:
                    raise GeminiError("Network error while contacting Gemini: %s" % e)
        raise last_error or GeminiError("Gemini is temporarily busy or overloaded (error 503). Please try again.")


class ChatSession:
    """Holds one multi-turn Gemini conversation and optional clipboard context."""

    def __init__(self, context_text=None):
        self.context_text = context_text or ""
        self.messages = []      # list of (role, display_text, api_text)

    def set_context(self, text):
        self.context_text = text or ""

    def clear(self, keep_context=False):
        self.messages = []
        if not keep_context:
            self.context_text = ""

    def pending_api_messages(self, user_prompt):
        """Builds the message list to send, prepending attached clipboard context on the first turn."""
        api_msgs = [(role, api_text) for role, _disp, api_text in self.messages]
        prompt = user_prompt.strip()
        if self.context_text and not api_msgs:
            full_prompt = "%s\n\nClipboard content:\n%s" % (prompt, self.context_text)
        else:
            full_prompt = prompt
        api_msgs.append(("user", full_prompt))
        return api_msgs, prompt, full_prompt

    def commit_turn(self, display_prompt, api_prompt, reply):
        self.messages.append(("user", display_prompt, api_prompt))
        self.messages.append(("model", reply, reply))

    def last_reply(self):
        for role, disp, _api in reversed(self.messages):
            if role == "model":
                return disp
        return ""

    def format_transcript(self):
        if not self.messages:
            return ""
        blocks = []
        for role, disp, _api in self.messages:
            prefix = "You:" if role == "user" else "Gemini:"
            blocks.append("%s\r\n%s" % (prefix, disp))
        return "\r\n\r\n".join(blocks)
