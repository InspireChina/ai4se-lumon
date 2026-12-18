import { useEffect, useState } from "react";
import { dashboardApi } from "../../app/api";
import { useI18n } from "../../shared/i18n";
import type { DependencyState, SetupReport } from "../../shared/types";
import { SetupChecklist } from "../workspaces/SetupChecklist";

export type TwgStatus = DependencyState | "checking";

export function EnvironmentChecksPanel({ visible, onTwgChange }: {
  visible: boolean;
  onTwgChange?: (state: TwgStatus) => void;
}): React.JSX.Element {
  const { t } = useI18n();
  const [report, setReport] = useState<SetupReport | null>(null);
  const [status, setStatus] = useState<"idle" | "checking" | "ready" | "failed">("idle");
  const checking = status === "checking" || (status === "idle" && visible);

  useEffect(() => {
    if (!checking) return;
    let current = true;
    setStatus("checking");
    void dashboardApi.getSetup().then((next) => {
      if (!current) return;
      setReport(next);
      setStatus("ready");
    }).catch(() => {
      if (!current) return;
      setReport(null);
      setStatus("failed");
    });
    return () => { current = false; };
  }, [checking]);

  useEffect(() => {
    if (status === "idle" && !visible) return;
    const state = report?.checks.find(check => check.name === "twg")?.state;
    onTwgChange?.(checking ? "checking" : state ?? "error");
  }, [checking, report, status, visible, onTwgChange]);

  return <SetupChecklist variant="settings" report={report} loading={checking}
    error={status === "failed" ? t("setup.failed") : ""} onRefresh={() => setStatus("checking")} />;
}
