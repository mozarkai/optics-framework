import json
from typing import Optional, List, Dict, Any

from optics_framework.common.llm_interface import LLMInterface, image_mime_type, missing_extra_error, request_timeout_s
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.error import OpticsError, Code, plain
from optics_framework.common.google_credentials import service_account_credentials

# The google-genai SDK is an optional extra (``optics-framework[gemini]``). Import is guarded
# so merely importing this module never fails when the extra is absent; the actionable error
# is raised on instantiation, i.e. only when a 'gemini' engine is actually enabled in config.
try:
    from google import genai
    from google.genai import types as genai_types

    _IMPORT_ERROR: Optional[Exception] = None
except ImportError as exc:  # pragma: no cover - exercised only without the extra installed
    genai = None  # type: ignore[assignment]
    genai_types = None  # type: ignore[assignment]
    _IMPORT_ERROR = exc


_DEFAULT_MODEL = "gemini-2.5-flash"


def _vertex_kwargs(caps: dict[str, Any]) -> dict[str, Any]:
    """The Vertex AI client settings in ``caps``; a ``credentials_path`` key selects Vertex AI in the key's project."""
    kwargs: dict[str, Any] = {key: caps[key] for key in ("project", "location") if caps.get(key)}
    if "use_vertexai" in caps:
        kwargs["vertexai"] = bool(caps["use_vertexai"])
    if caps.get("credentials_path"):
        credentials = service_account_credentials(caps["credentials_path"])
        kwargs["credentials"] = credentials
        kwargs.setdefault("vertexai", True)
        if kwargs["vertexai"]:
            kwargs.setdefault("project", credentials.project_id)
    return kwargs


class GeminiLLM(LLMInterface):
    """
    Google Gemini engine (``google-genai`` SDK), supporting both the Gemini Developer API
    and Vertex AI. With no explicit ``capabilities`` the SDK auto-selects the backend and
    credentials from the environment (``GOOGLE_GENAI_USE_VERTEXAI``,
    ``GOOGLE_API_KEY`` / ``GEMINI_API_KEY``, ``GOOGLE_CLOUD_PROJECT``,
    ``GOOGLE_CLOUD_LOCATION``, ``GOOGLE_APPLICATION_CREDENTIALS``). Capabilities override env
    when present.
    """

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        if genai is None:
            raise missing_extra_error("gemini", "google-genai", _IMPORT_ERROR)

        caps: Dict[str, Any] = (config or {}).get("capabilities") or {}
        self.model_name: str = caps.get("model", _DEFAULT_MODEL)
        # Unset means the model's own default: Gemini 3 documents looping and degraded
        # output below 1.0, so pinning 0.0 is an explicit capabilities opt-in.
        self.temperature: Optional[float] = caps.get("temperature")

        # Explicit overrides win over env vars; absent kwargs fall back to SDK env auto-config.
        client_kwargs: Dict[str, Any] = {
            "http_options": genai_types.HttpOptions(timeout=int(request_timeout_s(caps) * 1000)),
            **_vertex_kwargs(caps),
        }
        api_key = caps.get("api_key") or caps.get("gemini_api_key")
        if api_key:
            client_kwargs["api_key"] = api_key

        try:
            self.client = genai.Client(**client_kwargs)
        except Exception as exc:  # noqa: BLE001 - surface any client/auth init failure uniformly
            raise OpticsError(
                Code.E0601, message=f"Failed to initialize Gemini client: {exc}"
            ) from exc
        internal_logger.debug("GeminiLLM initialized with model '%s'", self.model_name)

    def generate(
        self,
        prompt: str,
        images: Optional[List[bytes]] = None,
        system: Optional[str] = None,
        response_schema: Optional[Dict[str, Any]] = None,
        *,
        temperature: Optional[float] = None,
    ) -> str:
        contents: List[Any] = [prompt]
        if images:
            for img in images:
                contents.append(
                    genai_types.Part.from_bytes(data=img, mime_type=image_mime_type(img))
                )

        config_kwargs: Dict[str, Any] = {}
        effective_temperature = self.temperature if temperature is None else temperature
        if effective_temperature is not None:
            config_kwargs["temperature"] = effective_temperature
        if system:
            config_kwargs["system_instruction"] = system
        if response_schema is not None:
            config_kwargs["response_mime_type"] = "application/json"
            config_kwargs["response_json_schema"] = response_schema
        gen_config = genai_types.GenerateContentConfig(**config_kwargs)

        try:
            response = self.client.models.generate_content(
                model=self.model_name, contents=contents, config=gen_config
            )
        except Exception as exc:  # noqa: BLE001 - normalize all SDK/transport errors
            raise OpticsError(
                Code.E0801, message=f"Gemini request failed: {plain(exc)}"
            ) from exc
        usage = getattr(response, "usage_metadata", None)
        if usage is not None:
            internal_logger.debug(
                "Gemini usage (%s): prompt=%s cached=%s output=%s thoughts=%s",
                self.model_name, usage.prompt_token_count, usage.cached_content_token_count,
                usage.candidates_token_count, usage.thoughts_token_count,
            )
        return _reply_text(response, wants_json=response_schema is not None)


