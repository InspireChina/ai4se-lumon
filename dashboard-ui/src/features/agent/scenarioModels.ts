import { agentScenarios, type AgentModel, type AgentScenario, type ScenarioOverride, type ScenarioOverrides } from "../../shared/types";

export interface ModelDefaults {
  model: string;
  reasoningEffort: string;
}

export function sameOverrides(left: ScenarioOverrides, right: ScenarioOverrides): boolean {
  return agentScenarios.every((id) =>
    (left[id]?.model ?? null) === (right[id]?.model ?? null) &&
    (left[id]?.reasoning_effort ?? null) === (right[id]?.reasoning_effort ?? null)
  );
}

export function supportedEffort(model: AgentModel | undefined, requested: string): string {
  if (!model || model.supported_reasoning_efforts.includes(requested)) return requested;
  return model.default_reasoning_effort;
}

export function changeScenario(
  overrides: ScenarioOverrides, id: AgentScenario, choice: ScenarioOverride,
  models: AgentModel[], defaults: ModelDefaults,
): ScenarioOverrides {
  const next = { ...overrides };
  if (!choice.model && !choice.reasoning_effort) {
    delete next[id];
    return next;
  }
  const selected = models.find((item) => item.model === (choice.model ?? defaults.model));
  const requested = choice.reasoning_effort ?? defaults.reasoningEffort;
  const effort = supportedEffort(selected, requested);
  next[id] = effort === requested ? choice : { ...choice, reasoning_effort: effort };
  return next;
}

// Reconcile dependent fields only on an explicit edit. Catalog refreshes never edit the draft.
export function changeDefaults(
  overrides: ScenarioOverrides, models: AgentModel[], previous: ModelDefaults, defaults: ModelDefaults,
): ScenarioOverrides {
  let next = overrides;
  for (const id of agentScenarios) {
    const choice = overrides[id];
    if (!choice) continue;
    const modelChanged = !choice.model && previous.model !== defaults.model;
    const effortChanged = !choice.reasoning_effort && previous.reasoningEffort !== defaults.reasoningEffort;
    if (modelChanged || effortChanged) {
      next = changeScenario(next, id, choice, models, defaults);
    }
  }
  return next;
}
