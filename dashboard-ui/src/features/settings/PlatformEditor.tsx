import { Pencil, Plus, Trash2, X } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import { IconTile } from "../../shared/DashboardIcon";
import { useI18n } from "../../shared/i18n";
import type { TestLoginProfile, TestSetupStep, TestPlatformEnvironment as Environment, TestPlatformProfile as Profile } from "../../shared/types";
import { platformNames, type PlatformLabels } from "./platformLabels";

export function newEnvironment(name: string, kind: Environment["kind"]): Environment {
  return { name, kind, description: "", startup_command: "", accounts: [] };
}

export type PlatformEditorMode = "add" | "edit" | "accounts";

function replaceAt<T>(items: T[], index: number, updated: T): T[] {
  return items.map((item, i) => i === index ? updated : item);
}

function duplicates(items: { name: string }[]): boolean {
  return new Set(items.map(item => item.name.trim().toLowerCase())).size !== items.length;
}

function mobileProfileName(repository: string, names: string[], platform: string): string {
  const taken = new Set(names.map(name => name.trim().toLowerCase()));
  let name = repository.slice(0, 80);
  for (let index = 1; taken.has(name.toLowerCase()); index++) {
    const suffix = index === 1 ? ` (${platform})` : ` (${platform} ${index})`;
    name = repository.slice(0, 80 - suffix.length) + suffix;
  }
  return name;
}

function LoginAccountFields({ environment, picker, labels: l, onChange }: {
  picker: React.ReactNode;
  environment: Environment; labels: PlatformLabels; onChange: (patch: Partial<Environment>) => void;
}): React.JSX.Element {
  const { accounts } = environment;
  const lastUsername = useRef<HTMLInputElement>(null);
  const addButton = useRef<HTMLButtonElement>(null);
  const pendingFocus = useRef<"username" | "add" | null>(null);

  useEffect(() => {
    if (pendingFocus.current === "username") lastUsername.current?.focus();
    if (pendingFocus.current === "add") addButton.current?.focus();
    pendingFocus.current = null;
  }, [accounts.length]);

  function editAccount(index: number, account: TestLoginProfile): void {
    onChange({ accounts: replaceAt(accounts, index, account) });
  }

  function addAccount(): void {
    pendingFocus.current = "username";
    onChange({ accounts: [...accounts, { note: "", username: "" }] });
  }

  function removeAccount(index: number): void {
    pendingFocus.current = "add";
    onChange({ accounts: accounts.filter((_, i) => i !== index) });
  }

  return <div className="at-login-fields">
    <div className="at-login-toolbar">
      {picker}
      <button ref={addButton} type="button" className="button button-secondary" disabled={accounts.length >= 32} onClick={addAccount}>
        <Plus size={15} aria-hidden="true" />{l.addAccount}
      </button>
    </div>
    {accounts.length === 0 && <p className="at-no-accounts">{l.noAccounts}</p>}
    {accounts.map((account, index) => <div className="at-login-profile" key={`${environment.name}-${index}`}>
      <div className="at-pair">
        <label><span>{l.username}</span>
          <input ref={index === accounts.length - 1 ? lastUsername : undefined}
            className="text-input" required={account.username !== undefined} maxLength={512}
            autoComplete="off" spellCheck={false} value={account.username ?? ""}
            onChange={e => editAccount(index, { ...account, username: e.target.value })} />
        </label>
        <label><span>{l.loginPassword}</span>
          <input className="text-input" type="password" maxLength={4096}
            autoComplete="new-password" placeholder={account.credential_id ? l.savedPassword : undefined}
            value={account.password ?? ""} onChange={e => editAccount(index, {
              ...account, username: account.username ?? "", password: e.target.value || null,
            })} />
        </label>
      </div>
      <label className="at-account-note"><span>{l.note}</span>
        <input className="text-input" maxLength={240} value={account.note}
          onChange={e => editAccount(index, { ...account, note: e.target.value })} />
      </label>
      <button type="button" className="button at-icon-button at-remove" aria-label={l.remove} title={l.remove}
        onClick={() => removeAccount(index)}>
        <Trash2 size={16} aria-hidden="true" />
      </button>
    </div>)}
  </div>;
}

