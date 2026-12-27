import type { IncomingHttpHeaders } from "node:http";
import type { Logger, RouteNote, UsageStore } from "../ports.js";
import { extractProject } from "./headers.js";
import { formatTokenUsage, type TokenUsage } from "./openai-adapter.js";
import { startChatCall, type ChatCallInfo } from "./telemetry.js";

export interface CallRecord {
  succeed(usage: TokenUsage, answer: string, note?: RouteNote): void;
  fail(error: unknown, status?: number): void;
}

export function startCallRecord(
  headers: IncomingHttpHeaders,
  { route, ...info }: Omit<ChatCallInfo, "project"> & { project?: string; route?: RouteNote | undefined },
  sinks: { usage?: UsageStore | undefined; logger: Logger },
): CallRecord {
  const project = info.project ?? extractProject(headers);
  const startedAt = Date.now();
  const call = startChatCall(headers, { ...info, project });

  const append = (outcome: { ok: boolean; error?: string }, usage?: TokenUsage, note?: RouteNote): void => {
    sinks.usage
      ?.append({
        at: Date.now(),
        project,
        model: info.model,
        ...route,
        ...note,
        stream: info.stream,
        ...outcome,
        durationMs: Date.now() - startedAt,
        input: usage?.input ?? 0,
        output: usage?.output ?? 0,
        cacheRead: usage?.cacheRead ?? 0,
        cacheWrite: usage?.cacheWrite ?? 0,
      })
      .catch((error: unknown) =>
        sinks.logger.warn(`usage not saved: ${error instanceof Error ? error.message : String(error)}`),
      );
  };

  return {
    succeed(usage, answer, note) {
      call.succeed(usage, answer);
      append({ ok: true }, usage, note);
      sinks.logger.info(`usage project=${project} model=${info.model} ${formatTokenUsage(usage)}`);
    },
    fail(error, status) {
      call.fail(error, status);
      append({ ok: false, error: status ? String(status) : error instanceof Error ? error.name : "error" });
    },
  };
}
