"""Canonical texts facade for backend services, notifications, and HTTP endpoints."""
from __future__ import annotations

from bot.texts import backend as _backend
from bot.texts import runtime as _runtime
from bot.texts.backend import *  # noqa: F403
from bot.texts.runtime import *  # noqa: F403


def _collect_public_names(module) -> tuple[str, ...]:
    explicit = getattr(module, "__all__", None)
    if explicit is not None:
        return tuple(explicit)
    return tuple(name for name in vars(module) if name.isupper() and not name.startswith("_"))


def _assert_no_key_collisions() -> None:
    """Fail fast if any text key is defined in two domain modules."""
    seen: dict[str, str] = {}
    for _mod, _dom in (
        (_backend, "backend"),
        (_runtime, "runtime"),
    ):
        for _name in _collect_public_names(_mod):
            if _name in seen:
                raise ImportError(
                    f"texts key collision: {_name!r} defined in both "
                    f"{seen[_name]} and {_dom}"
                )
            seen[_name] = _dom


_assert_no_key_collisions()
