from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from toop.config import settings
from toop.db import get_connection, init_db


@pytest.fixture(autouse=True)
def _default_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test from the code's defaults, in English.

    `settings` loads the developer's .env, which holds the production values
    (GROUP_CHAT_ID, VOTE_WIDGET=true, ...). CI has no .env, so without this
    reset a test could pass on CI and fail on a laptop, or the other way round.
    Tests that need a value set it themselves.

    Production defaults to Persian (config.BOT_LANG="fa"); tests that exercise
    the Persian catalog set settings.BOT_LANG="fa" explicitly. t() reads
    settings.BOT_LANG from its own module, so this one override governs every
    call site.
    """
    for name, field in type(settings).model_fields.items():
        monkeypatch.setattr(settings, name, field.get_default(call_default_factory=True))
    monkeypatch.setattr(settings, "BOT_LANG", "en")


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "toop.db"


@pytest.fixture
def conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    c = get_connection(db_path)
    init_db(c)
    try:
        yield c
    finally:
        c.close()
