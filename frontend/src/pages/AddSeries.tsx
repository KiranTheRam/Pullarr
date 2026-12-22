import { Icon } from "../components/Icon";
import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { api } from "../api/client";
import type { FolderPreview, MetadataResult, MonitorMode, RootFolder } from "../api/types";
import { FolderBrowser } from "../components/FolderBrowser";
import { EmptyState, Modal, QueryError, Spinner, Toggle, Toolbar, statusPill } from "../components/common";

function AddSeriesModal({
  result,
  rootFolders,
  onClose,
}: {
  result: MetadataResult;
  rootFolders: RootFolder[];
  onClose: () => void;
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const [rootFolderId, setRootFolderId] = useState<number>(rootFolders[0].id);
  const [monitored, setMonitored] = useState(true);
  const [monitorMode, setMonitorMode] = useState<MonitorMode>("all");
  const [monitorFrom, setMonitorFrom] = useState("");
  const [searchNow, setSearchNow] = useState(false);
  const [folderName, setFolderName] = useState("");
  const [folderTouched, setFolderTouched] = useState(false);
  const [extraFolders, setExtraFolders] = useState<string[]>([]);
  const [browsing, setBrowsing] = useState<"primary" | "extra" | null>(null);

  const { data: preview, isFetching: previewLoading, error: previewError, refetch: retryPreview } = useQuery({
    queryKey: ["folder-preview", rootFolderId, result.provider_id],
    queryFn: () =>
      api.post<FolderPreview>("/library/folder-preview", {
        root_folder_id: rootFolderId,
        comicvine_id: Number(result.provider_id),
        title: result.title,
        year: result.year,
        alt_titles: result.alt_titles,
      }),
  });

  useEffect(() => {
    if (preview && !folderTouched) setFolderName(preview.folder_name);
  }, [preview, folderTouched]);

  const addMutation = useMutation({
    mutationFn: () =>
      api.post<{ id: number }>("/series", {
        comicvine_id: Number(result.provider_id),
        root_folder_id: rootFolderId,
        monitored,
        monitor_mode: monitorMode,
        monitor_from: monitorMode === "from_issue" ? Number(monitorFrom) : null,
        search_now: searchNow,
        folder_name: folderName.trim(),
        extra_folders: extraFolders,
      }),
    onSuccess: (series) => {
      queryClient.invalidateQueries({ queryKey: ["series"] });
      navigate(`/series/${series.id}`, {
        state: {
          addedSeries: true,
          addedAt: Date.now(),
          searchNow,
        },
      });
    },
  });

  const rootPath = rootFolders.find((rf) => rf.id === rootFolderId)?.path ?? "";
  const usingDetected = !folderTouched && preview?.matched;
  const resolvedFolder = folderName.startsWith("/")
    ? folderName
    : `${rootPath.replace(/\/$/, "")}/${folderName}`;

  return (
    <Modal title={`Add — ${result.title}`} onClose={onClose}>
      <div className="series-meta" style={{ marginBottom: 14 }}>
        {result.status !== "unknown" && <span className={`pill ${statusPill[result.status] ?? "gray"}`}>{result.status}</span>}
        {result.publisher && <span>{result.publisher}</span>}
        {result.year && <span>{result.year}</span>}
        {result.total_issues != null && <span>{result.total_issues} {result.total_issues === 1 ? "issue" : "issues"}</span>}
      </div>

      {rootFolders.length > 1 && (
        <div className="form-row">
          <label htmlFor="add-root">Root folder</label>
          <select
            id="add-root"
            value={rootFolderId}
            onChange={(e) => {
              setRootFolderId(Number(e.target.value));
              setFolderName("");
              setFolderTouched(false);
            }}
          >
            {rootFolders.map((rf) => (
              <option key={rf.id} value={rf.id}>
                {rf.path}
              </option>
            ))}
          </select>
        </div>
      )}

      <div className="form-row">
        <label htmlFor="add-folder">Series folder</label>
        <div style={{ display: "flex", gap: 8, flex: 1 }}>
          <input
            id="add-folder"
            style={{ flex: 1 }}
            value={folderName}
            placeholder={previewLoading ? "Detecting..." : ""}
            onChange={(e) => {
              setFolderName(e.target.value);
              setFolderTouched(true);
            }}
          />
          <button className="btn" type="button" onClick={() => setBrowsing("primary")}>
            Browse...
          </button>
        </div>
      </div>
      {previewError && !folderTouched && <QueryError error={previewError} retry={() => retryPreview()} />}
      <div style={{ color: "var(--text-dim)", fontSize: 13, margin: "-6px 0 12px", overflowWrap: "anywhere" }}>
        {usingDetected
          ? `Existing folder detected: ${preview!.path}`
          : `${resolvedFolder}${preview && !preview.exists && folderName === preview.folder_name ? " (will be created)" : ""}`}
      </div>

      {extraFolders.map((path, i) => (
        <div className="form-row" key={path}>
          <label>{i === 0 ? "Extra folders" : ""}</label>
          <div style={{ display: "flex", gap: 8, flex: 1, alignItems: "center" }}>
            <code style={{ flex: 1, wordBreak: "break-all" }}>{path}</code>
            <button
              className="btn icon-btn"
              type="button"
              title="Remove folder"
              onClick={() => setExtraFolders((prev) => prev.filter((_, j) => j !== i))}
            >
              X
            </button>
          </div>
        </div>
      ))}
      <div className="form-row">
        <label></label>
        <button className="btn" type="button" onClick={() => setBrowsing("extra")}>
          + Add another folder
        </button>
      </div>

      <div className="form-row">
        <label>Monitor</label>
        <Toggle label="Monitor series" on={monitored} onChange={setMonitored} />
        <span style={{ color: "var(--text-faint)", fontSize: 13 }}>
          Grab newly released issues automatically at each monitor interval
        </span>
      </div>

      <div className="form-row">
        <label htmlFor="add-monitor-mode">Automatic grabs</label>
        <select id="add-monitor-mode" value={monitorMode} onChange={(e) => setMonitorMode(e.target.value as MonitorMode)}>
          <option value="all">All released missing issues</option>
          <option value="future">Issues released after the current last issue</option>
          <option value="from_issue">From a chosen issue number</option>
        </select>
        {monitorMode === "from_issue" && <input aria-label="Starting issue number" type="number" min="0.01" step="any" value={monitorFrom} onChange={(e) => setMonitorFrom(e.target.value)} placeholder="Issue #" />}
      </div>

      <div className="form-row">
        <label>Search for missing content</label>
        <Toggle label="Search for missing issues now" on={searchNow} onChange={setSearchNow} />
        <span style={{ color: "var(--text-faint)", fontSize: 13 }}>
          Search GetComics for released missing issues right after the first disk scan
        </span>
      </div>

      {addMutation.isError && (
        <div className="error-banner">{(addMutation.error as Error).message}</div>
      )}

      <div style={{ display: "flex", justifyContent: "flex-end", gap: 8, marginTop: 16 }}>
        <button className="btn" onClick={onClose}>
          Cancel
        </button>
        <button
          className="btn primary"
          disabled={addMutation.isPending || !folderName.trim() || (monitorMode === "from_issue" && !(Number(monitorFrom) > 0))}
          onClick={() => addMutation.mutate()}
        >
          {addMutation.isPending ? "Adding..." : `Add ${result.title}`}
        </button>
      </div>

      {browsing && (
        <FolderBrowser
          onClose={() => setBrowsing(null)}
          onPick={(path) => {
            if (browsing === "primary") {
              setFolderName(path);
              setFolderTouched(true);
            } else if (!extraFolders.includes(path)) {
              setExtraFolders((prev) => [...prev, path]);
            }
            setBrowsing(null);
          }}
        />
      )}
    </Modal>
  );
}

export default function AddSeries() {
  const [params, setParams] = useSearchParams();
  const submitted = params.get("q")?.trim() ?? "";
  const publisher = params.get("publisher") ?? "";
  const year = params.get("year") ?? "";
  const [query, setQuery] = useState(submitted);
  useEffect(() => { setQuery(submitted); }, [submitted]);

  function filter(nextPublisher: string, nextYear: string) {
    setParams({
      q: submitted,
      ...(nextPublisher && { publisher: nextPublisher }),
      ...(nextYear && { year: nextYear }),
    }, { replace: true });
  }
  const [adding, setAdding] = useState<MetadataResult | null>(null);

  const { data: rootFolders, isError: rootsError, error: rootsErrorValue, refetch: refetchRoots } = useQuery({
    queryKey: ["rootfolders"],
    queryFn: () => api.get<RootFolder[]>("/rootfolders"),
  });

  const { data: results, isFetching, isError, error, refetch } = useQuery({
    queryKey: ["series", "metadata-search", submitted],
    queryFn: () => api.get<MetadataResult[]>(`/search/metadata?q=${encodeURIComponent(submitted)}`),
    enabled: submitted.length > 0,
    staleTime: 120_000,
    retry: false,
  });

  const publishers = [...new Set(results?.map((r) => r.publisher).filter(Boolean))].sort();
  const years = [...new Set(results?.flatMap((r) => r.year ? [r.year] : []))].sort((a, b) => b - a);
  const visible = results?.filter((r) =>
    (!publisher || r.publisher === publisher) && (!year || String(r.year) === year)
  );
  const canAdd = !!rootFolders && rootFolders.length > 0;

  return (
    <>
      <Toolbar title="Add New Series"><Link to="/library/import" className="btn">Import folders</Link></Toolbar>
      <div className="content">
        <form
          onSubmit={(e) => {
            e.preventDefault();
            const next = query.trim();
            if (!next) return;
            if (next === submitted) refetch();
            else setParams({ q: next });
          }}
          style={{ display: "flex", gap: 10, marginBottom: 8, maxWidth: 640 }}
        >
          <input
            autoFocus
            type="search"
            aria-label="Search ComicVine"
            style={{ flex: 1, minWidth: 0 }}
            placeholder="Search ComicVine for a comic series..."
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
          <button className="btn primary" type="submit" disabled={!query.trim() || (isFetching && query.trim() === submitted)}>
            Search
          </button>
        </form>
        <p className="section-hint">Use parentheses for a start year, e.g. Batman (2016).</p>
        {results && results.length > 0 && (
          <div className="metadata-filters">
            <span role="status">{visible?.length} of {results.length} results</span>
            {(publishers.length > 1 || publisher) && (
              <select aria-label="Filter by publisher" value={publisher} onChange={(e) => filter(e.target.value, year)}>
                <option value="">All publishers</option>
                {publishers.map((p) => <option key={p}>{p}</option>)}
              </select>
            )}
            {(years.length > 1 || year) && (
              <select aria-label="Filter by start year" value={year} onChange={(e) => filter(publisher, e.target.value)}>
                <option value="">All years</option>
                {years.map((y) => <option key={y}>{y}</option>)}
              </select>
            )}
            {(publisher || year) && <button className="btn sm" onClick={() => filter("", "")}>Clear filters</button>}
          </div>
        )}

        {rootFolders && rootFolders.length === 0 && (
          <div className="error-banner">
            No root folder configured; add one in Settings before adding series.
          </div>
        )}
        {rootsError && <QueryError error={rootsErrorValue} retry={() => refetchRoots()} />}

        {isFetching && !results ? (
          <Spinner />
        ) : isError ? (
          <QueryError error={error} retry={() => refetch()} />
        ) : results && results.length === 0 ? (
          <EmptyState icon={<Icon name="search" size={44} />} title="No results" hint="Try a different title." />
        ) : visible?.length === 0 ? (
          <EmptyState icon={<Icon name="search" size={44} />} title="No results match these filters" hint="Clear the filters to see all results." />
        ) : (
          visible?.map((r) => {
            const title = <>{r.title} {r.year && <span className="search-year">({r.year})</span>}</>;
            return (
              <article className="search-result" key={`${r.provider}:${r.provider_id}`}>
                {r.cover_url && <img src={r.cover_url} loading="lazy" alt="" />}
                <div>
                  <h3>
                    {r.library_id ? (
                      <Link to={`/series/${r.library_id}`}>{title} <span className="pill green">Open in library</span></Link>
                    ) : r.in_library ? (
                      <>{title} <span className="pill green">In library</span></>
                    ) : canAdd ? (
                      <button onClick={() => setAdding(r)}>{title} <span className="search-add">+ Add</span></button>
                    ) : title}
                  </h3>
                  {r.status !== "unknown" && <span className={`pill ${statusPill[r.status] ?? "gray"}`}>{r.status}</span>}
                  {r.publisher && <span className="tag">{r.publisher}</span>}
                  {r.total_issues != null && <span className="tag">{r.total_issues} {r.total_issues === 1 ? "issue" : "issues"}</span>}
                  {r.genres.slice(0, 4).map((g) => <span className="tag" key={g}>{g}</span>)}
                  <div className="desc">{r.description}</div>
                </div>
              </article>
            );
          })
        )}
      </div>

      {adding && rootFolders && rootFolders.length > 0 && (
        <AddSeriesModal
          result={adding}
          rootFolders={rootFolders}
          onClose={() => setAdding(null)}
        />
      )}
    </>
  );
}
