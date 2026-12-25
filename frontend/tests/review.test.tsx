import { useState } from "react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { api, browserAuthMode, updateBrowserLogin } from "../src/api/client";
import Activity from "../src/pages/Activity";
import { pollInterval, siteStatus } from "../src/components/SuwayomiSettings";
import { nameSources, setSuwayomiLabels, sourceLabel } from "../src/sources";
import Settings from "../src/pages/Settings";
import { Modal } from "../src/components/common";
import { SourcesModal } from "../src/components/LibraryTools";

vi.mock("../src/api/client", () => ({ browserAuthMode: vi.fn(() => "external"), updateBrowserLogin: vi.fn(), api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), del: vi.fn() } }));

/** What Settings asks for besides the settings, with nothing set up. */
const unused = (path: string) => path === "/suwayomi"
  ? { state: "missing", message: "", version: "", warning: "", saved_address: false, default_address: false, stores: [], sites: [] }
  : path === "/prowlarr"
  ? { connected: false, url: "", synced_at: null, error: "", unusable: [], limit: 20, indexers: [] }
  : [];

const clients: QueryClient[] = [];
function mount(element: React.ReactNode, path = "/") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  clients.push(client);
  return render(<QueryClientProvider client={client}><MemoryRouter initialEntries={[path]}>{element}</MemoryRouter></QueryClientProvider>);
}
beforeEach(() => { vi.resetAllMocks(); vi.mocked(api.get).mockResolvedValue([]); });
afterEach(() => { cleanup(); clients.forEach((client) => client.clear()); clients.length = 0; vi.unstubAllGlobals(); });

test("source re-sync shows the latest error and clears an earlier success", async () => {
  vi.mocked(api.post)
    .mockResolvedValueOnce({ issues: 2, matched_issues: 1 })
    .mockRejectedValueOnce(new Error("Library root is empty. Is it mounted?"));
  mount(<SourcesModal seriesId={7} links={[]} onClose={() => {}} onChanged={() => {}} />);
  const user = userEvent.setup();
  const resync = () => screen.getByRole("button", { name: "Re-sync issues from links" });
  await user.click(resync());
  await screen.findByText("Rebuilt: 2 issues, 1 adopted from disk.");
  await user.click(resync());
  expect((await screen.findByRole("alert")).textContent).toBe("Library root is empty. Is it mounted?");
  expect(screen.queryByText(/Rebuilt:/)).toBeNull();
});

const event = { id: 1, event: "grabbed", series_title: "Test", detail: "Found a release", source_name: "getcomics", created_at: "2026-09-26T12:00:00Z" };

test("history filters stay usable when the selected filter is empty", async () => {
  vi.mocked(api.get).mockImplementation(async (path) => path.startsWith("/history") && !path.includes("event=failed") ? [event] : []);
  mount(<Activity />);
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "History", exact: true }));
  await screen.findByText("Found a release");
  await user.click(screen.getByRole("button", { name: "failed", exact: true }));
  await screen.findByText("No events match this filter");
  expect(screen.getByRole("button", { name: "all", exact: true })).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "Clear filter" }));
  await screen.findByText("Found a release");
});

test("history supports older pages and returning from the last page", async () => {
  vi.mocked(api.get).mockImplementation(async (path) => {
    if (!path.startsWith("/history")) return [];
    return path.includes("offset=50") ? [{ ...event, id: 52, detail: "Older event" }] : Array.from({ length: 51 }, (_, id) => ({ ...event, id, detail: `Event ${id}` }));
  });
  mount(<Activity />);
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "History", exact: true }));
  await screen.findByText("Event 0");
  await user.click(screen.getByRole("button", { name: "Next", exact: true }));
  await screen.findByText("Older event");
  expect(screen.getByRole("button", { name: "Next", exact: true }).hasAttribute("disabled")).toBe(true);
  await user.click(screen.getByRole("button", { name: "Previous", exact: true }));
  await screen.findByText("Event 0");
});

const download = { id: 4, title: "Test release", series_title: "Test", series_id: 7, status: "queued", kind: "direct", source_name: "getcomics", progress: 0, attempt_count: 2, next_retry_at: "2099-01-01T00:00:00Z", error: "" };

test("queue removal errors are visible and retain selection", async () => {
  vi.mocked(api.get).mockResolvedValue([download]);
  vi.mocked(api.post).mockRejectedValue(new Error("Import is still finishing"));
  mount(<Activity />);
  const user = userEvent.setup();
  const select = await screen.findByRole("checkbox", { name: "Select Test release" });
  await user.click(select);
  await user.click(screen.getByRole("button", { name: "Remove selected" }));
  expect((await screen.findByRole("alert")).textContent).toContain("Import is still finishing");
  expect((select as HTMLInputElement).checked).toBe(true);
  expect(screen.getByText(/Attempt 2/).textContent).toContain("Retry in");
});

