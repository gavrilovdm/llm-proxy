import type { IncomingHttpHeaders } from "node:http";
import type { Logger, UsageStore } from "../ports.js";
import { extractProject } from "./headers.js";
import { formatTokenUsage, type TokenUsage } from "./openai-adapter.js";
import { startChatCall, type ChatCallInfo } from "./telemetry.js";

export interface CallRecord {
  succeed(usage: TokenUsage, answer: string): void;
  fail(error: unknown, status?: number): void;
}

export function startCallRecord(
  headers: IncomingHttpHeaders,
  info: Omit<ChatCallInfo, "project">,
  sinks: { usage?: UsageStore | undefined; logger: Logger },
): CallRecord {
  const project = extractProject(headers);
  const startedAt = Date.now();
  const call = startChatCall(headers, { ...info, project });

  const append = (outcome: { ok: boolean; error?: string }, usage?: TokenUsage): void => {
    sinks.usage
      ?.append({
        at: Date.now(),
        project,
        model: info.model,
        ...(info.profile ? { profile: info.profile } : {}),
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
    succeed(usage, answer) {
      call.succeed(usage, answer);
      append({ ok: true }, usage);
      sinks.logger.info(`usage project=${project} model=${info.model} ${formatTokenUsage(usage)}`);
    },
    fail(error, status) {
      call.fail(error, status);
      append({ ok: false, error: status ? String(status) : error instanceof Error ? error.name : "error" });
    },
  };
}
