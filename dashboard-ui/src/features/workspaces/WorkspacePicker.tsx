import { Check, CircleAlert, Plus } from "lucide-react";
import { useI18n } from "../../shared/i18n";
import type { WorkspaceListItem } from "../../shared/types";

export interface WorkspacePickerProps {
  workspaces: WorkspaceListItem[];
  selectedId: string | null;
  onChange: (workspaceId: string) => void;
  onAdd: () => void;
}

export function WorkspacePicker({
  workspaces,
  selectedId,
  onChange,
  onAdd,
}: WorkspacePickerProps): React.JSX.Element {
  const { t } = useI18n();

  return <div className="workspace-picker" role="none">
    {workspaces.map(({ workspace_id, name, health }) => (
      <button key={workspace_id} type="button" role="menuitemradio" tabIndex={-1} value={workspace_id}
        aria-checked={workspace_id === selectedId} onClick={() => {
          if (workspace_id !== selectedId) onChange(workspace_id);
        }}>
        <span className="workspace-initial" aria-hidden="true">{Array.from(name.trim())[0]}</span>
        <span>{name}{health !== "ready" && <small>{t("picker.needsCheck")}</small>}</span>
        {workspace_id === selectedId && <Check size={16} aria-hidden="true" />}
      </button>
    ))}
    <div role="separator" />
    <button type="button" role="menuitem" tabIndex={-1} onClick={onAdd}>
      <Plus size={17} aria-hidden="true" />{t("picker.addWorkspace")}
    </button>
  </div>;
}

export function WorkspaceHealthLabel({
  health,
}: Pick<WorkspaceListItem, "health">): React.JSX.Element {
  const { t } = useI18n();

  if (health === "ready") {
    return <span className="status-pill status-ready">{t("health.available")}</span>;
  }
  return (
    <span className="status-pill status-warning">
      <CircleAlert size={13} aria-hidden="true" />
      {health === "missing" ? t("health.pathMissing") : t("health.invalidConfig")}
    </span>
  );
}
