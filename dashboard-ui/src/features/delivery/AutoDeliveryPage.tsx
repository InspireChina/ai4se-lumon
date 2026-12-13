import { DashboardIcon } from "../../shared/DashboardIcon";
import { useI18n } from "../../shared/i18n";
import { DeliveryHistoryPanel } from "./DeliveryHistoryPanel";

export function AutoDeliveryPage({ workspaceId, onError, onSettings }: {
  onSettings?: () => void;
  workspaceId: string;
  onError: (message: string | null) => void;
}): React.JSX.Element {
  const { t } = useI18n();
  return <div className="page-stack automation-page">
    <div className="automation-heading">
      <div className="page-heading"><h1>{t("autoDelivery.title")}</h1></div>
      {onSettings && <button className="button button-secondary" type="button" onClick={onSettings}>
        <DashboardIcon name="settings" size={16} />{t("app.settings")}
      </button>}
    </div>
    <DeliveryHistoryPanel key={workspaceId} workspaceId={workspaceId} onError={onError} />
  </div>;
}
