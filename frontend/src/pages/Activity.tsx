import { PageControls, PAGE_SIZE } from "../components/PageControls";
import { MonitorHistory, MonitorPreview } from "../components/MonitorRuns";
import DataTable from "../components/DataTable";
import { Icon } from "../components/Icon";
import { useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import { nameSources, sourceLabel } from "../sources";
import type { HistoryItem, JobItem, QueueItem } from "../api/types";
import { EmptyState, QueryError, Spinner, statusPill, Toolbar } from "../components/common";

function RetryStatus({ item }: { item: QueueItem }) {
  const seconds = item.next_retry_at ? Math.max(0, Math.ceil((Date.parse(item.next_retry_at) - Date.now()) / 1000)) : null;
  return <div className="filepath">
    {item.attempt_count > 0 && `Attempt ${item.attempt_count}`}
    {seconds !== null && ` · ${seconds > 0 ? `Retry in ${Math.ceil(seconds / 60)}m` : "Retry ready"}`}
  </div>;
}

function confirmRemoval(items: QueueItem[]) {
  const activeTorrents = items.filter((item) => item.kind === "torrent" && item.status !== "needs_attention");
  if (!activeTorrents.length) return true;
  const target = items.length === 1 ? items[0].title || items[0].series_title : `${items.length} downloads`;
  return window.confirm(`Remove ${target}? This also asks the torrent client to delete the downloaded data for ${activeTorrents.length} active torrent(s).`);
}

function Queue() {
  const queryClient = useQueryClient();
  const [selected, setSelected] = useState<Set<number>>(() => new Set());
  const { data, isLoading, isError, error, refetch } = useQuery({
    queryKey: ["queue"],
    queryFn: () => api.get<QueueItem[]>("/queue"),
    refetchInterval: 2000,
  });

  const remove = useMutation({
    mutationFn: (id: number) => api.del(`/queue/${id}`),
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: ["queue"] });
      queryClient.invalidateQueries({ queryKey: ["history"] });
    },
  });

  const resolve = useMutation({
    mutationFn: (id: number) => api.post(`/queue/${id}/resolve`),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["queue"] });
      queryClient.invalidateQueries({ queryKey: ["history"] });
    },
  });

  const removeSelected = useMutation({
    mutationFn: (ids: number[]) => api.post("/queue/remove", { ids }),
    onSuccess: () => {
      setSelected(new Set());
    },
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: ["queue"] });
      queryClient.invalidateQueries({ queryKey: ["history"] });
    },
  });

  if (isLoading) return <Spinner />;
  if (isError) return <QueryError error={error} retry={() => refetch()} />;
  if (!data || data.length === 0)
    return <EmptyState icon={<Icon name="activity" size={44} />} title="Queue is empty" hint="Grabbed releases will appear here." />;

  const selectedVisible = data.filter((item) => selected.has(item.id));
  const allSelected = selectedVisible.length === data.length;

  const toggle = (id: number) => {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  return (
    <>
      {(remove.isError || removeSelected.isError || resolve.isError) && <div className="error-banner" role="alert">{String(remove.error || removeSelected.error || resolve.error)}</div>}
      <div className="table-actions" style={{ display: "flex", alignItems: "center", gap: 12, marginBottom: 10 }}>
        <button
          className="btn"
          onClick={() => setSelected(allSelected ? new Set() : new Set(data.map((i) => i.id)))}
        >
          {allSelected ? "Clear selected" : "Select all"}
        </button>
        <span>{selectedVisible.length} selected</span>
        <button
          className="btn danger"
          disabled={selectedVisible.length === 0 || removeSelected.isPending}
          onClick={() => {
            if (confirmRemoval(selectedVisible)) removeSelected.mutate(selectedVisible.map((item) => item.id));
          }}
        >
          {removeSelected.isPending ? "Removing..." : "Remove selected"}
        </button>
      </div>
      <DataTable className="card-table queue-table">
        <thead>
          <tr>
            <th style={{ width: 34 }}>
              <input
                type="checkbox"
                aria-label="Select all downloads"
                checked={allSelected}
                onChange={() => setSelected(allSelected ? new Set() : new Set(data.map((i) => i.id)))}
              />
            </th>
            <th>Title</th>
            <th style={{ width: 110 }}>Source</th>
            <th style={{ width: 90 }}>Type</th>
            <th style={{ width: 110 }}>Status</th>
            <th style={{ width: 180 }}>Progress</th>
            <th style={{ width: 60 }}></th>
          </tr>
        </thead>
        <tbody>
          {data.map((item) => (
            <tr key={item.id}>
              <td className="cell-select">
                <input
                  type="checkbox"
                  aria-label={`Select ${item.title || item.series_title}`}
                  checked={selected.has(item.id)}
                  onChange={() => toggle(item.id)}
                />
              </td>
              <td className="cell-qtitle">
                {item.series_id ? <Link to={`/series/${item.series_id}`}>{item.title || item.series_title}</Link> : item.title || item.series_title}
                {item.status === "needs_attention" && <div className="filepath">Map the downloaded files, then mark this item resolved.</div>}
                {item.error && <div className="filepath">{nameSources(item.error)}</div>}
              </td>
              <td className="cell-source">{sourceLabel(item.source_name)}</td>
              <td className="cell-type">
                <span className={`pill ${item.kind === "torrent" ? "orange" : "blue"}`}>
                  {item.kind === "torrent" && item.torrent_client === "transmission" ? "Transmission" : item.kind}
                </span>
              </td>
              <td className="cell-status">
                <span className={`pill ${statusPill[item.status] ?? "gray"}`}>{item.status}</span>
              </td>
              <td className="cell-progress">
                <RetryStatus item={item} />
                <div className="progress-bar">
                  <div style={{ width: `${Math.round(item.progress * 100)}%` }} />
                  <span>{Math.round(item.progress * 100)}%</span>
                </div>
              </td>
              <td className="cell-remove">
                <button
                  className="btn icon-btn"
                  title="Remove"
                  aria-label={`Remove ${item.title || item.series_title}`}
                  disabled={remove.isPending}
                  onClick={() => { if (confirmRemoval([item])) remove.mutate(item.id); }}
                >
                  X
                </button>
                {item.status === "needs_attention" && <>
                  {item.series_id && <Link className="btn sm" to={`/series/${item.series_id}?files=1`}>Map files</Link>}
                  <button className="btn sm" disabled={resolve.isPending} onClick={() => resolve.mutate(item.id)}>Mark resolved</button>
                </>}
              </td>
            </tr>
          ))}
        </tbody>
      </DataTable>
    </>
  );
}

