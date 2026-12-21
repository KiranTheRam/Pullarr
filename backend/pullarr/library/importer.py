"""Import completed download payloads (DDL staging dirs or torrent data)
into the library.

Handles: single .cbz/.zip/.cbr files, directories of archives, and
directories of loose images (zipped into one CBZ). File→issue matching is
shared with the library scanner via library.matcher. Imported CBZ files get
a ComicInfo.xml injected when they lack one (CBR is left untouched)."""

import logging
import hashlib
import shutil
import tempfile
import zipfile
from contextlib import ExitStack
from dataclasses import dataclass, field
from collections.abc import Callable
from pathlib import Path

from ..download.archive import (ARCHIVE_EXTS, IMAGE_EXTS, ArchiveBudget, ImportValidationError,
                                MAX_ARCHIVE_ENTRIES, MAX_CONTAINER_BYTES, MAX_EXPANDED_BYTES,
                                MAX_MEMBER_BYTES, MAX_PACK_ARCHIVES, MAX_PACK_DEPTH,
                                check_container_size, checked_zip_infos, copy_zip_member, expand_rar_pack,
                                expansion_limit, is_rar, open_zip, validate_archive, zip_member_blocks)
from ..download.cbz import build_comicinfo, upsert_comicinfo
from ..filename import normalize_issue_label
from ..models import Issue, Series
from ..util import additional_editions, issue_has_editions, natural_key, normalize_title, strip_issue_suffix
from .matcher import MediaFile, find_media_files, match_files
from .naming import (filename_for_issue, range_filename, series_folder, unmatched_filename,
                     volume_filename, volume_range_filename)
from .scanner import recorded_files_expect_content, require_root_available

log = logging.getLogger(__name__)


@dataclass
class ImportedFile:
    dest: Path
    issue: Issue | None  # a single-issue file
    volume: int | None  # a whole-volume (TPB) archive
    covered: list[Issue] = field(default_factory=list)  # every issue this file backs
    # imported | duplicate | unmatched | kept_existing (a pack member whose
    # issue already has a library file; the existing file was left alone)
    status: str = "imported"


MAX_PACK_EXPANDED_BYTES = MAX_EXPANDED_BYTES


def _sha256(path: Path) -> str:
    check_container_size(path)
    budget = ArchiveBudget(limit=MAX_CONTAINER_BYTES)
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            budget.check(len(block))
            digest.update(block)
    return digest.hexdigest()


def _content_hash(path: Path) -> str:
    """Compare archive payloads while ignoring generated ComicInfo metadata."""
    if not zipfile.is_zipfile(path):
        return _sha256(path)
    digest = hashlib.sha256()
    with open_zip(path) as zf:
        entries = checked_zip_infos(zf, path, skip_metadata=True)
        budget = ArchiveBudget(limit=expansion_limit(path))
        for info in sorted(entries, key=lambda entry: entry.filename):
            if info.filename.lower() == "comicinfo.xml":
                continue
            digest.update(info.filename.encode("utf-8", errors="surrogateescape"))
            for block in zip_member_blocks(zf, info, path, budget):
                digest.update(block)
    return digest.hexdigest()


def _nested_archive_members(path: Path) -> list[zipfile.ZipInfo]:
    """Return comic archives inside an outer ZIP pack with no page images."""
    if not zipfile.is_zipfile(path):
        return []
    with open_zip(path) as zf:
        infos = [info for info in checked_zip_infos(zf, path) if not info.is_dir()]
        if any(Path(info.filename).suffix.lower() in IMAGE_EXTS for info in infos):
            return []
        nested = [
            info for info in infos
            if Path(info.filename).suffix.lower() in ARCHIVE_EXTS
        ]
    if not nested:
        return []
    if len(nested) > MAX_PACK_ARCHIVES:
        raise ImportValidationError(
            f"invalid archive pack: {path.name} contains too many nested archives"
        )
    expanded = sum(info.file_size for info in nested)
    proportional_limit = expansion_limit(path)
    if expanded > min(proportional_limit, MAX_PACK_EXPANDED_BYTES):
        raise ImportValidationError(
            f"invalid archive pack: {path.name} expands beyond the safety limit"
        )
    return nested


