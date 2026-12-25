from datetime import datetime

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

MonitorMode = Literal["all", "future", "from_issue"]


class RootFolderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    path: str


class RootFolderIn(BaseModel):
    path: str


class SourceLinkOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    source_name: str
    external_id: str
    external_title: str
    external_url: str


class IssueOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    metron_id: int | None
    number: float
    display_number: str
    volume: int | None
    title: str
    summary: str
    imprint: str
    writers: str
    pencillers: str
    inkers: str
    colorists: str
    letterers: str
    cover_artists: str
    editors: str
    translators: str
    story_arcs: str
    reprints: str
    characters: str
    teams: str
    genres: str
    web_url: str
    format: str
    language: str
    page_count: int | None
    monitored: bool
    downloaded: bool
    file_path: str
    file_source: str = ""
    file_download_id: int | None = None
    released_at: datetime | None


class SeriesOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    comicvine_id: int | None
    metron_id: int | None
    title: str
    alt_titles: str
    search_title: str = ""
    search_templates: str = ""
    description: str
    status: str
    publisher: str
    year: int | None
    cover_url: str
    genres: str
    monitored: bool
    monitor_mode: MonitorMode = "all"
    monitor_from: float | None = None
    root_folder_id: int | None
    folder_name: str
    total_issues: int | None
    added_at: datetime
    issue_count: int = 0
    downloaded_count: int = 0


class SeriesDetailOut(SeriesOut):
    issues: list[IssueOut] = []
    source_links: list[SourceLinkOut] = []


class AddSeriesIn(BaseModel):
    comicvine_id: int
    root_folder_id: int
    monitored: bool = True
    monitor_mode: MonitorMode = "all"
    monitor_from: float | None = None
    search_now: bool = False
    # series folder under the root; empty means derive from title/year
    folder_name: str = ""
    extra_folders: list[str] = Field(default_factory=list)


class ImportFolderOut(BaseModel):
    folder_name: str
    path: str
    file_count: int
    query: str


class ImportItemIn(BaseModel):
    folder_name: str
    comicvine_id: int


class LibraryImportIn(BaseModel):
    root_folder_id: int
    items: list[ImportItemIn]
    monitored: bool = True
    monitor_mode: MonitorMode = "all"
    monitor_from: float | None = None
    search_now: bool = False


class LibraryImportResultOut(BaseModel):
    folder_name: str
    status: Literal["added", "exists", "failed"]
    series_id: int | None = None
    detail: str = ""


class SeriesBulkIn(BaseModel):
    series_ids: list[int] = Field(min_length=1, max_length=200)


class SeriesBulkEditIn(SeriesBulkIn):
    monitored: bool | None = None
    monitor_mode: MonitorMode | None = None
    monitor_from: float | None = None
    root_folder_id: int | None = None
    move_files: bool = False


class SeriesBulkRefreshIn(SeriesBulkIn):
    search_missing: bool = False


class FolderPreviewIn(BaseModel):
    """Ask which folder a prospective ComicVine volume would use before add."""
    root_folder_id: int
    comicvine_id: int | None = None
    title: str
    year: int | None = None
    alt_titles: list[str] = Field(default_factory=list)


class FolderPreviewOut(BaseModel):
    folder_name: str
    path: str
    exists: bool
    matched: bool  # an existing folder was adopted (vs a fresh default name)


class SeriesUpdateIn(BaseModel):
    search_title: str | None = None
    search_templates: str | None = None
    monitored: bool | None = None
    monitor_mode: MonitorMode | None = None
    monitor_from: float | None = None
    root_folder_id: int | None = None
    folder_name: str | None = None


class IssueMonitorIn(BaseModel):
    issue_ids: list[int]
    monitored: bool


class MetadataResult(BaseModel):
    provider: str
    provider_id: str
    title: str
    alt_titles: list[str]
    description: str
    status: str
    publisher: str
    year: int | None
    cover_url: str
    genres: list[str]
    total_issues: int | None
    in_library: bool = False
    library_id: int | None = None


