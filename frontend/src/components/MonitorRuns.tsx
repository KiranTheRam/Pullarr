import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import { sourceLabel } from "../sources";
import type { MonitorItem, MonitorRun, MonitorRunDetail } from "../api/types";
import DataTable from "./DataTable";
import { QueryError, Spinner, statusPill } from "./common";

const count = (n: number, noun: string) => `${n} ${noun}${n === 1 ? "" : "s"}`;

function issueList(issues: string[]) {
  if (issues.length > 6) return `#${issues[0]} to #${issues[issues.length - 1]} (${issues.length} missing)`;
  return issues.map((issue) => `#${issue}`).join(", ");
}

function Status({ run }: { run: MonitorRun }) {
  return <span className={`pill ${statusPill[run.status] ?? "gray"}`}>{run.status}</span>;
}

function SeriesLink({ item }: { item: MonitorItem }) {
  return <Link to={`/series/${item.series_id}`}>{item.title}</Link>;
}

/** Reasons grouped by series. */
function Reasons({ items, field }: { items: MonitorItem[]; field: "problems" | "notes" }) {
  return <ul className="run-reasons">{items.map((item) =>
    <li key={item.series_id}><SeriesLink item={item} /> — {item[field].join(". ")}</li>)}</ul>;
}

function RunDetail({ run }: { run: MonitorRunDetail }) {
  const grabs = run.items.flatMap((item) => item.grabs.map((grab) => ({ item, grab })));
  const problems = run.items.filter((item) => item.problems.length);
  const notes = run.items.filter((item) => item.notes.length);
  const finished = run.status !== "running";
  return <div className="run-detail">
    {grabs.length > 0 ? <DataTable className="grabs-table">
      <thead><tr><th>Series</th><th>Issues</th><th>Release</th><th>Source</th></tr></thead>
      <tbody>{grabs.map(({ item, grab }, index) => <tr key={index}>
        <td><SeriesLink item={item} /></td>
        <td>{issueList(grab.issues)}</td>
        <td>{grab.title}</td>
        <td>{sourceLabel(grab.source)}{grab.kind === "torrent" ? " (torrent)" : ""}</td>
      </tr>)}</tbody>
    </DataTable> : finished && <p>{run.preview ? "Nothing would be downloaded." : "Nothing was queued."}</p>}
    {problems.length > 0 && <><h3>Problems</h3><Reasons items={problems} field="problems" /></>}
    {notes.length > 0 && <details>
      <summary>Why some issues were not matched ({notes.length} series)</summary>
      <Reasons items={notes} field="notes" />
    </details>}
  </div>;
}

function useRun(id: number | undefined, running: boolean) {
  return useQuery({
    queryKey: ["monitor-run", id],
    queryFn: () => api.get<MonitorRunDetail>(`/system/monitor/runs/${id}`),
    enabled: id !== undefined,
    refetchInterval: running ? 3000 : false,
  });
}