test("manual repair links to file mapping and resolves without a retry", async () => {
  vi.mocked(api.get).mockResolvedValue([{ ...download, status: "needs_attention" }]);
  vi.mocked(api.post).mockResolvedValue(undefined);
  mount(<Activity />);
  const user = userEvent.setup();
  const map = await screen.findByRole("link", { name: "Map files" });
  expect(map.getAttribute("href")).toBe("/series/7?files=1");
  await user.click(screen.getByRole("button", { name: "Mark resolved" }));
  await waitFor(() => expect(api.post).toHaveBeenCalledWith("/queue/4/resolve"));
  expect(api.post).not.toHaveBeenCalledWith("/queue/4/retry");
});

test("settings draft survives navigation and can be discarded without storing secrets", async () => {
  const store = vi.fn();
  vi.stubGlobal("localStorage", { setItem: store });
  vi.stubGlobal("sessionStorage", { setItem: store });
  vi.mocked(api.get).mockImplementation(async (path) => path === "/settings" ? {
    metron_enabled: "false", source_priority: "getcomics", source_getcomics_enabled: "true", naming_template: "{series}",
  } : unused(path));
  function Navigation() {
    const [settings, setSettings] = useState(true);
    return <><button onClick={() => setSettings(!settings)}>Navigate</button>{settings ? <Settings /> : <p>Library</p>}</>;
  }
  mount(<Navigation />);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("switch", { name: "Enable Metron" }));
  await user.click(screen.getByRole("button", { name: "Navigate" }));
  await user.click(screen.getByRole("button", { name: "Navigate" }));
  expect((await screen.findByRole("switch", { name: "Enable Metron" })).getAttribute("aria-checked")).toBe("true");
  expect(screen.getByText(/Unsaved draft/)).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "Discard changes" }));
  expect(screen.getByRole("switch", { name: "Enable Metron" }).getAttribute("aria-checked")).toBe("false");
  expect(store).not.toHaveBeenCalled();
});

test("modal traps keyboard focus and restores the opener", async () => {
  function Example() {
    const [open, setOpen] = useState(false);
    return <><button onClick={() => setOpen(true)}>Open</button>{open && <Modal title="Test dialog" onClose={() => setOpen(false)}><button>Last action</button></Modal>}</>;
  }
  mount(<Example />);
  const user = userEvent.setup();
  const opener = screen.getByRole("button", { name: "Open" });
  await user.click(opener);
  const close = screen.getByRole("button", { name: "Close dialog" });
  expect(document.activeElement).toBe(close);
  await user.tab({ shift: true });
  expect(document.activeElement).toBe(screen.getByRole("button", { name: "Last action" }));
  await user.tab();
  expect(document.activeElement).toBe(close);
  await user.keyboard("{Escape}");
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(document.activeElement).toBe(opener);
});

test("Torznab settings support multiple indexers and preserve masked API keys", async () => {
  const config = { id: "existing", name: "Prowlarr", url: "http://prowlarr:9696/all/api", api_key: "••••••••", categories: "7030", search_type: "search", enabled: true };
  const saved = { torznab_indexers: JSON.stringify([config]), torrent_query_templates: "{series} {issue}" };
  vi.mocked(api.get).mockImplementation(async (path) => path === "/settings" ? saved : unused(path));
  vi.mocked(api.put).mockImplementation(async (_, body) => body);
  mount(<Settings />);
  const user = userEvent.setup();
  await screen.findByDisplayValue("Prowlarr");
  await user.click(screen.getByRole("button", { name: "Add Torznab indexer" }));
  const names = screen.getAllByLabelText("Name", { exact: true });
  await user.type(names[1], "French comics");
  await user.type(screen.getAllByLabelText("Torznab API URL")[1], "http://prowlarr:9696/2/api");
  await user.type(screen.getAllByLabelText("API key", { exact: true, selector: "fieldset input" })[1], "new-key");
  await user.click(screen.getByRole("button", { name: "Save Changes" }));
  await waitFor(() => expect(api.put).toHaveBeenCalled());
  const body = vi.mocked(api.put).mock.calls[0][1] as Record<string, string>;
  const indexers = JSON.parse(body.torznab_indexers);
  expect(indexers).toHaveLength(2);
  expect(indexers[0].api_key).toBe("••••••••");
  expect(indexers[1].name).toBe("French comics");
});