def _extract_nested_archives(
    pack: Path, members: list[zipfile.ZipInfo], destination: Path, budget: ArchiveBudget | None = None
) -> None:
    """Safely flatten nested comic archives without trusting ZIP paths."""
    destination.mkdir(parents=True, exist_ok=True)
    used: set[str] = set()
    budget = budget or ArchiveBudget(limit=expansion_limit(pack))
    with open_zip(pack) as zf:
        infos = checked_zip_infos(zf, pack)
        budget.check(entries=len(infos))
        # Check ignored sidecars too; a corrupt pack must fail before placing files.
        offsets = {info.header_offset for info in members}
        for info in infos:
            if info.header_offset not in offsets and not info.is_dir():
                for _ in zip_member_blocks(zf, info, pack, budget):
                    pass
        for index, original in enumerate(members, start=1):
            info = next(info for info in infos if info.header_offset == original.header_offset)
            name = Path(info.filename).name
            if not name:
                continue
            candidate = name
            if candidate.casefold() in used:
                candidate = f"{Path(name).stem}-{index}{Path(name).suffix}"
            used.add(candidate.casefold())
            target = destination / candidate
            with open(target, "xb") as output:
                copy_zip_member(zf, info, pack, output, budget)
    log.info("Expanded %d nested comic archives from %s", len(members), pack.name)


def _expand_media_files(
    media_files: list[MediaFile], staging: ExitStack, budget: ArchiveBudget, depth: int = 0,
) -> list[MediaFile]:
    expanded = []
    for media in media_files:
        if media.is_dir:
            expanded.append(media)
            continue
        children = []
        if is_rar(media.path):
            with ExitStack() as candidate:
                directory = Path(candidate.enter_context(tempfile.TemporaryDirectory(prefix="pullarr-pack-")))
                children = expand_rar_pack(media.path, directory, budget)
                if children:
                    staging.enter_context(candidate.pop_all())
        elif members := _nested_archive_members(media.path):
            directory = Path(staging.enter_context(tempfile.TemporaryDirectory(prefix="pullarr-pack-")))
            _extract_nested_archives(media.path, members, directory, budget)
            children = sorted(directory.iterdir())
        if children:
            if depth >= MAX_PACK_DEPTH:
                raise ImportValidationError("invalid archive pack: nesting is too deep")
            nested = find_media_files(directory, files=children, file_extensions=ARCHIVE_EXTS)
            expanded.extend(_expand_media_files(nested, staging, budget, depth + 1))
        else:
            if depth:
                validate_archive(media.path, _budget=budget)
            expanded.append(media)
    return expanded


def _media_matches_series(media: MediaFile, series: Series) -> bool:
    titles = {
        normalize_title(title)
        for title in [series.title, *(series.alt_titles or "").split("\n")]
        if normalize_title(title)
    }
    embedded = normalize_title(media.metadata_series) if media.metadata_series else ""
    parsed = normalize_title(strip_issue_suffix(media.path.stem))
    return embedded in titles if embedded else parsed in titles


def _already_in_library(issue: Issue, payload_paths: set[Path]) -> bool:
    if not issue.downloaded or not issue.file_path:
        return False
    # A scan can have matched the incoming file itself. It still needs placing.
    path = Path(issue.file_path)
    return path.is_file() and path.resolve() not in payload_paths


def _dest_ext(media: MediaFile) -> str:
    """Target extension: pack loose images to .cbz, else preserve the archive
    format (normalizing container synonyms)."""
    if media.is_dir:
        return ".cbz"
    return {".zip": ".cbz", ".rar": ".cbr", ".7z": ".cb7"}.get(
        media.path.suffix.lower(), media.path.suffix.lower()
    )


