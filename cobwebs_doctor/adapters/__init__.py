"""Agent adapters. Importing this package registers all of them."""

from .base import REGISTRY, Adapter
from . import claude_code, opencode, antigravity, codex, gemini_cli  # noqa: F401  (they register themselves)

__all__ = ["REGISTRY", "Adapter"]
