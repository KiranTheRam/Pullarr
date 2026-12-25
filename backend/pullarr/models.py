from __future__ import annotations

import enum
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class UTCDateTime(TypeDecorator):
    """Store datetimes as UTC and return aware UTC values.

    SQLite does not preserve timezone information for DateTime columns, so this
    type normalizes values on the way in and restores UTC tzinfo on the way out.
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class Base(DeclarativeBase):
    pass


class SeriesStatus(str, enum.Enum):
    RELEASING = "releasing"
    FINISHED = "finished"
    HIATUS = "hiatus"
    CANCELLED = "cancelled"
    NOT_YET_RELEASED = "not_yet_released"
    UNKNOWN = "unknown"


class RootFolder(Base):
    __tablename__ = "root_folders"

    id: Mapped[int] = mapped_column(primary_key=True)
    path: Mapped[str] = mapped_column(String, unique=True)

    series: Mapped[list[Series]] = relationship(back_populates="root_folder")


class Series(Base):
    """A comic series — one ComicVine "volume" (e.g. Batman (2016))."""

    __tablename__ = "series"

    id: Mapped[int] = mapped_column(primary_key=True)
    comicvine_id: Mapped[int | None] = mapped_column(Integer, unique=True, nullable=True)
    metron_id: Mapped[int | None] = mapped_column(Integer, unique=True, nullable=True)
    title: Mapped[str] = mapped_column(String)
    sort_title: Mapped[str] = mapped_column(String, default="")
    alt_titles: Mapped[str] = mapped_column(Text, default="")  # newline-separated
    search_title: Mapped[str] = mapped_column(String, default="")
    search_templates: Mapped[str] = mapped_column(Text, default="")
    description: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[SeriesStatus] = mapped_column(
        Enum(SeriesStatus, values_callable=lambda e: [m.value for m in e]),
        default=SeriesStatus.UNKNOWN,
    )
    publisher: Mapped[str] = mapped_column(String, default="")
    year: Mapped[int | None] = mapped_column(Integer, nullable=True)  # start year
    cover_url: Mapped[str] = mapped_column(String, default="")
    genres: Mapped[str] = mapped_column(String, default="")  # comma-separated
    creators: Mapped[str] = mapped_column(Text, default="")  # one per line
    total_issues: Mapped[int | None] = mapped_column(Integer, nullable=True)
    monitored: Mapped[bool] = mapped_column(Boolean, default=True)
    monitor_mode: Mapped[str] = mapped_column(String, default="all")
    monitor_from: Mapped[float | None] = mapped_column(Float, nullable=True)
    search_offset: Mapped[int] = mapped_column(Integer, default=0)
    last_monitored_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    root_folder_id: Mapped[int | None] = mapped_column(ForeignKey("root_folders.id"), nullable=True)
    folder_name: Mapped[str] = mapped_column(String, default="")
    added_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    metadata_refreshed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)

    root_folder: Mapped[RootFolder | None] = relationship(back_populates="series")
    issues: Mapped[list[Issue]] = relationship(
        back_populates="series", cascade="all, delete-orphan", order_by="Issue.number"
    )
    source_links: Mapped[list[SeriesSourceLink]] = relationship(
        back_populates="series", cascade="all, delete-orphan"
    )
    extra_folders: Mapped[list[SeriesFolder]] = relationship(
        back_populates="series", cascade="all, delete-orphan"
    )


class SeriesFolder(Base):
    """Additional library directories scanned for a series, beyond its primary
    folder (Series.folder_name). Lets one series span, e.g., an issues folder
    and a separate TPB folder."""

    __tablename__ = "series_folders"
    __table_args__ = (UniqueConstraint("series_id", "path"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    series_id: Mapped[int] = mapped_column(ForeignKey("series.id"))
    path: Mapped[str] = mapped_column(String)  # relative to root when under it, else absolute

    series: Mapped[Series] = relationship(back_populates="extra_folders")


class SeriesSourceLink(Base):
    """Maps a series to its identity on a content source. For GetComics the
    external_id is the search term whose posts belong to this series (usually
    the series title; overridable when the site titles it differently)."""

    __tablename__ = "series_source_links"
    __table_args__ = (UniqueConstraint("series_id", "source_name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    series_id: Mapped[int] = mapped_column(ForeignKey("series.id"))
    source_name: Mapped[str] = mapped_column(String)
    external_id: Mapped[str] = mapped_column(String)
    external_title: Mapped[str] = mapped_column(String, default="")
    external_url: Mapped[str] = mapped_column(String, default="")

    series: Mapped[Series] = relationship(back_populates="source_links")


class Issue(Base):
    __tablename__ = "issues"
    __table_args__ = (
        Index(
            "ix_issues_series_comicvine",
            "series_id",
            "comicvine_id",
            unique=True,
            sqlite_where=text("comicvine_id IS NOT NULL"),
        ),
        Index("ix_issues_series_number", "series_id", "number"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    series_id: Mapped[int] = mapped_column(ForeignKey("series.id"))
    comicvine_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    metron_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    number: Mapped[float] = mapped_column(Float)  # sortable numeric key
    display_number: Mapped[str] = mapped_column(String, default="")  # raw ComicVine issue number
    # collected-volume (TPB) number this issue belongs to; only populated by
    # manual file mapping — ComicVine has no issue→TPB data
    volume: Mapped[int | None] = mapped_column(Integer, nullable=True)
    title: Mapped[str] = mapped_column(String, default="")
    summary: Mapped[str] = mapped_column(Text, default="")
    imprint: Mapped[str] = mapped_column(String, default="")
    writers: Mapped[str] = mapped_column(Text, default="")
    pencillers: Mapped[str] = mapped_column(Text, default="")
    inkers: Mapped[str] = mapped_column(Text, default="")
    colorists: Mapped[str] = mapped_column(Text, default="")
    letterers: Mapped[str] = mapped_column(Text, default="")
    cover_artists: Mapped[str] = mapped_column(Text, default="")
    editors: Mapped[str] = mapped_column(Text, default="")
    translators: Mapped[str] = mapped_column(Text, default="")
    story_arcs: Mapped[str] = mapped_column(Text, default="")
    reprints: Mapped[str] = mapped_column(Text, default="")
    characters: Mapped[str] = mapped_column(Text, default="")
    teams: Mapped[str] = mapped_column(Text, default="")
    genres: Mapped[str] = mapped_column(Text, default="")
    web_url: Mapped[str] = mapped_column(String, default="")
    format: Mapped[str] = mapped_column(String, default="")
    language: Mapped[str] = mapped_column(String, default="")
    page_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    metadata_refreshed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    monitored: Mapped[bool] = mapped_column(Boolean, default=True)
    downloaded: Mapped[bool] = mapped_column(Boolean, default=False)
    file_path: Mapped[str] = mapped_column(String, default="")
    file_source: Mapped[str] = mapped_column(String, default="")
    file_download_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    file_mapped: Mapped[bool] = mapped_column(Boolean, default=False)  # explicitly mapped to this issue
    file_confirmed: Mapped[bool] = mapped_column(Boolean, default=False)  # user-selected path that can still be replaced
    released_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)

    series: Mapped[Series] = relationship(back_populates="issues")


class DownloadKind(str, enum.Enum):
    DIRECT = "direct"
    TORRENT = "torrent"


class DownloadStatus(str, enum.Enum):
    QUEUED = "queued"
    DOWNLOADING = "downloading"
    IMPORTING = "importing"
    DONE = "done"
    FAILED = "failed"
    NEEDS_ATTENTION = "needs_attention"


class Download(Base):
    __tablename__ = "downloads"

    id: Mapped[int] = mapped_column(primary_key=True)
    series_id: Mapped[int | None] = mapped_column(ForeignKey("series.id"), nullable=True)
    issue_id: Mapped[int | None] = mapped_column(ForeignKey("issues.id"), nullable=True)
    kind: Mapped[DownloadKind] = mapped_column(
        Enum(DownloadKind, values_callable=lambda e: [m.value for m in e])
    )
    status: Mapped[DownloadStatus] = mapped_column(
        Enum(DownloadStatus, values_callable=lambda e: [m.value for m in e]),
        default=DownloadStatus.QUEUED,
    )
    title: Mapped[str] = mapped_column(String, default="")  # human-readable release title
    source_name: Mapped[str] = mapped_column(String, default="")
    payload: Mapped[str] = mapped_column(Text, default="")  # source-specific: post URL / magnet
    torrent_client: Mapped[str] = mapped_column(String, default="qbittorrent", server_default="qbittorrent")
    torrent_hash: Mapped[str] = mapped_column(String, default="")
    progress: Mapped[float] = mapped_column(Float, default=0.0)  # 0..1
    error: Mapped[str] = mapped_column(Text, default="")
    error_code: Mapped[str] = mapped_column(String, default="")
    transient_error: Mapped[bool] = mapped_column(Boolean, default=False)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    next_retry_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    blocked: Mapped[bool] = mapped_column(Boolean, default=False)
    # issue ids the title promised but the imported files did not contain
    undelivered: Mapped[list[int]] = mapped_column(JSON, default=list, server_default="[]")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=utcnow, onupdate=utcnow
    )

    series: Mapped[Series | None] = relationship()
    issue: Mapped[Issue | None] = relationship()


class HistoryEvent(Base):
    __tablename__ = "history"

    id: Mapped[int] = mapped_column(primary_key=True)
    series_id: Mapped[int | None] = mapped_column(ForeignKey("series.id"), nullable=True)
    issue_id: Mapped[int | None] = mapped_column(ForeignKey("issues.id"), nullable=True)
    event: Mapped[str] = mapped_column(String)  # grabbed / imported / failed / deleted
    detail: Mapped[str] = mapped_column(Text, default="")
    source_name: Mapped[str] = mapped_column(String, default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)

    series: Mapped[Series | None] = relationship()
    issue: Mapped[Issue | None] = relationship()


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String, primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


class ApiKey(Base):
    """A named API key for scripted/external access (e.g. NextPanel). The web
    UI uses the bootstrap key from initialize.json; these are user-managed keys
    created and revoked from Settings, any of which authenticates API calls."""

    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String)
    key: Mapped[str] = mapped_column(String, unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)


class MonitorRun(Base):
    """One monitor pass, or a preview of the next one."""

    __tablename__ = "monitor_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    preview: Mapped[bool] = mapped_column(Boolean, default=False)
    # running / done / warning / failed / cancelled / interrupted
    status: Mapped[str] = mapped_column(String, default="running")
    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    total: Mapped[int] = mapped_column(Integer, default=0)
    checked: Mapped[int] = mapped_column(Integer, default=0)
    skipped: Mapped[int] = mapped_column(Integer, default=0)
    queued: Mapped[int] = mapped_column(Integer, default=0)  # previews: would be queued
    warnings: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str] = mapped_column(Text, default="")
    # series with something to report; see tasks.MonitorResult.items
    items: Mapped[list[dict]] = mapped_column(JSON, default=list)


class JobKind(str, enum.Enum):
    REFRESH_SERIES = "refresh_series"
    SEARCH_MISSING = "search_missing"
    SCAN_SERIES = "scan_series"
    SCAN_LIBRARY = "scan_library"


class JobStatus(str, enum.Enum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class Job(Base):
    """Persisted user/background work so the UI can report real state."""

    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[JobKind] = mapped_column(
        Enum(JobKind, values_callable=lambda e: [m.value for m in e])
    )
    status: Mapped[JobStatus] = mapped_column(
        Enum(JobStatus, values_callable=lambda e: [m.value for m in e]),
        default=JobStatus.QUEUED,
    )
    series_id: Mapped[int | None] = mapped_column(ForeignKey("series.id"), nullable=True)
    progress: Mapped[float] = mapped_column(Float, default=0.0)
    phase: Mapped[str] = mapped_column(String, default="queued")
    detail: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[str] = mapped_column(Text, default="")
    payload: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=utcnow, onupdate=utcnow
    )

    series: Mapped[Series | None] = relationship()
