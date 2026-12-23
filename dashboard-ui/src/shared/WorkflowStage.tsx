import { AlertCircle, Check, CircleHelp, LoaderCircle, Minus, RotateCcw, Square } from "lucide-react";

const markers = {
  pending: null,
  running: LoaderCircle,
  complete: Check,
  returned: RotateCcw,
  stopped: Square,
  failed: AlertCircle,
  blocked: AlertCircle,
  skipped: Minus,
  unknown: CircleHelp,
};

export type StageState = keyof typeof markers;

export function WorkflowStage({ label, state, current = false, hint, duration }: {
  label: string;
  state: StageState;
  current?: boolean;
  hint?: string;
  duration?: string;
}): React.JSX.Element {
  const Icon = markers[state];
  return <li className={`is-${state}${current ? " is-active" : ""}`} aria-current={current ? "step" : undefined} title={hint}>
    <span className="delivery-stage-marker" aria-hidden="true">
      {Icon ? <Icon size={13} className={state === "running" ? "spin" : undefined} /> : <span className="delivery-stage-dot" />}
    </span>
    <span>{label}{hint && <span className="sr-only"> {hint}</span>}</span>
    {duration && <span className="delivery-stage-duration">{duration}</span>}
  </li>;
}
