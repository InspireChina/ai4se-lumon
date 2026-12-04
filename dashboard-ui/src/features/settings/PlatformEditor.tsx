import { ChevronDown, KeyRound, Monitor, Plus, Trash2, X } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import { useI18n } from "../../shared/i18n";
import type { TestLoginProfile, TestPlatformEnvironment as Environment, TestPlatformProfile as Profile } from "../../shared/types";
import type { PlatformLabels } from "./platformLabels";

export function newEnvironment(name: string, kind: Environment["kind"]): Environment {
  return { name, kind, description: "", startup_command: "", accounts: [], selected_account: "" };
}

export type PlatformEditorMode = "add" | "edit" | "accounts";

const defaultVariables = { username_variable: "LUMON_QA_USERNAME", password_variable: "LUMON_QA_PASSWORD" };

function replaceAt<T>(items: T[], index: number, updated: T): T[] {
  return items.map((item, i) => i === index ? updated : item);
}

function duplicates(items: { name: string }[]): boolean {
  return new Set(items.map(item => item.name.trim().toLowerCase())).size !== items.length;
}

export function AccountSelect({ environment, guest, label, disabled, onChange }: {
  environment: Environment; guest: string; label: string; disabled?: boolean; onChange: (name: string) => void;
}): React.JSX.Element {
  return <select className="text-input" aria-label={label} value={environment.selected_account}
    disabled={disabled} onChange={event => onChange(event.target.value)}>
    <option value="">{guest}</option>
    {environment.accounts.filter(account => account.name).map((account, i) =>
      <option key={i} value={account.name}>{account.name}</option>)}
  </select>;
}

