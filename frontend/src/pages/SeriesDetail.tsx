import DataTable from "../components/DataTable";
import { Icon } from "../components/Icon";
import { useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useLocation, useNavigate, useParams } from "react-router-dom";
import { api } from "../api/client";
import { sourceLabel } from "../sources";
import type {
  Issue,
  JobItem,
  QueueItem,
  Release,
  ReleaseSearch,
  ScanResult,
  SeriesDetail as SeriesDetailType,
} from "../api/types";
import {
  issueLabel,
  formatBytes,
  Modal,
  QueryError,
  Spinner,
  statusPill,
  Toolbar,
} from "../components/common";
import {
  CleanupModal,
  FilesModal,
  FoldersPanel,
  RenameModal,
  SourcesModal,
} from "../components/LibraryTools";
import SeriesActions from "../components/SeriesActions";
import SeriesMonitoring from "../components/SeriesMonitoring";

type SeriesLocationState = {
  addedSeries?: boolean;
  addedAt?: number;
  searchNow?: boolean;
};

const ADD_SYNC_NOTICE_TIMEOUT_MS = 120000;

function SeriesDescription({ description }: { description: string }) {
  const descriptionRef = useRef<HTMLDivElement>(null);
  const [expanded, setExpanded] = useState(false);
  const [canExpand, setCanExpand] = useState(false);

  useEffect(() => {
    setExpanded(false);
  }, [description]);

  useEffect(() => {
    const element = descriptionRef.current;
    if (!element || expanded) return;

    const measureOverflow = () => {
      setCanExpand(element.scrollHeight > element.clientHeight + 1);
    };

    measureOverflow();
    const observer = new ResizeObserver(measureOverflow);
    observer.observe(element);
    return () => observer.disconnect();
  }, [description, expanded]);

  if (!description) return null;

  return (
    <div className="series-description">
      <div
        id="series-description"
        ref={descriptionRef}
        className={`series-desc${expanded ? " expanded" : " collapsed"}`}
      >
        {description}
      </div>
      {canExpand && (
        <button
          type="button"
          className="series-desc-toggle"
          aria-controls="series-description"
          aria-expanded={expanded}
          onClick={() => setExpanded((current) => !current)}
        >
          {expanded ? "Show less" : "Show more"}
        </button>
      )}
    </div>
  );
}

