import { PageControls, PAGE_SIZE } from "../components/PageControls";
import DataTable from "../components/DataTable";
import { Icon } from "../components/Icon";
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api } from "../api/client";
import type { WantedItem } from "../api/types";
import { issueLabel, EmptyState, QueryError, Spinner, Toolbar } from "../components/common";

export default function Wanted() {
  const [scope, setScope] = useState<"automatic" | "missing" | "future">("automatic");
  const [offset, setOffset] = useState(0);
  const choose = (next: typeof scope) => { setScope(next); setOffset(0); };
  const { data, isLoading, isFetching, isError, error, refetch } = useQuery({
    queryKey: ["wanted", scope, offset],
    queryFn: () => api.get<WantedItem[]>(`/wanted?scope=${scope}&limit=${PAGE_SIZE + 1}&offset=${offset}`),
    refetchInterval: 15000,
  });

  return (
    <>
      <Toolbar title="Wanted">
        <button className={`btn${scope === "automatic" ? " primary" : ""}`} onClick={() => choose("automatic")}>Automatic</button>
        <button className={`btn${scope === "missing" ? " primary" : ""}`} onClick={() => choose("missing")}>All missing</button>
        <button className={`btn${scope === "future" ? " primary" : ""}`} onClick={() => choose("future")}>Upcoming</button>
      </Toolbar>
      <div className="content">
        {isLoading ? (
          <Spinner />
        ) : isError ? (
          <QueryError error={error} retry={() => refetch()} />
        ) : !data || data.length === 0 ? (
          <EmptyState
            icon={<Icon name="check" size={44} />}
            title={offset ? "No more issues" : scope === "automatic" ? "No missing monitored issues" : scope === "future" ? "No upcoming monitored issues" : "No missing issues"}
            hint={!offset && scope === "automatic" ? "All released, monitored issues in monitored series are downloaded." : undefined}
          />
        ) : (
          <DataTable className="card-table wanted-table">
            <thead>
              <tr>
                <th style={{ width: 280 }}>Series</th>
                <th style={{ width: 140 }}>Issue</th>
                <th>Title</th>
                <th style={{ width: 150 }}>{scope === "future" ? "Release" : "Monitoring"}</th>
              </tr>
            </thead>
            <tbody>
              {data.slice(0, PAGE_SIZE).map((w) => (
                <tr key={w.issue_id}>
                  <td className="cell-series">
                    <Link to={`/series/${w.series_id}`} style={{ color: "var(--info)" }}>
                      {w.series_title}
                    </Link>
                  </td>
                  <td className="cell-issue">{issueLabel(w.number, w.volume, w.display_number)}</td>
                  <td className="cell-wtitle" style={{ color: "var(--text-dim)" }}>{w.title || "—"}</td>
                  <td className="cell-status">
                    {scope === "future" ? (
                      w.released_at ? new Date(w.released_at).toLocaleDateString() : "Unknown"
                    ) : (
                      <span className={`pill ${w.series_monitored && w.issue_monitored ? "blue" : "gray"}`}>
                        {w.series_monitored && w.issue_monitored ? "Automatic" : "Unmonitored"}
                      </span>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </DataTable>
        )}
        {(offset > 0 || (data?.length ?? 0) > PAGE_SIZE) &&
          <PageControls offset={offset} next={(data?.length ?? 0) > PAGE_SIZE} pending={isFetching} setOffset={setOffset} />}
      </div>
    </>
  );
}
