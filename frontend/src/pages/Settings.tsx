import { Link, useLocation } from "react-router-dom";
import { Icon } from "../components/Icon";
import { useEffect, useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, browserAuthMode, updateBrowserLogin } from "../api/client";
import type {
  ApiKey,
  KavitaTestResult,
  RootFolder,
  Settings as SettingsType,
  Suwayomi,
} from "../api/types";
import { FolderBrowser } from "../components/FolderBrowser";
import { ProwlarrSettings } from "../components/ProwlarrSettings";
import { SuwayomiSettings } from "../components/SuwayomiSettings";
import { SUWAYOMI_PREFIX, sourceLabel, suwayomiEntries } from "../sources";
import { changedSettings } from "../settingsForm";
import { ErrorNotice, QueryError, Spinner, Toggle, Toolbar } from "../components/common";

interface TorznabConfig {
  id: string; name: string; url: string; api_key: string;
  categories: string; search_type: string; enabled: boolean;
}

const newIndexerId = () =>
  Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) => byte.toString(16).padStart(2, "0")).join("");

function TorznabSettings({ form, setForm }: { form: SettingsType; setForm: (value: SettingsType) => void }) {
  const entries: TorznabConfig[] = JSON.parse(form.torznab_indexers || "[]");
  const update = (next: TorznabConfig[]) => setForm({ ...form, torznab_indexers: JSON.stringify(next) });
  return <div className="settings-section">
    <h3>Other Torznab indexers (optional)</h3>
    <p className="section-hint">Add Torznab API URLs by hand, for example from Jackett. Indexers in Prowlarr are easier to use through Prowlarr above. Enable a torrent download client below to search and download releases. Re-enter an indexer's API key after changing its URL.</p>
    {entries.map((entry, index) => {
      const set = (patch: Partial<TorznabConfig>) => update(entries.map((item, i) => i === index ? { ...item, ...patch } : item));
      return <fieldset key={entry.id} style={{ marginBottom: 16 }}>
        <legend>{entry.name || "New indexer"}</legend>
        <Toggle label="Enable indexer" on={entry.enabled} onChange={(enabled) => set({ enabled })} />
        {([ ["name", "Name"], ["url", "Torznab API URL"], ["api_key", "API key"], ["categories", "Categories"] ] as const).map(([key, label]) => <div className="form-row" key={key}>
          <label htmlFor={`${entry.id}-${key}`}>{label}</label>
          <input id={`${entry.id}-${key}`} type={key === "api_key" ? "password" : "text"} placeholder={key === "url" ? "http://jackett:9117/api/v2.0/indexers/example/results/torznab/api" : ""} value={entry[key]} onChange={(e) => set({ [key]: e.target.value })} />
        </div>)}
        <div className="form-row"><label htmlFor={`${entry.id}-type`}>Search type</label><select id={`${entry.id}-type`} value={entry.search_type} onChange={(e) => set({ search_type: e.target.value })}><option value="search">Search</option><option value="book">Book</option></select></div>
        <button className="btn sm" onClick={() => update(entries.filter((_, i) => i !== index))}>Remove indexer</button>
      </fieldset>;
    })}
    <button className="btn" onClick={() => update([...entries, { id: newIndexerId(), name: "", url: "", api_key: "", categories: "7030", search_type: "search", enabled: true }])}>Add Torznab indexer</button>
    <div className="form-row"><label htmlFor="torrent-templates">Default query templates</label><textarea id="torrent-templates" value={form.torrent_query_templates ?? "{series} {issue}"} onChange={(e) => setForm({ ...form, torrent_query_templates: e.target.value })} /></div>
    <p className="section-hint">One variant per line. Tokens: {"{series}, {issue}, {year}"}; padding: {"{issue:03d}"}. Example: {"{series} Tome {issue}"} or {"{series} T{issue:02d}"}. Override these on a series page. Automatic grabs require the rendered title and issue query to match the release title.</p>
  </div>;
}

