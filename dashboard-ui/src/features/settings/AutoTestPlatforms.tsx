import { ChevronDown, Download, Globe, LoaderCircle, Pencil, Plus, Save, Terminal } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import { ApiError } from "../../app/api";
import { DashboardIcon, IconTile } from "../../shared/DashboardIcon";
import { useI18n } from "../../shared/i18n";
import type { TestPlatformProfile as Profile, TestPlatformEnvironment } from "../../shared/types";
import { BuildCommandField, newEnvironment, PlatformEditor, type PlatformEditorMode } from "./PlatformEditor";
import { platformLabels, platformNames, type PlatformLabels } from "./platformLabels";
import "./autoTestPlatforms.css";

function sourceHost(url?: string) {
  if (!url || !URL.canParse(url)) return;
  const { protocol, host } = new URL(url);
  if (protocol === "https:" || protocol === "http:") return host;
}

function platformSource(profile: Profile, labels: PlatformLabels, notConfigured: string, preview?: string) {
  const env = profile.environments[0];
  if (profile.platform === "web") {
    const detail = env.app_url?.trim() ? sourceHost(env.app_url) : notConfigured;
    if (env.startup_command.trim()) return { icon: Terminal, label: labels.start, detail };
    return { icon: Globe, label: env.app_url?.trim() ? labels.direct : labels.appUrl, detail };
  }
  if (env.fetch_url?.trim()) {
    // A replacement URL can contain credentials. Only summarize the saved preview.
    const detail = env.fetch_url === "**********" ? sourceHost(preview) : undefined;
    return { icon: Download, label: labels.download, detail };
  }
  const detail = env.build_command?.trim() ? labels.customCommand : labels.agentCommand;
  return { icon: Terminal, label: labels.build, detail };
}