const suwayomiSite = {
  id: "42", name: "Comics (EN)", enabled: true, auto_link: true, pkg: "ext.comics", adult: false,
  check: { result: "works", detail: "", at: "2026-01-02T03:04:05Z" }, checking: false, missing: false,
  update: false, obsolete: false, languages: 1,
} as const;
const suwayomiReady = {
  state: "ready", message: "", version: "v2.4.2373", warning: "", saved_address: false, default_address: true,
  stores: [{ name: "A store", url: "https://store.example.org/index.json" }], sites: [suwayomiSite],
};
const prowlarrReady = {
  connected: true, url: "http://prowlarr:9696", synced_at: "2026-01-02T03:04:05Z", error: "", unusable: ["TV only"], limit: 20,
  indexers: [
    { id: "a", name: "Tracker", state: "on", categories: "7030", custom_categories: false },
    { id: "b", name: "Paused", state: "disabled", categories: "7030", custom_categories: false },
  ],
};
const extensionPage = {
  items: [
    { pkg: "ext.zip", name: "Zip Comic", lang: "en", adult: false, added: false },
    { pkg: "ext.comics", name: "Comics", lang: "en", adult: false, added: true },
  ],
  total: 2, hidden_adult: 1, page: 1, pages: 1, languages: ["en", "fr"],
};

function serveSettings({ settings = {}, suwayomi = suwayomiReady, prowlarr = prowlarrReady }:
  { settings?: Record<string, string>; suwayomi?: object; prowlarr?: object } = {}) {
  vi.mocked(api.get).mockImplementation(async (path) => {
    if (path === "/settings") return {
      source_priority: "getcomics", source_getcomics_enabled: "true",
      suwayomi_sources: JSON.stringify([{ id: "42", name: "Comics (EN)", enabled: true }]), ...settings,
    };
    if (path === "/suwayomi") return suwayomi;
    if (path === "/prowlarr") return prowlarr;
    if (path.startsWith("/suwayomi/extensions?")) return extensionPage;
    return [];
  });
  vi.mocked(api.put).mockImplementation(async (_, body) => body);
}

test("sites and indexers are saved at once and leave unsaved edits alone", async () => {
  serveSettings();
  vi.mocked(api.patch).mockResolvedValue(suwayomiReady);
  mount(<Settings />);
  const user = userEvent.setup();
  const priority = await screen.findByLabelText("Enable Comics (EN)");
  const rows = [...document.querySelectorAll(".priority-row .priority-name")].map((row) => row.textContent);
  expect(rows.slice(0, 2)).toEqual(["GetComics", "Comics (EN)"]);
  await user.click(screen.getByLabelText("Enable GetComics")); // an edit that waits for Save Changes
  await user.click(priority);
  expect(api.patch).toHaveBeenCalledWith("/suwayomi/sites/42", { enabled: false });
  await user.click(await screen.findByLabelText("Link series on Comics (EN) automatically"));
  expect(api.patch).toHaveBeenCalledWith("/suwayomi/sites/42", { auto_link: false });
  vi.mocked(api.patch).mockResolvedValue(prowlarrReady);
  await user.click(screen.getByLabelText("Search Tracker"));
  expect(api.patch).toHaveBeenCalledWith("/prowlarr/indexers/a", { enabled: false });
  expect((screen.getByLabelText("Search Paused") as HTMLButtonElement).disabled).toBe(true);
  expect(screen.getByText(/no comics or books: TV only/)).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "Save Changes" }));
  await waitFor(() => expect(api.put).toHaveBeenCalled());
  // only the edit is sent, so nothing that changed elsewhere is undone
  expect(vi.mocked(api.put).mock.calls[0]).toEqual(["/settings", { source_getcomics_enabled: "false" }]);
});

test("a site is added from a search that starts with comics", async () => {
  serveSettings();
  vi.mocked(api.post).mockResolvedValue({ choices: [
    { id: "1", name: "Zip (EN)", lang: "en", added: true }, { id: "2", name: "Zip (FR)", lang: "fr", added: false },
  ], overview: suwayomiReady });
  mount(<Settings />);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Add Zip Comic" }));
  expect(vi.mocked(api.get).mock.calls.map(([path]) => path)).toContain(
    "/suwayomi/extensions?query=comic&language=en&adult=false&page=1");
  expect(api.post).toHaveBeenCalledWith("/suwayomi/sites", { pkg: "ext.zip", language: "en" });
  expect(screen.queryByRole("button", { name: "Add Comics" })).toBeNull();
  // the user picks if no language fits
  await user.selectOptions(await screen.findByLabelText("Language", { selector: "#language-ext\\.zip" }), "2");
  expect(screen.queryByRole("option", { name: "Zip (EN)" })).toBeNull();
});

test("Suwayomi leads with the next step", async () => {
  serveSettings({ suwayomi: { ...suwayomiReady, state: "not_started", stores: [], sites: [] } });
  const { unmount } = mount(<Settings />);
  expect(await screen.findByText("docker compose --profile suwayomi up -d")).toBeTruthy();
  expect(screen.queryByLabelText("Store address")).toBeNull();
  unmount();
  serveSettings({ suwayomi: { ...suwayomiReady, stores: [], sites: [] } });
  mount(<Settings />);
  expect(await screen.findByLabelText("Store address")).toBeTruthy();
  expect(screen.getByText(/only add stores you trust/)).toBeTruthy();
});