_NORMAL_ENDS = (None, "STOP", "FINISH_REASON_UNSPECIFIED")
_FILTERED = (
    "SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII",
    "IMAGE_SAFETY", "IMAGE_PROHIBITED_CONTENT", "IMAGE_RECITATION",
)
# Only these reasons are known not to be a filter, so only their text is quoted in an error: a filter may have
# stopped a reply for personal data, and OTHER or a reason the SDK does not list yet may be a filter.
_QUOTABLE = ("MAX_TOKENS", "LANGUAGE", "MALFORMED_FUNCTION_CALL", "UNEXPECTED_TOOL_CALL", "TOO_MANY_TOOL_CALLS")


def _reply_text(response: Any, *, wants_json: bool) -> str:
    """The reply's text when it is usable, else E0801 naming why Gemini blocked the prompt or gave no usable reply.

    A reply that has text and, in JSON mode, parses is used whatever the stop reason: a flag alone does not make
    a complete reply wrong. An empty reply that ended normally is returned as it is in plain text mode, as before;
    one that stopped for a reason says why.
    """
    feedback = getattr(response, "prompt_feedback", None)
    blocked = _reason(getattr(feedback, "block_reason", None))
    if blocked not in (None, "BLOCKED_REASON_UNSPECIFIED"):
        raise OpticsError(
            Code.E0801,
            message=f"Gemini blocked the prompt ({blocked}).{_says(getattr(feedback, 'block_reason_message', None))}",
        )
    candidate = (getattr(response, "candidates", None) or [None])[0]
    finished = _reason(getattr(candidate, "finish_reason", None))
    text = response.text or ""
    said = _says(getattr(candidate, "finish_message", None))
    if finished in _NORMAL_ENDS:
        if wants_json and not text:
            raise OpticsError(Code.E0801, message=f"Gemini returned no text{_named(finished)}.{said}")
        return text
    if text and (not wants_json or _parses(text)):
        internal_logger.warning("Gemini ended the reply with %s; its text is used as it is.", finished)
        return text
    why = _unusable(finished, text, getattr(response, "usage_metadata", None))
    raise OpticsError(Code.E0801, message=why + said)


def _named(finished: str | None) -> str:
    return f" ({finished})" if finished not in (None, "FINISH_REASON_UNSPECIFIED") else ""


def _unusable(finished: str | None, text: str, usage: Any) -> str:
    """Why a reply that stopped for ``finished`` cannot be used."""
    if finished == "MAX_TOKENS":
        # On thinking models (Gemini 2.5 and later) thinking tokens count toward the output limit.
        thoughts = getattr(usage, "thoughts_token_count", None)
        thinking = f", {thoughts} tokens of it on thinking" if thoughts else ""
        return f"Gemini hit its output limit before finishing the reply{thinking}{_start(finished, text)}"
    if finished in _FILTERED:
        return f"A Gemini filter stopped the reply ({finished})."
    return f"Gemini ended the reply early ({finished}){_start(finished, text)}"


def _start(finished: str | None, text: str) -> str:
    start = " ".join(text[:200].split()) if finished in _QUOTABLE else ""
    return f"; it starts {start!r}." if start else "."


def _says(explanation: str | None) -> str:
    said = " ".join((explanation or "").split())
    if not said:
        return ""
    return f" Gemini says: {said}" if said.endswith((".", "!", "?")) else f" Gemini says: {said}."


def _parses(text: str) -> bool:
    try:
        json.loads(text)
    except (ValueError, RecursionError):
        return False
    return True


def _reason(value: Any) -> str | None:
    return None if value is None else str(getattr(value, "value", value))