class ReleaseOut(BaseModel):
    """Interactive-search result: a DDL release (post) or a torrent."""
    kind: str  # ddl | torrent
    source_name: str
    title: str
    issue_number: float | None = None
    issue_end: float | None = None  # last issue when the release is a bundle
    volume_number: int | None = None
    external_id: str = ""  # ddl: post URL
    url: str = ""
    magnet: str = ""  # magnet URI or HTTP(S) torrent-file URL
    size_text: str = ""
    year: int | None = None
    year_span: tuple[int, int] | None = None
    outside_run: bool = False
    posted_at: datetime | None = None
    size_bytes: int = 0
    seeders: int = 0
    leechers: int = 0


class GrabIn(BaseModel):
    # DDL grab (issue_id optional: series-level packs import by filename)
    issue_id: int | None = None
    source_name: str | None = None
    external_id: str | None = None
    # torrent grab (magnet URI or HTTP(S) torrent-file URL)
    series_id: int | None = None
    magnet: str | None = None
    title: str | None = None


class QueueRemoveIn(BaseModel):
    ids: list[int]


class QueueRemoveOut(BaseModel):
    removed: int


class ReleaseSearchOut(BaseModel):
    releases: list[ReleaseOut]
    warnings: list[str]


class QueueItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    series_id: int | None
    issue_id: int | None
    kind: str
    status: str
    title: str
    source_name: str
    torrent_client: str = "qbittorrent"
    progress: float
    error: str
    error_code: str
    transient_error: bool
    attempt_count: int
    next_retry_at: datetime | None
    blocked: bool
    created_at: datetime
    series_title: str = ""


class HistoryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    series_id: int | None
    event: str
    detail: str
    source_name: str
    created_at: datetime
    series_title: str = ""


class WantedItemOut(BaseModel):
    issue_id: int
    series_id: int
    series_title: str
    cover_url: str
    number: float
    display_number: str
    volume: int | None
    title: str
    released_at: datetime | None
    series_monitored: bool
    issue_monitored: bool


class ApiKeyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    key: str
    created_at: datetime
    last_used_at: datetime | None


class ApiKeyCreateIn(BaseModel):
    name: str


class SuwayomiConnectionIn(BaseModel):
    url: str  # empty for the default address
    auth: str = "none"
    username: str = ""
    password: str = ""


class SuwayomiStoreIn(BaseModel):
    url: str


class SuwayomiAddIn(BaseModel):
    pkg: str
    language: str = "en"
    source_ids: list[str] = []


class SuwayomiSwitchIn(BaseModel):
    enabled: bool | None = None
    auto_link: bool | None = None


class SuwayomiUpdateIn(BaseModel):
    pkg: str = ""  # empty for every extension in use


class SuwayomiStoreOut(BaseModel):
    name: str
    url: str


class SuwayomiCheckOut(BaseModel):
    result: Literal["works", "cloudflare", "broken", "unreachable"]
    detail: str = ""
    at: datetime


class SuwayomiSiteOut(BaseModel):
    id: str
    name: str
    enabled: bool
    auto_link: bool
    pkg: str
    adult: bool
    check: SuwayomiCheckOut | None
    checking: bool
    missing: bool  # its extension is not installed any more
    update: bool
    obsolete: bool  # its store stopped offering the extension
    languages: int  # how many sites its extension has


class SuwayomiOut(BaseModel):
    # what to do next: start it, fix the connection, or nothing
    state: Literal["missing", "not_started", "unreachable", "login", "unusable", "ready"]
    message: str
    version: str
    warning: str
    saved_address: bool
    default_address: bool
    stores: list[SuwayomiStoreOut]
    sites: list[SuwayomiSiteOut]


class SuwayomiExtensionOut(BaseModel):
    pkg: str
    name: str
    lang: str
    adult: bool
    added: bool


class SuwayomiExtensionsOut(BaseModel):
    items: list[SuwayomiExtensionOut]
    total: int
    hidden_adult: int
    page: int
    pages: int
    languages: list[str]


class SuwayomiSourceOut(BaseModel):
    id: str
    name: str
    lang: str
    added: bool = False


class SuwayomiAddOut(BaseModel):
    choices: list[SuwayomiSourceOut]
    overview: SuwayomiOut


class ProwlarrConnectionIn(BaseModel):
    url: str
    api_key: str


class ProwlarrIndexerIn(BaseModel):
    enabled: bool | None = None
    categories: str | None = None  # empty goes back to the automatic choice


class ProwlarrIndexerOut(BaseModel):
    id: str
    name: str
    # why it is searched or not: off by the user, disabled in Prowlarr, or
    # over the number of indexers Pullarr can use
    state: Literal["on", "off", "disabled", "limit"]
    categories: str
    custom_categories: bool