def _preflight_destinations(
    planned: list[tuple[MediaFile, Issue | None, int | None, list[Issue], Path]],
    issues: list[Issue],
    files: list[Path] | None,
) -> None:
    """Refuse an ambiguous destination before placing any part of the payload."""
    holders: dict[Path, list[Issue]] = {}
    for issue in issues:
        if issue.file_path:
            holders.setdefault(Path(issue.file_path).resolve(), []).append(issue)
    claimed: set[Path] = set()
    for media, issue, volume, covered, dest in planned:
        key = dest.resolve()
        if key in claimed:
            raise ImportValidationError(
                f"import collision: multiple payload files would both be saved as {dest.name}; "
                "use a naming template that keeps issue numbers distinct"
            )
        claimed.add(key)
        owners = covered or ([issue] if issue is not None else [])
        for holder in holders.get(key, []):
            if holder not in owners:
                number = holder.display_number or f"{holder.number:g}"
                raise ImportValidationError(
                    f"import collision: {dest.name} already holds issue {number}; "
                    "use a naming template that keeps issue numbers distinct"
                )
        if not dest.exists():
            continue
        if not dest.is_file():
            raise ImportValidationError(f"import collision: {dest.name} is not a file")
        if media.is_dir:
            # Compare only the selected torrent pages, including when another
            # torrent has pages in the same directory.
            with tempfile.TemporaryDirectory(prefix="pullarr-preflight-") as tmp:
                packed = Path(tmp) / "pages.cbz"
                _pack_images(media.path, packed, files)
                same = _content_hash(packed) == _content_hash(dest)
        else:
            same = _content_hash(media.path) == _content_hash(dest)
        if not same:
            raise ImportValidationError(
                f"import collision: {dest.name} already exists with different content"
            )


def import_payload(
    content_path: Path,
    series: Series,
    issues: list[Issue],
    library_root: Path,
    template: str,
    force_issue: Issue | None = None,
    move: bool = False,
    check_library: Callable[[], None] | None = None,
    files: list[Path] | None = None,
) -> list[ImportedFile]:
    """Copies (or, with move=True, moves) payload files into the library,
    named by convention. Returns an ImportedFile per placed or skipped file, each with the
    issue(s) it backs — one for a single issue, several for a multi-issue
    bundle ("#1-3") or a whole-volume (TPB) archive.

    force_issue: when the payload is a single file that matches nothing by
    name (the release was grabbed for a specific issue), import it as that
    issue anyway. files restricts a torrent import to its explicitly listed
    payload; loose-image directories are packed from those files only."""
    with ExitStack() as staging:
        return _import_payload(content_path, series, issues, library_root, template, force_issue,
                               move, check_library, files, staging)


def _can_be_requested_issue(media: MediaFile, requested: Issue, issues: list[Issue]) -> bool:
    """Whether an unmatched file's own numbering allows the requested issue.

    Unknown names can use it. A conflicting number or untracked variant is
    evidence against it. A number that agrees only fails to match when several
    tracked issues share it, and then the request says which one was meant.
    """
    labels = set()
    if media.metadata_number:
        labels.add(normalize_issue_label(media.metadata_number))
    if media.issue_number is not None:
        name_label = media.coverage.issue_label if media.coverage else ""
        labels.add(normalize_issue_label(name_label or f"{media.issue_number:g}"))
    if not labels:
        return True
    wanted = normalize_issue_label(requested.display_number or f"{requested.number:g}")
    shared = sum(normalize_issue_label(i.display_number or f"{i.number:g}") == wanted for i in issues)
    return labels == {wanted} and shared > 1


