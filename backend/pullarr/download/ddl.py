"""Direct-download worker: stream release files (CBR/CBZ/ZIP packs) from a
DDL source into a staging directory, ready for the shared archive importer."""

import logging
import re
import shutil
from collections.abc import Awaitable, Callable
from inspect import isawaitable
from pathlib import Path
from urllib.parse import unquote, urlparse
from xml.etree.ElementTree import Element, SubElement, tostring

import httpx
from starlette.concurrency import run_in_threadpool

from .archive import ImportValidationError, validate_archive
from .cbz import guess_extension, write_cbz
from ..sources.base import DDLSource, IssuePages
from ..util import sanitize_filename

log = logging.getLogger(__name__)

FILENAME_RE = re.compile(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', re.I)

ProgressCallback = Callable[[int, int], Awaitable[None] | None]
CancelCallback = Callable[[], Awaitable[bool] | bool]


class DownloadCancelled(RuntimeError):
    pass


def filename_from_response(resp: httpx.Response, fallback: str) -> str:
    """File name from Content-Disposition, else the final URL path."""
    cd = resp.headers.get("Content-Disposition", "")
    m = FILENAME_RE.search(cd)
    if m:
        name = unquote(m.group(1)).strip()
        if name:
            return _safe_download_filename(name)
    path_name = unquote(Path(urlparse(str(resp.url)).path).name)
    return _safe_download_filename(path_name or fallback)


def _safe_download_filename(name: str) -> str:
    # The importer identifies containers by suffix; shortening a server's long
    # filename must not discard its archive extension.
    suffix = Path(name).suffix
    if suffix.lower() in {".cbz", ".cbr", ".cb7", ".zip", ".rar", ".7z"}:
        return sanitize_filename(name[:-len(suffix)]) + suffix
    return sanitize_filename(name)


async def download_release(
    source: DDLSource,
    release_external_id: str,
    staging_dir: Path,
    progress_cb: ProgressCallback | None = None,
    cancel_cb: CancelCallback | None = None,
) -> Path:
    """Resolve a release's download options and stream one into a fresh
    subdirectory of staging_dir. Options (mirrors) are tried in order until one
    fully downloads, so a blocked primary (e.g. a 403ing comicfiles mirror)
    falls back to the next (e.g. Pixeldrain). Returns the import payload dir.
    progress_cb(done_bytes, total_bytes) is called as data arrives; total is
    0 when the server sends no Content-Length."""
    pages = await source.open_pages(release_external_id)
    if pages is not None:
        return await _pack_pages(pages, staging_dir, progress_cb, cancel_cb)
    options = await source.resolve_downloads(release_external_id)
    payload_dir = _unique_dir(staging_dir, release_external_id)
    payload_dir.mkdir(parents=True, exist_ok=True)

    last_error: Exception | None = None
    for opt_index, parts in enumerate(options):
        _clear_dir(payload_dir)
        done_total = 0
        try:
            for i, url in enumerate(parts, start=1):
                done_total = await _fetch_file(
                    source.client, url, payload_dir, f"part{i}",
                    progress_cb, cancel_cb, done_total,
                )
            files = list(payload_dir.iterdir())
            if not files:
                raise ImportValidationError("invalid archive: mirror returned no files")
            for path in files:
                await run_in_threadpool(validate_archive, path, allow_pack=True)
            await _raise_if_cancelled(cancel_cb)
        except (httpx.HTTPError, OSError, ImportValidationError) as exc:
            last_error = exc
            log.warning("download option %d/%d failed (%s); trying next mirror",
                        opt_index + 1, len(options), exc)
            continue
        except BaseException:
            shutil.rmtree(payload_dir, ignore_errors=True)  # cancellation etc. — leave nothing partial
            raise
        if any(payload_dir.iterdir()):
            return payload_dir

    shutil.rmtree(payload_dir, ignore_errors=True)
    raise last_error or RuntimeError("no files downloaded")


async def _pack_pages(
    pages: IssuePages, staging_dir: Path,
    progress_cb: ProgressCallback | None, cancel_cb: CancelCallback | None,
) -> Path:
    images: list[bytes] = []
    for url in pages.urls:
        await _raise_if_cancelled(cancel_cb)
        image = await pages.fetch(url)
        if not guess_extension(image, ""):
            raise RuntimeError(f"page {len(images) + 1} of {len(pages.urls)} is not an image")
        images.append(image)
        if progress_cb:
            await _maybe_await(progress_cb(len(images), len(pages.urls)))
    await pages.verify()
    await _raise_if_cancelled(cancel_cb)
    info = Element("ComicInfo")
    SubElement(info, "Series").text = pages.series
    if pages.web_url:
        SubElement(info, "Web").text = pages.web_url
    payload_dir = _unique_dir(staging_dir, pages.title)
    payload_dir.mkdir(parents=True, exist_ok=True)
    try:
        path = payload_dir / f"{sanitize_filename(pages.title)}.cbz"
        await run_in_threadpool(write_cbz, path, images, tostring(info, encoding="unicode"))
        await run_in_threadpool(validate_archive, path)
    except BaseException:
        shutil.rmtree(payload_dir, ignore_errors=True)
        raise
    return payload_dir


def _clear_dir(d: Path) -> None:
    for p in d.iterdir():
        p.unlink(missing_ok=True)


async def _fetch_file(
    client: httpx.AsyncClient,
    url: str,
    dest_dir: Path,
    fallback_name: str,
    progress_cb: ProgressCallback | None,
    cancel_cb: CancelCallback | None,
    done_before: int,
) -> int:
    await _raise_if_cancelled(cancel_cb)
    async with client.stream("GET", url) as resp:
        resp.raise_for_status()
        name = filename_from_response(resp, fallback_name)
        total = int(resp.headers.get("Content-Length") or 0)
        dest = dest_dir / name
        tmp = dest.with_name(dest.name + ".partial")
        done = done_before
        with open(tmp, "wb") as fh:
            async for chunk in resp.aiter_bytes(chunk_size=1024 * 256):
                await _raise_if_cancelled(cancel_cb)
                fh.write(chunk)
                done += len(chunk)
                if progress_cb:
                    await _maybe_await(progress_cb(done, done_before + total))
        tmp.replace(dest)
        log.info("Downloaded %s (%d bytes)", dest.name, dest.stat().st_size)
        return done


def _unique_dir(staging_dir: Path, seed: str) -> Path:
    name = Path(urlparse(seed).path).name or "release"
    candidate = staging_dir / sanitize_filename(name, 80)
    n = 1
    while candidate.exists() and any(candidate.iterdir()):
        n += 1
        suffix = f"-{n}"
        candidate = staging_dir / (sanitize_filename(name, 80 - len(suffix)) + suffix)
    return candidate


async def _maybe_await(result) -> None:
    if isawaitable(result):
        await result


async def _raise_if_cancelled(cancel_cb: CancelCallback | None) -> None:
    if cancel_cb is None:
        return
    cancelled = cancel_cb()
    if isawaitable(cancelled):
        cancelled = await cancelled
    if cancelled:
        raise DownloadCancelled("removed by user")
