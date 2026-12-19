"""Model backends: any OpenAI-compatible endpoint, plus a llama-swap lifecycle adapter."""

from __future__ import annotations

from kamu.backends.base import ModelBackend, ModelError, Unsupported
from kamu.backends.openai_compat import LlamaSwapBackend, OpenAIBackend
from kamu.config.schema import KamuConfig
from kamu.config.secrets import read_secret


def make_backend(cfg: KamuConfig, credentials_dir: str | None = None) -> ModelBackend:
    m = cfg.model
    key = read_secret(m.api_key_credential, credentials_dir) if m.api_key_credential else None
    cls = LlamaSwapBackend if m.backend == "llama-swap" else OpenAIBackend
    return cls(
        cfg.model_base_url, m.id, api_key=key, connect_timeout=m.connect_timeout, request_params=m.request_params
    )


__all__ = ["LlamaSwapBackend", "ModelBackend", "ModelError", "OpenAIBackend", "Unsupported", "make_backend"]