test("a site says whether it works and what to do", () => {
  const status = (changes: object) => siteStatus({ ...suwayomiSite, ...changes });
  const check = (result: string, detail = "") => ({ check: { result, detail, at: "2026-01-02T03:04:05Z" } });
  expect(status({}).label).toBe("Works");
  expect(status(check("cloudflare")).next).toMatch(/set up FlareSolverr in Suwayomi/);
  expect(status(check("cloudflare", "FlareSolverr did not get past it")).next)
    .toMatch(/^FlareSolverr did not get past it\. Check that FlareSolverr runs/);
  expect(status(check("broken", "lists no series")).next).toMatch(/^The site lists no series\. Check again later/);
  expect(status({ ...check("broken", "x"), update: true }).next).toMatch(/Update its extension/);
  expect(status(check("unreachable")).next).toMatch(/once Suwayomi is running/);
  expect(status({ missing: true }).next).toMatch(/Install it again/);
  expect(status({ check: null }).label).toBe("Not checked");
  expect(pollInterval({ ...suwayomiReady, sites: [{ ...suwayomiSite, checking: true }] } as never)).toBe(2000);
  expect(pollInterval(suwayomiReady as never)).toBe(false);
});

test("connecting Prowlarr takes an address and a key", async () => {
  serveSettings({ prowlarr: { ...prowlarrReady, connected: false, url: "", synced_at: null, indexers: [] } });
  vi.mocked(api.put).mockResolvedValue({ ...prowlarrReady, error: "Could not reach Prowlarr; check its URL" });
  mount(<Settings />);
  const user = userEvent.setup();
  await user.type(await screen.findByLabelText("Prowlarr address"), "http://prowlarr:9696");
  await user.type(screen.getByLabelText("API key", { selector: "#prowlarr-key" }), "secret");
  await user.click(within(screen.getByRole("region", { name: "Prowlarr (optional)" })).getByRole("button", { name: "Connect" }));
  expect(api.put).toHaveBeenCalledWith("/prowlarr", { url: "http://prowlarr:9696", api_key: "secret" });
  expect(await screen.findByText(/nothing was changed: Could not reach Prowlarr/)).toBeTruthy();
  expect(screen.getByText(/turn on a torrent download client below/)).toBeTruthy();
});

test("messages name Suwayomi sources instead of showing their ids", () => {
  setSuwayomiLabels({ "suwayomi:42": "Comics (EN)" });
  expect(nameSources("Errors from suwayomi:42, suwayomi:9")).toBe("Errors from Comics (EN) · Suwayomi, Suwayomi source 9");
  expect(nameSources("GET http://suwayomi:4567/api")).toBe("GET http://suwayomi:4567/api");
  setSuwayomiLabels({});
});

test("Suwayomi sources are shown by name, and by id once removed", () => {
  setSuwayomiLabels({ "suwayomi:42": "Comics (EN)" });
  expect(sourceLabel("suwayomi:42")).toBe("Comics (EN) · Suwayomi");
  expect(sourceLabel("suwayomi:7")).toBe("Suwayomi source 7");
  expect(sourceLabel("getcomics")).toBe("GetComics");
  expect(sourceLabel("Nyaa.si")).toBe("Nyaa.si");
  setSuwayomiLabels({});
});

test("release search accepts a manual query and grabs torrent files with the issue context", async () => {
  const { InteractiveSearch } = await import("../src/pages/SeriesDetail");
  const release = { kind: "torrent", source_name: "Prowlarr / French tracker", title: "Batman T03", magnet: "http://prowlarr/download/1", size_bytes: 123, seeders: 8, leechers: 2 };
  vi.mocked(api.get).mockResolvedValue({ releases: [release], warnings: [] });
  vi.mocked(api.post).mockResolvedValue({});
  const close = vi.fn();
  mount(<InteractiveSearch seriesId={1} issueId={3} title="Batman #3" onClose={close} />);
  const user = userEvent.setup();
  await screen.findByText("Batman T03");
  expect(screen.getByText("8/2")).toBeTruthy();
  await user.type(screen.getByRole("textbox", { name: "Search query" }), "Batman T03");
  await user.click(screen.getByRole("button", { name: "Search", exact: true }));
  await waitFor(() => expect(api.get).toHaveBeenCalledWith("/search/releases?issue_id=3&q=Batman%20T03&include_source_status=true"));
  await user.click(screen.getByRole("button", { name: "Grab", exact: true }));
  await waitFor(() => expect(api.post).toHaveBeenCalledWith("/queue/grab", { series_id: 1, issue_id: 3, source_name: release.source_name, magnet: release.magnet, title: release.title }));
  expect(close).toHaveBeenCalled();
});

