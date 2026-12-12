import { LoaderCircle, Monitor, Pencil, Plus, Save, Smartphone, Users } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import { ApiError } from "../../app/api";
import { useI18n } from "../../shared/i18n";
import type { TestPlatformProfile as Profile, TestPlatformEnvironment } from "../../shared/types";
import { BuildCommandField, newEnvironment, PlatformEditor, type PlatformEditorMode } from "./PlatformEditor";
import { platformLabels, platformNames } from "./platformLabels";
import "./autoTestPlatforms.css";

export function AutoTestPlatforms({ profiles, version, repositories, onSave, onDirtyChange }: {
  profiles: Profile[]; version?: string; repositories: string[]; onSave: (profiles: Profile[], version?: string) => Promise<boolean>;
  onDirtyChange: (dirty: boolean) => void;
}): React.JSX.Element {
  const { locale, t } = useI18n();
  const l = platformLabels[locale];
  const titleId = useId();
  const [draft, setDraft] = useState<Profile[] | null>(null);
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
    if (next.some(profile => profile.platform === "android" && profile.environments.some(env => !env.build_command?.trim()))) {
      setSaveError(l.required);
      return;
    }
    setSaving(true);
    setSaveError(undefined);
    try {
      if (!await onSave(next, editVersion.current)) return;
      setDraft(null);
      setEditing(null);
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
      <button type="button" className="button button-secondary" disabled={saving || current.length >= 64}
        onClick={() => edit(current.length, "add")}>
        <Plus size={15} aria-hidden="true" />{l.add}
      </button>
    </header>
    {current.map((profile, index) => {
      const environment = profile.environments[0];
      const isWeb = profile.platform === "web";
      const appUrl = isWeb ? environment.app_url : undefined;
      const Icon = isWeb ? Monitor : Smartphone;
      return <article key={index} className="at-card">
        <header className="at-card-identity">
          <span className={`workspace-glyph ${isWeb ? "glyph-blue" : "glyph-violet"}`}><Icon size={18} aria-hidden="true" /></span>
          <div className="at-card-name">
            <h4>{profile.name}</h4>
            <p>{platformNames[profile.platform]}{(isWeb || profile.name !== profile.repository) && ` · ${profile.repository}`}</p>
          </div>
        </header>
        <div className="at-card-field at-card-command">
          {!isWeb ? (
            <BuildCommandField platform={profile.platform} environment={environment} labels={l} disabled={saving}
              onChange={patch => updateDefault(index, patch)} />
          ) : appUrl ? (
            <label className="at-card-field">
              <span className="at-field-heading">
                <span className="at-field-title">{l.launch}</span>
                <span className="at-card-target mono">{appUrl.match(/^https?:\/\/[^/?#]+/i)?.[0]}</span>
              </span>
              <input className="text-input mono" aria-label={l.launch} value={environment.startup_command} disabled={saving}
                maxLength={1024} spellCheck={false}
                onChange={e => updateDefault(index, { startup_command: e.target.value })} />
            </label>
          ) : <span className="at-card-target">
            {environment.startup_command.trim() ? l.startupUrlRequired : l.localBuild}
          </span>}
        </div>
        <div className="at-card-account">
          <div className="at-field-heading">
            <span className="at-field-title">{isWeb ? l.loginAccounts : l.testAccounts}</span>
            <span className="at-count">{environment.accounts.length}</span>
          </div>
          <div className="at-account-list-row">
            <button className="button button-secondary at-manage" type="button" disabled={saving}
              aria-label={`${l.manage} · ${profile.name}`} onClick={() => edit(index, "accounts")}>
              <Users size={15} aria-hidden="true" />{l.manage}
            </button>
            {isWeb && environment.accounts.length > 0 && (
              <ul className="at-account-list" aria-label={`${profile.name} · ${l.loginAccounts}`}>
                {environment.accounts.map((account, accountIndex) =>
                  <li key={accountIndex}>{account.username ?? (account.note || l.legacyAccount)}</li>)}
              </ul>
            )}
          </div>
        </div>
        <button type="button" className="button at-icon-button at-card-edit" disabled={saving}
          aria-label={`${l.edit} · ${profile.name}`} title={l.edit} onClick={() => edit(index, "edit")}>
          <Pencil size={15} aria-hidden="true" />
        </button>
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
