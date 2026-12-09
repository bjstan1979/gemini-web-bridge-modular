"""Modular local protocol adapters for Gemini Web Bridge."""

from .openai_chat import (
    build_openai_chat_completion,
    build_openai_models_response,
    build_openai_stream_chunk,
    format_openai_sse_done,
    format_openai_sse_frame,
    openai_chat_to_gemini_body,
)

__all__ = [
    "build_openai_chat_completion",
    "build_openai_models_response",
    "build_openai_stream_chunk",
    "format_openai_sse_done",
    "format_openai_sse_frame",
    "openai_chat_to_gemini_body",
]