test("the DDL download arrow queues an unnumbered book and reports acceptance", async () => {
  const { InteractiveSearch } = await import("../src/pages/SeriesDetail");
  const release = { kind: "ddl", source_name: "getcomics", title: "Teen Titans – Beast Boy (2020)", external_id: "https://getcomics.org/dc/teen-titans-beast-boy-2020/", size_text: "123 MB", year: 2020 };
  vi.mocked(api.get).mockResolvedValue({ releases: [release], warnings: [] });
  let accept: (value: unknown) => void = () => {};
  vi.mocked(api.post).mockImplementation(() => new Promise((resolve) => { accept = resolve; }));
  const close = vi.fn();
  const queued = vi.fn();
  mount(<InteractiveSearch seriesId={25} title="Beast Boy" onClose={close} onGrabbed={queued} />);
  await screen.findByText(release.title);
  const user = userEvent.setup();
  const arrow = screen.getByRole("button", { name: "Grab", exact: true });
  await user.click(arrow);
  expect(arrow.hasAttribute("disabled")).toBe(true);
  expect(arrow.textContent).toBe("Queuing…");
  expect(close).not.toHaveBeenCalled();
  expect(api.post).toHaveBeenCalledWith("/queue/grab", { series_id: 25, issue_id: undefined, source_name: release.source_name, external_id: release.external_id, title: release.title });
  accept({ id: 35, status: "queued", issue_id: 314 });
  await waitFor(() => expect(queued).toHaveBeenCalledWith(1));
  expect(close).toHaveBeenCalled();
});

test("a rejected DDL grab shows its error and keeps the search dialog open", async () => {
  const { InteractiveSearch } = await import("../src/pages/SeriesDetail");
  const release = { kind: "ddl", source_name: "getcomics", title: "Teen Titans – Raven (TPB) (2019)", external_id: "post" };
  vi.mocked(api.get).mockResolvedValue({ releases: [release], warnings: [] });
  vi.mocked(api.post).mockRejectedValue(new Error("The download could not be queued"));
  const close = vi.fn();
  mount(<InteractiveSearch seriesId={24} title="Raven" onClose={close} />);
  await screen.findByText(release.title);
  await userEvent.setup().click(screen.getByRole("button", { name: "Grab", exact: true }));
  expect((await screen.findByRole("alert")).textContent).toContain("The download could not be queued");
  expect(close).not.toHaveBeenCalled();
});


test("browser password changes validate confirmation, clear fields, and report failures", async () => {
  vi.mocked(browserAuthMode).mockReturnValue("managed");
  vi.mocked(api.get).mockImplementation(async (path) => path === "/settings" ? {} : unused(path));
  vi.mocked(updateBrowserLogin).mockRejectedValueOnce(new Error("The current password is incorrect."));
  mount(<Settings />);
  const user = userEvent.setup();
  await user.type(await screen.findByLabelText("Current password"), "old fixture password");
  await user.type(screen.getByLabelText("New password"), "new fixture password");
  await user.type(screen.getByLabelText("Confirm new password"), "wrong fixture password");
  await user.click(screen.getByRole("button", { name: "Change Password" }));
  expect((await screen.findByRole("alert")).textContent).toContain("do not match");
  expect(updateBrowserLogin).not.toHaveBeenCalled();
  await user.clear(screen.getByLabelText("Confirm new password"));
  await user.type(screen.getByLabelText("Confirm new password"), "new fixture password");
  await user.click(screen.getByRole("button", { name: "Change Password" }));
  expect((await screen.findByRole("alert")).textContent).toContain("current password is incorrect");
  await user.click(screen.getByRole("button", { name: "Change Password" }));
  await waitFor(() => expect((screen.getByLabelText("Current password") as HTMLInputElement).value).toBe(""));
  const [action, fields] = vi.mocked(updateBrowserLogin).mock.calls[1];
  expect(action).toBe("password");
  expect(fields?.get("password")).toBe("new fixture password");
  await user.click(screen.getByRole("button", { name: "Sign Out" }));
  expect(updateBrowserLogin).toHaveBeenLastCalledWith("logout", undefined);
});

test("unsaved settings disable browser password changes and sign-out", async () => {
  vi.mocked(browserAuthMode).mockReturnValue("managed");
  vi.mocked(api.get).mockImplementation(async (path) => path === "/settings" ? {metron_enabled: "false"} : unused(path));
  mount(<Settings />);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("switch", {name: "Enable Metron"}));
  expect(screen.getByRole("button", {name: "Change Password"}).hasAttribute("disabled")).toBe(true);
  expect(screen.getByRole("button", {name: "Sign Out"}).hasAttribute("disabled")).toBe(true);
  await user.click(screen.getByRole("button", {name: "Discard changes"}));
  expect(screen.getByRole("button", {name: "Sign Out"}).hasAttribute("disabled")).toBe(false);
});