def _import_payload(
    content_path: Path, series: Series, issues: list[Issue], library_root: Path, template: str,
    force_issue: Issue | None, move: bool, check_library: Callable[[], None] | None,
    files: list[Path] | None, staging: ExitStack,
) -> list[ImportedFile]:
    archive_budget = ArchiveBudget()
    library_root = Path(library_root)
    if check_library is None:
        expect_content = recorded_files_expect_content(library_root, (issue.file_path for issue in issues if issue.downloaded))
        check_library = lambda: require_root_available(library_root, expect_content)
    folder_name = series.folder_name or series_folder(series.title, series.year)
    folder = library_root / folder_name
    if Path(folder_name).is_absolute():
        # Explicit external primary folders are supported, but are themselves
        # availability boundaries: never recreate a missing external mount.
        root_check = check_library
        expect_destination = recorded_files_expect_content(
            folder, (issue.file_path for issue in issues if issue.downloaded),
        )

        def check_library():
            root_check()
            require_root_available(folder, expect_destination)

        check_library()
    else:
        # Relative folders may equal the root ("."), but must stay within it.
        if not folder.resolve().is_relative_to(library_root.resolve()):
            raise ImportValidationError("invalid series folder outside library root")
        check_library()
        missing = []
        current = folder
        while current != library_root and not current.exists():
            missing.append(current)
            current = current.parent
        for child in reversed(missing):
            check_library()
            child.mkdir(exist_ok=True)
    imported: list[ImportedFile] = []
    originals = find_media_files(content_path, files=files, file_extensions=ARCHIVE_EXTS)
    original_paths = {media.path for media in originals}
    media_files = _expand_media_files(originals, staging, archive_budget)

    result = match_files(media_files, issues, series)

    def destination(media: MediaFile, issue: Issue | None, volume: int | None) -> Path:
        ext = _dest_ext(media)
        if issue is not None:
            dest_name = filename_for_issue(template, series, issue, ext=ext)
        elif media.issue_range is not None:
            lo, hi = media.issue_range
            dest_name = range_filename(series.title, lo, hi, series.year, ext=ext)
        elif media.volume_range is not None:
            lo, hi = media.volume_range
            dest_name = volume_range_filename(series.title, lo, hi, ext)
        elif volume is not None:
            dest_name = volume_filename(series.title, volume, ext)
        else:
            dest_name = unmatched_filename(series.title, media.path.stem, series.year, ext)
        return folder / dest_name

    def place(media: MediaFile, issue: Issue | None, volume: int | None,
              covered: list[Issue], dest: Path) -> None:
        check_library()
        tmp = dest.with_suffix(dest.suffix + ".importing")
        tmp.unlink(missing_ok=True)
        moved = False
        if not media.is_dir:
            check_container_size(media.path)
        try:
            if media.is_dir:
                _pack_images(media.path, tmp, files)
            elif move:
                shutil.move(str(media.path), tmp)
                moved = True
            else:
                shutil.copy2(media.path, tmp)
            check_library()
            # Private pack members were all validated before planning any writes.
            if media.path in original_paths:
                validate_archive(tmp, _budget=archive_budget)
            status = "imported"
            if dest.exists():
                if _content_hash(tmp) == _content_hash(dest):
                    status = "duplicate"
                    tmp.unlink(missing_ok=True)
                else:
                    raise ImportValidationError(
                        f"import collision: {dest.name} already exists with different content"
                    )
            else:
                check_library()
                tmp.replace(dest)
                log.info("Imported %s -> %s", media.path.name, dest)
        except Exception:
            if moved and tmp.exists() and not media.path.exists():
                shutil.move(str(tmp), media.path)
            else:
                tmp.unlink(missing_ok=True)
            raise
        check_library()
        # Unmatched editions can be identified by their original ComicInfo
        # alone. Keep it available for the next scan.
        if covered or issue is not None or volume is not None or not media.editions:
            _stamp_comicinfo(dest, series, issue, volume)
        imported.append(ImportedFile(dest=dest, issue=issue,
                                     volume=volume if issue is None else None,
                                     covered=covered or ([issue] if issue else []),
                                     status=status if (covered or issue or volume is not None)
                                     else "unmatched"))

    unmatched = list(result.unmatched)
    matched = list(result.matched)

    # Packs sometimes include previews or extras whose trailing number is the
    # same as a real issue. Prefer the archive whose parsed series title
    # matches, and retain the other file as an unmatched extra rather than
    # failing the entire pack with a destination collision.
    claimed_issues: set[int] = set()
    unique_matched = []
    for mf in sorted(matched, key=lambda item: not _media_matches_series(item.media, series)):
        if mf.issue is not None and mf.issue.id in claimed_issues:
            unmatched.append(mf.media)
            continue
        if mf.issue is not None:
            claimed_issues.add(mf.issue.id)
        unique_matched.append(mf)
    matched = unique_matched
    planned = []
    if (
        force_issue is not None
        and len(media_files) == 1
        and issue_has_editions(force_issue, additional_editions(media_files[0].editions, series, len(issues)))
        and _can_be_requested_issue(media_files[0], force_issue, issues)
        and not (media_files[0].coverage and (
            media_files[0].coverage.ambiguous or media_files[0].coverage.is_range
            or media_files[0].coverage.volume
        ))
        # only when the single file matched nothing at all (no issue, no bundle
        # coverage) — a "#1-3" file that covers issues must NOT be forced to one
        and not any(mf.issue is not None or mf.covered_issues for mf in matched)
    ):
        only = media_files[0]
        matched = [m for m in matched if m.media is not only]
        unmatched = [m for m in unmatched if m is not only]
        planned.append((only, force_issue, None, [force_issue], destination(only, force_issue, None)))

    payload_paths = {path.resolve() for path in original_paths} if len(matched) > 1 else set()
    for mf in matched:
        owners = mf.covered_issues
        if payload_paths and owners and all(_already_in_library(owner, payload_paths) for owner in owners):
            # A pack overlapping issues the library already has (e.g. singles
            # grabbed earlier): keep those files and import the rest, instead
            # of failing every other issue in the pack on one collision.
            log.info("Skipping %s from pack: issue already in library", mf.media.path.name)
            imported.append(ImportedFile(
                dest=Path(owners[0].file_path), issue=mf.issue, volume=mf.volume,
                covered=owners, status="kept_existing",
            ))
            continue
        planned.append((mf.media, mf.issue, mf.volume, mf.covered_issues,
                        destination(mf.media, mf.issue, mf.volume)))
    for media in unmatched:
        # A rejected archive can carry edition or conflicting coverage labels
        # that the next library scan needs to see.
        stem = media.path.name if media.is_dir else media.path.stem
        coverage = media.coverage
        name = unmatched_filename(
            series.title, stem, series.year, _dest_ext(media),
            preserve_identity=bool(media.editions or (coverage and (coverage.is_range or coverage.ambiguous))),
        )
        planned.append((media, None, None, [], folder / name))
    _preflight_destinations(planned, issues, files)
    for plan in planned:
        place(*plan)
    return imported


