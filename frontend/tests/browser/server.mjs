// Serve the production bundle with deterministic API fixtures, including service-worker requests.
import { createServer } from "node:http";
import { readFile } from "node:fs/promises";
import { resolve, extname } from "node:path";

const title = "Injustice: Gods Among Us — The Complete Collection";
const path = "/comics/" + "LongUnbrokenSeriesFolderName".repeat(5);
const issue = { id: 1, number: 36, display_number: "36", volume: null, title: "Chapter 36: " + "LongTitle".repeat(20), monitored: true, downloaded: false, file_path: "" };
const series = { id: 1, title, year: 2013, cover_url: "/fixture-cover.svg", description: "A digital first series.", status: "finished", publisher: "DC Comics", genres: "Super-Hero", monitored: true, monitor_mode: "all", monitor_from: null, issue_count: 36, downloaded_count: 0, issues: [issue], source_links: [{ id: 1, source_name: "getcomics", external_title: title }], folder_name: path, root_folder_id: 1 };
const download = { id: 1, series_id: 1, series_title: title, title: title.repeat(3), source_name: "getcomics", status: "downloading", kind: "direct", progress: .42, attempt_count: 1, error: "", created_at: "2026-12-02T12:00:00Z" };


const root = resolve("../backend/static");
const mime = { ".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".png": "image/png", ".svg": "image/svg+xml", ".webmanifest": "application/manifest+json" };
createServer(async (request, response) => {
  const url = new URL(request.url, "http://127.0.0.1:4173");
  response.setHeader("Cache-Control", "no-store");
  if (url.pathname === "/fixture-cover.svg") {
    response.setHeader("Content-Type", "image/svg+xml");
    response.end('<svg xmlns="http://www.w3.org/2000/svg" width="208" height="312" viewBox="0 0 208 312"><rect width="208" height="312" fill="#28374d"/><path d="M0 240 208 80v232H0z" fill="#172333"/><text x="104" y="100" text-anchor="middle" fill="#e1e2e6" font-family="sans-serif" font-size="25" font-weight="bold">INJUSTICE</text><text x="104" y="128" text-anchor="middle" fill="#9099a8" font-family="sans-serif" font-size="12">GODS AMONG US</text><text x="104" y="286" text-anchor="middle" fill="#9099a8" font-family="sans-serif" font-size="12">LAYOUT TEST COVER</text></svg>');
    return;
  }
  if (url.pathname === "/initialize.json") {
    response.setHeader("Content-Type", "application/json");
    response.end(JSON.stringify({ apiKey: "", authMode: "external", version: "test" }));
    return;
  }
  if (url.pathname.startsWith("/api/v1/")) {
    const endpoint = url.pathname.replace("/api/v1", "");
    let data = [];
    if (endpoint === "/series") data = [series];
    if (endpoint === "/series/1") data = series;
    if (endpoint === "/series/1/folders") data = [{ id: null, path, resolved: path, primary: true, exists: false }];
    if (endpoint === "/library/folder-preview") data = { folder_name: path, path, exists: false, matched: false };
    if (endpoint === "/rootfolders") data = [{ id: 1, path }];
    if (endpoint === "/wanted") data = [{ ...issue, issue_id: 1, series_id: 1, series_title: title, series_monitored: true, issue_monitored: true }];
    if (endpoint === "/queue" || endpoint === "/queue/failed") data = [download];
    if (endpoint === "/history") data = [{ id: 1, series_id: 1, series_title: title, event: "grabbed", detail: path, source_name: "getcomics", created_at: download.created_at }];
    if (endpoint === "/system/schedule") data = [
      { id: "monitor", interval_seconds: 3600, next_run_at: download.created_at, outcome: "warning", finished_at: download.created_at, detail: "1 checked, 1 failed" },
      { id: "torrent_sync", interval_seconds: 20, next_run_at: null },
    ];
    const run = { id: 2, preview: false, status: "warning", started_at: download.created_at, finished_at: download.created_at, total: 2, checked: 1, skipped: 0, queued: 1, warnings: 0, failed: 1, note: "" };
    const items = [{ series_id: 1, title, grabs: [{ title: title.repeat(3), source: "getcomics", kind: "direct", issues: ["36", "37"] }], problems: ["Library unavailable"], notes: ["getcomics: 14 releases found, none covered the 3 missing issues"] }];
    const preview = { ...run, id: 3, preview: true, note: "1 series will refresh metadata first, so the real pass may find newly listed issues." };
    if (endpoint === "/system/monitor/runs") data = url.searchParams.get("preview") === "true" ? [preview] : [run, { ...run, id: 1, status: "done", queued: 0, failed: 0 }];
    if (endpoint === "/system/monitor/runs/2") data = { ...run, items: items.map((item) => ({ ...item, notes: [] })) };
    if (endpoint === "/system/monitor/runs/3") data = { ...preview, items };
    if (endpoint === "/jobs") data = [{ id: 1, series_id: 1, series_title: title, created_at: download.created_at, kind: "refresh", phase: "metadata", status: "running", progress: .3, detail: path }];
    if (endpoint === "/calendar") data = [{ series_id: 1, series_title: title, issue_id: 1, issue_number: "36", issue_title: issue.title, released_at: new Date().toISOString(), downloaded: false }];
    if (endpoint === "/settings") data = { source_priority: "getcomics", metron_enabled: "false", torznab_indexers: JSON.stringify([{ id: "test", name: "Prowlarr", url: path, api_key: "", categories: "7030", enabled: true, search_type: "search" }]) };
    if (endpoint === "/sources") data = ["getcomics"];
    const store = "https://store.example.org/" + "long-path/".repeat(12) + "index.json";
    const site = { id: "42", name: "Comics from a site with a long name (EN)", enabled: true, auto_link: true, pkg: "ext.a", adult: false, check: { result: "works", detail: "", at: download.created_at }, checking: false, missing: false, update: true, obsolete: false, languages: 3 };
    if (endpoint === "/suwayomi") data = { state: "ready", message: "", version: "v2.4.2373", warning: "", saved_address: false, default_address: true, stores: [{ name: "A store", url: store }],
      sites: [site, { ...site, id: "43", name: "Blocked", enabled: false, check: { ...site.check, result: "cloudflare" } }] };
    if (endpoint === "/suwayomi/extensions") data = { items: [{ pkg: "ext.b", name: "Another comic site", lang: "en", adult: false, added: false }], total: 11, hidden_adult: 1, page: 1, pages: 2, languages: ["en", "fr"] };
    if (endpoint === "/prowlarr") data = { connected: true, url: "http://prowlarr:9696", synced_at: download.created_at, error: "", unusable: ["TV only"], limit: 20, indexers: [{ id: "a", name: "A tracker with a rather long name", state: "on", categories: "7030", custom_categories: false }] };
    if (endpoint === "/search/metadata") {
      const book = { ...series, title: "X", provider: "comicvine", genres: [], status: "unknown" };
      data = url.searchParams.get("q") === "X" ? [
        { ...book, publisher: "Dark Horse Comics", year: 1994, provider_id: "12", in_library: true, library_id: 1 },
        { ...book, publisher: "Small Press", year: 2013, provider_id: "13", in_library: false },
      ] : [{ ...series, provider: "comicvine", provider_id: "1", genres: ["Super-Hero"], in_library: false }];
    }
    if (endpoint === "/search/releases") data = { releases: [{ kind: "ddl", source_name: "getcomics", title: title.repeat(3), url: "https://example.com/release", size_text: "100 MB", external_id: "test" }], warnings: [] };
    if (endpoint === "/series/1/files") data = [{ path, name: path, covered_count: 0, matched_issue_id: null, issue_number: null, volume_number: null }];
    if (endpoint === "/series/1/rename") data = [{ issue_ids: [1], current_path: path, current_name: path, new_path: path, new_name: path + "-new.cbz", conflict: false }];
    if (endpoint === "/series/1/cleanup") data = { groups: [{ label: title, files: [{ path, name: path, size: 1000, referenced: true, keep: true }] }], orphans: [] };
    if (endpoint === "/library/import/folders") data = [{ path, folder_name: path, file_count: 12, query: title }];
    if (endpoint === "/fs") data = { path, parent: "/", entries: [{ name: path, path }] };

    response.setHeader("Content-Type", "application/json");
    response.end(JSON.stringify(data));
    return;
  }
  const file = resolve(root, "." + decodeURIComponent(url.pathname));
  if (!file.startsWith(root + "/") && file !== root) { response.writeHead(404).end(); return; }
  try {
    const contents = await readFile(file);
    response.setHeader("Content-Type", mime[extname(file)] || "application/octet-stream");
    response.end(contents);
  } catch {
    response.setHeader("Content-Type", "text/html");
    response.end(await readFile(resolve(root, "index.html")));
  }
}).listen(4173, "127.0.0.1");
