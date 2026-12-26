import { ArrowDown, ArrowUp, Check, ChevronLeft, ChevronRight, ChevronsUpDown, Github, Search } from "lucide-react";
import { useRef, useState, type Ref } from "react";
import { DashboardIcon } from "../../shared/DashboardIcon";
import { useI18n } from "../../shared/i18n";
import type { RepositoryOverview } from "../../shared/types";
import { RepositoryPicker } from "./RepositoryPicker";

const pageSize = 30;
const automation = { auto_scan: "Auto Scan", auto_delivery: "Auto Delivery" } as const;
type Automation = keyof typeof automation;
type SortKey = "name" | "branch";
type Sort = { key: SortKey; direction: "ascending" | "descending" };
type RepositoryRow = RepositoryOverview & Record<Automation, boolean>;

interface WorkspaceRepositoryListProps {
  active: boolean;
  repositories: RepositoryRow[];
  searchRef: Ref<HTMLInputElement>;
  busy: boolean;
  disabled: boolean;
  branchOptions: Record<string, string[]>;
  loadingBranches: Record<string, boolean>;
  onLoadBranches: (name: string) => void;
  onBranch: (name: string, branch: string) => void;
  onScope: (name: string, field: Automation, enabled: boolean) => void;
  onBrowse: () => void;
}

export function WorkspaceRepositoryList({
  active, repositories, searchRef, busy, disabled, branchOptions, loadingBranches,
  onLoadBranches, onBranch, onScope, onBrowse,
}: WorkspaceRepositoryListProps): React.JSX.Element | null {
  const { t, locale } = useI18n();
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState("all");
  const [sort, setSort] = useState<Sort | null>(null);
  const [page, setPage] = useState(0);
  const panel = useRef<HTMLDivElement>(null);
  if (!active) return null;

  const term = query.trim().toLowerCase();
  const matching = repositories.filter(repo =>
    repo.name.toLowerCase().includes(term) || repo.branch.toLowerCase().includes(term));
  const filters = [
    { id: "all", label: t("repository.all"), matches: () => true },
    { id: "scan-on", label: t("repository.on", { feature: automation.auto_scan }), matches: (r: RepositoryRow) => r.auto_scan },
    { id: "scan-off", label: t("repository.off", { feature: automation.auto_scan }), matches: (r: RepositoryRow) => !r.auto_scan },
    { id: "delivery-on", label: t("repository.on", { feature: automation.auto_delivery }), matches: (r: RepositoryRow) => r.auto_delivery },
    { id: "delivery-off", label: t("repository.off", { feature: automation.auto_delivery }), matches: (r: RepositoryRow) => !r.auto_delivery },
  ];
  const selected = filters.find(item => item.id === filter) ?? filters[0];
  const rows = matching.filter(selected.matches);
  if (sort) {
    const collator = new Intl.Collator(locale, { numeric: true, sensitivity: "base" });
    rows.sort((a, b) => collator.compare(a[sort.key], b[sort.key]) * (sort.direction === "ascending" ? 1 : -1));
  }
  const lastPage = Math.max(0, Math.ceil(rows.length / pageSize) - 1);
  const current = Math.min(page, lastPage);
  const start = current * pageSize;
  const visible = rows.slice(start, start + pageSize);

  function changePage(next: number) {
    setPage(next);
    panel.current?.focus({ preventScroll: true });
    panel.current?.scrollIntoView?.({ block: "start" });
  }

  function sortHeader(key: SortKey, label: string) {
    const direction = sort?.key === key ? sort.direction : undefined;
    const Icon = direction === "ascending" ? ArrowUp : direction === "descending" ? ArrowDown : ChevronsUpDown;
    return <th scope="col" aria-sort={direction}>
      <button type="button" onClick={() => {
        setSort({ key, direction: direction === "ascending" ? "descending" : "ascending" });
        setPage(0);
      }}>{label}<Icon size={14} aria-hidden="true" /></button>
    </th>;
  }

  function scopeCell(repo: RepositoryRow, field: Automation) {
    return <td className="repository-toggle-cell">
      <label className="repository-check">
        <span>{automation[field]}</span>
        <input type="checkbox" role="switch" aria-label={`${repo.name} ${automation[field]}`}
          checked={repo[field]} disabled={disabled}
          onChange={event => onScope(repo.name, field, event.target.checked)} />
        <Check size={13} aria-hidden="true" />
      </label>
    </td>;
  }

  return <>
    {repositories.length > 0 && <div className="repository-tools">
      <label className="repository-search-input">
        <Search size={16} aria-hidden="true" />
        <input ref={searchRef} type="search" aria-label={t("repository.search")} placeholder={t("repository.search")}
          aria-keyshortcuts="/" value={query} onChange={event => { setQuery(event.target.value); setPage(0); }} />
        <kbd aria-hidden="true">/</kbd>
      </label>
      <RepositoryPicker kind="filter" label={t("repository.filter")} value={filter}
        filters={filters.map(item => ({ ...item, count: matching.filter(item.matches).length }))}
        onChange={id => { setFilter(id); setPage(0); }} />
    </div>}
    <div className="repository-results" id="workspace-repositories" role="tabpanel"
      aria-labelledby="workspace-repositories-tab" aria-busy={busy} tabIndex={-1} ref={panel}>
      {!repositories.length ? <div className="repository-empty">
        {t("overview.emptyTitle")}
        <button type="button" className="button button-secondary" onClick={onBrowse}>
          <Github size={15} aria-hidden="true" />{t("repository.browse")}
        </button>
      </div> : !rows.length ? <div className="repository-empty" role="status">
        {t("onboarding.repoEmpty")}
        <button type="button" className="button button-secondary"
          onClick={() => { setQuery(""); setFilter("all"); setPage(0); }}>{t("repository.clear")}</button>
      </div> : <table className="repository-compact">
        <thead><tr>
          {sortHeader("name", t("repository.name"))}
          {sortHeader("branch", t("onboarding.repoBranch"))}
          <th scope="col"><span><DashboardIcon name="auto-scan" size={14} />Auto Scan</span></th>
          <th scope="col"><span><DashboardIcon name="auto-delivery" size={14} />Auto Delivery</span></th>
        </tr></thead>
        <tbody>{visible.map(repo => <tr key={repo.name}>
          <td><strong title={repo.remote_name ?? repo.path}>{repo.name}</strong></td>
          <td><RepositoryPicker kind="branch" label={`${repo.name} ${t("onboarding.repoBranch")}`}
            value={repo.branch} disabled={disabled} loading={loadingBranches[repo.name] ?? false}
            branches={[...new Set([repo.branch, ...(branchOptions[repo.name] ?? [])])]}
            onOpen={() => onLoadBranches(repo.name)} onChange={branch => onBranch(repo.name, branch)} /></td>
          {scopeCell(repo, "auto_scan")}
          {scopeCell(repo, "auto_delivery")}
        </tr>)}</tbody>
      </table>}
      {lastPage > 0 && <div className="repository-pages">
        <span aria-live="polite">{start + 1}–{start + visible.length} / {rows.length}</span>
        <button className="button button-secondary" type="button" disabled={!current} aria-label={t("autoScan.previous")}
          onClick={() => changePage(current - 1)}><ChevronLeft size={16} /></button>
        <button className="button button-secondary" type="button" disabled={current === lastPage} aria-label={t("autoScan.next")}
          onClick={() => changePage(current + 1)}><ChevronRight size={16} /></button>
      </div>}
    </div>
  </>;
}
