import io
import zipfile
from datetime import datetime, timezone

import pytest

from pullarr.download.archive import ImportValidationError
from pullarr.jobs.tasks import _import_result
from pullarr.library.importer import import_payload
from pullarr.library.naming import DEFAULT_TEMPLATE
from pullarr.models import Issue, Series

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


@pytest.fixture(autouse=True)
def mounted_library(tmp_path):
    (tmp_path / "lib").mkdir()


@pytest.fixture
def series():
    return Series(id=1, title="Absolute Batman", year=2024, publisher="DC Comics",
                  folder_name="", description="")


@pytest.fixture
def issues():
    return [
        Issue(id=n, series_id=1, number=float(n), volume=None, title="")
        for n in range(1, 6)
    ]


def run_import(content_path, series, issues, root, **kwargs):
    return import_payload(content_path, series, issues, root, DEFAULT_TEMPLATE, **kwargs)


def make_cbz(path, pages=2):
    with zipfile.ZipFile(path, "w") as zf:
        for i in range(pages):
            zf.writestr(f"{i:03d}.png", PNG)


def cbz_bytes(pages=2):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as zf:
        for i in range(pages):
            zf.writestr(f"{i:03d}.png", PNG)
    return output.getvalue()


class TestImportPayload:
    def test_single_cbz_matched_to_issue(self, tmp_path, series, issues):
        src = tmp_path / "payload" / "Absolute Batman 002 (2025) (Webrip).cbz"
        src.parent.mkdir()
        make_cbz(src)

        imported = run_import(src, series, issues, tmp_path / "lib")

        assert len(imported) == 1
        r = imported[0]
        assert r.dest.name == "Absolute Batman #002.cbz"
        assert r.dest.parent.name == "Absolute Batman (2024)"
        assert r.dest.exists()
        assert r.issue is issues[1]
        assert r.covered == [issues[1]]
        assert r.volume is None

    def test_comicinfo_injected_into_cbz(self, tmp_path, series, issues):
        src = tmp_path / "payload" / "Absolute Batman 002.cbz"
        src.parent.mkdir()
        make_cbz(src)

        imported = run_import(src, series, issues, tmp_path / "lib")

        with zipfile.ZipFile(imported[0].dest) as zf:
            xml = zf.read("ComicInfo.xml").decode()
        assert "<Series>Absolute Batman</Series>" in xml
        assert "<Number>2</Number>" in xml
        assert "<Publisher>DC Comics</Publisher>" in xml

    def test_existing_comicinfo_merged_and_refreshed(self, tmp_path, series, issues):
        src = tmp_path / "payload" / "Absolute Batman 002.cbz"
        src.parent.mkdir()
        with zipfile.ZipFile(src, "w") as zf:
            zf.writestr("001.png", PNG)
            zf.writestr(
                "ComicInfo.xml",
                "<ComicInfo><Series>Original</Series>"
                "<ScanInformation>Keep me</ScanInformation></ComicInfo>",
            )

        imported = run_import(src, series, issues, tmp_path / "lib")

        with zipfile.ZipFile(imported[0].dest) as zf:
            xml = zf.read("ComicInfo.xml").decode()
        assert "Absolute Batman" in xml
        assert "Keep me" in xml

    def test_mixed_archives_and_loose_image_dirs(self, tmp_path, series, issues):
        payload = tmp_path / "Absolute Batman (Digital)"
        payload.mkdir()
        make_cbz(payload / "Absolute Batman 002.cbz")
        (payload / "Absolute Batman 004.pdf").write_bytes(b"%PDF-1.7\n")
        loose = payload / "Absolute Batman - Issue 3"
        loose.mkdir()
        (loose / "p01.png").write_bytes(PNG)
        (loose / "p02.png").write_bytes(PNG)

        imported = run_import(payload, series, issues, tmp_path / "lib")

        assert len(imported) == 2
        by_issue = {r.issue.number: r.dest for r in imported if r.issue is not None}
        assert set(by_issue) == {2.0, 3.0}
        with zipfile.ZipFile(by_issue[3.0]) as zf:
            assert "p01.png" in zf.namelist() and "p02.png" in zf.namelist()

    def test_multi_issue_bundle_covers_its_span(self, tmp_path, series, issues):
        # one file holding issues 1-3 (the "Absolute Carnage #1-3" case)
        payload = tmp_path / "payload"
        payload.mkdir()
        make_cbz(payload / "Absolute Batman 001-003 (2024) (Digital) (Group).cbz")

        imported = run_import(payload, series, issues, tmp_path / "lib",
                              force_issue=issues[0])

        assert len(imported) == 1
        r = imported[0]
        assert r.issue is None
        assert r.dest.name == "Absolute Batman #001-003.cbz"
        assert sorted(i.number for i in r.covered) == [1.0, 2.0, 3.0]

    def test_outer_zip_pack_imports_nested_archives(self, tmp_path, series, issues):
        payload = tmp_path / "payload"
        payload.mkdir()
        pack = payload / "Absolute Batman (001-003+) (2024).zip"
        with zipfile.ZipFile(pack, "w") as zf:
            # The bonus preview also parses as #1; the real series archive
            # must win that match instead of causing an import collision.
            zf.writestr("House of Comics - Free Previews 01.cbz", cbz_bytes())
            for number in range(1, 4):
                zf.writestr(
                    f"Absolute Batman {number:02d} (of 03).cbz", cbz_bytes()
                )

        imported = run_import(
            payload, series, issues, tmp_path / "lib", force_issue=issues[0]
        )

        by_issue = {item.issue.number: item for item in imported if item.issue is not None}
        assert set(by_issue) == {1.0, 2.0, 3.0}
        assert all(item.dest.exists() for item in by_issue.values())
        extras = [item for item in imported if item.status == "unmatched"]
        assert len(extras) == 1
        assert "Free Previews" in extras[0].dest.name

    def test_pack_keeps_owned_issue_and_fills_gaps(self, tmp_path, series, issues):
        lib = tmp_path / "lib"
        existing = lib / "Absolute Batman (2024)" / "Absolute Batman #002.cbz"
        existing.parent.mkdir()
        make_cbz(existing, pages=3)
        original = existing.read_bytes()
        issues[1].downloaded = True
        issues[1].file_path = str(existing)
        # A stale database entry must not prevent replacement of a missing file.
        issues[2].downloaded = True
        issues[2].file_path = str(existing.with_name("Absolute Batman #003.cbz"))
        pack = tmp_path / "pack.zip"
        with zipfile.ZipFile(pack, "w") as zf:
            for number in range(1, 4):
                zf.writestr(f"Absolute Batman {number:03}.cbz", cbz_bytes())

        imported = run_import(pack, series, issues, lib, move=True)
        assert {r.issue.number: r.status for r in imported} == {
            1: "imported", 2: "kept_existing", 3: "imported",
        }
        assert all(r.dest.is_file() for r in imported)
        assert existing.read_bytes() == original
        assert _import_result(imported, "Pack", 2) == (
            False, "2 file(s) from Pack. Kept existing library files for #2",
        )

    def test_owned_pack_only_needs_attention_if_unmatched_files_remain(self, tmp_path, series, issues):
        payload = tmp_path / "payload"
        payload.mkdir()
        for issue in issues[:2]:
            preferred = tmp_path / "lib" / f"Preferred {issue.id}.cbz"
            make_cbz(preferred)
            issue.downloaded = True
            issue.file_path = str(preferred)
            make_cbz(payload / f"Absolute Batman {issue.id:03}.cbz")
        imported = run_import(payload, series, issues, tmp_path / "lib")
        assert [r.status for r in imported] == ["kept_existing", "kept_existing"]
        assert not _import_result(imported, "Pack", 0)[0]
        make_cbz(payload / "Unidentified extra.cbz")
        imported = run_import(payload, series, issues, tmp_path / "lib")
        attention, detail = _import_result(imported, "Pack", 0)
        assert attention and "1 file(s) need manual matching" in detail

    @pytest.mark.parametrize("owned", [True, False])
    def test_single_or_untracked_collision_still_blocks_import(self, tmp_path, series, issues, owned):
        lib = tmp_path / "lib"
        existing = lib / "Absolute Batman (2024)" / "Absolute Batman #002.cbz"
        existing.parent.mkdir()
        make_cbz(existing, pages=3)
        payload = tmp_path / "payload"
        payload.mkdir()
        make_cbz(payload / "Absolute Batman 002.cbz")
        if owned:
            issues[1].downloaded = True
            issues[1].file_path = str(existing)
        else:
            make_cbz(payload / "Absolute Batman 001.cbz")
        with pytest.raises(ImportValidationError, match="already exists with different content"):
            run_import(payload, series, issues, lib)
        assert list(existing.parent.iterdir()) == [existing]

    def test_hash_range_title_covers_span(self, tmp_path, series, issues):
        payload = tmp_path / "payload"
        payload.mkdir()
        make_cbz(payload / "Absolute Batman #2 - 4.cbz")

        imported = run_import(payload, series, issues, tmp_path / "lib")

        r = imported[0]
        assert sorted(i.number for i in r.covered) == [2.0, 3.0, 4.0]
        assert r.dest.name == "Absolute Batman #002-004.cbz"

    def test_volume_archive_without_issue_match(self, tmp_path, series, issues):
        payload = tmp_path / "payload"
        payload.mkdir()
        make_cbz(payload / "Absolute Batman Vol. 07.zip")

        imported = run_import(payload, series, issues, tmp_path / "lib")

        assert len(imported) == 1
        r = imported[0]
        assert r.issue is None
        assert r.volume == 7
        assert r.dest.name == "Absolute Batman Vol. 07.cbz"
        assert r.dest.exists()

    def test_unmatched_archive_keeps_original_stem(self, tmp_path, series, issues):
        payload = tmp_path / "payload"
        payload.mkdir()
        make_cbz(payload / "Extras and Omake.cbz")

        imported = run_import(payload, series, issues, tmp_path / "lib")

        r = imported[0]
        assert r.issue is None
        assert r.volume is None
        assert r.covered == []
        assert r.dest.name == "Absolute Batman (2024) - Extras and Omake.cbz"

    def test_force_issue_for_unparseable_single_file(self, tmp_path, series, issues):
        payload = tmp_path / "payload"
        payload.mkdir()
        make_cbz(payload / "AbsBat-digital.cbz")

        imported = run_import(payload, series, issues, tmp_path / "lib",
                              force_issue=issues[4])

        r = imported[0]
        assert r.issue is issues[4]
        assert r.dest.name == "Absolute Batman #005.cbz"

    @pytest.mark.parametrize("label", ["#999", "#1A"])
    def test_force_issue_cannot_override_untracked_number(self, tmp_path, series, issues, label):
        src = tmp_path / f"Absolute Batman {label}.cbz"
        make_cbz(src)
        result, = run_import(src, series, issues, tmp_path / "lib", force_issue=issues[0])
        assert result.status == "unmatched" and not result.covered

    def test_force_issue_settles_a_repeated_issue_number(self, tmp_path, series, issues):
        # ComicVine can list two #1s. A file tagged "1" agrees with the
        # requested one, so the number is not evidence against it.
        twin = Issue(id=9, series_id=1, number=1.001, display_number="1", title="")
        src = tmp_path / "Absolute Batman 001.cbz"
        make_cbz(src)
        with zipfile.ZipFile(src, "a") as zf:
            zf.writestr("ComicInfo.xml", "<ComicInfo><Series>Absolute Batman</Series><Number>1</Number></ComicInfo>")
        result, = run_import(src, series, [*issues, twin], tmp_path / "lib", force_issue=twin)
        assert result.issue is twin and result.status == "imported"

    def test_force_issue_ignored_when_name_matches(self, tmp_path, series, issues):
        payload = tmp_path / "payload"
        payload.mkdir()
        make_cbz(payload / "Absolute Batman 002.cbz")

        imported = run_import(payload, series, issues, tmp_path / "lib",
                              force_issue=issues[4])

        assert imported[0].issue is issues[1]

    def test_move_semantics_removes_source(self, tmp_path, series, issues):
        payload = tmp_path / "payload"
        payload.mkdir()
        src = payload / "Absolute Batman 002.cbz"
        make_cbz(src)

        run_import(payload, series, issues, tmp_path / "lib", move=True)

        assert not src.exists()

    def test_existing_files_not_overwritten(self, tmp_path, series, issues):
        payload = tmp_path / "payload"
        payload.mkdir()
        make_cbz(payload / "Absolute Batman 002.cbz")
        lib = tmp_path / "lib"

        first = run_import(payload, series, issues, lib)
        mtime = first[0].dest.stat().st_mtime_ns
        second = run_import(payload, series, issues, lib)

        assert second[0].dest.stat().st_mtime_ns == mtime


@pytest.mark.parametrize(("released_at", "year"), [
    (datetime(2026, 1, 7, tzinfo=timezone.utc), 2026),
    (None, 2024),
])
def test_import_formats_issue_number_and_year(tmp_path, series, issues, released_at, year):
    issues[0].display_number = '1'
    issues[0].released_at = released_at
    src = tmp_path / 'Absolute Batman 1.cbz'
    make_cbz(src)
    result = import_payload(src, series, issues, tmp_path / 'lib', '{series} {issue:03d} ({year})')
    assert result[0].dest.name == f'Absolute Batman 001 ({year}).cbz'
    assert result[0].dest.parent.name == 'Absolute Batman (2024)'
