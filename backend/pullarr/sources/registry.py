"""Central access to configured sources and the metadata provider, honoring
settings (enabled flags, credentials, priority order)."""

from sqlalchemy.ext.asyncio import AsyncSession

from .. import settings_service
from ..metadata.comicvine import provider as comicvine_provider
from ..metadata.metron import provider as metron_provider
from . import suwayomi
from .base import DDLSource, TorrentIndexer
from .getcomics import source as getcomics_source

DDL_SOURCES: dict[str, DDLSource] = {
    getcomics_source.name: getcomics_source,
}
TORRENT_INDEXERS: dict[str, TorrentIndexer] = {}
ALL_SOURCE_NAMES = [*DDL_SOURCES, *TORRENT_INDEXERS]


async def apply_settings(session: AsyncSession) -> dict[str, str]:
    """Push runtime settings into source/provider instances; returns the
    settings dict."""
    values = await settings_service.get_all(session)
    comicvine_provider.configure(values["comicvine_api_key"])
    metron_provider.configure(values["metron_username"], values["metron_password"])
    await getcomics_source.configure(
        base_url=values["getcomics_base_url"],
        proxy=values["getcomics_proxy"],
        service_preference=values["getcomics_service_preference"],
    )
    return values


def configured_ddl_sources(values: dict[str, str]) -> dict[str, DDLSource]:
    """Every DDL source that exists under these settings, enabled or not: the
    built-in ones, then the user's Suwayomi sources."""
    return {
        **DDL_SOURCES,
        **{src.name: src for src in suwayomi.configured_sources(values, enabled_only=False)},
    }


def _enabled(values: dict[str, str]) -> dict[str, DDLSource]:
    return {
        **{name: src for name, src in DDL_SOURCES.items()
           if values.get(f"source_{name}_enabled") == "true"},
        **{src.name: src for src in suwayomi.configured_sources(values)},
    }


def is_source_enabled(values: dict[str, str], name: str) -> bool:
    return name in _enabled(values)


def enabled_ddl_sources(values: dict[str, str]) -> list[DDLSource]:
    enabled = _enabled(values)
    order = dict.fromkeys(s.strip() for s in values["source_priority"].split(",") if s.strip())
    # then any enabled source missing from the priority string
    return [enabled[name] for name in [*order, *(n for n in enabled if n not in order)] if name in enabled]


def enabled_torrent_indexers(values: dict[str, str]) -> list[TorrentIndexer]:
    from . import prowlarr
    from .torznab import configured_indexers
    return configured_indexers(values.get("torznab_indexers", "[]")) + prowlarr.configured_indexers(values) + [
        idx
        for name, idx in TORRENT_INDEXERS.items()
        if values.get(f"source_{name}_enabled") == "true"
    ]
