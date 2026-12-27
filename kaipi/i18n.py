"""UI-only translations. Never translate prompts, stored messages or tool output."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from typing import cast

from kaipi import settings

LANGUAGES = {"zh": "简体中文", "en": "English"}
_render_language: ContextVar[str | None] = ContextVar("render_language", default=None)


@lru_cache(maxsize=1)
def messages() -> dict[str, dict[str, str]]:
    return cast(
        dict[str, dict[str, str]],
        json.loads(
            Path(__file__)
            .with_name("locales")
            .joinpath("messages.json")
            .read_text(encoding="utf-8")
        ),
    )


@lru_cache(maxsize=1)
def _language(path: Path, modified: int, inode: int) -> str:
    value = settings.read().get("language")
    return value if isinstance(value, str) and value in LANGUAGES else "zh"


def language() -> str:
    path = settings.path()
    try:
        stat = path.stat()
    except OSError:
        return "zh"
    return _language(path, stat.st_mtime_ns, stat.st_ino)


@contextmanager
def render_batch() -> Iterator[None]:
    """Read the language once per transcript or menu, without affecting other threads."""
    token = _render_language.set(language())
    try:
        yield
    finally:
        _render_language.reset(token)


def tr(message: str, **values: object) -> str:
    """Source strings are message IDs (gettext style); substitutions stay untouched."""
    translated = messages().get(message, {}).get(_render_language.get() or language(), message)
    return translated.format(**values) if values else translated


def attachment_summary(text: str) -> str:
    """Localize generated draft metadata, leaving the original parser payload intact."""
    text = tr(text)
    text = re.sub(r" · (\d+) 帧全部保留", lambda m: tr(" · {count} 帧全部保留", count=m[1]), text)
    text = text.replace(" · 帧时长(ms): ", tr(" · 帧时长(ms): "))
    return re.sub(
        r" · 已缩放，长边 (\d+)px 以内",
        lambda m: tr(" · 已缩放，长边 {edge}px 以内", edge=m[1]),
        text,
    )