function LoginProfileFields({ environment, labels: l, compact = false, onChange }: {
  environment: Environment; labels: PlatformLabels; compact?: boolean; onChange: (patch: Partial<Environment>) => void;
}): React.JSX.Element {
  const { accounts, selected_account } = environment;
  const lastName = useRef<HTMLInputElement>(null);
  const addButton = useRef<HTMLButtonElement>(null);
  const pendingFocus = useRef<"name" | "add" | null>(null);
  const accountLabel = compact ? l.defaultLogin : l.account;

  useEffect(() => {
    if (pendingFocus.current === "name") lastName.current?.focus();
    if (pendingFocus.current === "add") addButton.current?.focus();
    pendingFocus.current = null;
  }, [accounts.length]);

  function editAccount(index: number, account: TestLoginProfile): void {
    const previous = accounts[index];
    onChange({
      accounts: replaceAt(accounts, index, account),
      selected_account: previous.name && selected_account === previous.name ? account.name : selected_account,
    });
  }

  function addAccount(): void {
    if (compact) pendingFocus.current = "name";
    onChange({ accounts: [...accounts, { name: "", ...defaultVariables, username: "" }] });
  }

  function removeAccount(index: number): void {
    if (compact) pendingFocus.current = "add";
    onChange({
      accounts: accounts.filter((_, i) => i !== index),
      selected_account: selected_account === accounts[index].name ? "" : selected_account,
    });
  }

  return <div className="at-login-fields">
    <div className="at-login-toolbar">
      <label>
        <span>{accountLabel}</span>
        <AccountSelect environment={environment} guest={l.guest} label={accountLabel}
          onChange={selected_account => onChange({ selected_account })} />
      </label>
      <button ref={addButton} type="button" className="button button-secondary" disabled={accounts.length >= 32} onClick={addAccount}>
        <Plus size={15} aria-hidden="true" />{compact ? l.addProfile : l.addAccount}
      </button>
    </div>
    {compact && accounts.length === 0 && <p className="at-no-profiles">{l.noProfiles}</p>}
    {accounts.map((account, index) => <div className="at-login-profile" key={index}>
      <label className="at-profile-name"><span>{l.profileName}</span>
        <input ref={index === accounts.length - 1 ? lastName : undefined}
          className="text-input" required maxLength={80} value={account.name}
          onChange={e => editAccount(index, { ...account, name: e.target.value })} />
      </label>
      <div className="at-pair">
        <label><span>{l.username}</span>
          <input className="text-input" required={account.username !== undefined} maxLength={512}
            autoComplete="off" spellCheck={false} value={account.username ?? ""}
            onChange={e => editAccount(index, { ...account, username: e.target.value })} />
        </label>
        <label><span>{l.loginPassword}</span>
          <input className="text-input" type="password" required={account.username !== undefined && !account.credential_id} maxLength={4096}
            autoComplete="new-password" placeholder={account.credential_id ? l.savedPassword : undefined}
            value={account.password ?? ""} onChange={e => editAccount(index, {
              ...account, username: account.username ?? "", password: e.target.value || null,
            })} />
        </label>
      </div>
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

export function PlatformEditor({ initial, mode, labels: l, names, repositories, saving, onSave, onCancel }: {
  initial: Profile; mode: PlatformEditorMode; labels: PlatformLabels; names: string[]; repositories: string[]; saving: boolean;
  onSave: (profile: Profile) => void; onCancel: () => void;
}): React.JSX.Element {
  const { t } = useI18n();
  const [profile, setProfile] = useState(initial);
  const [error, setError] = useState("");
  const dialog = useRef<HTMLDialogElement>(null);
  const firstField = useRef<HTMLInputElement>(null);
  const titleHeading = useRef<HTMLHeadingElement>(null);
  const titleId = useId();
  const descriptionId = useId();
  const accountsOnly = mode === "accounts";
  const title = accountsOnly ? l.loginProfiles : mode === "add" ? l.add : l.edit;
  const Icon = accountsOnly ? KeyRound : Monitor;

  useEffect(() => {
    const element = dialog.current;
    const previousFocus = document.activeElement;
    element?.showModal();
    if (accountsOnly) titleHeading.current?.focus();
    else firstField.current?.focus();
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

  function editEnvironment(index: number, patch: Partial<Environment>): void {
    const environment = { ...profile.environments[index], ...patch };
    change({ environments: replaceAt(profile.environments, index, environment) });
  }

  function save(): void {
    const environments = profile.environments;
    const incompleteAccount = (account: TestLoginProfile) => !account.name.trim()
      || (account.username !== undefined && (!account.username.trim() || (!account.password && !account.credential_id)));
    if (!profile.name.trim() || environments.some(env => !env.name.trim() || env.accounts.some(incompleteAccount))) {
      setError(l.required);
      return;
    }
    if (duplicates([...names.map(name => ({ name })), profile]) || duplicates(environments)
      || environments.some(env => duplicates(env.accounts))) {
      setError(l.duplicate);
      return;
    }
    onSave(profile);
  }

  return <dialog className={accountsOnly ? "at-dialog at-dialog-accounts" : "at-dialog"} ref={dialog} aria-labelledby={titleId}
    aria-describedby={accountsOnly ? descriptionId : undefined}
    onCancel={event => { event.preventDefault(); if (!saving) onCancel(); }}>
    <form onSubmit={event => { event.preventDefault(); if (!saving) save(); }}>
      <header className="at-dialog-heading">
        <span className={`workspace-glyph ${accountsOnly ? "at-glyph-accent" : "glyph-violet"}`}><Icon size={18} aria-hidden="true" /></span>
        <div>
          <h2 ref={titleHeading} id={titleId} tabIndex={accountsOnly ? -1 : undefined}>{title}</h2>
          {accountsOnly && <p id={descriptionId}>{profile.name}</p>}
        </div>
        <button type="button" className="button at-icon-button" aria-label={t("app.close")} disabled={saving} onClick={onCancel}>
          <X size={18} aria-hidden="true" />
        </button>
      </header>
      <div className="at-dialog-body">
        <fieldset disabled={saving} className="at-fields">
          {accountsOnly ? (
            <LoginProfileFields compact environment={profile.environments[0]} labels={l}
              onChange={patch => editEnvironment(0, patch)} />
          ) : <>
            <label><span>{l.app}</span>
              <input ref={firstField} className="text-input" required maxLength={80} value={profile.name}
                onChange={e => change({ name: e.target.value })} />
            </label>
            <div className="at-pair">
              <label><span>{l.platform}</span>
                <select className="text-input" value={profile.platform}
                  onChange={e => change({ platform: e.target.value as Profile["platform"] })}>
                  <option value="web">Web</option><option value="ios">iOS</option>
                </select>
              </label>
              <label><span>{l.repo}</span>
                <select className="text-input" required value={profile.repository} onChange={e => change({ repository: e.target.value })}>
                  <option value="" disabled>{l.selectRepo}</option>
                  {repositories.map(repo => <option key={repo}>{repo}</option>)}
                </select>
              </label>
            </div>
            {mode === "add" && <StartupCommandField environment={profile.environments[0]} label={l.launch}
              onChange={patch => editEnvironment(0, patch)} />}
            {mode === "edit" && <div className="at-environments">
              <div className="at-environment-heading">
                <h3>{l.envs}</h3>
                <button type="button" className="button button-secondary" disabled={profile.environments.length >= 32}
                  onClick={() => change({ environments: [...profile.environments, newEnvironment("", "test")] })}>
                  <Plus size={15} aria-hidden="true" />{l.addEnv}
                </button>
              </div>
              {profile.environments.map((env, index) => <details key={index} className="at-environment"
                open={index >= initial.environments.length || undefined}
                onInvalidCapture={event => { event.currentTarget.open = true; }}>
                <summary>
                  <strong>{env.name || l.envName}</strong>
                  {index === 0 && <span>{l.default}</span>}
                  <ChevronDown size={16} aria-hidden="true" />
                </summary>
                <div className="at-environment-fields">
                  <div className="at-pair">
                    <label><span>{l.envName}</span>
                      <input className="text-input" required maxLength={80} value={env.name}
                        onChange={e => editEnvironment(index, { name: e.target.value })} />
                    </label>
                    <label><span>{l.kind}</span>
                      <select className="text-input" value={env.kind}
                        onChange={e => editEnvironment(index, { kind: e.target.value as Environment["kind"] })}>
                        {(["development", "test", "staging", "uat"] as const).map(kind => <option key={kind} value={kind}>{l[kind]}</option>)}
                      </select>
                    </label>
                  </div>
                  <label><span>{l.description}</span>
                    <input className="text-input" maxLength={240} value={env.description}
                      onChange={e => editEnvironment(index, { description: e.target.value })} />
                  </label>
                  <StartupCommandField environment={env} label={l.launch} onChange={patch => editEnvironment(index, patch)} />
                  <LoginProfileFields environment={env} labels={l} onChange={patch => editEnvironment(index, patch)} />
                  {index > 0 && <button type="button" className="button button-secondary at-fit"
                    onClick={() => change({ environments: [env, ...profile.environments.filter((_, i) => i !== index)] })}>
                    {l.makeDefault}
                  </button>}
                </div>
              </details>)}
            </div>}
          </>}
        </fieldset>
      </div>
      <footer className="at-dialog-footer">
        {error && <p role="alert">{error}</p>}
        <button className="button button-secondary" type="button" disabled={saving} onClick={onCancel}>{l.cancel}</button>
        <button className="button button-primary" type="submit" disabled={saving}>{saving ? l.saving : l.save}</button>
      </footer>
    </form>
  </dialog>;
}