def _stamp_comicinfo(dest: Path, series: Series, issue: Issue | None, volume: int | None) -> None:
    try:
        released = issue.released_at if issue else None
        web = issue.web_url if issue else ""
        if issue and not web and issue.comicvine_id:
            web = f"https://comicvine.gamespot.com/issue/4000-{issue.comicvine_id}/"
        xml = build_comicinfo(
            series=series.title,
            number=(issue.display_number or issue.number) if issue else None,
            volume=volume,
            title=issue.title if issue else "",
            summary=issue.summary if issue else series.description,
            publisher=series.publisher,
            imprint=issue.imprint if issue else "",
            year=released.year if released else series.year,
            month=released.month if released else None,
            day=released.day if released else None,
            count=series.total_issues,
            web=web,
            page_count=issue.page_count if issue else None,
            writer=issue.writers if issue else "",
            penciller=issue.pencillers if issue else "",
            inker=issue.inkers if issue else "",
            colorist=issue.colorists if issue else "",
            letterer=issue.letterers if issue else "",
            cover_artist=issue.cover_artists if issue else "",
            editor=issue.editors if issue else "",
            translator=issue.translators if issue else "",
            genre=(issue.genres if issue and issue.genres else series.genres),
            story_arc=issue.story_arcs if issue else "",
            characters=issue.characters if issue else "",
            teams=issue.teams if issue else "",
            format=issue.format if issue else "",
            language=issue.language if issue else "",
        )
        if upsert_comicinfo(dest, xml):
            log.info("Updated ComicInfo.xml in %s", dest.name)
    except (OSError, zipfile.BadZipFile, ImportValidationError) as exc:
        log.warning("could not inject ComicInfo.xml into %s: %s", dest, exc)


def _pack_images(img_dir: Path, dest: Path, files: list[Path] | None = None) -> None:
    images = sorted(
        (p for p in (files if files is not None else img_dir.iterdir())
         if p.parent == img_dir and p.is_file() and p.suffix.lower() in IMAGE_EXTS),
        key=lambda p: natural_key(p.name),
    )
    if len(images) >= MAX_ARCHIVE_ENTRIES:
        raise ImportValidationError("too many loose comic pages")
    total = 0
    for img in images:
        size = img.stat().st_size
        total += size
        if size > MAX_MEMBER_BYTES or total > MAX_EXPANDED_BYTES:
            raise ImportValidationError("loose comic pages exceed archive safety limits")
    budget = ArchiveBudget()
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_STORED) as zf:
        for img in images:
            size = 0
            with img.open("rb") as source, zf.open(img.name, "w", force_zip64=True) as output:
                while block := source.read(1024 * 1024):
                    size += len(block)
                    budget.check(len(block))
                    if size > MAX_MEMBER_BYTES:
                        raise ImportValidationError("loose comic page exceeds archive safety limit")
                    output.write(block)
    log.info("Packed %s (%d images) -> %s", img_dir, len(images), dest)
