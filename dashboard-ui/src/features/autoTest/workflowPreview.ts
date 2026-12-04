import { useEffect, useState } from "react";
import { ApiError, dashboardApi } from "../../app/api";

class WorkflowRenderError extends Error {}

type Preview = { source: string; url: string };
type PreviewFailure = { source: string; detail?: string };

async function renderWorkflow(workspaceId: string, source: string, signal: AbortSignal): Promise<string> {
  await dashboardApi.validateAutoTestWorkflow(workspaceId, source, signal);
  const { renderToString } = await import("@plantuml/core");
  signal.throwIfAborted();
  const svg = await new Promise<string>((resolve, reject) => {
    renderToString(source.split(/\r\n|\r|\n/), resolve, (message) => reject(new WorkflowRenderError(message.replace(/^(?:[\w.$]+(?:Exception|Error)):\s*/, "").trim())),
      { maxSvgSize: 16384 });
  });
  if (/Syntax Error\?/i.test(svg)) {
    const line = svg.match(/\[From (?:textarea|string) \(line (\d+)\)/i)?.[1];
    throw new WorkflowRenderError(line ? `Line ${line}: PlantUML syntax error.` : "PlantUML syntax error.");
  }
  // An image displays the SVG without granting it access to the Dashboard DOM.
  return "data:image/svg+xml;charset=utf-8," + encodeURIComponent(svg);
}

export function useWorkflowPreview(workspaceId: string, source: string | undefined) {
  const [preview, setPreview] = useState<Preview>();
  const [failure, setFailure] = useState<PreviewFailure>();

  useEffect(() => {
    if (source === undefined) return;
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      void renderWorkflow(workspaceId, source, controller.signal).then((url) => {
        if (controller.signal.aborted) return;
        setPreview({ source, url });
        setFailure(undefined);
      }).catch((reason: unknown) => {
        if (controller.signal.aborted) return;
        setFailure({ source, detail: reason instanceof ApiError || reason instanceof WorkflowRenderError ? reason.message || undefined : undefined });
      });
    }, 180);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [workspaceId, source]);

  return { preview, failure: failure?.source === source ? failure : undefined };
}