class ProwlarrOut(BaseModel):
    connected: bool
    url: str
    synced_at: datetime | None
    error: str  # why the latest sync failed; the indexers are then unchanged
    unusable: list[str]  # indexers with neither comics nor books
    limit: int
    indexers: list[ProwlarrIndexerOut]


class TorrentClientTestIn(BaseModel):
    url: str
    username: str
    password: str
    category: str | None = None

class WebhookTestIn(BaseModel):
    url: str
    secret: str = ""


class ComicVineTestIn(BaseModel):
    api_key: str


class MetronTestIn(BaseModel):
    username: str
    password: str


class KavitaTestIn(BaseModel):
    url: str
    api_key: str = ""


class KavitaLibraryOut(BaseModel):
    id: int
    name: str
    folders: list[str] = []


class KavitaTestOut(BaseModel):
    ok: bool
    version: str
    libraries: list[KavitaLibraryOut]


class JobOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    kind: str
    status: str
    series_id: int | None
    progress: float
    phase: str
    detail: str
    error: str
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    updated_at: datetime
    series_title: str = ""


class MonitorGrabOut(BaseModel):
    title: str
    source: str
    kind: str
    issues: list[str]


class MonitorItemOut(BaseModel):
    series_id: int
    title: str
    grabs: list[MonitorGrabOut] = []
    problems: list[str] = []
    notes: list[str] = []


class MonitorRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    preview: bool
    status: str
    started_at: datetime
    finished_at: datetime | None
    total: int
    checked: int
    skipped: int
    queued: int
    warnings: int
    failed: int
    note: str


class MonitorRunDetailOut(MonitorRunOut):
    items: list[MonitorItemOut]


class SystemStatus(BaseModel):
    version: str
    series_count: int
    issue_count: int
    downloaded_count: int
    queue_count: int


# ---- library import / scan / rename ----

class ScanResultOut(BaseModel):
    folder: str
    folder_exists: bool
    matched_issues: int
    volume_files: int
    cleared: int
    unmatched: list[str] = []


class RenameItemOut(BaseModel):
    issue_ids: list[int]
    current_path: str
    current_name: str
    new_path: str
    new_name: str
    conflict: bool = False


class RenameApplyIn(BaseModel):
    # optional subset; when omitted, apply all currently-planned renames
    issue_ids: list[int] | None = None


class RenameOutcomeOut(BaseModel):
    current_name: str
    new_name: str
    status: str
    detail: str = ""


class SeriesFileOut(BaseModel):
    path: str
    name: str
    is_dir: bool
    issue_number: float | None = None
    volume_number: int | None = None
    matched_issue_id: int | None = None
    covered_count: int = 0  # issues this file covers (N for a volume archive)


class FileMapIn(BaseModel):
    file_path: str
    issue_id: int


class FileMapRangeIn(BaseModel):
    file_path: str
    from_number: float
    to_number: float


class FileMapRangeOut(BaseModel):
    mapped: int
    volume: int | None


class CleanupFileOut(BaseModel):
    path: str
    name: str
    size: int
    referenced: bool
    keep: bool


class CleanupGroupOut(BaseModel):
    label: str
    files: list[CleanupFileOut]


class CleanupPlanOut(BaseModel):
    groups: list[CleanupGroupOut] = []
    orphans: list[CleanupFileOut] = []


class CleanupApplyIn(BaseModel):
    delete: list[str]


class CleanupResultOut(BaseModel):
    deleted: int
    repointed: int
    skipped: int
    freed_bytes: int


class SourceCandidateOut(BaseModel):
    source_name: str
    external_id: str
    title: str
    url: str = ""
    alt_titles: list[str] = []


class SourceLinkIn(BaseModel):
    source_name: str
    external_id: str
    external_title: str = ""
    external_url: str = ""


class ResyncOut(BaseModel):
    issues: int
    matched_issues: int


class SeriesFolderOut(BaseModel):
    id: int | None  # None for the primary folder
    path: str
    resolved: str
    primary: bool
    exists: bool


class SeriesFolderIn(BaseModel):
    path: str


class FilesystemEntryOut(BaseModel):
    name: str
    path: str


class FilesystemListOut(BaseModel):
    path: str
    parent: str | None
    entries: list[FilesystemEntryOut]
