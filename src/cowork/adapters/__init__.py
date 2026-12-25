"""Plugin registry for cowork CLI protocol adapters.

Importing this package intentionally does not import :mod:`cowork.dispatch`.
"""

from __future__ import annotations

from .base import ProviderAdapter
from .codex import CodexAdapter
from .deepseek import DeepSeekAdapter
from .pi import PiAdapter
from .claude import ClaudeAdapter
from .agy import AgyAdapter
from .quick import QuickAdapter
from .grok import GrokAdapter
from .doubao import DoubaoAdapter
from .codebuddy import CodeBuddyAdapter

_SUPPORTED_PROTOCOLS = (
    "codex", "deepseek", "pi", "claude", "agy", "quick", "grok",
    "doubao", "codebuddy",
)

ADAPTERS: dict[str, ProviderAdapter] = {
    "codex": CodexAdapter(),
    "deepseek": DeepSeekAdapter(),
    "pi": PiAdapter(),
    "claude": ClaudeAdapter(),
    "agy": AgyAdapter(),
    "quick": QuickAdapter(),
    "grok": GrokAdapter(),
    "doubao": DoubaoAdapter(),
    "codebuddy": CodeBuddyAdapter(),
}


_PROTOCOL_ALIASES: dict[str, str] = {
    "ds": "deepseek", "deepseek_ro": "deepseek", "deepseek_rw": "deepseek",
    "gemini_pi": "pi", "antigravity": "agy",
    "agy_worker": "agy", "agy_ro": "agy", "agy_rw": "agy",
    "aws_quick": "quick",
    "grok_ro": "grok", "grok_rw": "grok",
    "doubao_ro": "doubao", "doubao_rw": "doubao",
    "codebuddy_ro": "codebuddy", "codebuddy_rw": "codebuddy",
    "codex_ro": "codex", "codex_rw": "codex",
    "claude_adb": "claude",
}


def resolve_protocol(protocol: str) -> str:
    proto = protocol.strip().lower()
    return _PROTOCOL_ALIASES.get(proto, proto)


def get_adapter(protocol: str) -> ProviderAdapter:
    if not isinstance(protocol, str) or protocol not in ADAPTERS:
        raise ValueError(f"不支持的 CLI 协议: {protocol!r}")
    return ADAPTERS[protocol]


def list_adapters() -> list[str]:
    return list(_SUPPORTED_PROTOCOLS)


def supported_protocols() -> tuple[str, ...]:
    return _SUPPORTED_PROTOCOLS


__all__ = [
    "ProviderAdapter",
    "CodexAdapter",
    "DeepSeekAdapter",
    "PiAdapter",
    "ClaudeAdapter",
    "AgyAdapter",
    "QuickAdapter",
    "GrokAdapter",
    "DoubaoAdapter",
    "CodeBuddyAdapter",
    "ADAPTERS",
    "get_adapter",
    "resolve_protocol",
    "list_adapters",
    "supported_protocols",
]
