export interface RootFolder {
  id: number;
  path: string;
}

export type MonitorMode = "all" | "future" | "from_issue";

export interface KavitaLibrary {
  id: number;
  name: string;
  folders: string[];
}

export interface SuwayomiSite {
  id: string;
  name: string;
  enabled: boolean;
  /** Whether refreshes may link series on this site by title. */
  auto_link: boolean;
  pkg: string;
  adult: boolean;
  check: { result: "works" | "cloudflare" | "broken" | "unreachable"; detail: string; at: string } | null;
  checking: boolean;
  missing: boolean;
  update: boolean;
  obsolete: boolean;
  languages: number;
}

export interface Suwayomi {
  state: "missing" | "not_started" | "unreachable" | "login" | "unusable" | "ready";
  message: string;
  version: string;
  warning: string;
  saved_address: boolean;
  default_address: boolean;
  stores: { name: string; url: string }[];
  sites: SuwayomiSite[];
}

export interface SuwayomiExtension {
  pkg: string;
  name: string;
  lang: string;
  adult: boolean;
  added: boolean;
}

export interface SuwayomiExtensions {
  items: SuwayomiExtension[];
  total: number;
  hidden_adult: number;
  page: number;
  pages: number;
  languages: string[];
}

export interface SuwayomiChoice {
  id: string;
  name: string;
  lang: string;
  added: boolean;
}

export interface ProwlarrIndexer {
  id: string;
  name: string;
  /** Why it is searched or not; see backend/pullarr/sources/prowlarr.py. */
  state: "on" | "off" | "disabled" | "limit";
  categories: string;
  custom_categories: boolean;
}

export interface Prowlarr {
  connected: boolean;
  url: string;
  synced_at: string | null;
  error: string;
  unusable: string[];
  limit: number;
  indexers: ProwlarrIndexer[];
}

export interface KavitaTestResult {
  ok: boolean;
  version: string;
  libraries: KavitaLibrary[];
}

export interface SourceLink {
  id: number;
  source_name: string;
  external_id: string;
  external_title: string;
  external_url: string;
}

export interface Issue {
  id: number;
  metron_id: number | null;
  number: number;
  display_number: string;
  volume: number | null;
  title: string;
  summary: string;
  imprint: string;
  writers: string;
  pencillers: string;
  inkers: string;
  colorists: string;
  letterers: string;
  cover_artists: string;
  editors: string;
  translators: string;
  story_arcs: string;
  reprints: string;
  characters: string;
  teams: string;
  genres: string;
  web_url: string;
  format: string;
  language: string;
  page_count: number | null;
  monitored: boolean;
  downloaded: boolean;
  file_path: string;
  file_source: string;
  file_download_id: number | null;
  released_at: string | null;
}

export interface Series {
  id: number;
  comicvine_id: number | null;
  metron_id: number | null;
  title: string;
  alt_titles: string;
  search_title?: string;
  search_templates?: string;
  description: string;
  status: string;
  publisher: string;
  year: number | null;
  cover_url: string;
  genres: string;
  monitored: boolean;
  monitor_mode: MonitorMode;
  monitor_from: number | null;
  root_folder_id: number | null;
  folder_name: string;
  total_issues: number | null;
  added_at: string;
  issue_count: number;
  downloaded_count: number;
}

export interface SeriesDetail extends Series {
  issues: Issue[];
  source_links: SourceLink[];
}

export interface ImportFolder {
  folder_name: string;
  path: string;
  file_count: number;
  query: string;
}

export interface ImportResult {
  folder_name: string;
  status: "added" | "exists" | "failed";
  series_id: number | null;
  detail: string;
}

export interface CalendarIssue {
  series_id: number;
  series_title: string;
  cover_url: string;
  issue_id: number;
  issue_number: string;
  issue_title: string;
  released_at: string;
  downloaded: boolean;
}

export interface MetadataResult {
  provider: string;
  provider_id: string;
  title: string;
  alt_titles: string[];
  description: string;
  status: string;
  publisher: string;
  year: number | null;
  cover_url: string;
  genres: string[];
  total_issues: number | null;
  in_library: boolean;
  library_id?: number | null;
}

