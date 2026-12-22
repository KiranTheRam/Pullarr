"""Choose a series folder without borrowing a different volume's files."""

import os
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from ..models import RootFolder, Series, SeriesFolder
from ..util import normalize_title
from .naming import series_folder


async def assigned_folders(session: AsyncSession, exclude_id: int | None = None) -> set[Path]:
    """Include primary and extra folders even before a first file exists.
    Compare configured paths without probing every mounted share."""
    query = (
        select(RootFolder.path, Series.folder_name, Series.title, Series.year, SeriesFolder.path)
        .select_from(Series)
        .join(RootFolder, Series.root_folder_id == RootFolder.id)
        .outerjoin(SeriesFolder, SeriesFolder.series_id == Series.id)
    )
    if exclude_id is not None:
        query = query.where(Series.id != exclude_id)
    paths = set()
    for root, name, title, year, extra in await session.execute(query):
        paths.add(Path(os.path.abspath(Path(root) / (name or series_folder(title, year)))))
        if extra:
            paths.add(Path(os.path.abspath(Path(root) / extra)))
    return paths


def overlaps_folder(path: Path, assigned: set[Path]) -> bool:
    """Scans include descendants, so neither parent nor child can be shared."""
    path = Path(os.path.abspath(path))
    return (path in assigned or any(p in assigned for p in path.parents)
            or any(p.is_relative_to(path) for p in assigned))


def default_folder(root: Path, series: Series, assigned: set[Path]) -> str:
    name = series_folder(series.title, series.year)
    if series.comicvine_id and overlaps_folder(root / name, assigned):
        # Two volumes can have the same title, publisher and start year.
        return f"{name} [cv-{series.comicvine_id}]"
    return name


def _folder_ranks(series: Series) -> dict[str, int]:
    """Rank dated and undated names separately. Include the exact spelling
    Pullarr writes when filesystem punctuation (e.g. a slash) is removed."""
    ranks: dict[str, int] = {}

    def register(title: str, rank: int) -> None:
        if not normalize_title(title):
            return
        for year, priority in ((series.year, rank), (None, rank + 2)):
            name = f"{title} ({year})" if year else title
            for key in (normalize_title(name), normalize_title(series_folder(title, year))):
                ranks[key] = min(ranks.get(key, priority), priority)

    register(series.title, 0)
    for alias in (series.alt_titles or "").splitlines():
        register(alias, 1)
    # Retain short folder names for subtitled books, but only a complete
    # multi-word subtitle can stand alone. Never guess from a prefix.
    subtitle = series.title.partition(":")[2].strip()
    if len(normalize_title(subtitle).split()) >= 2:
        register(subtitle, 4)
    return ranks


def find_existing_folder(root: Path, series: Series, max_depth: int = 3) -> str | None:
    """Return a unique best match anywhere under the root, or leave it alone."""
    root = Path(root)
    ranks = _folder_ranks(series)
    if not ranks or max_depth < 1:
        return None
    best: list[Path] = []
    best_rank = max(ranks.values()) + 1
    stack = [(root, 0)]
    while stack:
        parent, depth = stack.pop()
        try:
            children = [p for p in parent.iterdir()
                        if not p.name.startswith(".") and not p.is_symlink() and p.is_dir()]
        except OSError:
            continue
        for child in children:
            rank = ranks.get(normalize_title(child.name))
            if rank is not None and rank <= best_rank:
                if rank < best_rank:
                    best_rank = rank
                    best.clear()
                best.append(child)
            if depth + 1 < max_depth:
                stack.append((child, depth + 1))
    return str(best[0].relative_to(root)) if len(best) == 1 else None


async def adopt_missing_folder(session: AsyncSession, root: Path, series: Series) -> None:
    """Only discover a folder for a new, uncustomized destination. A missing
    user-selected path or previously populated folder is not permission to move."""
    if series.extra_folders or any(i.downloaded for i in series.issues):
        return
    default = series_folder(series.title, series.year)
    if series.folder_name and series.folder_name != default:
        return
    if await run_in_threadpool((root / default).exists):
        return
    found = await run_in_threadpool(find_existing_folder, root, series)
    if found and not overlaps_folder(root / found, await assigned_folders(session, series.id)):
        series.folder_name = found
