from __future__ import annotations

import logging
import re
from typing import Any

try:
    import anthropic
    _ANTHROPIC_AVAILABLE = True
except ImportError:  # pragma: no cover
    anthropic = None  # type: ignore[assignment]
    _ANTHROPIC_AVAILABLE = False

from config.settings import Settings, get_settings


LOGGER = logging.getLogger(__name__)


class ClaudeAgentClient:
    """Thin wrapper around the Anthropic SDK for agent calls.

    - Uses prompt caching on the system prompt (static, large → good cache hit).
    - Falls back gracefully when no API key is configured.
    - All agents share one instance via ``get_claude_client()``.
    """

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self._client: Any | None = None

    # ------------------------------------------------------------------
    # Availability
    # ------------------------------------------------------------------

    @property
    def available(self) -> bool:
        """True when the Anthropic SDK is installed and an API key is set."""
        return _ANTHROPIC_AVAILABLE and bool(
            self.settings.claude_api_key.get_secret_value()
        )

    def _get_client(self) -> Any:
        if not _ANTHROPIC_AVAILABLE:
            raise RuntimeError("anthropic package is not installed. Run: pip install anthropic")
        if self._client is None:
            self._client = anthropic.Anthropic(
                api_key=self.settings.claude_api_key.get_secret_value(),
                timeout=float(self.settings.ai_timeout_seconds),
            )
        return self._client

    # ------------------------------------------------------------------
    # Core call
    # ------------------------------------------------------------------

    def call(self, system_prompt: str, user_message: str) -> str:
        """Send a single-turn message and return Claude's text response.

        The system prompt is tagged for prompt caching so repeat calls
        (same system prompt, different user messages) benefit from the
        cache hit and avoid re-processing the large static context.
        """
        client = self._get_client()
        LOGGER.debug(
            "Calling Claude model=%s user_msg_len=%s",
            self.settings.claude_model,
            len(user_message),
        )
        response = client.messages.create(
            model=self.settings.claude_model,
            max_tokens=1024,
            system=[
                {
                    "type": "text",
                    "text": system_prompt,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            messages=[{"role": "user", "content": user_message}],
        )
        text: str = response.content[0].text
        usage = response.usage
        LOGGER.debug(
            "Claude response | input=%s output=%s cache_read=%s cache_write=%s",
            usage.input_tokens,
            usage.output_tokens,
            getattr(usage, "cache_read_input_tokens", 0),
            getattr(usage, "cache_creation_input_tokens", 0),
        )
        return text


# ------------------------------------------------------------------
# Response parsers (shared across agents)
# ------------------------------------------------------------------

def parse_float(text: str, key: str, default: float = 0.0) -> float:
    """Extract the first float after 'key:' in text, case-insensitive."""
    pattern = rf"{re.escape(key)}\s*:\s*([+-]?\d+(?:\.\d+)?)"
    match = re.search(pattern, text, re.IGNORECASE)
    if match:
        try:
            return float(match.group(1))
        except ValueError:
            pass
    return default


def parse_word(text: str, key: str, default: str = "") -> str:
    """Extract the first word/token after 'key:' in text, case-insensitive."""
    pattern = rf"{re.escape(key)}\s*:\s*(\S+)"
    match = re.search(pattern, text, re.IGNORECASE)
    return match.group(1).lower().strip(".,") if match else default


def parse_bullet_list(text: str, section: str) -> list[str]:
    """Return bullet-point lines found after a section header."""
    pattern = rf"{re.escape(section)}\s*:?\s*\n((?:\s*[-*]\s*.+\n?)+)"
    match = re.search(pattern, text, re.IGNORECASE)
    if not match:
        return []
    lines = match.group(1).strip().splitlines()
    return [re.sub(r"^\s*[-*]\s*", "", line).strip() for line in lines if line.strip()]


# ------------------------------------------------------------------
# Module-level singleton
# ------------------------------------------------------------------

_DEFAULT_CLIENT: ClaudeAgentClient | None = None


def get_claude_client(settings: Settings | None = None) -> ClaudeAgentClient:
    global _DEFAULT_CLIENT
    if _DEFAULT_CLIENT is None:
        _DEFAULT_CLIENT = ClaudeAgentClient(settings=settings)
    return _DEFAULT_CLIENT
