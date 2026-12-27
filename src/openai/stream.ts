import type { IncomingHttpHeaders } from "node:http";
import { OAuthError } from "../errors.js";
import type { HttpClient, TokenProvider } from "../ports.js";
import { OPENAI_API_URL } from "./endpoints.js";
import { endedEarly, failureOf, isFinal, isPreamble, readEvents, type ResponseEvent } from "./events.js";
import { failureFromResponse, OpenAiFailure } from "./failure.js";

export interface OpenAiUpstream {
  tokens: TokenProvider;
  http: HttpClient;
}

export interface ResponseStream {
  events: AsyncGenerator<ResponseEvent>;
  sessionHeaders: Record<string, string>;
}

const TURN_STATE = "x-codex-turn-state";
const SESSION_HEADERS = ["session-id", "thread-id", "x-client-request-id", "x-codex-window-id", TURN_STATE];

export function sessionHeaders(inbound: IncomingHttpHeaders): Record<string, string> {
  return Object.fromEntries(
    SESSION_HEADERS.flatMap((name) => {
      const value = inbound[name];
      return typeof value === "string" ? [[name, value]] : [];
    }),
  );
}

export async function openAiAccessToken(tokens: TokenProvider): Promise<string> {
  try {
    return await tokens.getAccessToken();
  } catch (error) {
    if (!(error instanceof OAuthError)) throw error;
    const loggedOut = error.code === "login_required";
    throw new OpenAiFailure(loggedOut ? 401 : 503, {
      message: error.message,
      type: loggedOut ? "authentication_error" : "api_error",
      code: error.code,
    });
  }
}

export async function openResponseStream(
  body: Record<string, unknown>,
  upstream: OpenAiUpstream,
  signal: AbortSignal,
  session: Record<string, string> = {},
): Promise<ResponseStream> {
  const accessToken = await openAiAccessToken(upstream.tokens);
  const response = await upstream.http.send(
    new Request(`${OPENAI_API_URL}/responses`, {
      method: "POST",
      headers: {
        ...session,
        authorization: `Bearer ${accessToken}`,
        "content-type": "application/json",
        accept: "text/event-stream",
      },
      body: JSON.stringify(body),
      signal,
    }),
  );
  if (!response.ok || !response.body) throw await failureFromResponse(response);

  const events = untilFinal(readEvents(response.body));
  const opening: ResponseEvent[] = [];
  for (;;) {
    const next = await events.next();
    if (next.done) break;
    opening.push(next.value);
    if (!isPreamble(next.value)) break;
  }
  const turnState = response.headers.get(TURN_STATE);
  return { events: resume(opening, events), sessionHeaders: turnState ? { [TURN_STATE]: turnState } : {} };
}

async function* resume(
  opening: ResponseEvent[],
  rest: AsyncGenerator<ResponseEvent>,
): AsyncGenerator<ResponseEvent> {
  yield* opening;
  yield* rest;
}

async function* untilFinal(events: AsyncGenerator<ResponseEvent>): AsyncGenerator<ResponseEvent> {
  for await (const event of events) {
    const failure = failureOf(event);
    if (failure) throw failure;
    yield event;
    if (isFinal(event)) return;
  }
  throw endedEarly();
}
