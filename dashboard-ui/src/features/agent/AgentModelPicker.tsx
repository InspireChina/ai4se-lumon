import { ChevronDown, LoaderCircle, RefreshCw, RotateCcw } from "lucide-react";
import { useEffect, useState } from "react";
import { dashboardApi } from "../../app/api";
import { IconTile } from "../../shared/DashboardIcon";
import { useI18n } from "../../shared/i18n";
import { agentScenarios, type AgentModel, type AgentScenario, type ScenarioOverride, type ScenarioOverrides } from "../../shared/types";
import { changeDefaults, changeScenario, supportedEffort, type ModelDefaults } from "./scenarioModels";
import "./AgentModelPicker.css";

interface AgentModelPickerProps extends ModelDefaults {
  overrides: ScenarioOverrides;
  refreshVersion: number;
  onRefresh: () => void;
  onChange: (model: string, reasoningEffort: string, overrides: ScenarioOverrides) => void;
}

const labels = {
  agent: "app.agentSettings",
  "auto-delivery": "app.autoDelivery",
  "auto-scan": "app.autoScan",
  "auto-test": "app.autoTest",
  workflow: "app.flows",
} as const;

export function AgentModelPicker({
  model, reasoningEffort, overrides, refreshVersion, onRefresh, onChange,
}: AgentModelPickerProps): React.JSX.Element {
  const { t } = useI18n();
  const [models, setModels] = useState<AgentModel[]>([]);
  const [loading, setLoading] = useState(true);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let active = true;
    setLoading(true);
    setFailed(false);
    void dashboardApi.listAgentModels().then((catalog) => {
      if (active) setModels(catalog);
    }).catch(() => {
      if (active) setFailed(true);
    }).finally(() => {
      if (active) setLoading(false);
    });
    return () => { active = false; };
  }, [refreshVersion]);

  const shared = models.find((item) => item.model === model);
  const defaults = { model, reasoningEffort };
  const missingModel = Object.values(overrides).some((choice) =>
    choice.model && !models.some((item) => item.model === choice.model)
  );
  let help: string | null = null;
  if (loading) help = t("agent.modelsLoading");
  else if (failed) help = t("agent.modelsFailed");
  else if (!shared || missingModel) help = t("agent.modelRetained");

  function setDefaults(nextModel: string, nextEffort: string): void {
    const next = changeDefaults(overrides, models, defaults, { model: nextModel, reasoningEffort: nextEffort });
    onChange(nextModel, nextEffort, next);
  }

  function setScenario(id: AgentScenario, choice: ScenarioOverride): void {
    onChange(model, reasoningEffort, changeScenario(overrides, id, choice, models, defaults));
  }

  const refreshLabel = t("agent.refreshModels");
  return <div className="field-full scenario-models">
    <div className="scenario-grid scenario-head" aria-hidden="true">
      <span>{t("agent.scenario")}</span><span>{t("agent.model")}</span><span>{t("agent.reasoning")}</span>
    </div>
    <ModelRow
      name={t("agent.sharedDefault")} models={models} defaults={defaults}
      help={Boolean(help)}
      onModel={(id) => setDefaults(id, supportedEffort(models.find((item) => item.model === id), reasoningEffort))}
      onEffort={(effort) => setDefaults(model, effort)}
    >
      <button className="icon-button" type="button" aria-label={refreshLabel} title={refreshLabel} disabled={loading} onClick={onRefresh}>
        {loading ? <LoaderCircle size={15} className="spin" /> : <RefreshCw size={15} />}
      </button>
    </ModelRow>
    {help && <p id="agent-model-help" className={`field-help ${failed ? "model-picker-error" : ""}`} role={failed ? "alert" : "status"}>{help}</p>}
    {agentScenarios.map((id) => {
      const name = t(labels[id]);
      const choice = overrides[id];
      const resetLabel = t("agent.resetScenario", { name });
      return <ModelRow
        key={id} scenario={id} name={name} models={models} defaults={defaults}
        defaultName={shared?.display_name ?? model} choice={choice}
        onModel={(value) => setScenario(id, { ...choice, model: value || undefined })}
        onEffort={(value) => setScenario(id, { ...choice, reasoning_effort: value || undefined })}
      >
        {choice && <button className="icon-button" type="button" aria-label={resetLabel} title={resetLabel} onClick={() => {
          document.getElementById(`agent-${id}-model`)?.focus();
          setScenario(id, {});
        }}>
          <RotateCcw size={15} />
        </button>}
      </ModelRow>;
    })}
  </div>;
}

interface ModelRowProps {
  scenario?: AgentScenario;
  name: string;
  models: AgentModel[];
  defaults: ModelDefaults;
  defaultName?: string;
  choice?: ScenarioOverride;
  help?: boolean;
  onModel: (value: string) => void;
  onEffort: (value: string) => void;
  children: React.ReactNode;
}

function ModelRow({
  scenario, name, models, defaults, defaultName, choice, help, onModel, onEffort, children,
}: ModelRowProps): React.JSX.Element {
  const { t } = useI18n();
  const { model, reasoningEffort: effort } = defaults;
  const prefix = scenario ? `agent-${scenario}` : "agent";
  const modelValue = scenario ? choice?.model ?? "" : model;
  const effortValue = scenario ? choice?.reasoning_effort ?? "" : effort;
  const selected = models.find((item) => item.model === (modelValue || model));
  const efforts = selected?.supported_reasoning_efforts ?? [];
  const icon = scenario === "workflow" ? "flows" : scenario ?? "settings";
  return <div className={`scenario-grid scenario-row${scenario ? "" : " model-picker-controls"}`} role="group" aria-label={name}>
    <div className="scenario-name"><IconTile name={icon} />{name}</div>
    <label className="scenario-field">
      <span>{t("agent.model")}</span>
      <select id={`${prefix}-model`} className="text-input" value={modelValue} data-inherited={!modelValue} title={selected?.display_name ?? (modelValue || model)}
        aria-label={`${name} ${t("agent.model")}`} aria-describedby={help ? "agent-model-help" : undefined}
        onChange={(event) => onModel(event.target.value)}>
        {scenario && <option value="">{t("agent.inherit", { value: defaultName ?? model })}</option>}
        {modelValue && !selected && <option value={modelValue}>{modelValue}</option>}
        {models.map((item) => <option key={item.model} value={item.model}>{item.display_name}</option>)}
      </select>
      <ChevronDown size={14} aria-hidden="true" />
    </label>
    <label className="scenario-field">
      <span>{t("agent.reasoning")}</span>
      <select id={`${prefix}-reasoning`} className="text-input" value={effortValue} data-inherited={!effortValue}
        aria-label={`${name} ${t("agent.reasoning")}`} onChange={(event) => onEffort(event.target.value)}>
        {scenario && <option value="" disabled={Boolean(selected && !efforts.includes(effort))}>{t("agent.inherit", { value: effort })}</option>}
        {effortValue && !efforts.includes(effortValue) && <option value={effortValue}>{effortValue}</option>}
        {efforts.map((level) => <option key={level} value={level}>{level}</option>)}
      </select>
      <ChevronDown size={14} aria-hidden="true" />
    </label>
    {children}
  </div>;
}