test("an environment-managed login can sign out from Settings", async () => {
  vi.mocked(browserAuthMode).mockReturnValue("environment");
  vi.mocked(api.get).mockImplementation(async (path) => path === "/settings" ? {} : unused(path));
  mount(<Settings />);
  await screen.findByText(/This login is managed by your deployment/);
  expect(screen.queryByRole("button", { name: "Change Password" })).toBeNull();
  await userEvent.setup().click(screen.getByRole("button", { name: "Sign Out" }));
  expect(updateBrowserLogin).toHaveBeenCalledWith("logout", undefined);
});

test("series actions show their own errors and clear a previous scan result", async () => {
  const { default: SeriesDetail } = await import("../src/pages/SeriesDetail");
  const series = { id: 1, title: "Batman", genres: "", issues: [], monitored: true, source_links: [], extra_folders: [] };
  const scanResult = { matched_issues: 1, volume_files: 0, cleared: 0, unmatched: [], folder_exists: true };
  vi.mocked(api.get).mockImplementation(async (path) => path === "/series/1" ? series : []);
  vi.mocked(api.post)
    .mockResolvedValueOnce(scanResult)
    .mockRejectedValueOnce(new Error("Metadata provider unavailable"))
    .mockRejectedValueOnce(new Error("Library root is missing"));
  mount(<Routes><Route path="/series/:id" element={<SeriesDetail />} /></Routes>, "/series/1");
  const user = userEvent.setup();
  const scan = async () => {
    await user.click(await screen.findByRole("button", { name: "Files" }));
    await user.click(screen.getByRole("button", { name: "Scan disk" }));
  };
  await scan();
  await screen.findByText("Scan complete.");
  await user.click(screen.getByRole("button", { name: "More" }));
  await user.click(screen.getByRole("button", { name: "Refresh metadata" }));
  await screen.findByText("Refresh failed.");
  await scan();
  await screen.findByText("Scan disk failed.");
  expect(screen.queryByText("Scan complete.")).toBeNull();
  expect(screen.getAllByRole("alert").map((node) => node.textContent)).toEqual([
    "Refresh failed. Metadata provider unavailable",
    "Scan disk failed. Library root is missing",
  ]);
});

test("Transmission can be tested and selected for new torrent grabs", async () => {
  const saved = {
    qbittorrent_enabled: "true", transmission_enabled: "false", torrent_download_client: "qbittorrent",
    transmission_url: "http://transmission:9091/transmission/rpc", transmission_username: "reader",
    transmission_password: "••••••••",
  };
  vi.mocked(api.get).mockImplementation(async (path) => path === "/settings" ? saved : unused(path));
  vi.mocked(api.post).mockResolvedValue({ version: "4.1.3" });
  vi.mocked(api.put).mockImplementation(async (_, body) => body);
  mount(<Settings />);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("switch", { name: "Enable Transmission" }));
  await user.click(screen.getByRole("button", { name: "Test Transmission" }));
  await screen.findByText("Connected to Transmission 4.1.3");
  expect(api.post).toHaveBeenCalledWith("/settings/transmission/test", {
    url: saved.transmission_url, username: saved.transmission_username, password: saved.transmission_password,
  });
  await user.selectOptions(screen.getByLabelText("Client for new torrent grabs"), "transmission");
  await user.click(screen.getByRole("button", { name: "Save Changes" }));
  await waitFor(() => expect(api.put).toHaveBeenCalledWith("/settings", {
    transmission_enabled: "true", torrent_download_client: "transmission",
  }));
});

test("quarantine defaults to two days and allows disabling expiry", async () => {
  vi.mocked(api.get).mockImplementation(async (path) => path === "/settings" ? {} : unused(path));
  vi.mocked(api.put).mockImplementation(async (_, body) => body);
  mount(<Settings />);
  const user = userEvent.setup();
  const days = await screen.findByRole("spinbutton", { name: "Quarantine retention (days)" });
  expect((days as HTMLInputElement).value).toBe("2");
  await user.clear(days);
  await user.type(days, "0");
  await user.click(screen.getByRole("button", { name: "Save Changes" }));
  await waitFor(() => expect(api.put).toHaveBeenCalledWith("/settings", expect.objectContaining({
    quarantine_retention_days: "0",
  })));
});