export function AutoTestPlatforms({ profiles, version, previews, repositories, onSave, onDirtyChange }: {
  previews?: Record<string, Record<string, string>>;
  profiles: Profile[]; version?: string; repositories: string[]; onSave: (profiles: Profile[], version?: string) => Promise<boolean>;
  onDirtyChange: (dirty: boolean) => void;
}): React.JSX.Element {
  const { locale, t } = useI18n();
  const l = platformLabels[locale];
  const titleId = useId();
  const [draft, setDraft] = useState<Profile[] | null>(null);
  const [expanded, setExpanded] = useState<number | null>(null);
  const [editing, setEditing] = useState<{ index: number; mode: PlatformEditorMode } | null>(null);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string>();
  const editVersion = useRef(version);
  const current = draft ?? profiles;
  const modified = draft !== null && JSON.stringify(draft) !== JSON.stringify(profiles);
  const dirty = modified || editing !== null;
  useEffect(() => { onDirtyChange(dirty); }, [dirty, onDirtyChange]);

  function updateDefault(index: number, patch: Partial<TestPlatformEnvironment>): void {
    if (!modified) editVersion.current = version;
    setSaveError(undefined);
    setDraft(current.map((profile, position) => {
      if (position !== index) return profile;
      const [first, ...rest] = profile.environments;
      return { ...profile, environments: [{ ...first, ...patch }, ...rest] };
    }));
  }
  async function save(next: Profile[]): Promise<void> {
    if (next.some(profile => profile.platform === "web" && profile.environments.some(env => env.startup_command.trim() && !env.app_url?.trim()))) {
      setSaveError(l.startupUrlRequired);
      return;
    }
    setSaving(true);
    setSaveError(undefined);
    try {
      if (!await onSave(next, editVersion.current)) return;
      setDraft(null);
      setEditing(null);
      setExpanded(null);
    } catch (reason) {
      setSaveError(reason instanceof ApiError ? reason.message : t("app.dashboardRequestFailed"));
    } finally {
      setSaving(false);
    }
  }

  function edit(index: number, mode: PlatformEditorMode): void {
    if (!modified) editVersion.current = version;
    setSaveError(undefined);
    setEditing({ index, mode });
  }
  const blank: Profile = { name: "", platform: "web", repository: "", environments: [newEnvironment("DEV", "development")] };
  return <section className="at-platforms" aria-labelledby={titleId}>
    <header className="at-platform-toolbar">
      <h3 id={titleId}>{l.title}<span className="at-count">{current.length}</span></h3>
      <button type="button" className="button button-primary" aria-label={l.add} title={l.add} disabled={saving || current.length >= 64}
        onClick={() => edit(current.length, "add")}>
        <Plus size={15} aria-hidden="true" /><span>{l.add}</span>
      </button>
    </header>
    {current.map((profile, index) => {
      const environment = profile.environments[0];
      const isWeb = profile.platform === "web";
      const preview = previews?.[profile.name]?.[environment.name];
      const { icon: SourceIcon, label, detail } = platformSource(profile, l, t("settings.notConfigured"), preview);
      const open = expanded === index;
      const sourceId = titleId + "-source-" + index;
      return <article key={index} className="at-card">
        <header className="at-card-identity">
          <IconTile name={profile.platform} />
          <div className="at-card-name">
            <h4>{profile.name}</h4>
            <p>{platformNames[profile.platform]}{(isWeb || profile.name !== profile.repository) && ` · ${profile.repository}`}</p>
          </div>
        </header>
        <button type="button" className="button at-source" aria-expanded={open} aria-controls={sourceId}
          aria-describedby={detail ? sourceId + "-detail" : undefined}
          aria-label={`${label} · ${profile.name}`} onClick={() => setExpanded(open ? null : index)}>
          <SourceIcon size={16} aria-hidden />
          <span className="at-source-summary">
            {label}
            {detail && <span id={sourceId + "-detail"} title={detail}>{detail}</span>}
          </span>
          <ChevronDown size={15} aria-hidden />
        </button>
        <div className="at-card-account">
          <button className="button button-secondary at-manage" type="button" disabled={saving}
            aria-label={`${l.manage} · ${profile.name}`} aria-describedby={sourceId + "-count"} onClick={() => edit(index, "accounts")}>
            <DashboardIcon name="accounts" size={15} /><span>{l.manage}</span>
            <span className="at-count" id={sourceId + "-count"}>{environment.accounts.length}</span>
          </button>
        </div>
        <button type="button" className="button at-icon-button at-card-edit" disabled={saving}
          aria-label={`${l.edit} · ${profile.name}`} title={l.edit} onClick={() => edit(index, "edit")}>
          <Pencil size={15} aria-hidden="true" />
        </button>
        <div id={sourceId} className="at-source-fields" hidden={!open}>
          {isWeb ? <>
            <label className="at-card-field">
              <span className="at-field-title">{l.appUrl}</span>
              <input className="text-input mono" type="url" placeholder="https://…" value={environment.app_url ?? ""}
                disabled={saving} onChange={e => updateDefault(index, { app_url: e.target.value })} />
            </label>
            <label className="at-card-field">
              <span className="at-field-title">{l.launch}</span>
              <input className="text-input mono" value={environment.startup_command} disabled={saving}
                maxLength={1024} spellCheck={false} onChange={e => updateDefault(index, { startup_command: e.target.value })} />
            </label>
          </> : <BuildCommandField environment={environment} preview={preview} labels={l} disabled={saving}
            onChange={patch => updateDefault(index, patch)} />}
        </div>
      </article>;
    })}
    {modified && <div className="settings-actions at-platform-actions">
      {saveError && !editing ? <span className="at-save-error" role="alert">{saveError}</span>
        : <span className="unsaved-label">{t("settings.unsaved")}</span>}
      <button type="button" className="button button-secondary" disabled={saving} onClick={() => setDraft(null)}>{l.revert}</button>
      <button type="button" className="button button-primary" disabled={saving} onClick={() => void save(current)}>
        {saving ? <LoaderCircle size={15} className="spin" aria-hidden="true" /> : <Save size={15} aria-hidden="true" />}
        {l.savePlatforms}
      </button>
    </div>}
    {editing && <PlatformEditor mode={editing.mode}
      previews={previews?.[current[editing.index]?.name]}
      initial={current[editing.index] ?? blank} names={current.filter((_, index) => index !== editing.index).map(p => p.name)}
      repositories={repositories} labels={l} saving={saving} saveError={saveError} saveLabel={modified ? l.savePlatforms : l.save}
      onCancel={() => { setSaveError(undefined); setEditing(null); }}
      onSave={profile => {
        const next = [...current];
        next[editing.index] = profile;
        void save(next);
      }} />}
  </section>;
}