function StartupCommandField({ environment, label, onChange }: {
  environment: Environment; label: string; onChange: (patch: Partial<Environment>) => void;
}): React.JSX.Element {
  return <label><span>{label}</span>
    <input className="text-input mono" maxLength={1024} spellCheck={false} value={environment.startup_command}
      onChange={e => onChange({ startup_command: e.target.value })} />
  </label>;
}

export function BuildCommandField({ environment, preview, labels, disabled, onChange }: {
  preview?: string;
  environment: Environment; labels: PlatformLabels; disabled: boolean;
  onChange: (patch: Partial<Environment>) => void;
}): React.JSX.Element {
  const [replacing, setReplacing] = useState(false);
  const saved = environment.fetch_url === "**********";
  const url = saved ? "" : environment.fetch_url ?? "";
  const privateUrl = /[@?#]/.test(url);
  return <>
    {saved && preview && !replacing ? (
      <div className="at-card-field">
        <span className="at-field-title">{labels.fetchUrl}</span>
        <div className="at-fetch-preview">
          <code className="mono">{preview}</code>
          <button type="button" className="button at-icon-button" disabled={disabled}
            aria-label={labels.replaceUrl} title={labels.replaceUrl} onClick={() => setReplacing(true)}>
            <Pencil size={15} aria-hidden="true" />
          </button>
        </div>
      </div>
    ) : (
      <label className="at-card-field">
        <span className="at-field-title">{labels.fetchUrl}</span>
        <input className="text-input mono" type={privateUrl ? "password" : "url"} autoComplete="off" spellCheck={false}
          disabled={disabled} maxLength={4096} placeholder={saved ? labels.replaceUrl : labels.optionalUrl}
          value={url} autoFocus={replacing} onBlur={() => setReplacing(false)}
          onChange={event => onChange({ fetch_url: event.target.value || null })} />
      </label>
    )}
    {saved && <button className="button button-secondary at-switch-build" type="button" disabled={disabled}
      onClick={() => onChange({ fetch_url: null })}>{labels.localBuild}</button>}
    {!environment.fetch_url?.trim() && <label className="at-card-field">
      <span className="at-field-title">{labels.buildCommand}</span>
      <textarea className="text-input text-area mono" rows={2} maxLength={2048} spellCheck={false}
        disabled={disabled} placeholder={labels.autoBuild}
        value={environment.build_command ?? ""} onChange={event => onChange({ build_command: event.target.value })} />
    </label>}
  </>;
}

function SetupFields({ steps, labels: l, onChange }: {
  steps: TestSetupStep[]; labels: PlatformLabels; onChange: (steps: TestSetupStep[]) => void;
}): React.JSX.Element {
  return <div className="at-setup">
    <header className="at-environment-heading">
      <strong>{l.setup}</strong>
      <button type="button" className="button button-secondary" disabled={steps.length >= 16}
        onClick={() => onChange([...steps, { action: "click", selector: "", environment_variable: "" }])}>
        <Plus size={15} aria-hidden="true" />{l.addStep}
      </button>
    </header>
    {steps.map((step, index) => {
      const change = (patch: Partial<TestSetupStep>) => onChange(replaceAt(steps, index, { ...step, ...patch }));
      return <div key={index} className="at-setup-step">
        <select className="text-input" aria-label={`${l.setup} ${index + 1}`} value={step.action} onChange={event => {
          const action = event.target.value as TestSetupStep["action"];
          change({ action, environment_variable: action === "fill" ? step.environment_variable : "" });
        }}>
          {(["click", "fill", "wait"] as const).map(action => <option value={action} key={action}>{l[action]}</option>)}
        </select>
        <input className="text-input mono" required maxLength={500} value={step.selector} spellCheck={false}
          placeholder={l.selector} aria-label={l.selector} onChange={event => change({ selector: event.target.value })} />
        <button type="button" className="button at-icon-button at-remove" aria-label={`${l.remove} ${index + 1}`}
          onClick={() => onChange(steps.filter((_, i) => i !== index))}><Trash2 size={16} aria-hidden="true" /></button>
        {step.action === "fill" && <input className="text-input mono at-setup-variable" required
          pattern="LUMON_QA_[A-Z0-9_]{1,70}" aria-label={l.variable} placeholder="LUMON_QA_"
          value={step.environment_variable} spellCheck={false}
          onChange={event => change({ environment_variable: event.target.value })} />}
      </div>;
    })}
  </div>;
}

export function PlatformEditor({ initial, previews, mode, labels: l, names, repositories, saving, saveError, saveLabel, onSave, onCancel }: {
  previews?: Record<string, string>;
  initial: Profile; mode: PlatformEditorMode; labels: PlatformLabels; names: string[]; repositories: string[]; saving: boolean;
  saveError?: string; saveLabel: string; onSave: (profile: Profile) => void; onCancel: () => void;
}): React.JSX.Element {
  const { t } = useI18n();
  const [profile, setProfile] = useState(initial);
  const [environmentIndex, setEnvironmentIndex] = useState(0);
  const [error, setError] = useState("");
  const dialog = useRef<HTMLDialogElement>(null);
  const firstField = useRef<HTMLInputElement>(null);
  const repositoryField = useRef<HTMLSelectElement>(null);
  const titleHeading = useRef<HTMLHeadingElement>(null);
  const titleId = useId();
  const descriptionId = useId();
  const environment = profile.environments[environmentIndex];
  const accountsOnly = mode === "accounts";
  const isMobile = profile.platform !== "web";
  const showPlatform = mode === "add" || initial.platform === "web";
  const accountsTitle = isMobile ? l.testAccounts : l.loginAccounts;
  const title = accountsOnly ? accountsTitle : mode === "add" ? l.add : l.edit;

  useEffect(() => {
    const element = dialog.current;
    const previousFocus = document.activeElement;
    element?.showModal();
    if (accountsOnly) titleHeading.current?.focus();
    else (firstField.current ?? repositoryField.current)?.focus();
    return () => {
      element?.close();
      if (previousFocus instanceof HTMLElement && previousFocus.isConnected) {
        previousFocus.focus({ preventScroll: true });
      }
    };
  }, [accountsOnly]);

  function change(patch: Partial<Profile>): void {
    setError("");
    setProfile(previous => ({ ...previous, ...patch }));
  }

  function editEnvironment(patch: Partial<Environment>): void {
    change({ environments: replaceAt(profile.environments, environmentIndex, { ...environment, ...patch }) });
  }

  function save(): void {
    // A new mobile profile uses only the mobile source fields, even if Web fields were edited first.
    const next = isMobile && mode === "add" ? {
      ...profile,
      name: mobileProfileName(profile.repository, names, platformNames[profile.platform]),
      environments: [{ ...newEnvironment("DEV", "development"), build_command: environment.build_command ?? "", ...(environment.fetch_url ? { fetch_url: environment.fetch_url } : {}) }],
    } : profile;
    const environments = next.environments;
    const incompleteAccount = (account: TestLoginProfile) => account.username !== undefined && !account.username.trim();
    const incomplete = environments.findIndex(env => !env.name.trim() || env.accounts.some(incompleteAccount));
    if (!next.name.trim() || incomplete >= 0) {
      if (incomplete >= 0) setEnvironmentIndex(incomplete);
      setError(l.required);
      return;
    }
    if (duplicates([...names.map(name => ({ name })), next]) || duplicates(environments)) {
      setError(l.duplicate);
      return;
    }
    const missingUrl = profile.platform === "web"
      ? environments.findIndex(env => env.startup_command.trim() && !env.app_url?.trim())
      : -1;
    if (missingUrl >= 0) {
      setEnvironmentIndex(missingUrl);
      setError(l.startupUrlRequired);
      return;
    }
    setError("");
    onSave(next);
  }

  const picker = profile.environments.length > 1 && <label className="at-environment">
    <span>{l.environment}</span>
    <select className="text-input" value={environmentIndex}
      onChange={event => setEnvironmentIndex(Number(event.target.value))}>
      {profile.environments.map((env, index) => <option key={env.name} value={index}>{env.name}</option>)}
    </select>
  </label>;

  return <dialog className={accountsOnly ? "at-dialog at-dialog-accounts" : "at-dialog"} ref={dialog} aria-labelledby={titleId}
    aria-describedby={mode !== "add" ? descriptionId : undefined}
    onCancel={event => { event.preventDefault(); if (!saving) onCancel(); }}>
    <form onSubmit={event => { event.preventDefault(); if (!saving) save(); }}>
      <header className="at-dialog-heading">
        <IconTile name={accountsOnly ? "accounts" : profile.platform} />
        <div>
          <h2 ref={titleHeading} id={titleId} tabIndex={accountsOnly ? -1 : undefined}>{title}</h2>
          {mode !== "add" && <p id={descriptionId}>{initial.name}</p>}
        </div>
        <button type="button" className="button at-icon-button" aria-label={t("app.close")} disabled={saving} onClick={onCancel}>
          <X size={18} aria-hidden="true" />
        </button>
      </header>
      <div className="at-dialog-body">
        <fieldset disabled={saving} className="at-fields">
          {accountsOnly ? (
            <LoginAccountFields environment={environment} picker={picker} labels={l} onChange={editEnvironment} />
          ) : <>
            {picker}
            {!isMobile && <label><span>{l.app}</span>
              <input ref={firstField} className="text-input" required maxLength={80} value={profile.name}
                onChange={e => change({ name: e.target.value })} />
            </label>}
            <div className={showPlatform ? "at-pair" : undefined}>
              {showPlatform && <label><span>{l.platform}</span>
                <select className="text-input" value={profile.platform}
                  onChange={e => change({ platform: e.target.value as Profile["platform"] })}>
                  <option value="web">Web</option><option value="ios">iOS</option><option value="android">Android</option>
                </select>
              </label>}
              <label><span>{l.repo}</span>
                <select ref={repositoryField} className="text-input" required value={profile.repository} onChange={e => change({ repository: e.target.value })}>
                  <option value="" disabled>{l.selectRepo}</option>
                  {repositories.map(repo => <option key={repo}>{repo}</option>)}
                </select>
              </label>
            </div>
            {isMobile ? (
              <BuildCommandField key={environment.name} environment={environment} preview={previews?.[environment.name]} labels={l} disabled={saving} onChange={editEnvironment} />
            ) : (
              <>
                <label><span>{l.appUrl}</span>
                  <input className="text-input mono" type="url" maxLength={2048} spellCheck={false}
                    placeholder="http://localhost:3000" value={environment.app_url ?? ""}
                    onChange={event => editEnvironment({ app_url: event.target.value })} />
                </label>
                <StartupCommandField environment={environment} label={l.launch} onChange={editEnvironment} />
                <SetupFields steps={environment.setup ?? []} labels={l}
                  onChange={setup => editEnvironment({ setup })} />
              </>
            )}
          </>}
        </fieldset>
      </div>
      <footer className="at-dialog-footer">
        {(error || saveError) && <p role="alert">{error || saveError}</p>}
        <button className="button button-secondary" type="button" disabled={saving} onClick={onCancel}>{l.cancel}</button>
        <button className="button button-primary" type="submit" disabled={saving}>{saving ? l.saving : saveLabel}</button>
      </footer>
    </form>
  </dialog>;
}
