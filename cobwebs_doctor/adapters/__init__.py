"""Agent adapters. Importing this package registers all of them."""

from .base import REGISTRY, Adapter
from . import claude_code  # noqa: F401  (registers itself)

__all__ = ["REGISTRY", "Adapter"]