function History() {
  const [eventFilter, setEventFilter] = useState("");
  const [offset, setOffset] = useState(0);
  const { data, isLoading, isError, error, refetch, isFetching } = useQuery({
    queryKey: ["history", eventFilter, offset],
    queryFn: () => api.get<HistoryItem[]>(`/history?limit=${PAGE_SIZE + 1}&offset=${offset}${eventFilter ? `&event=${eventFilter}` : ""}`),
    refetchInterval: 5000,
  });
  const items = data?.slice(0, PAGE_SIZE) ?? [];
  return <>
    <div className="table-actions issue-filters">
      {["", "failed", "retrying", "imported", "needs_attention", "resolved"].map((value) => (
        <button key={value || "all"} className={`btn sm${eventFilter === value ? " primary" : ""}`} onClick={() => { setEventFilter(value); setOffset(0); }}>{value ? value.replaceAll("_", " ") : "all"}</button>
      ))}
    </div>
    {isLoading ? <Spinner /> : isError ? <QueryError error={error} retry={() => refetch()} /> : !items.length ? <>
      <EmptyState icon={<Icon name="history" size={44} />} title={eventFilter ? "No events match this filter" : offset ? "No more history" : "No history yet"} />
      {eventFilter && <button className="btn" onClick={() => { setEventFilter(""); setOffset(0); }}>Clear filter</button>}
    </> : <DataTable className="card-table history-table">
      <thead><tr><th>Event</th><th>Series</th><th>Detail</th><th>Source</th><th>Date</th></tr></thead>
      <tbody>{items.map((ev) => <tr key={ev.id}>
        <td className="cell-event"><span className={`pill ${statusPill[ev.event] ?? "gray"}`}>{ev.event}</span></td>
        <td className="cell-series">{ev.series_id ? <Link to={`/series/${ev.series_id}`}>{ev.series_title}</Link> : ev.series_title}</td>
        <td className="cell-detail" style={{ color: "var(--text-dim)", overflowWrap: "anywhere" }}>{nameSources(ev.detail)}</td>
        <td className="cell-source">{sourceLabel(ev.source_name)}</td><td className="cell-date">{new Date(ev.created_at).toLocaleString()}</td>
      </tr>)}</tbody>
    </DataTable>}
    <PageControls offset={offset} next={(data?.length ?? 0) > PAGE_SIZE} pending={isFetching} setOffset={setOffset} />
  </>;
}

