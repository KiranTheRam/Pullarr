const SOURCE_LABELS: Record<string, string> = {
  getcomics: "GetComics",
};

export const SUWAYOMI_PREFIX = "suwayomi:";

/** Names of the user's Suwayomi sources, loaded once by the app shell. */
let suwayomiLabels: Record<string, string> = {};

export function setSuwayomiLabels(labels: Record<string, string>): void {
  suwayomiLabels = labels;
}

export function sourceLabel(name: string): string {
  if (name.startsWith(SUWAYOMI_PREFIX)) {
    // files keep their source after it is removed from the settings
    const label = suwayomiLabels[name];
    return label ? `${label} · Suwayomi` : `Suwayomi source ${name.slice(SUWAYOMI_PREFIX.length)}`;
  }
  return SOURCE_LABELS[name] ?? name;
}

export interface SuwayomiEntry {
  id: string;
  name: string;
  enabled: boolean;
  /** Whether refreshes may link series on this site by title and year. */
  auto_link: boolean;
}

export function suwayomiEntries(raw: string | undefined): SuwayomiEntry[] {
  try {
    const parsed = JSON.parse(raw || "[]");
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
}