function BrowserSecurity({ dirty }: { dirty: boolean }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const mode = browserAuthMode();

  async function submit(action: "password" | "logout", event?: FormEvent<HTMLFormElement>) {
    event?.preventDefault();
    const form = event?.currentTarget;
    const fields = new URLSearchParams();
    if (form) {
      new FormData(form).forEach((value, name) => fields.set(name, String(value)));
      if (fields.get("password") !== fields.get("confirmation")) {
        setError("The new passwords do not match.");
        return;
      }
    }
    setError("");
    setBusy(true);
    try {
      await updateBrowserLogin(action, form ? fields : undefined);
      form?.reset();
    } catch (error) {
      setError(error instanceof Error ? error.message : "Could not update the browser login.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="settings-section" aria-labelledby="browser-security-title">
      <h3 id="browser-security-title">Browser Security</h3>
      {mode !== "external" ? (
        <>
          <p className="section-hint">
            {mode === "environment"
              ? "This login is managed by your deployment. Change the configured password and restart Pullarr."
              : "Changing your password signs out every browser session. API keys keep working."}
          </p>
          {dirty && <p className="section-hint">Save your other settings before continuing.</p>}
          {error && <p role="alert">{error}</p>}
          {mode === "managed" && <form onSubmit={(event) => void submit("password", event)}>
            <div className="form-row">
              <label htmlFor="browser-current-password">Current password</label>
              <input id="browser-current-password" name="current" type="password" autoComplete="current-password" maxLength={256} required />
            </div>
            <div className="form-row">
              <label htmlFor="browser-new-password">New password</label>
              <input id="browser-new-password" name="password" type="password" autoComplete="new-password" minLength={8} maxLength={256} required />
            </div>
            <div className="form-row">
              <label htmlFor="browser-confirm-password">Confirm new password</label>
              <input id="browser-confirm-password" name="confirmation" type="password" autoComplete="new-password" minLength={8} maxLength={256} required />
            </div>
            <button className="btn primary" disabled={busy || dirty}>Change Password</button>
          </form>}{" "}
          <button className="btn" type="button" disabled={busy || dirty} onClick={() => void submit("logout")}>Sign Out</button>
        </>
      ) : (
        <p className="section-hint">Pullarr's browser login is disabled for this deployment.</p>
      )}
    </section>
  );
}

function RootFolders() {
  const queryClient = useQueryClient();
  const [path, setPath] = useState("");
  const { data } = useQuery({
    queryKey: ["rootfolders"],
    queryFn: () => api.get<RootFolder[]>("/rootfolders"),
  });

  const add = useMutation({
    mutationFn: () => api.post("/rootfolders", { path }),
    onSuccess: () => {
      setPath("");
      queryClient.invalidateQueries({ queryKey: ["rootfolders"] });
    },
  });

  const remove = useMutation({
    mutationFn: (id: number) => api.del(`/rootfolders/${id}`),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["rootfolders"] }),
  });

  return (
    <div className="settings-section">
      <h3>Root Folders</h3>
      <p className="section-hint">Library locations where series folders and CBZ files are created.</p>
      {data?.map((rf) => (
        <div className="form-row" key={rf.id}>
          <label className="form-path">{rf.path}</label>
          <button className="btn icon-btn" title="Remove root folder" aria-label={`Remove ${rf.path}`} onClick={() => remove.mutate(rf.id)}>
            <Icon name="close" />
          </button>
        </div>
      ))}
      {add.isError && <div className="error-banner">{(add.error as Error).message}</div>}
      {remove.isError && <div className="error-banner">{(remove.error as Error).message}</div>}
      <div className="form-row">
        <input
          type="text"
          placeholder="/data/comics"
          value={path}
          onChange={(e) => setPath(e.target.value)}
        />
        <button className="btn primary" disabled={!path || add.isPending} onClick={() => add.mutate()}>
          + Add
        </button>
      </div>
    </div>
  );
}

function ApiKeyRow({ apiKey, onRemove }: { apiKey: ApiKey; onRemove: () => void }) {
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(apiKey.key);
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      /* clipboard unavailable */
    }
  };
  const used = apiKey.last_used_at
    ? `last used ${new Date(apiKey.last_used_at).toLocaleString()}`
    : "never used";
  return (
    <div className="form-row" style={{ alignItems: "center" }}>
      <div style={{ flex: 1, minWidth: 0 }}>
        <div style={{ fontWeight: 600 }}>{apiKey.name}</div>
        <code
          style={{
            fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace",
            fontSize: 13,
            color: "var(--text-dim)",
            wordBreak: "break-all",
          }}
        >
          {apiKey.key}
        </code>
        <div style={{ fontSize: 12, color: "var(--text-faint)" }}>
          Added {new Date(apiKey.created_at).toLocaleDateString()} · {used}
        </div>
      </div>
      <button className="btn" onClick={copy}>
        {copied ? "Copied" : "Copy"}
      </button>
      <button className="btn icon-btn" title="Revoke key" aria-label={`Revoke ${apiKey.name}`} onClick={onRemove}>
        <Icon name="close" />
      </button>
    </div>
  );
}