export interface FolderPreview {
  folder_name: string;
  path: string;
  exists: boolean;
  matched: boolean;
}

export interface Release {
  kind: "ddl" | "torrent";
  source_name: string;
  title: string;
  issue_number: number | null;
  issue_end: number | null;
  volume_number: number | null;
  external_id: string;
  url: string;
  magnet: string;
  size_text: string;
  year: number | null;
  year_span?: [number, number] | null;
  outside_run?: boolean;
  posted_at: string | null;
  size_bytes: number;
  seeders: number;
  leechers: number;
}

export interface ReleaseSearch {
  releases: Release[];
  warnings: string[];
}

export interface QueueItem {
  id: number;
  series_id: number | null;
  issue_id: number | null;
  kind: string;
  status: string;
  title: string;
  source_name: string;
  torrent_client?: string;
  progress: number;
  error: string;
  error_code: string;
  attempt_count: number;
  next_retry_at: string | null;
  blocked: boolean;
  created_at: string;
  series_title: string;
}

export interface HistoryItem {
  id: number;
  series_id: number | null;
  event: string;
  detail: string;
  source_name: string;
  created_at: string;
  series_title: string;
}

export interface WantedItem {
  issue_id: number;
  series_id: number;
  series_title: string;
  cover_url: string;
  number: number;
  display_number: string;
  volume: number | null;
  title: string;
  released_at: string | null;
  series_monitored: boolean;
  issue_monitored: boolean;
}

export interface JobItem {
  id: number;
  kind: string;
  status: string;
  series_id: number | null;
  progress: number;
  phase: string;
  detail: string;
  error: string;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  updated_at: string;
  series_title: string;
}

export interface MonitorItem {
  series_id: number;
  title: string;
  grabs: { title: string; source: string; kind: string; issues: string[] }[];
  problems: string[];
  notes: string[];
}

export interface MonitorRun {
  id: number;
  preview: boolean;
  status: string;
  started_at: string;
  finished_at: string | null;
  total: number;
  checked: number;
  skipped: number;
  queued: number;
  warnings: number;
  failed: number;
  note: string;
}

export interface MonitorRunDetail extends MonitorRun {
  items: MonitorItem[];
}

export interface SystemStatus {
  version: string;
  series_count: number;
  issue_count: number;
  downloaded_count: number;
  queue_count: number;
}

export type Settings = Record<string, string>;

export interface ApiKey {
  id: number;
  name: string;
  key: string;
  created_at: string;
  last_used_at: string | null;
}

export interface ScanResult {
  folder: string;
  folder_exists: boolean;
  matched_issues: number;
  volume_files: number;
  cleared: number;
  unmatched: string[];
}

export interface RenameItem {
  issue_ids: number[];
  current_path: string;
  current_name: string;
  new_path: string;
  new_name: string;
  conflict: boolean;
}

export interface RenameOutcome {
  current_name: string;
  new_name: string;
  status: string;
  detail: string;
}

export interface SeriesFile {
  covered_count: number;
  path: string;
  name: string;
  is_dir: boolean;
  issue_number: number | null;
  volume_number: number | null;
  matched_issue_id: number | null;
}

export interface CleanupFile {
  path: string;
  name: string;
  size: number;
  referenced: boolean;
  keep: boolean;
}

export interface CleanupGroup {
  label: string;
  files: CleanupFile[];
}

export interface CleanupPlan {
  groups: CleanupGroup[];
  orphans: CleanupFile[];
}

export interface SourceCandidate {
  source_name: string;
  external_id: string;
  title: string;
  url: string;
  alt_titles: string[];
}

export interface SeriesFolder {
  id: number | null;
  path: string;
  resolved: string;
  primary: boolean;
  exists: boolean;
}

export interface FilesystemEntry {
  name: string;
  path: string;
}

export interface FilesystemList {
  path: string;
  parent: string | null;
  entries: FilesystemEntry[];
}
