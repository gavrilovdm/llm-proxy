import { CHATGPT_USAGE_URL } from "./endpoints.js";

export interface OpenAiErrorBody {
  message: string;
  type: string;
  code: string | null;
  param?: string | null;
}

export class OpenAiFailure extends Error {
  readonly body: OpenAiErrorBody;

  constructor(
    readonly status: number,
    body: Partial<OpenAiErrorBody>,
    readonly retryAfter: string | null = null,
  ) {
    const message = body.message || "OpenAI could not complete the request.";
    super(status === 429 ? `${message} Manage usage: ${CHATGPT_USAGE_URL}` : message);
    this.name = "OpenAiFailure";
    this.body = {
      message: this.message,
      type: body.type ?? "api_error",
      code: body.code ?? null,
      ...(body.param ? { param: body.param } : {}),
    };
  }
}

const STATUS_BY_CODE: Readonly<Record<string, number>> = {
  subscription_sharing_usage_limit_exceeded: 429,
  rate_limit_exceeded: 429,
  subscription_sharing_usage_unavailable: 503,
  subscription_sharing_user_unavailable: 503,
  subscription_sharing_user_not_eligible: 403,
  subscription_sharing_route_not_supported: 403,
  chatpass_v2_scope_not_authorized: 403,
  chatpass_v2_invalid_authorization_context: 403,
  subscription_sharing_invalid_user: 401,
  subscription_sharing_unsupported_capability: 400,
};

export function invalidRequest(message: string, param: string): OpenAiFailure {
  return new OpenAiFailure(400, { message, type: "invalid_request_error", code: "unsupported_by_proxy", param });
}

export async function failureFromResponse(response: Response): Promise<OpenAiFailure> {
  const text = await response.text().catch(() => "");
  let payload: { error?: Partial<OpenAiErrorBody>; detail?: unknown } = {};
  try {
    payload = (JSON.parse(text) ?? {}) as typeof payload;
  } catch {
    payload = {};
  }
  const detail = typeof payload.detail === "string" ? { message: payload.detail } : {};
  return new OpenAiFailure(
    response.status,
    { message: `OpenAI answered HTTP ${response.status}.`, ...detail, ...payload.error },
    response.headers.get("retry-after"),
  );
}

export function failureFromEvent(error: Partial<OpenAiErrorBody> | null | undefined): OpenAiFailure {
  const status =
    STATUS_BY_CODE[error?.code ?? ""] ?? (error?.type === "invalid_request_error" ? 400 : 502);
  return new OpenAiFailure(status, error ?? {});
}
