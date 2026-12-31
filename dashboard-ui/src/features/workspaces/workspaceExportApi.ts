import { ApiError } from "../../app/api";

export interface ExportReport {
  dry_run: boolean;
  safe: boolean;
  create: string[];
  update: string[];
  remove: string[];
  unchanged: string[];
}

export interface ExportOptions {
  output?: string;
  exclude: string[];
}

async function post(workspaceId: string, suffix: string, options: ExportOptions, signal?: AbortSignal): Promise<Response> {
  const response = await fetch(`/api/workspaces/${encodeURIComponent(workspaceId)}/export${suffix}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(options),
    cache: "no-store",
    signal,
  });
  if (!response.ok) {
    const payload = await response.json();
    if (typeof payload?.error?.message === "string") throw new ApiError(response.status, payload.error.message);
    throw new Error("Workspace export failed");
  }
  return response;
}

export async function exportReport(workspaceId: string, options: ExportOptions, preview: boolean, signal?: AbortSignal): Promise<ExportReport> {
  const response = await post(workspaceId, preview ? "/preview" : "", options, signal);
  return response.json();
}

export async function downloadExport(workspaceId: string, exclude: string[]): Promise<void> {
  const response = await post(workspaceId, "/archive", { exclude });
  const link = document.createElement("a");
  link.href = URL.createObjectURL(await response.blob());
  link.download = "workspace.tar.gz";
  try {
    link.click();
  } finally {
    window.setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  }
}