export function MonitorPreview() {
  const queryClient = useQueryClient();
  const { data, isError, error, refetch } = useQuery({
    queryKey: ["monitor-runs", "preview"],
    queryFn: () => api.get<MonitorRun[]>("/system/monitor/runs?preview=true&limit=1"),
    refetchInterval: (query) => query.state.data?.[0]?.status === "running" ? 3000 : 30000,
  });
  const run = data?.[0];
  const running = run?.status === "running";
  const detail = useRun(run?.id, running);
  // The last poll can land just before the final result is saved.
  useEffect(() => {
    if (run && !running) queryClient.invalidateQueries({ queryKey: ["monitor-run", run.id] });
  }, [run?.id, running, queryClient]);
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["monitor-runs", "preview"] });
  const start = useMutation({ mutationFn: () => api.post<MonitorRun>("/system/monitor/preview"), onSettled: refresh });
  const cancel = useMutation({ mutationFn: (id: number) => api.post(`/system/monitor/runs/${id}/cancel`), onSettled: refresh });
  const failure = start.error ?? cancel.error;

  return <section className="schedule" aria-labelledby="preview-title">
    <h2 id="preview-title" className="jobs-heading">Monitor preview</h2>
    <p>Searches your sources and lists what the next series monitor pass would download. Nothing is queued or
      changed, and it works while monitoring is paused. A large library can take a while.</p>
    {running
      ? <button className="btn" disabled={cancel.isPending || cancel.isSuccess && cancel.variables === run.id} onClick={() => cancel.mutate(run.id)}>
          {cancel.isSuccess && cancel.variables === run.id ? "Stopping after this series…" : "Stop preview"}</button>
      : <button className="btn primary" disabled={start.isPending} onClick={() => start.mutate()}>Preview next pass</button>}
    {failure && <div role="alert" className="run-error">{(failure as Error).message}</div>}
    {isError && <QueryError error={error} retry={() => refetch()} />}
    {run && <>
      <p className="run-summary" role="status">
        <Status run={run} /> {running
          ? `${run.checked + run.skipped + run.failed} of ${run.total} series, ${count(run.queued, "download")} so far`
          : `${new Date(run.started_at).toLocaleString()} · ${count(run.queued, "download")} from ${run.checked} series checked`}
        {run.note && <span className="schedule-note">{run.note}</span>}
      </p>
      {detail.data && <RunDetail run={detail.data} />}
      {detail.isError && <QueryError error={detail.error} retry={() => detail.refetch()} />}
    </>}
  </section>;
}

function ExpandedRun({ id, running }: { id: number; running: boolean }) {
  const { data, isLoading, isError, error, refetch } = useRun(id, running);
  if (isLoading) return <Spinner />;
  if (isError) return <QueryError error={error} retry={() => refetch()} />;
  return data ? <RunDetail run={data} /> : null;
}

export function MonitorHistory() {
  const [open, setOpen] = useState<number | null>(null);
  const { data, isLoading, isError, error, refetch } = useQuery({
    queryKey: ["monitor-runs", "history"],
    queryFn: () => api.get<MonitorRun[]>("/system/monitor/runs?limit=50"),
    refetchInterval: 15000,
  });
  return <section className="schedule" aria-labelledby="passes-title">
    <h2 id="passes-title" className="jobs-heading">Monitor history</h2>
    <p>The last 50 passes of the series monitor.</p>
    {isLoading ? <Spinner /> : isError ? <QueryError error={error} retry={() => refetch()} /> :
      !data?.length ? <p>No passes recorded yet.</p> :
      <div className="run-history"><DataTable className="runs-table">
        <thead><tr><th>Started</th><th>Result</th><th>Series</th><th>Downloads queued</th><th>Details</th></tr></thead>
        <tbody>{data.flatMap((run) => {
          const row = <tr key={run.id}>
            <td>{new Date(run.started_at).toLocaleString()}</td>
            <td><Status run={run} />{run.note && <div className="schedule-note">{run.note}</div>}</td>
            <td>{run.checked} checked, {run.skipped} skipped{run.failed > 0 && `, ${run.failed} failed`}{run.warnings > 0 && `, ${run.warnings} with warnings`}</td>
            <td>{run.queued}</td>
            <td>{run.queued + run.failed + run.warnings > 0 ?
              <button className="btn sm" aria-expanded={open === run.id}
                aria-label={`${open === run.id ? "Hide" : "Show"} details for ${new Date(run.started_at).toLocaleString()}`}
                onClick={() => setOpen(open === run.id ? null : run.id)}>{open === run.id ? "Hide" : "Show"}</button> : "—"}</td>
          </tr>;
          return open === run.id
            ? [row, <tr key={`${run.id}-detail`}><td colSpan={5} data-label=""><ExpandedRun id={run.id} running={run.status === "running"} /></td></tr>]
            : [row];
        })}</tbody>
      </DataTable></div>}
  </section>;
}
