"""Fixtures shared by the background-work tests."""

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from pullarr import settings_service
from pullarr.jobs import scheduler, tasks
from pullarr.models import Base


@pytest.fixture
async def sessions(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(tasks, "session_scope", factory)
    monkeypatch.setattr(scheduler, "session_scope", factory)
    monkeypatch.setattr(tasks.registry, "apply_settings", settings_service.get_all)
    monkeypatch.setattr(tasks.registry, "enabled_ddl_sources", lambda _: [])
    monkeypatch.setattr(tasks, "_source_cooldown_until", {})
    monkeypatch.setattr(tasks, "_link_retry_at", {})
    try:
        yield factory
    finally:
        await engine.dispose()
