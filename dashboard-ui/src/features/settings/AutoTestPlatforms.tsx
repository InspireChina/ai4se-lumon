import { Monitor, Pencil, Plus, Settings2, Smartphone } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import { useI18n } from "../../shared/i18n";
import type { TestPlatformProfile as Profile, TestPlatformEnvironment } from "../../shared/types";
import { newEnvironment, PlatformEditor, type PlatformEditorMode } from "./PlatformEditor";
import { platformLabels } from "./platformLabels";
import "./autoTestPlatforms.css";

export function AutoTestPlatforms({ profiles, version, repositories, onSave, onDirtyChange }: {
  profiles: Profile[]; version?: string; repositories: string[]; onSave: (profiles: Profile[], version?: string) => Promise<boolean>;
  onDirtyChange: (dirty: boolean) => void;
}): React.JSX.Element {
  const { locale } = useI18n();
  const l = platformLabels[locale];
  const titleId = useId();
  const [draft, setDraft] = useState<Profile[] | null>(null);
  const [editing, setEditing] = useState<{ index: number; mode: PlatformEditorMode } | null>(null);
  const [saving, setSaving] = useState(false);
  const editVersion = useRef(version);
  const current = draft ?? profiles;
  const modified = draft !== null && JSON.stringify(draft) !== JSON.stringify(profiles);
  const dirty = modified || editing !== null;
  useEffect(() => { onDirtyChange(dirty); }, [dirty, onDirtyChange]);

  function updateDefault(index: number, patch: Partial<TestPlatformEnvironment>): void {
    if (!modified) editVersion.current = version;
    setDraft(current.map((p,i) => i === index ? { ...p, environments: [{ ...p.environments[0], ...patch }, ...p.environments.slice(1)] } : p));
  }
  async function save(next: Profile[]): Promise<void> {
    setSaving(true);
    try { if (await onSave(next, editVersion.current)) { setDraft(null); setEditing(null); } }
    finally { setSaving(false); }
  }
  function edit(index: number, mode: PlatformEditorMode): void {
    if (!modified) editVersion.current = version;
    setEditing({ index, mode });
  }
  const blank: Profile = { name: "", platform: "web", repository: "", environments: [newEnvironment("DEV", "development")] };
  return <section className="at-platforms" aria-labelledby={titleId}>
    <header className="at-platform-toolbar">
      <h3 id={titleId}>{l.title}</h3>
      <div className="at-platform-actions">
        {modified && <>
          <button type="button" className="button" disabled={saving} onClick={() => setDraft(null)}>{l.revert}</button>
          <button type="button" className="button button-primary" disabled={saving}
            onClick={() => void save(current)}>{l.savePlatforms}</button>
        </>}
        <button type="button" className="button button-secondary"
          disabled={saving || current.length >= 64} onClick={() => edit(current.length, "add")}>
          <Plus size={16} aria-hidden="true" />{l.add}
        </button>
      </div>
    </header>
    {current.map((profile, index) => {
      const environment = profile.environments[0];
      const isWeb = profile.platform === "web";
      const appUrl = isWeb ? environment.app_url : undefined;
      const customBuild = !isWeb && Boolean(environment.build_command);
      const Icon = isWeb ? Monitor : Smartphone;
      return <article key={index} className="at-card">
        <header className="at-card-identity">
          <span className="workspace-glyph at-glyph-platform"><Icon size={18} aria-hidden="true" /></span>
          <div className="at-card-name"><h4>{profile.name}</h4><p>{isWeb ? "Web" : "iOS"} · {profile.repository}</p></div>
        </header>
        <div className="at-card-field at-card-command">
          {appUrl ? <>
            <span className="at-card-target mono">{appUrl.match(/^https?:\/\/[^/?#]+/i)?.[0]}</span>
            <label className="at-card-field">
              <span className="at-field-title">{l.launch}</span>
              <input className="text-input mono" value={environment.startup_command} disabled={saving}
                maxLength={1024} spellCheck={false}
                onChange={e => updateDefault(index, { startup_command: e.target.value })} />
            </label>
          </> : customBuild ? <>
            <span className="at-field-title">{l.customBuild}</span>
            <span className="at-card-target mono">{environment.app_path || l.detectApp}</span>
          </> : <span className="at-card-target">
            {isWeb ? (environment.startup_command.trim() ? l.startupUrlRequired : l.localBuild) : l.xcodeBuild}
          </span>}
        </div>
        <div className="at-card-account at-card-field">
          <span className="at-field-title">{l.loginAccounts}</span>
          <div className="at-account-list-row">
            {environment.accounts.length > 0 ? (
              <ul className="at-account-list" aria-label={`${profile.name} · ${l.loginAccounts}`}>
                {environment.accounts.map((account, accountIndex) =>
                  <li key={accountIndex}>{account.username ?? (account.note || l.legacyAccount)}</li>)}
              </ul>
            ) : <p className="at-no-accounts">{l.noAccounts}</p>}
            <button className="button button-secondary at-icon-button at-manage" type="button" disabled={saving}
              aria-label={`${l.manage} · ${profile.name}`} title={l.manage} onClick={() => edit(index, "accounts")}>
              <Settings2 size={15} aria-hidden="true" />
            </button>
          </div>
        </div>
        <button type="button" className="button at-icon-button at-card-edit" disabled={saving}
          aria-label={`${l.edit} · ${profile.name}`} title={l.edit} onClick={() => edit(index, "edit")}>
          <Pencil size={15} aria-hidden="true" />
        </button>
      </article>;
    })}
    {editing && <PlatformEditor mode={editing.mode}
      initial={current[editing.index] ?? blank} names={current.filter((_,i)=>i!==editing.index).map(p=>p.name)}
      repositories={repositories} labels={l} saving={saving} onCancel={() => setEditing(null)}
      onSave={p => {const next=[...current]; next[editing.index]=p; void save(next);}} />}
  </section>;
}