function FailedDownloads() {
  const queryClient = useQueryClient();
  const [offset, setOffset] = useState(0);
  const { data, isLoading, isError, error, refetch } = useQuery({
    queryKey: ["queue", "failed", offset],
    queryFn: () => api.get<QueueItem[]>(`/queue/failed?limit=${PAGE_SIZE + 1}&offset=${offset}`),
    refetchInterval: 10000,
  });
  const retry = useMutation({
    mutationFn: (id: number) => api.post(`/queue/${id}/retry`),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["queue"] });
      queryClient.invalidateQueries({ queryKey: ["queue", "failed"] });
    },
  });
  const block = useMutation({
    mutationFn: (id: number) => api.post(`/queue/${id}/block`),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["queue", "failed"] }),
  });
  if (isLoading) return <Spinner />;
  if (isError) return <QueryError error={error} retry={() => refetch()} />;
  if (!data?.length) return <><EmptyState icon={<Icon name="check" size={44} />} title={offset ? "No more failed downloads" : "No failed downloads"} /><PageControls offset={offset} next={false} pending={false} setOffset={setOffset} /></>;
  return (
    <>{(retry.isError || block.isError) && <div className="error-banner">{String((retry.error || block.error) as Error)}</div>}<DataTable className="failed-table">
      <thead><tr><th>Release</th><th>Failure</th><th>Attempts</th><th>Date</th><th></th></tr></thead>
      <tbody>{data.slice(0, PAGE_SIZE).map((item) => (
        <tr key={item.id}>
          <td>{item.title || item.series_title}<div className="filepath">{sourceLabel(item.source_name)}</div></td>
          <td><span className="pill red">{item.error_code || "failed"}</span> {item.error}</td>
          <td>{item.attempt_count}</td>
          <td>{new Date(item.created_at).toLocaleString()}</td>
          <td style={{ whiteSpace: "nowrap" }}>
            <button className="btn sm" disabled={retry.isPending} title="Retry download" aria-label={`Retry ${item.title || item.series_title}`} onClick={() => retry.mutate(item.id)}>Retry</button>{" "}
            <button className="btn sm" disabled={item.blocked || block.isPending} onClick={() => block.mutate(item.id)} title="Exclude this release only; other releases remain eligible">{item.blocked ? "Release blocked" : "Block release"}</button>
          </td>
        </tr>
      ))}</tbody>
    </DataTable><PageControls offset={offset} next={data.length > PAGE_SIZE} pending={retry.isPending || block.isPending} setOffset={setOffset} /></>
  );
}

const schedules = {
  monitor: ["Series monitor", "Refreshes metadata when due, scans folders and searches for missing monitored issues."],
  direct_queue: ["Direct downloads", "Processes queued downloads and retries one release at a time."],
  torrent_sync: ["Torrent sync", "Checks enabled clients and imports completed transfers."],
  prowlarr_sync: ["Prowlarr sync", "Copies new, renamed and removed indexers from Prowlarr."],
  quarantine_cleanup: ["Quarantine cleanup", "Deletes inactive downloads after the retention period in Sources."],
};

type ScheduledTask = {
  id: keyof typeof schedules;
  running: boolean;
  interval_seconds: number;
  next_run_at: string | null;
  started_at: string | null;
  finished_at: string | null;
  outcome: string;
  detail: string;
};

function interval(seconds: number) {
  if (seconds % 3600 === 0) return seconds === 3600 ? "Hourly" : `Every ${seconds / 3600} hours`;
  if (seconds % 60 === 0) return `Every ${seconds / 60} min`;
  return `Every ${seconds} sec`;
}