function ApiKeys() {
  const queryClient = useQueryClient();
  const [name, setName] = useState("");
  const { data } = useQuery({
    queryKey: ["apikeys"],
    queryFn: () => api.get<ApiKey[]>("/apikeys"),
  });

  const add = useMutation({
    mutationFn: () => api.post<ApiKey>("/apikeys", { name: name.trim() }),
    onSuccess: () => {
      setName("");
      queryClient.invalidateQueries({ queryKey: ["apikeys"] });
    },
  });

  const remove = useMutation({
    mutationFn: (id: number) => api.del(`/apikeys/${id}`),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["apikeys"] }),
  });

  return (
    <div className="settings-section">
      <h3>API Keys</h3>
      <p className="section-hint">
        Create keys for external clients (e.g. NextPanel or scripts) to access the API. Send a
        key as the <code>X-Api-Key</code> header. Any key here grants full access — revoke ones
        you no longer use.
      </p>
      {data?.map((k) => (
        <ApiKeyRow key={k.id} apiKey={k} onRemove={() => remove.mutate(k.id)} />
      ))}
      {data && data.length === 0 && (
        <p style={{ color: "var(--text-faint)", fontSize: 13 }}>No API keys yet.</p>
      )}
      {add.isError && <div className="error-banner">{(add.error as Error).message}</div>}
      {remove.isError && <div className="error-banner">{(remove.error as Error).message}</div>}
      <div className="form-row">
        <input
          type="text"
          placeholder="Key name (e.g. NextPanel)"
          value={name}
          onChange={(e) => setName(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && name.trim() && !add.isPending) add.mutate();
          }}
          style={{ flex: 1, maxWidth: 380 }}
        />
        <button className="btn primary" disabled={!name.trim() || add.isPending} onClick={() => add.mutate()}>
          + Generate Key
        </button>
      </div>
    </div>
  );
}

const SOURCE_HINTS: Record<string, string> = {
  getcomics: "Main-server direct downloads, with ordered Pixeldrain and MediaFire fallback.",
};

export function SourcePriority({
  form,
  setForm,
  switchSite,
}: {
  form: SettingsType;
  setForm: (f: SettingsType) => void;
  /** Saves at once: a Suwayomi site is not part of this form. */
  switchSite: (id: string, enabled: boolean) => void;
}) {
  const extensions = new Map(
    suwayomiEntries(form.suwayomi_sources).map((entry) => [SUWAYOMI_PREFIX + entry.id, entry]),
  );
  const known = Object.keys(form)
    .filter((k) => k.startsWith("source_") && k.endsWith("_enabled"))
    .map((k) => k.slice("source_".length, -"_enabled".length))
    .concat([...extensions.keys()]);
  const order = (form.source_priority ?? "")
    .split(",")
    .map((s) => s.trim())
    .filter((s, i, arr) => s && known.includes(s) && arr.indexOf(s) === i);
  for (const source of known) if (!order.includes(source)) order.push(source);

  const move = (index: number, delta: number) => {
    const next = [...order];
    const target = index + delta;
    if (target < 0 || target >= next.length) return;
    [next[index], next[target]] = [next[target], next[index]];
    setForm({ ...form, source_priority: next.join(",") });
  };

  return (
    <div className="priority-list">
      {order.map((name, i) => {
        const extension = extensions.get(name);
        const label = extension ? extension.name : sourceLabel(name);
        const hint = extension ? "Single issues through Suwayomi." : SOURCE_HINTS[name];
        const enabled = extension ? extension.enabled : form[`source_${name}_enabled`] === "true";
        return (
          <div className={`priority-row${enabled ? "" : " disabled"}`} key={name}>
            <span className="priority-rank">{i + 1}</span>
            <span className="priority-arrows">
              <button className="btn icon-btn" disabled={i === 0} onClick={() => move(i, -1)} title="Higher priority" aria-label="Higher priority">
                <Icon name="arrow-up" />
              </button>
              <button
                className="btn icon-btn"
                disabled={i === order.length - 1}
                onClick={() => move(i, 1)}
                title="Lower priority" aria-label="Lower priority"
              >
                <Icon name="arrow-down" />
              </button>
            </span>
            <span className="priority-name">{label}</span>
            {hint && <span className="priority-hint">{hint}</span>}
            <Toggle
              label={`Enable ${label}`}
              on={enabled}
              onChange={(v) => extension
                ? switchSite(extension.id, v)
                : setForm({ ...form, [`source_${name}_enabled`]: v ? "true" : "false" })}
            />
          </div>
        );
      })}
    </div>
  );
}