test("Wanted pages through missing issues and resets when switching scope", async () => {
  const { default: Wanted } = await import("../src/pages/Wanted");
  const issue = { series_id: 1, series_title: "Secret Wars", series_monitored: true, issue_monitored: true };
  vi.mocked(api.get).mockImplementation(async (path) => {
    if (path.includes("scope=future")) return [];
    if (path.includes("offset=50")) return [{ ...issue, number: 51, issue_id: 51, title: "Later issue" }];
    return Array.from({ length: 51 }, (_, index) => ({ ...issue, number: index + 1, issue_id: index + 1 }));
  });
  mount(<Wanted />);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Next" }));
  await screen.findByText("Later issue");
  await user.click(screen.getByRole("button", { name: "Upcoming" }));
  await screen.findByText("No upcoming monitored issues");
  expect(api.get).toHaveBeenLastCalledWith("/wanted?scope=future&limit=51&offset=0");
});

test("partial batch failures leave only the remaining releases selected", async () => {
  const { InteractiveSearch } = await import("../src/pages/SeriesDetail");
  const releases = [1, 2].map((n) => ({ kind: "ddl", source_name: "getcomics", title: "Saga #" + n, external_id: "post" + n }));
  vi.mocked(api.get).mockResolvedValue({ releases, warnings: [] });
  vi.mocked(api.post).mockResolvedValueOnce({}).mockRejectedValueOnce(new Error("Source unavailable"));
  const close = vi.fn();
  mount(<InteractiveSearch seriesId={1} title="Saga" onClose={close} />);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Select all" }));
  await user.click(screen.getByRole("button", { name: "Grab selected" }));
  expect((await screen.findByRole("alert")).textContent).toContain("Queued 1 of 2. Saga #2");
  expect((screen.getByLabelText("Select Saga #1") as HTMLInputElement).checked).toBe(false);
  expect((screen.getByLabelText("Select Saga #2") as HTMLInputElement).checked).toBe(true);
  expect(close).not.toHaveBeenCalled();
});

test("removing active torrents warns about client data for individual and bulk actions", async () => {
  vi.mocked(api.get).mockResolvedValue([{ ...download, kind: "torrent" }]);
  const confirm = vi.fn(() => false);
  vi.stubGlobal("confirm", confirm);
  const user = userEvent.setup();
  mount(<Activity />);
  await user.click(await screen.findByRole("button", { name: "Remove Test release" }));
  await user.click(screen.getByRole("button", { name: "Select all" }));
  await user.click(screen.getByRole("button", { name: "Remove selected" }));
  expect(confirm).toHaveBeenCalledTimes(2);
  expect(confirm).toHaveBeenCalledWith(expect.stringContaining("delete the downloaded data"));
  expect(api.del).not.toHaveBeenCalled();
  expect(api.post).not.toHaveBeenCalled();
});

test("monitor preview starts, reports a conflict and can be stopped", async () => {
  const run = { id: 4, preview: true, status: "running", started_at: event.created_at, finished_at: null, total: 9, checked: 3, skipped: 1, queued: 2, warnings: 0, failed: 0, note: "" };
  let previews: unknown[] = [];
  vi.mocked(api.get).mockImplementation(async (path: string) =>
    path.includes("runs?preview=true") ? previews : path.endsWith("/runs/4") ? { ...run, items: [] } : []);
  vi.mocked(api.post).mockRejectedValueOnce(new Error("A monitor pass or preview is already running."));
  mount(<Activity />, "/activity?tab=jobs");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Preview next pass" }));
  expect((await screen.findByText("A monitor pass or preview is already running.")).getAttribute("role")).toBe("alert");

  vi.mocked(api.post).mockImplementation(async () => { previews = [run]; return run; });
  await user.click(screen.getByRole("button", { name: "Preview next pass" }));
  await screen.findByText(/4 of 9 series, 2 downloads so far/);
  await user.click(screen.getByRole("button", { name: "Stop preview" }));
  await screen.findByRole("button", { name: /Stopping after this series/ });
  expect(vi.mocked(api.post).mock.calls.at(-1)?.[0]).toBe("/system/monitor/runs/4/cancel");
});

test("a one-letter search can be filtered and existing editions open the library", async () => {
  const { default: AddSeries } = await import("../src/pages/AddSeries");
  const book = { provider: "comicvine", title: "X", genres: [], status: "unknown", publisher: "Dark Horse Comics" };
  vi.mocked(api.get).mockImplementation(async (path) => path === "/rootfolders" ? [{ id: 1, path: "/comics" }] : [
    { ...book, provider_id: "103", year: 1994, in_library: true, library_id: 42 },
    { ...book, provider_id: "104", year: 2013, total_issues: 1 },
    { ...book, provider_id: "105", year: 1992, publisher: "Other" },
  ]);
  mount(<AddSeries />, "/add");
  const user = userEvent.setup();
  const input = screen.getByRole("searchbox");
  await user.type(input, " X {Enter}");
  await screen.findByText("3 of 3 results");
  expect(api.get).toHaveBeenCalledWith("/search/metadata?q=X");
  expect(screen.getByRole("link", { name: /Open in library/ }).getAttribute("href")).toBe("/series/42");
  await user.selectOptions(screen.getByLabelText("Filter by publisher"), "Dark Horse Comics");
  await user.selectOptions(screen.getByLabelText("Filter by start year"), "1992");
  await screen.findByText("No results match these filters");
  await user.click(screen.getByText("Clear filters"));
  await screen.findByText("1 issue");
  expect(screen.queryByText("unknown")).toBeNull();
  expect(api.get).toHaveBeenCalledTimes(2);
  await user.click(screen.getByRole("button", { name: /2013/ }));
  await screen.findByRole("dialog");
  expect(api.post).toHaveBeenCalledWith("/library/folder-preview", expect.objectContaining({ year: 2013, comicvine_id: 104 }));
});