export function InteractiveSearch({
  seriesId,
  issueId,
  title,
  onClose,
  onGrabbed,
}: {
  seriesId: number;
  issueId?: number;
  title: string;
  onClose: () => void;
  onGrabbed?: (count: number) => void;
}) {
  const queryClient = useQueryClient();
  const [query, setQuery] = useState("");
  const [submittedQuery, setSubmittedQuery] = useState("");
  const params = (issueId != null ? `issue_id=${issueId}` : `series_id=${seriesId}`)
    + (submittedQuery ? `&q=${encodeURIComponent(submittedQuery)}` : "");
  const { data: result, isLoading, isError, error, refetch } = useQuery({
    queryKey: ["releases", params],
    queryFn: () => api.get<ReleaseSearch>(`/search/releases?${params}&include_source_status=true`),
  });
  const [showOtherYears, setShowOtherYears] = useState(false);
  const otherYears = result?.releases.filter((r) => r.outside_run).length ?? 0;
  const data = useMemo(() => result?.releases.filter((r) => showOtherYears || !r.outside_run), [result, showOtherYears]);

  const [activeSource, setActiveSource] = useState("");
  const [selectedDdl, setSelectedDdl] = useState<Set<string>>(() => new Set());
  const sourceNames = useMemo(
    () => [...new Set((data ?? []).map((release) => release.source_name))],
    [data],
  );
  const currentSource = sourceNames.includes(activeSource) ? activeSource : "all";
  const visibleReleases = useMemo(
    () => (data ?? []).filter((release) => currentSource === "all" || release.source_name === currentSource),
    [data, currentSource],
  );
  const ddlSelectable = visibleReleases.filter((release) => release.kind === "ddl");
  const releaseKey = (release: Release) =>
    `${release.kind}:${release.source_name}:${release.external_id || release.magnet}:${release.issue_number ?? ""}:${release.issue_end ?? ""}`;
  const selectedVisibleDdl = ddlSelectable.filter((release) =>
    selectedDdl.has(releaseKey(release)),
  );
  const allVisibleDdlSelected =
    ddlSelectable.length > 0 && selectedVisibleDdl.length === ddlSelectable.length;

  const grabRelease = (release: Release) =>
    api.post("/queue/grab", release.kind === "ddl"
      ? {
          issue_id: issueId,
          series_id: seriesId,
          source_name: release.source_name,
          external_id: release.external_id,
          title: release.title,
        }
      : { series_id: seriesId, issue_id: issueId, source_name: release.source_name, magnet: release.magnet, title: release.title });

  const grab = useMutation({
    mutationFn: grabRelease,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["queue"] });
      queryClient.invalidateQueries({ queryKey: ["history"] });
      onGrabbed?.(1);
      onClose();
    },
  });

  const grabSelected = useMutation({
    mutationFn: async (releases: Release[]) => {
      let accepted = 0;
      for (const release of releases) {
        try {
          await grabRelease(release);
        } catch (error) {
          throw new Error(`Queued ${accepted} of ${releases.length}. ${release.title} — ${(error as Error).message}`);
        }
        accepted++;
        setSelectedDdl((current) => {
          const next = new Set(current);
          next.delete(releaseKey(release));
          return next;
        });
      }
    },
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: ["queue"] });
      queryClient.invalidateQueries({ queryKey: ["history"] });
    },
    onSuccess: (_, releases) => {
      onGrabbed?.(releases.length);
      onClose();
    },
  });

  const toggleDdl = (release: Release) => {
    const key = releaseKey(release);
    setSelectedDdl((current) => {
      const next = new Set(current);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  const toggleAllVisibleDdl = () => {
    setSelectedDdl((current) => {
      const next = new Set(current);
      for (const release of ddlSelectable) {
        const key = releaseKey(release);
        if (allVisibleDdlSelected) next.delete(key);
        else next.add(key);
      }
      return next;
    });
  };

  return (
    <Modal title={`Search — ${title}`} onClose={onClose}>
      <form className="form-row" onSubmit={(event) => {
        event.preventDefault();
        if (query.trim() === submittedQuery) refetch();
        else {
          setShowOtherYears(false);
          setSelectedDdl(new Set());
          setActiveSource("");
          setSubmittedQuery(query.trim());
        }
      }}>
        <input type="text" aria-label="Search query" placeholder="Automatic query (or enter your own)" value={query} onChange={(event) => setQuery(event.target.value)} />
        <button className="btn" type="submit">Search</button>
      </form>
      {result?.warnings.map((warning) => <div className="error-banner" role="status" key={warning}>{warning} <button className="btn sm" onClick={() => refetch()}>Retry search</button></div>)}
      {otherYears > 0 && <label className="editor-checkbox">
        <input type="checkbox" checked={showOtherYears} onChange={(event) => setShowOtherYears(event.target.checked)} />
        Show releases outside this run’s dates ({otherYears})
      </label>}
      {isLoading ? (
        <Spinner />
      ) : isError ? (
        <QueryError error={error} retry={() => refetch()} />
      ) : !data || data.length === 0 ? (
        <p style={{ color: "var(--text-dim)" }}>
          {otherYears ? "Only releases outside this run’s dates were found." : "No matching releases found from the sources that responded."}
        </p>
      ) : (
        <>
          {grab.isError && <div className="error-banner" role="alert">{(grab.error as Error).message}</div>}
          {grabSelected.isError && (
            <div className="error-banner" role="alert">{(grabSelected.error as Error).message}</div>
          )}
          <div className="source-tabs">
            <button className={`source-tab${currentSource === "all" ? " active" : ""}`} onClick={() => setActiveSource("all")}>All sources</button>
            {sourceNames.map((source) => {
              const sourceCount = (data ?? []).filter((release) => release.source_name === source).length;
              return (
                <button
                  className={`source-tab${source === currentSource ? " active" : ""}`}
                  key={source}
                  onClick={() => setActiveSource(source)}
                >
                  {sourceLabel(source)}
                  <span>{sourceCount}</span>
                </button>
              );
            })}
          </div>
          {ddlSelectable.length > 0 && (
            <div className="release-actions">
              <button className="btn sm" disabled={grabSelected.isPending} onClick={toggleAllVisibleDdl}>
                {allVisibleDdlSelected ? "Clear selected" : "Select all"}
              </button>
              <span>{selectedVisibleDdl.length} selected</span>
              <button
                className="btn primary sm"
                disabled={selectedVisibleDdl.length === 0 || grabSelected.isPending || grab.isPending}
                onClick={() => grabSelected.mutate(selectedVisibleDdl)}
              >
                {grabSelected.isPending ? "Grabbing..." : "Grab selected"}
              </button>
            </div>
          )}
          <DataTable className="card-table release-table">
            <thead>
              <tr>
                {ddlSelectable.length > 0 && <th style={{ width: 42 }}></th>}
                <th>Title</th>
                <th>Size</th>
                <th>Year / Peers</th>
                <th></th>
              </tr>
            </thead>
            <tbody>
              {visibleReleases.map((r, i) => (
                <tr key={`${r.source_name}-${r.external_id || r.magnet || i}`}>
                  {ddlSelectable.length > 0 && (
                    <td className="cell-select">
                      {r.kind === "ddl" && (
                        <input
                          type="checkbox"
                          aria-label={`Select ${r.title}`}
                          disabled={grabSelected.isPending}
                          checked={selectedDdl.has(releaseKey(r))}
                          onChange={() => toggleDdl(r)}
                        />
                      )}
                    </td>
                  )}
                  <td className="cell-rtitle">
                    {r.url ? (
                      <a href={r.url} target="_blank" rel="noreferrer" style={{ color: "var(--info)" }}>
                        {r.title}
                      </a>
                    ) : (
                      r.title
                    )}
                    <span className="tag">{sourceLabel(r.source_name)}</span>
                    {r.outside_run && <span className="pill orange">Outside run dates</span>}
                    {r.issue_end != null && r.issue_number != null && (
                      <span className="tag" title="One file covering multiple issues">
                        covers #{r.issue_number}–{r.issue_end}
                      </span>
                    )}
                    {r.issue_number == null && r.volume_number != null && (
                      <span className="tag" title="Collected edition (TPB)">TPB</span>
                    )}
                  </td>
                  <td className="cell-size">{r.kind === "torrent" ? formatBytes(r.size_bytes) : r.size_text || "—"}</td>
                  <td className="cell-peers">{r.kind === "torrent" ? `${r.seeders}/${r.leechers}` : r.year_span?.join("–") ?? r.year ?? "—"}</td>
                  <td className="cell-grab">
                    <button
                      className="btn icon-btn"
                      title="Grab"
                      aria-label="Grab"
                      disabled={grab.isPending || grabSelected.isPending}
                      onClick={() => grab.mutate(r)}
                    >
                      {grab.isPending && grab.variables === r ? "Queuing…" : <Icon name="download" />}
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </DataTable>
        </>
      )}
    </Modal>
  );
}

function TorrentSearchOptions({ series, onChanged }: { series: SeriesDetailType; onChanged: () => void }) {
  const [title, setTitle] = useState(series.search_title ?? "");
  const [templates, setTemplates] = useState(series.search_templates ?? "");
  const save = useMutation({
    mutationFn: () => api.put(`/series/${series.id}`, { search_title: title, search_templates: templates }),
    onSuccess: onChanged,
  });
  return <section className="automation-section">
    <h3>Torrent search options</h3>
    <div className="form-row"><label htmlFor="search-title">Search title</label><input type="text" id="search-title" placeholder={series.title} value={title} onChange={(e) => setTitle(e.target.value)} /></div>
    <div className="form-row"><label htmlFor="search-templates">Query templates</label><textarea id="search-templates" placeholder="Use the templates from Settings" value={templates} onChange={(e) => setTemplates(e.target.value)} /></div>
    <p className="section-hint">One variant per line, tried until results are found. Tokens: {"{series}, {issue}, {year}"}. Example: {"{series} T{issue:02d}"}. Leave blank to use Settings.</p>
    {save.isError && <div className="error-banner">{(save.error as Error).message}</div>}
    {save.isSuccess && <span role="status">Saved </span>}
    <button className="btn sm" disabled={save.isPending} onClick={() => save.mutate()}>Save search options</button>
  </section>;
}

function groupByVolume(issues: Issue[]): { volume: number | null; issues: Issue[] }[] {
  const byVolume = new Map<number | null, Issue[]>();
  for (const ch of issues) {
    const key = ch.volume;
    if (!byVolume.has(key)) byVolume.set(key, []);
    byVolume.get(key)!.push(ch);
  }
  // volume-less issues first (usually the newest, not yet collected),
  // then volumes descending — like Sonarr's latest-season-on-top
  return [...byVolume.entries()]
    .sort(([a], [b]) => (a === null ? -1 : b === null ? 1 : b - a))
    .map(([volume, chs]) => ({ volume, issues: chs.sort((a, b) => b.number - a.number) }));
}

export default function SeriesDetail() {
  const { id } = useParams();
  const seriesId = Number(id);
  const location = useLocation();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const locationState = location.state as SeriesLocationState | null;
  const [search, setSearch] = useState<{ issueId?: number; title: string } | null>(null);
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});
  const [revealed, setRevealed] = useState<Record<string, boolean>>({});
  const toggleReveal = (k: string) => setRevealed((r) => ({ ...r, [k]: !r[k] }));
  const [showFolders, setShowFolders] = useState(false);
  const [showRename, setShowRename] = useState(false);
  const [showFiles, setShowFiles] = useState(() => new URLSearchParams(location.search).get("files") === "1");
  const [showSources, setShowSources] = useState(false);
  const [showAutomation, setShowAutomation] = useState(false);
  const [showCleanup, setShowCleanup] = useState(false);
  const [scanResult, setScanResult] = useState<ScanResult | null>(null);
  const [workNotice, setWorkNotice] = useState<string | null>(null);
  // A search/refresh started here: its outcome is shown once the job ends.
  const [watchedJob, setWatchedJob] = useState<{ id: number; label: string; seriesId: number } | null>(null);
  const [grabNotice, setGrabNotice] = useState<{ seriesId: number; count: number } | null>(null);
  const [showAddSyncNotice, setShowAddSyncNotice] = useState(false);
  const [issueFilter, setIssueFilter] = useState<"all" | "missing" | "downloaded" | "monitored">("all");

  const showWorkNotice = (message: string, timeout = 9000) => {
    setWorkNotice(message);
    window.setTimeout(
      () => setWorkNotice((current) => (current === message ? null : current)),
      timeout,
    );
  };

  const { data: series, isLoading, isError, error, refetch } = useQuery({
    queryKey: ["series", seriesId],
    queryFn: () => api.get<SeriesDetailType>(`/series/${seriesId}`),
    refetchInterval: 10000,
  });

  const { data: queue } = useQuery({
    queryKey: ["queue"],
    queryFn: () => api.get<QueueItem[]>("/queue"),
    refetchInterval: 2000,
  });
  const { data: recentJobs, error: jobsError } = useQuery({
    queryKey: ["jobs", seriesId],
    queryFn: () => api.get<JobItem[]>(`/jobs?series_id=${seriesId}&limit=10`),
    refetchInterval: 2000,
  });
  const jobs = recentJobs?.filter((job) => job.status === "queued" || job.status === "running");
  const finishedJob = watchedJob?.seriesId === seriesId
    ? recentJobs?.find((job) => job.id === watchedJob.id && (job.status === "done" || job.status === "failed"))
    : undefined;
  const waitingForJob = watchedJob?.seriesId === seriesId && !finishedJob && !jobsError && Boolean(workNotice);
  const seriesBusy = Boolean(jobs?.length || waitingForJob);
  useEffect(() => {
    if (!finishedJob) return;
    setWorkNotice(null);
    queryClient.invalidateQueries({ queryKey: ["series"] });
    queryClient.invalidateQueries({ queryKey: ["wanted"] });
    queryClient.invalidateQueries({ queryKey: ["queue"] });
  }, [finishedJob?.id, queryClient]);

  useEffect(() => {
    setShowAddSyncNotice(Boolean(locationState?.addedSeries));
  }, [location.key, locationState?.addedSeries]);

  useEffect(() => {
    if (!showAddSyncNotice || !series) return;
    if (series.issues.length > 0) {
      setShowAddSyncNotice(false);
      return;
    }

    const addedAt = locationState?.addedAt ?? Date.now();
    const remaining = ADD_SYNC_NOTICE_TIMEOUT_MS - (Date.now() - addedAt);
    if (remaining <= 0) {
      setShowAddSyncNotice(false);
      return;
    }

    const timer = window.setTimeout(() => setShowAddSyncNotice(false), remaining);
    return () => window.clearTimeout(timer);
  }, [locationState?.addedAt, series, showAddSyncNotice]);

  const invalidate = () => {
    queryClient.invalidateQueries({ queryKey: ["series", seriesId] });
    queryClient.invalidateQueries({ queryKey: ["series"] });
  };

  const toggleMonitor = useMutation({
    mutationFn: () => api.put(`/series/${seriesId}`, { monitored: !series?.monitored }),
    onSuccess: invalidate,
  });

  const refresh = useMutation({
    mutationFn: () => api.post<{ job_id: number }>(`/series/${seriesId}/refresh`),
    onSuccess: (res) => {
      setWatchedJob({ id: res.job_id, label: "Refresh", seriesId });
      showWorkNotice("Refreshing metadata, source links, and issues…");
      queryClient.invalidateQueries({ queryKey: ["jobs", seriesId] });
    },
  });

  const searchMissing = useMutation({
    mutationFn: () => api.post<{ job_id: number }>(`/series/${seriesId}/search`),
    onSuccess: (res) => {
      setWatchedJob({ id: res.job_id, label: "Search", seriesId });
      showWorkNotice("Searching sources for every missing released issue — grabs land in the queue…");
      queryClient.invalidateQueries({ queryKey: ["jobs", seriesId] });
    },
  });

  const scan = useMutation({
    mutationFn: () => api.post<ScanResult>(`/series/${seriesId}/scan`),
    onMutate: () => setScanResult(null),
    onSuccess: (res) => {
      setScanResult(res);
      invalidate();
    },
  });


  const deleteSeries = useMutation({
    mutationFn: () => api.del(`/series/${seriesId}`),
    onSuccess: () => {
      invalidate();
      navigate("/");
    },
  });

  const toggleIssue = useMutation({
    mutationFn: (args: { issueIds: number[]; monitored: boolean }) =>
      api.put(`/series/${seriesId}/issues/monitor`, {
        issue_ids: args.issueIds,
        monitored: args.monitored,
      }),
    onSuccess: invalidate,
  });

  if (isError) {
    return <><Toolbar title="Series" /><div className="content"><QueryError error={error} retry={() => refetch()} /></div></>;
  }
  if (isLoading || !series) {
    return (
      <>
        <Toolbar title="Series" />
        <Spinner />
      </>
    );
  }

  const hasVolumes = series.issues.some((c) => c.volume !== null);
  const groups = hasVolumes
    ? groupByVolume(series.issues)
    : [{ volume: null, issues: [...series.issues].sort((a, b) => b.number - a.number) }];

  const anyCollapsed = groups.some(group => collapsed[group.volume ?? "none"]);
  const allCollapsed = groups.every(group => collapsed[group.volume ?? "none"]);

  // how many issues share each file — a file used by >1 issue is a
  // whole-volume archive (those issues have no individual file of their own)
  const fileCounts: Record<string, number> = {};
  for (const c of series.issues) {
    if (c.file_path) fileCounts[c.file_path] = (fileCounts[c.file_path] ?? 0) + 1;
  }
  const isVolumeArchive = (path: string) => (fileCounts[path] ?? 0) > 1;

  const activeDownloads = (queue ?? []).filter((item) => item.series_id === seriesId);
  const addSyncNotice =
    showAddSyncNotice && series.issues.length === 0
      ? `Adding series. Pullarr is fetching the issue list, linking sources, and scanning the library${locationState?.searchNow ? " before searching for missing content" : ""}...`
      : null;
  // Persisted jobs provide more specific, live progress. The temporary notice is
  // only a fallback while the newly-created job has not appeared in polling yet.
  const fallbackWorkNotice = jobs?.length ? null : workNotice || addSyncNotice;
  const hasTopBanners =
    Boolean(fallbackWorkNotice || scanResult || finishedJob || grabNotice?.seriesId === seriesId) || activeDownloads.length > 0 || Boolean(jobs?.length);

  const issueRows = (issues: Issue[]) => {
    const filtered = issues.filter((issue) =>
      issueFilter === "all" ? true : issueFilter === "missing" ? !issue.downloaded :
      issueFilter === "downloaded" ? issue.downloaded : issue.monitored
    );
    if (!filtered.length) return <p style={{ color: "var(--text-dim)", padding: 12 }}>No issues match this filter.</p>;
    return (
    <DataTable className="card-table issue-table">
      <thead>
        <tr>
          <th style={{ width: 36 }}></th>
          <th style={{ width: 130 }}>Issue</th>
          <th>Title</th>
          <th style={{ width: 120 }}>Status</th>
          <th style={{ width: 90 }}></th>
        </tr>
      </thead>
      <tbody>
        {filtered.map((ch) => (
          <tr key={ch.id}>
            <td className="cell-monitor">
              <button
                className={`monitor-toggle${ch.monitored ? " on" : ""}`}
                title={ch.monitored ? "Monitored" : "Unmonitored"}
                aria-label={ch.monitored ? "Unmonitor issue" : "Monitor issue"}
                onClick={() =>
                  toggleIssue.mutate({ issueIds: [ch.id], monitored: !ch.monitored })
                }
              >
                <Icon name={ch.monitored ? "bookmark" : "bookmark-off"} />
              </button>
            </td>
            <td className="cell-issue">
              {ch.downloaded && ch.file_path && !isVolumeArchive(ch.file_path) ? (
                <button
                  className="link-text"
                  title="Show filename on disk"
                  onClick={() => toggleReveal(`c${ch.id}`)}
                >
                  {issueLabel(ch.number, ch.volume, ch.display_number)}
                </button>
              ) : (
                issueLabel(ch.number, ch.volume, ch.display_number)
              )}
              {revealed[`c${ch.id}`] && ch.file_path && (
                <div className="filepath">{ch.file_path}</div>
              )}
              {ch.downloaded && ch.file_source && (
                <div className="muted" title={ch.file_download_id ? `Download #${ch.file_download_id}` : undefined}>
                  From {ch.file_source}
                </div>
              )}
            </td>
            <td className="cell-title" style={{ color: ch.title ? "inherit" : "var(--text-faint)" }}>
              {ch.title || "—"}
            </td>
            <td className="cell-status">
              {ch.downloaded ? (
                <span className="pill green" title={ch.file_path}>
                  Downloaded
                </span>
              ) : (
                <span className="pill gray">Missing</span>
              )}
            </td>
            <td className="cell-actions">
              <button
                className="btn icon-btn"
                title="Interactive search"
                aria-label="Interactive search"
                onClick={() =>
                  setSearch({
                    issueId: ch.id,
                    title: `${series.title} ${issueLabel(ch.number, ch.volume, ch.display_number)}`,
                  })
                }
              >
                <Icon name="search" />
              </button>
            </td>
          </tr>
        ))}
      </tbody>
    </DataTable>
    );
  };

  return (
    <>
      <Toolbar className="series-toolbar">
        <Link className="series-back" to="/" aria-label="Back to library">
          <Icon name="arrow-left" /> <span>Library</span>
        </Link>
        <button
          className="btn primary"
          title="Search sources now and grab every missing released issue, regardless of monitoring"
          onClick={() => searchMissing.mutate()}
          disabled={searchMissing.isPending || refresh.isPending || seriesBusy}
        >
          <Icon name="search-missing" /> Search missing
        </button>
        <button
          className="btn search-releases"
          aria-label="Search releases"
          title="Browse releases from enabled sources"
          onClick={() => setSearch({ title: `${series.title} (all releases)` })}
        >
          <Icon name="search" /> <span><span>Search </span>releases</span>
        </button>
        <SeriesActions
          key={seriesId}
          files={[
            { label: "Browse files", icon: "files", run: () => setShowFiles(true),
              hint: "Browse detected files and manually match them to issues" },
            { label: scan.isPending ? "Scanning…" : "Scan disk", icon: "scan",
              disabled: scan.isPending, run: () => scan.mutate(),
              hint: "Scan this series’ folders and match files on disk" },
            { label: "Rename files", icon: "rename", run: () => setShowRename(true),
              hint: "Preview and apply the configured file naming pattern" },
            { label: "Clean up", icon: "cleanup", run: () => setShowCleanup(true),
              hint: "Find duplicate or orphaned files" },
          ]}
          series={[
            { label: "Refresh metadata", icon: "refresh", disabled: refresh.isPending || searchMissing.isPending || seriesBusy,
              run: () => refresh.mutate(), hint: "Refresh metadata, source links, issues, and library state" },
            { label: "Automation", icon: "settings", run: () => setShowAutomation(true) },
            { label: "Remove series", icon: "close", disabled: deleteSeries.isPending,
              hint: "Remove this series from Pullarr without deleting files",
              run: () => {
                if (confirm(`Remove "${series.title}" from library? Files on disk are kept.`))
                  deleteSeries.mutate();
              } },
          ]}
        />
      </Toolbar>
      <div className="content">
        {grabNotice?.seriesId === seriesId && (
          <div className="activity-banner" role="status">
            <strong>Queued {grabNotice.count} {grabNotice.count === 1 ? "download" : "downloads"}.</strong>
            <Link to="/activity">View progress in Activity</Link>
            <button className="btn sm" onClick={() => setGrabNotice(null)}>Dismiss</button>
          </div>
        )}
        {([
          ["Check job status", jobsError],
          ["Refresh", refresh.error],
          ["Search missing issues", searchMissing.error],
          ["Scan disk", scan.error],
          ["Change series monitoring", toggleMonitor.error],
          ["Change issue monitoring", toggleIssue.error],
          ["Remove series", deleteSeries.error],
        ] as const).map(([action, error]) => error && (
          <div className="error-banner" role="alert" key={action}>
            <strong>{action} failed.</strong> {error.message}
          </div>
        ))}
        {finishedJob && watchedJob && (
          <div className={finishedJob.status === "failed" ? "error-banner job-result" : "activity-banner job-result"} role="status">
            <strong>{watchedJob.label} {finishedJob.status === "failed" ? "failed" : "finished"}.</strong>
            <ul>
              {(finishedJob.status === "failed" ? finishedJob.error : finishedJob.detail)
                .split("; ")
                .filter(Boolean)
                .map((line, index) => <li key={index}>{line}</li>)}
            </ul>
            <button className="btn sm" onClick={() => setWatchedJob(null)}>Dismiss</button>
          </div>
        )}
        {jobs && jobs.length > 0 && jobs.map((job) => (
          <div className="activity-banner" key={job.id}>
            <span className="mini-spinner" />
            <strong>{job.kind.replaceAll("_", " ")}.</strong>
            <span>{job.phase} · {Math.round(job.progress * 100)}%</span>
          </div>
        ))}
        {fallbackWorkNotice && (
          <div className="activity-banner">
            <span className="mini-spinner" />
            <strong>Working.</strong>
            <span>{fallbackWorkNotice}</span>
          </div>
        )}
        {activeDownloads.length > 0 && (
          <div className="activity-banner">
            <span className="mini-spinner" />
            <strong>Pulling issues.</strong>
            {activeDownloads.slice(0, 3).map((item) => (
              <span className="activity-chip" key={item.id} title={item.title || item.series_title}>
                {item.kind} · {item.status} · {Math.round(item.progress * 100)}%
              </span>
            ))}
            {activeDownloads.length > 3 && (
              <span className="activity-chip">+{activeDownloads.length - 3} more</span>
            )}
          </div>
        )}
        {scanResult && (
          <div className="scan-banner" onClick={() => setScanResult(null)}>
            <strong>Scan complete.</strong> {scanResult.matched_issues} issue
            {scanResult.matched_issues === 1 ? "" : "s"} matched
            {scanResult.volume_files > 0 && `, ${scanResult.volume_files} volume file(s)`}
            {scanResult.unmatched.length > 0 &&
              `, ${scanResult.unmatched.length} unmatched`}
            {scanResult.cleared > 0 && `, ${scanResult.cleared} cleared (missing)`}
            {!scanResult.folder_exists && " — folder not found on disk"}
            {scanResult.unmatched.length > 0 && (
              <button className="btn sm" onClick={() => setShowFiles(true)}>
                Review files
              </button>
            )}
          </div>
        )}
        <div className={`series-header${hasTopBanners ? "" : " flush-top"}`}>
          {series.cover_url && <img className="cover" src={series.cover_url} alt="" />}
          <div className="series-info">
            <div className="series-title-block">
              <h2>
                {series.title}{" "}
                {series.year && <span style={{ color: "var(--text-dim)" }}>({series.year})</span>}
              </h2>
              <div className="series-meta">
                <span className={`pill ${statusPill[series.status] ?? "gray"}`}>{series.status}</span>
                {series.publisher && <span>{series.publisher}</span>}
                <span>{series.downloaded_count} of {series.issue_count} issues</span>
                {series.metron_id && <span className="tag">Metron enriched</span>}
              </div>
              <button
                className="btn series-monitor"
                aria-pressed={series.monitored}
                title={series.monitored ? "Stop automatically grabbing new issues" : "Automatically grab new issues"}
                onClick={() => toggleMonitor.mutate()}
                disabled={toggleMonitor.isPending}
              >
                <Icon name={series.monitored ? "bookmark" : "bookmark-off"} />
                {series.monitored ? "Monitored" : "Unmonitored"}
              </button>
            </div>
            {series.genres && <div className="series-genres">
              {series.genres.split(",").filter(Boolean).map((genre) => (
                <span className="tag" key={genre}>{genre}</span>
              ))}
            </div>}
            <SeriesDescription description={series.description} />
            <div className="series-links">
              {series.source_links.map((sl) => (
                <span className="tag" key={sl.id} title={sl.external_title}>
                  <Icon name="link" /> {sourceLabel(sl.source_name)}
                </span>
              ))}
              <button className="btn sm" onClick={() => setShowSources(true)}>
                {series.source_links.length ? "Edit sources" : "Add sources"}
              </button>
              <button className="btn sm" aria-expanded={showFolders} onClick={() => setShowFolders(!showFolders)}>
                <Icon name="folder" size={16} /> Folders
              </button>
            </div>
            {showFolders && <FoldersPanel seriesId={seriesId} onChanged={invalidate} />}
          </div>
        </div>

        {series.issues.length > 0 && (
          <div className="table-actions issue-filters">
            <h3>Issues</h3>
            <span>{series.issue_count - series.downloaded_count} missing</span>
            <select
              aria-label="Filter issues"
              value={issueFilter}
              onChange={(event) => setIssueFilter(event.target.value as typeof issueFilter)}
            >
              <option value="all">All issues</option>
              <option value="missing">Missing</option>
              <option value="downloaded">Downloaded</option>
              <option value="monitored">Monitored</option>
            </select>
            {hasVolumes && !allCollapsed && (
              <button className="btn" onClick={() => setCollapsed(Object.fromEntries(
                groups.map(group => [group.volume ?? "none", true]),
              ))}>Collapse all</button>
            )}
            {hasVolumes && anyCollapsed && (
              <button className="btn" onClick={() => setCollapsed({})}>Expand all</button>
            )}
          </div>
        )}

        {series.issues.length === 0 ? (
          <p style={{ color: "var(--text-dim)" }}>
            No issues found yet — sources may still be syncing. Use More → Refresh metadata to retry.
          </p>
        ) : !hasVolumes ? (
          issueRows(groups[0].issues)
        ) : (
          groups.map(({ volume, issues }) => {
            const key = volume === null ? "none" : String(volume);
            const isCollapsed = collapsed[key] ?? false;
            const downloaded = issues.filter((c) => c.downloaded).length;
            const allMonitored = issues.every((c) => c.monitored);
            // the single archive file backing this volume, if it is one
            const files = new Set(
              issues.filter((c) => c.downloaded && c.file_path).map((c) => c.file_path),
            );
            const archiveFile =
              files.size === 1 && isVolumeArchive([...files][0]) ? [...files][0] : null;
            return (
              <div className="volume-group" key={key}>
                <div
                  className="volume-header"
                  onClick={() => setCollapsed({ ...collapsed, [key]: !isCollapsed })}
                >
                  <span className="chevron"><Icon name={isCollapsed ? "chevron-right" : "chevron-down"} size={16} /></span>
                  <button
                    className={`monitor-toggle${allMonitored ? " on" : ""}`}
                    title={allMonitored ? "Unmonitor this volume" : "Monitor this volume"}
                    aria-label={allMonitored ? "Unmonitor this volume" : "Monitor this volume"}
                    onClick={(e) => {
                      e.stopPropagation();
                      toggleIssue.mutate({
                        issueIds: issues.map((c) => c.id),
                        monitored: !allMonitored,
                      });
                    }}
                  >
                    <Icon name={allMonitored ? "bookmark" : "bookmark-off"} />
                  </button>
                  {archiveFile ? (
                    <h4
                      className="link-text"
                      title="Show volume filename on disk"
                      onClick={(e) => {
                        e.stopPropagation();
                        toggleReveal(`v${key}`);
                      }}
                    >
                      Volume {volume}
                    </h4>
                  ) : (
                    <h4>{volume === null ? "Issues without volume" : `Volume ${volume}`}</h4>
                  )}
                  <span
                    className={`pill ${downloaded === issues.length ? "green" : "gray"}`}
                  >
                    {downloaded} / {issues.length}
                  </span>
                </div>
                {revealed[`v${key}`] && archiveFile && (
                  <div className="filepath volume-filepath">{archiveFile}</div>
                )}
                {!isCollapsed && issueRows(issues)}
              </div>
            );
          })
        )}
      </div>

      {search && (
        <InteractiveSearch
          seriesId={seriesId}
          issueId={search.issueId}
          title={search.title}
          onClose={() => setSearch(null)}
          onGrabbed={(count) => setGrabNotice({ seriesId, count })}
        />
      )}
      {showAutomation && <Modal title="Series automation" onClose={() => setShowAutomation(false)}>
        <SeriesMonitoring series={series} onChanged={invalidate} />
        <TorrentSearchOptions key={series.id} series={series} onChanged={invalidate} />
      </Modal>}
      {showRename && (
        <RenameModal seriesId={seriesId} onClose={() => setShowRename(false)} onDone={invalidate} />
      )}
      {showFiles && (
        <FilesModal
          seriesId={seriesId}
          issues={series.issues}
          onClose={() => setShowFiles(false)}
          onChanged={invalidate}
        />
      )}
      {showSources && (
        <SourcesModal
          seriesId={seriesId}
          links={series.source_links}
          onClose={() => setShowSources(false)}
          onChanged={invalidate}
        />
      )}
      {showCleanup && (
        <CleanupModal
          seriesId={seriesId}
          onClose={() => setShowCleanup(false)}
          onDone={invalidate}
        />
      )}
    </>
  );
}