function Schedule() {
  const { data, isLoading, isError, error, refetch } = useQuery({
    queryKey: ["schedule"],
    queryFn: () => api.get<ScheduledTask[]>("/system/schedule"),
    refetchInterval: 5000,
  });
  if (isLoading) return <Spinner />;
  if (isError) return <QueryError error={error} retry={() => refetch()} />;
  return (
    <section className="schedule" aria-labelledby="schedule-title">
      <h2 id="schedule-title">Scheduled tasks</h2>
      <p>Latest checks since startup. Individual downloads appear in Queue, Failed and History. <Link to="/settings#automation">Automation settings</Link></p>
      {!data?.length ? <div role="alert">Scheduler is offline.</div> :
        <DataTable className="schedule-table">
          <thead><tr><th>Task</th><th>Schedule</th><th>Last check</th><th>Next check</th></tr></thead>
          <tbody>{data.map((task) => {
            const [title, description] = schedules[task.id] ?? [task.id, ""];
            const status = task.running ? "running" : task.outcome;
            const time = task.running ? task.started_at : task.finished_at;
            return <tr key={task.id}>
              <td><strong>{title}</strong><div className="schedule-note">{description}</div></td>
              <td>{interval(task.interval_seconds)}</td>
              <td>
                {status && <span className={`pill ${statusPill[status] ?? "gray"}`}>{status}</span>}{" "}
                {time ? new Date(time).toLocaleString() : "No checks yet"}
                {task.detail && <div className="schedule-note">{nameSources(task.detail)}</div>}
              </td>
              <td>{task.next_run_at ? new Date(task.next_run_at).toLocaleString() : <span className="pill gray">Paused</span>}</td>
            </tr>;
          })}</tbody>
        </DataTable>}
    </section>
  );
}

function Jobs() {
  const { data, isLoading, isError, error, refetch } = useQuery({
    queryKey: ["jobs"],
    queryFn: () => api.get<JobItem[]>("/jobs"),
    refetchInterval: 3000,
  });
  if (isLoading) return <Spinner />;
  if (isError) return <QueryError error={error} retry={() => refetch()} />;
  if (!data?.length) return <EmptyState icon={<Icon name="settings" size={44} />} title="No background jobs yet" />;
  return (
    <DataTable className="jobs-table">
      <thead><tr><th>Job</th><th>Series</th><th>Requested</th><th>Status</th><th>Phase</th><th>Progress</th><th>Detail</th></tr></thead>
      <tbody>{data.map((job) => (
        <tr key={job.id}>
          <td>{job.kind.replaceAll("_", " ")}</td><td>{job.series_id ? <Link to={`/series/${job.series_id}`}>{job.series_title}</Link> : "—"}</td>
          <td>{new Date(job.created_at).toLocaleString()}</td>
          <td><span className={`pill ${statusPill[job.status] ?? "gray"}`}>{job.status}</span></td>
          <td>{job.phase}</td><td>{Math.round(job.progress * 100)}%</td>
          <td style={{ color: job.error ? "var(--danger)" : "var(--text-dim)" }}>{job.error || job.detail || "—"}</td>
        </tr>
      ))}</tbody>
    </DataTable>
  );
}

export default function Activity() {
  const [params, setParams] = useSearchParams();
  const selected = params.get("tab");
  const tab = selected === "failed" || selected === "jobs" || selected === "history" ? selected : "queue";
  const setTab = (tab: string) => setParams(tab === "queue" ? {} : { tab });
  return (
    <>
      <Toolbar title="Activity">
        <button className={`btn${tab === "queue" ? " primary" : ""}`} onClick={() => setTab("queue")}>
          Queue
        </button>
        <button
          className={`btn${tab === "failed" ? " primary" : ""}`}
          onClick={() => setTab("failed")}
        >
          Failed
        </button>
        <button
          className={`btn${tab === "jobs" ? " primary" : ""}`}
          onClick={() => setTab("jobs")}
        >
          Jobs
        </button>
        <button
          className={`btn${tab === "history" ? " primary" : ""}`}
          onClick={() => setTab("history")}
        >
          History
        </button>
      </Toolbar>
      <div className="content">
        {tab === "queue" ? <Queue /> : tab === "failed" ? <FailedDownloads /> : tab === "jobs" ? <><Schedule /><MonitorPreview /><MonitorHistory /><h2 className="jobs-heading">Recent jobs</h2><Jobs /></> : <History />}
      </div>
    </>
  );
}