function parseLibraryMap(raw: string | undefined): Record<string, number> {
  if (!raw) return {};
  try {
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : {};
  } catch {
    return {};
  }
}

/** Kavita connection: credentials, scan granularity, and which Kavita library
 * each pullarr root folder feeds. Libraries come from the live server so the
 * mapping is a pick-list rather than hand-typed ids. */
function KavitaSettings({
  form,
  setForm,
  set,
  setBool,
  savedUrl,
}: {
  form: SettingsType;
  setForm: (f: SettingsType) => void;
  set: (key: string) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => void;
  setBool: (key: string) => (v: boolean) => void;
  savedUrl: string;
}) {
  const [testResult, setTestResult] = useState<string | null>(null);
  const { data: rootFolders } = useQuery({
    queryKey: ["rootfolders"],
    queryFn: () => api.get<RootFolder[]>("/rootfolders"),
  });

  // Load libraries from the saved connection (not the in-progress form) so
  // typing in the URL field does not fire a request per keystroke.
  const configured = form.kavita_enabled === "true" && !!savedUrl;
  const { data: loaded } = useQuery({
    queryKey: ["kavita-libraries", savedUrl],
    queryFn: () => api.post<KavitaTestResult>("/settings/kavita/test", { url: savedUrl }),
    enabled: configured,
    retry: false,
    staleTime: Infinity,
  });

  const [tested, setTested] = useState<KavitaTestResult | null>(null);
  const test = useMutation({
    mutationFn: () =>
      api.post<KavitaTestResult>("/settings/kavita/test", {
        url: form.kavita_url,
        api_key: form.kavita_api_key,
      }),
    onSuccess: (d) => {
      setTested(d);
      setTestResult(
        `✔ Connected — Kavita ${d.version}, ${d.libraries.length} librar${d.libraries.length === 1 ? "y" : "ies"}`,
      );
    },
    onError: (e) => setTestResult(`✖ ${(e as Error).message}`),
  });

  const libraries = tested?.libraries ?? loaded?.libraries ?? [];
  const map = parseLibraryMap(form.kavita_library_map);

  const setMapping = (rootId: number, libraryId: string) => {
    const next = { ...map };
    if (libraryId) next[String(rootId)] = Number(libraryId);
    else delete next[String(rootId)];
    setForm({
      ...form,
      kavita_library_map: Object.keys(next).length ? JSON.stringify(next) : "",
    });
  };

  return (
    <div className="settings-section">
      <h3>Connect — Kavita</h3>
      <p className="section-hint">
        Trigger a Kavita scan after issues are imported so new downloads appear in the reader
        right away. Create an API key in Kavita under Settings → Account → API Key.
        Re-enter the API key after changing the URL, before testing or saving.
      </p>
      <div className="form-row">
        <label>Enabled</label>
        <Toggle label="Enable Kavita" on={form.kavita_enabled === "true"} onChange={setBool("kavita_enabled")} />
      </div>
      <div className="form-row">
        <label>URL</label>
        <input
          type="text"
          inputMode="url"
          autoCapitalize="none"
          autoCorrect="off"
          placeholder="http://kavita:5000"
          value={form.kavita_url ?? ""}
          onChange={set("kavita_url")}
        />
      </div>
      <div className="form-row">
        <label>API key</label>
        <input type="password" value={form.kavita_api_key ?? ""} onChange={set("kavita_api_key")} />
      </div>
      <div className="form-row">
        <label>Scan scope</label>
        <select value={form.kavita_scan_mode ?? "series"} onChange={set("kavita_scan_mode")}>
          <option value="series">Series (falls back to library for new series)</option>
          <option value="library">Whole library every time</option>
        </select>
      </div>
      <p className="section-hint">
        A series scan only walks the affected series folder. Kavita cannot scan a series it has
        never seen, so the first import for a newly added series scans its whole library — as does
        a title Kavita holds more than once, since guessing between reboots could scan the wrong
        one.
      </p>
      <div className="form-row">
        <label></label>
        <button
          className="btn"
          onClick={() => test.mutate()}
          disabled={test.isPending || !form.kavita_url}
        >
          Test Connection
        </button>
        {testResult && (
          <span
            style={{ fontSize: 13, color: testResult.startsWith("✔") ? "var(--success)" : "var(--danger)" }}
          >
            <Icon name={testResult.startsWith("✔") ? "check" : "close"} /> {testResult.replace(/^[✔✖]\s*/, "")}
          </span>
        )}
      </div>
      <h4 style={{ margin: "16px 0 4px", fontSize: 14 }}>Library mapping</h4>
      <p className="section-hint">
        Which Kavita library each root folder belongs to — useful when DC, Marvel and other
        publishers live in separate libraries. Pullarr matches by folder name, so leave rows on
        “Match by path” unless pullarr and Kavita mount the library at paths with nothing in
        common.
      </p>
      {libraries.length === 0 && (
        <p className="section-hint">
          Test the connection to load the libraries available for mapping.
        </p>
      )}
      {rootFolders?.map((rf) => (
        <div className="form-row" key={rf.id}>
          <label className="form-path">{rf.path}</label>
          <select
            value={map[String(rf.id)] ?? ""}
            onChange={(e) => setMapping(rf.id, e.target.value)}
            disabled={libraries.length === 0}
          >
            <option value="">Match by path</option>
            {libraries.map((lib) => (
              <option value={lib.id} key={lib.id}>
                {lib.name}
              </option>
            ))}
          </select>
        </div>
      ))}
    </div>
  );
}

