import { createServer } from "node:http";
import type { AddressInfo } from "node:net";
import { OAuthError } from "../errors.js";

/**
 * The loopback redirect endpoint (RFC 8252 §7.3).
 *
 * Binds 127.0.0.1 explicitly rather than the wildcard: the redirect carries an
 * authorization code, and a wildcard bind would accept it from anyone on the
 * local network.
 *
 * The advertised host is nevertheless `localhost`, because the two are not
 * interchangeable to an authorization server: Anthropic's client registers
 * `http://localhost:<port>/callback` and rejects the same URI spelled
 * `127.0.0.1` outright — "Redirect URI http://127.0.0.1:63335/callback is not
 * supported by client". The port is not part of that check, so an OS-assigned
 * one still works. Browsers resolving `localhost` to ::1 first fall back to IPv4
 * on the refused connection, which is why binding stays IPv4-only.
 */

const DEFAULT_CALLBACK_PATH = "/callback";
const DEFAULT_REDIRECT_HOST = "localhost";
const BIND_ADDRESS = "127.0.0.1";

export interface LoopbackReceiver {
  /** e.g. `http://localhost:54321/callback` — known only after binding. */
  redirectUri: string;
  /** Resolves with the authorization code, or rejects on error/timeout. */
  waitForCode(): Promise<string>;
  waitForCallback(): Promise<URLSearchParams>;
  close(): Promise<void>;
}

export interface LoopbackOptions {
  /** State to require in the callback. A mismatch is a rejected login. */
  expectedState: string;
  /** 0 asks the OS for a free port. */
  port?: number;
  timeoutMs?: number;
  callbackPath?: string;
  redirectHost?: "localhost" | "127.0.0.1";
}

const DEFAULT_TIMEOUT_MS = 5 * 60_000;

export async function startLoopbackReceiver(
  options: LoopbackOptions,
): Promise<LoopbackReceiver> {
  const timeoutMs = options.timeoutMs ?? DEFAULT_TIMEOUT_MS;
  const callbackPath = options.callbackPath ?? DEFAULT_CALLBACK_PATH;
  const redirectHost = options.redirectHost ?? DEFAULT_REDIRECT_HOST;

  let settle: ((params: URLSearchParams) => void) | null = null;
  let fail: ((error: Error) => void) | null = null;
  const received = new Promise<URLSearchParams>((resolve, reject) => {
    settle = resolve;
    fail = reject;
  });
  // Nothing awaits `received` until waitForCode() is called, and a rejection
  // before then would be an unhandled rejection.
  received.catch(() => {});

  const server = createServer((request, response) => {
    const url = new URL(request.url ?? "/", "http://127.0.0.1");

    if (url.pathname !== callbackPath) {
      respond(response, 404, "Not found.");
      return;
    }

    const error = url.searchParams.get("error");
    if (error) {
      const description =
        url.searchParams.get("error_description") ?? "no description given";
      respond(response, 400, "Login failed. You can close this tab.");
      fail?.(
        new OAuthError(
          `Authorization server returned "${error}": ${description}`,
          error,
        ),
      );
      return;
    }

    // Compared before the code is even read: a callback with the wrong state is
    // not our login, and its code must not be touched.
    if (url.searchParams.get("state") !== options.expectedState) {
      respond(response, 400, "Login failed. You can close this tab.");
      fail?.(
        new OAuthError(
          "Authorization callback carried an unexpected state parameter.",
          "state_mismatch",
        ),
      );
      return;
    }

    if (!url.searchParams.get("code")) {
      respond(response, 400, "Login failed. You can close this tab.");
      fail?.(
        new OAuthError(
          "Authorization callback carried no code.",
          "missing_code",
        ),
      );
      return;
    }

    respond(response, 200, "Logged in. You can close this tab.");
    settle?.(url.searchParams);
  });

  await new Promise<void>((resolve, reject) => {
    server.once("error", reject);
    server.listen(options.port ?? 0, BIND_ADDRESS, resolve);
  });

  const address = server.address() as AddressInfo;
  const close = () =>
    new Promise<void>((resolve) => {
      server.close(() => resolve());
      // Browsers keep the redirect connection alive; without this the close
      // callback waits for a socket nobody will use again.
      server.closeAllConnections();
    });

  const waitForCallback = async (): Promise<URLSearchParams> => {
    const timer = setTimeout(() => {
      fail?.(
        new OAuthError(
          `Timed out after ${Math.round(timeoutMs / 1000)}s waiting for the browser to complete login.`,
          "login_timeout",
        ),
      );
    }, timeoutMs);
    try {
      return await received;
    } finally {
      clearTimeout(timer);
    }
  };

  return {
    redirectUri: `http://${redirectHost}:${address.port}${callbackPath}`,
    waitForCallback,
    waitForCode: async () => (await waitForCallback()).get("code")!,
    close,
  };
}

function respond(
  response: import("node:http").ServerResponse,
  status: number,
  message: string,
): void {
  const body = `<!doctype html><meta charset="utf-8"><title>llm-proxy</title><p style="font:16px system-ui;padding:2rem">${message}</p>`;
  response.writeHead(status, {
    "content-type": "text/html; charset=utf-8",
    "content-length": Buffer.byteLength(body),
  });
  response.end(body);
}
