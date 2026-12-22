"""Shared test doubles."""

from pullarr.sources.base import DDLSource


class StubSource(DDLSource):
    """A DDL source with the real defaults; tests set only what they use."""

    def __init__(self, **attributes) -> None:
        for name, value in attributes.items():
            setattr(self, name, value)

    async def search_series(self, query):
        return []

    async def list_releases(self, external_id):
        return []

    async def search_releases(self, query):
        return []

    async def resolve_downloads(self, release_external_id):
        raise NotImplementedError
