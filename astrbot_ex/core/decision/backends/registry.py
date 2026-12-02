"""Static trusted backend constructors; no plugin paths or dynamic imports."""
from __future__ import annotations

from types import MappingProxyType

from .jev import JevBackend
from .structured import StructuredBackend
from .openai_json import OpenAIJsonBackend
from .mock import MockBackend
from .laya import LayaBackend
from .openai_json import OpenAIJsonBackend
from .structured import StructuredBackend


BACKEND_FACTORIES = MappingProxyType({"mock": MockBackend, "jev": JevBackend, "laya": LayaBackend,
                                      "structured": StructuredBackend, "openai_json": OpenAIJsonBackend})


def backend_names() -> tuple[str, ...]:
    return tuple(BACKEND_FACTORIES)


def create_backend(name: str, **kwargs):
    if not isinstance(name, str) or name not in BACKEND_FACTORIES:
        raise ValueError("unknown trusted decision backend")
    return BACKEND_FACTORIES[name](**kwargs)