// Keep unsaved values only in this tab’s memory, never in browser storage.
let settingsDraft: SettingsType | null = null;

export default function Settings() {
  const queryClient = useQueryClient();
  const { data: saved, isLoading, isError, error, refetch } = useQuery({
    queryKey: ["settings"],
    queryFn: () => api.get<SettingsType>("/settings"),
  });

  const { hash } = useLocation();
  useEffect(() => {
    if (saved && hash === "#automation") document.getElementById("automation")?.scrollIntoView();
  }, [hash, Boolean(saved)]);

  // Only the edits are kept, on top of what is saved. Suwayomi and Prowlarr
  // save their changes at once, which must not discard what is typed here.
  const [draft, setDraft] = useState<SettingsType | null>(() => settingsDraft);
  const form: SettingsType = { ...saved, ...draft };
  const edits = saved ? changedSettings(form, saved) : {};
  const setForm = (value: SettingsType) => {
    settingsDraft = changedSettings(value, saved ?? {});
    setDraft(settingsDraft);
  };
  const discardDraft = () => { settingsDraft = null; setDraft(null); };
  const dirty = Object.keys(edits).length > 0;
  useEffect(() => {
    const warn = (event: BeforeUnloadEvent) => {
      if (dirty) event.preventDefault();
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty]);

  const save = useMutation({
    mutationFn: () => api.put<SettingsType>("/settings", edits),
    onSuccess: (data) => {
      queryClient.setQueryData(["settings"], data);
      queryClient.invalidateQueries({ queryKey: ["schedule"] });
      queryClient.invalidateQueries({ queryKey: ["source-labels"] });
      queryClient.invalidateQueries({ queryKey: ["sources"] });
      discardDraft();
    },
  });

  const switchSite = useMutation({
    mutationFn: ({ id, enabled }: { id: string; enabled: boolean }) =>
      api.patch<Suwayomi>(`/suwayomi/sites/${encodeURIComponent(id)}`, { enabled }),
    onSuccess: (overview) => {
      queryClient.setQueryData(["suwayomi"], overview);
      return queryClient.invalidateQueries({ queryKey: ["settings"] });
    },
  });

  const testQbt = useMutation({
    mutationFn: () =>
      api.post<{ version: string; import_path?: string; warning?: string }>("/settings/qbittorrent/test", {
        url: form.qbittorrent_url,
        username: form.qbittorrent_username,
        password: form.qbittorrent_password,
        category: form.qbittorrent_category,
      }),
  });

  const testTransmission = useMutation({
    mutationFn: () => api.post<{ version: string }>("/settings/transmission/test", {
      url: form.transmission_url ?? "",
      username: form.transmission_username ?? "",
      password: form.transmission_password ?? "",
    }),
  });

  const [cvTest, setCvTest] = useState<string | null>(null);
  const testCv = useMutation({
    mutationFn: () =>
      api.post("/settings/comicvine/test", { api_key: form.comicvine_api_key }),
    onSuccess: () => setCvTest("✔ ComicVine key works"),
    onError: (e) => setCvTest(`✖ ${(e as Error).message}`),
  });
  const [metronTest, setMetronTest] = useState<string | null>(null);
  const testMetron = useMutation({
    mutationFn: () => api.post<{ results: number }>("/settings/metron/test", {
      username: form.metron_username,
      password: form.metron_password,
    }),
    onSuccess: (d) => setMetronTest(`✔ Connected — ${d.results} matching test results`),
    onError: (e) => setMetronTest(`✖ ${(e as Error).message}`),
  });
  const [webhookTest, setWebhookTest] = useState<string | null>(null);
  const testWebhook = useMutation({
    mutationFn: () =>
      api.post("/settings/webhook/test", {
        url: form.webhook_url,
        secret: form.webhook_secret,
      }),
    onSuccess: () => setWebhookTest("✔ Webhook delivered"),
    onError: (e) => setWebhookTest(`✖ ${(e as Error).message}`),
  });
  const [browsingDdl, setBrowsingDdl] = useState(false);

  if (isError) {
    return <><Toolbar title="Settings" /><div className="content"><QueryError error={error} retry={() => refetch()} /></div></>;
  }
  if (isLoading || !saved) {
    return (
      <>
        <Toolbar title="Settings" />
        <Spinner />
      </>
    );
  }

  const set = (key: string) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => {
    if (key.startsWith("qbittorrent_")) testQbt.reset();
    setForm({ ...form, [key]: e.target.value });
  };
  const setBool = (key: string) => (v: boolean) => setForm({ ...form, [key]: v ? "true" : "false" });

  const text = (key: string, secret = false) => (
    <input id={key} type={secret ? "password" : "text"} value={form[key] ?? ""} onChange={set(key)} />
  );

  return (
    <>
      <Toolbar title="Settings">
        {dirty && <><span style={{ color: "var(--warning)", fontSize: 13 }}>Unsaved draft — kept while you navigate</span><button className="btn" onClick={discardDraft}>Discard changes</button></>}
        {save.isSuccess && !dirty && <span style={{ color: "var(--success)", fontSize: 13 }}>Saved</span>}
        <button className="btn primary" onClick={() => save.mutate()} disabled={save.isPending || !dirty}>
          Save Changes
        </button>
      </Toolbar>
      <div className="content">
        <BrowserSecurity dirty={dirty} />
        <RootFolders />
        <ApiKeys />
        {save.isError && <div className="error-banner" role="alert">{(save.error as Error).message}</div>}

        <div className="settings-section">
          <h3>Media Management</h3>
          <p className="section-hint">
            Include {"{issue}"} or {"{issue:03d}"} in issue names. Add {"{series}"}, {"{year}"} or {"{title}"} as needed.
            Output is Komga/Kavita-friendly (CBZ/CBR kept as downloaded, ComicInfo.xml added to CBZ).
          </p>
          <div className="form-row">
            <label>Issue naming</label>
            {text("naming_template")}
          </div>
        </div>
        <div className="settings-section" id="automation">
          <h3>Automation</h3>
          <p className="section-hint">
            The monitor refreshes metadata, scans folders and searches for missing issues.
            Pausing lets the current series finish. Manual searches and queued downloads continue.{" "}
            <Link to="/activity?tab=jobs">View scheduled tasks</Link>
          </p>
          <div className="form-row">
            <label>Automatic monitoring</label>
            <Toggle label="Automatic monitoring" on={form.monitor_enabled !== "false"} onChange={setBool("monitor_enabled")} />
          </div>
          <div className="form-row">
            <label htmlFor="monitor_interval_minutes">Monitor interval (minutes)</label>
            {text("monitor_interval_minutes")}
          </div>
          <div className="form-row">
            <label htmlFor="finished_series_check_days">Finished, complete series (days)</label>
            {text("finished_series_check_days")}
            <span style={{ color: "var(--text-faint)", fontSize: 13 }}>Applies only when all issues are downloaded.</span>
          </div>
          <div className="form-row">
            <label htmlFor="download_retry_attempts">Download retries</label>
            {text("download_retry_attempts")}
            <span style={{ color: "var(--text-faint)", fontSize: 13 }}>Retries transient failures with exponential backoff.</span>
          </div>
        </div>

        <div className="settings-section">
          <h3>Metadata enrichment — Metron (optional)</h3>
          <p className="section-hint">Adds issue summaries, creators, arcs, page counts, status, and collected-edition reprint mappings using ComicVine ID cross-references.</p>
          <div className="form-row"><label>Enabled</label><Toggle label="Enable Metron" on={form.metron_enabled === "true"} onChange={setBool("metron_enabled")} /></div>
          <div className="form-row"><label>Username</label>{text("metron_username")}</div>
          <div className="form-row"><label>Password</label>{text("metron_password", true)}</div>
          <div className="form-row"><label>Issues per refresh</label>{text("metron_issue_enrichment_limit")}
            <span style={{ color: "var(--text-faint)", fontSize: 13 }}>Gradually enriches large series while respecting Metron rate limits.</span>
          </div>
          <div className="form-row"><label></label><button className="btn" onClick={() => testMetron.mutate()} disabled={testMetron.isPending}>Test Metron</button>
            {metronTest && <span style={{ fontSize: 13, color: metronTest.startsWith("✔") ? "var(--success)" : "var(--danger)" }}><Icon name={metronTest.startsWith("✔") ? "check" : "close"} /> {metronTest.replace(/^[✔✖]\s*/, "")}</span>}
          </div>
        </div>

        <div className="settings-section">
          <h3>Metadata — ComicVine</h3>
          <p className="section-hint">
            Series and issue lists come from ComicVine. Get a free API key at
            comicvine.gamespot.com/api and paste it here — search won't work without it.
          </p>
          <div className="form-row">
            <label>API key</label>
            {text("comicvine_api_key", true)}
          </div>
          <div className="form-row">
            <label></label>
            <button className="btn" onClick={() => testCv.mutate()} disabled={testCv.isPending}>
              Test Key
            </button>
            {cvTest && (
              <span style={{ fontSize: 13, color: cvTest.startsWith("✔") ? "var(--success)" : "var(--danger)" }}>
                <Icon name={cvTest.startsWith("✔") ? "check" : "close"} /> {cvTest.replace(/^[✔✖]\s*/, "")}
              </span>
            )}
          </div>
        </div>

        <div className="settings-section">
          <h3>Sources</h3>
          <p className="section-hint">
            Releases are found and downloaded from the highest-priority enabled source.
          </p>
          <ErrorNotice error={switchSite.error} />
          <SourcePriority form={form} setForm={setForm}
            switchSite={(id, enabled) => switchSite.mutate({ id, enabled })} />
          <div className="form-row">
            <label>GetComics base URL</label>
            {text("getcomics_base_url")}
          </div>
          <div className="form-row">
            <label>Download service order</label>
            {text("getcomics_service_preference")}
            <span style={{ color: "var(--text-faint)", fontSize: 13 }}>Comma-separated: main, pixeldrain, mediafire.</span>
          </div>
          <div className="form-row">
            <label>HTTP proxy (optional)</label>
            {text("getcomics_proxy")}
            <span style={{ color: "var(--text-faint)", fontSize: 13 }}>
              Routes all GetComics traffic (searches + downloads) through this proxy, e.g. a
              VPN-side Privoxy such as http://gluetun:8118.
            </span>
          </div>
          <div className="form-row">
            <label>DDL staging directory</label>
            {text("ddl_directory")}
            <button className="btn" onClick={() => setBrowsingDdl(true)}>
              Browse...
            </button>
            <span style={{ color: "var(--text-faint)", fontSize: 13 }}>
              Where downloads land before import. Empty = &lt;data dir&gt;/ddl.
            </span>
          </div>
          <div className="form-row">
            <label htmlFor="quarantine_retention_days">Quarantine retention (days)</label>
            <input
              id="quarantine_retention_days"
              type="number" min="0" max="365" step="1"
              aria-describedby="quarantine-hint"
              value={form.quarantine_retention_days ?? "2"}
              onChange={set("quarantine_retention_days")}
            />
            <span id="quarantine-hint" style={{ color: "var(--text-dim)", fontSize: 13 }}>
              Pullarr checks hourly and deletes inactive quarantined downloads after this many days.
              The default is 2 days. Set to 0 to keep files indefinitely.
            </span>
          </div>
        </div>

        <SuwayomiSettings saved={saved} />
        <ProwlarrSettings torrentsEnabled={saved.qbittorrent_enabled === "true" || saved.transmission_enabled === "true"} />
        <TorznabSettings form={form} setForm={setForm} />

        {form.qbittorrent_enabled === "true" && form.transmission_enabled === "true" && (
          <div className="settings-section">
            <div className="form-row">
              <label htmlFor="torrent_download_client">Client for new torrent grabs</label>
              <select id="torrent_download_client" value={form.torrent_download_client ?? "qbittorrent"} onChange={set("torrent_download_client")}>
                <option value="qbittorrent">qBittorrent</option>
                <option value="transmission">Transmission</option>
              </select>
            </div>
          </div>
        )}

        <div className="settings-section">
          <h3>Download Client — qBittorrent (optional)</h3>
          <p className="section-hint">
            Re-enter the password after changing the URL or username, before testing or saving.
          </p>
          <div className="form-row">
            <label>Enabled</label>
            <Toggle label="Enable qBittorrent" on={form.qbittorrent_enabled === "true"} onChange={setBool("qbittorrent_enabled")} />
          </div>
          <div className="form-row">
            <label>URL</label>
            {text("qbittorrent_url")}
          </div>
          <div className="form-row">
            <label>Username</label>
            {text("qbittorrent_username")}
          </div>
          <div className="form-row">
            <label>Password</label>
            {text("qbittorrent_password", true)}
          </div>
          <div className="form-row">
            <label htmlFor="qbittorrent_category">Category</label>
            {text("qbittorrent_category")}
          </div>
          <div className="form-row">
            <label></label>
            <button className="btn" aria-label="Test Connection to qBittorrent" onClick={() => testQbt.mutate()} disabled={testQbt.isPending}>
              Test Connection
            </button>
            {testQbt.isError && <span role="alert" style={{ color: "var(--danger)" }}>{testQbt.error.message}</span>}
            {testQbt.data && (
              <span role="status" style={{ fontSize: 13, overflowWrap: "anywhere", color: testQbt.data.warning ? "var(--warning)" : "var(--success)" }}>
                <Icon name={testQbt.data.warning ? "warning" : "check"} /> Connected to qBittorrent {testQbt.data.version}.{" "}
                {testQbt.data.warning || (testQbt.data.import_path && <>Pullarr can read <code>{testQbt.data.import_path}</code>.</>)}
              </span>
            )}
          </div>
        </div>

        <div className="settings-section">
          <h3>Download Client — Transmission (optional)</h3>
          <div className="form-row">
            <Toggle label="Enable Transmission" on={form.transmission_enabled === "true"} onChange={setBool("transmission_enabled")} />
          </div>
          <div className="form-row">
            <label htmlFor="transmission_url">Transmission RPC URL</label>
            {text("transmission_url")}
          </div>
          <div className="form-row">
            <label htmlFor="transmission_username">Transmission username</label>
            {text("transmission_username")}
          </div>
          <div className="form-row">
            <label htmlFor="transmission_password">Transmission password</label>
            {text("transmission_password", true)}
          </div>
          <div className="form-row">
            <label htmlFor="transmission_download_dir">Transmission download directory</label>
            {text("transmission_download_dir")}
            <span className="section-hint">Leave blank to use the daemon default. The path must be accessible in both apps.</span>
          </div>
          <div className="form-row">
            <button className="btn" onClick={() => testTransmission.mutate()} disabled={testTransmission.isPending}>
              Test Transmission
            </button>
            {testTransmission.isSuccess && <span role="status">Connected to Transmission {testTransmission.data.version}</span>}
            {testTransmission.isError && <span role="alert">{testTransmission.error.message}</span>}
          </div>
        </div>

        <KavitaSettings
          form={form}
          setForm={setForm}
          set={set}
          setBool={setBool}
          savedUrl={saved.kavita_url ?? ""}
        />

        <div className="settings-section">
          <h3>Connect — Webhook</h3>
          <p className="section-hint">
            Notify a request manager (e.g. NextPanel) whenever issues are imported, so requests
            flip to Available instantly. Point the URL at NextPanel's
            /api/v1/webhooks/pullarr endpoint and paste the same webhook secret configured there.
            Re-enter the secret after changing the URL, before testing or saving.
          </p>
          <div className="form-row">
            <label>Enabled</label>
            <Toggle label="Enable webhooks" on={form.webhook_enabled === "true"} onChange={setBool("webhook_enabled")} />
          </div>
          <div className="form-row">
            <label>Webhook URL</label>
            {text("webhook_url")}
          </div>
          <div className="form-row">
            <label>Secret</label>
            {text("webhook_secret", true)}
          </div>
          <div className="form-row">
            <label></label>
            <button className="btn" onClick={() => testWebhook.mutate()} disabled={testWebhook.isPending || !form.webhook_url}>
              Send Test Event
            </button>
            {webhookTest && (
              <span style={{ fontSize: 13, color: webhookTest.startsWith("✔") ? "var(--success)" : "var(--danger)" }}>
                <Icon name={webhookTest.startsWith("✔") ? "check" : "close"} /> {webhookTest.replace(/^[✔✖]\s*/, "")}
              </span>
            )}
          </div>
        </div>
      </div>
      {browsingDdl && (
        <FolderBrowser
          onPick={(path) => {
            setForm({ ...form, ddl_directory: path });
            setBrowsingDdl(false);
          }}
          onClose={() => setBrowsingDdl(false)}
        />
      )}
    </>
  );
}