test("out-of-run trades are opt-in and excluded from the default bulk selection", async () => {
  const { InteractiveSearch } = await import("../src/pages/SeriesDetail");
  const pack = { kind: "ddl", source_name: "getcomics", title: "New Avengers Vol. 3 #1–33", external_id: "a", issue_number: 1, issue_end: 33, volume_number: 3 };
  const trade = { ...pack, title: "New Avengers Vol. 2 (2026)", issue_number: null, issue_end: null, external_id: "b", outside_run: true };
  vi.mocked(api.get).mockResolvedValue({ releases: [pack, trade], warnings: [] });
  const user = userEvent.setup();
  mount(<InteractiveSearch seriesId={2} title="New Avengers" onClose={() => {}} />);
  const toggle = await screen.findByRole("checkbox", { name: /Show releases outside/ });
  expect(screen.queryByText("TPB")).toBeNull();
  await user.click(screen.getByText("Select all"));
  await screen.findByText("1 selected");
  await user.click(toggle);
  await screen.findByText("Outside run dates");
  expect((screen.getByLabelText("Select " + trade.title) as HTMLInputElement).checked).toBe(false);
  await user.click(screen.getByText("Select all"));
  await screen.findByText("2 selected");
  await user.click(toggle);
  await screen.findByText("1 selected");
  await user.click(screen.getByText("Grab selected"));
  await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
  expect(api.post).toHaveBeenCalledWith("/queue/grab", expect.objectContaining({ external_id: "a" }));
});

test("qBittorrent tests the edited category and clears stale import warnings", async () => {
  const saved = { qbittorrent_url: "http://qbt", qbittorrent_category: "books", qbittorrent_username: "admin", qbittorrent_password: "••••••••" };
  vi.mocked(api.get).mockImplementation(async (path) => path === "/settings" ? saved : unused(path));
  vi.mocked(api.post).mockResolvedValueOnce({ version: "v5.3", warning: "Cannot read the category folder" })
    .mockResolvedValueOnce({ version: "v5.3", import_path: "/media/comics" });
  mount(<Settings />);
  const user = userEvent.setup();
  const test = await screen.findByRole("button", { name: /Test Connection to qBittorrent/ });
  await user.click(test);
  await screen.findByText(/Cannot read the category folder/);
  const input = screen.getByLabelText("Category");
  await user.clear(input);
  expect(screen.queryByText(/Cannot read the category folder/)).toBeNull();
  await user.type(input, "comics");
  await user.click(test);
  await screen.findByText("/media/comics");
  expect(api.post).toHaveBeenLastCalledWith("/settings/qbittorrent/test", expect.objectContaining({ category: "comics" }));
});

test("switching library roots clears the old folder until the new preview is ready", async () => {
  const { default: AddSeries } = await import("../src/pages/AddSeries");
  const book = { provider: "comicvine", provider_id: "20", title: "Saga", genres: [], status: "unknown", year: 2012 };
  vi.mocked(api.get).mockImplementation(async (path) => path === "/rootfolders" ?
    [{ id: 1, path: "/one" }, { id: 2, path: "/two" }] : [book]);
  let finish!: (value: unknown) => void;
  vi.mocked(api.post).mockResolvedValueOnce({ folder_name: "Image/Saga", matched: true, path: "/one/Image/Saga" })
    .mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }));
  mount(<AddSeries />, "/add?q=Saga");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: /Saga.*Add/ }));
  await screen.findByDisplayValue("Image/Saga");
  await user.selectOptions(screen.getByRole("combobox", { name: "Root folder" }), "2");
  const add = screen.getByRole("button", { name: "Add Saga" });
  expect(add.hasAttribute("disabled")).toBe(true);
  expect(screen.queryByDisplayValue("Image/Saga")).toBeNull();
  finish({ folder_name: "Saga (2012) [cv-20]", exists: false });
  await screen.findByDisplayValue("Saga (2012) [cv-20]");
  expect(add.hasAttribute("disabled")).toBe(false);
});
