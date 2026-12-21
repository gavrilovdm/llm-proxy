import { randomUUID } from "node:crypto";
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import { ensureDir, isNotFound, writeFileAtomic } from "../config.js";
import { OAuthError } from "../errors.js";
import { OPENAI_LOGIN_COMMAND } from "./endpoints.js";

export interface OpenAiTokens {
  accessToken: string;
  refreshToken: string | null;
  scopes: string[];
  expiresAt: number;
}

export interface OpenAiAccount {
  subject: string;
  email: string | null;
}

export interface OpenAiSession {
  hostId: string;
  clientId: string | null;
  account: OpenAiAccount | null;
  tokens: OpenAiTokens | null;
}

export interface OpenAiSessionStore {
  load(): Promise<OpenAiSession | null>;
  save(session: OpenAiSession): Promise<void>;
}

export const OPENAI_SESSION_FILE = "openai.json";

export function newOpenAiSession(): OpenAiSession {
  return { hostId: `urn:uuid:${randomUUID()}`, clientId: null, account: null, tokens: null };
}

export class FileOpenAiSessionStore implements OpenAiSessionStore {
  readonly path: string;

  constructor(private readonly baseDir: string) {
    this.path = join(baseDir, OPENAI_SESSION_FILE);
  }

  async load(): Promise<OpenAiSession | null> {
    let raw: string;
    try {
      raw = await readFile(this.path, "utf8");
    } catch (error) {
      if (isNotFound(error)) return null;
      throw error;
    }
    return parseSession(raw, this.path);
  }

  async save(session: OpenAiSession): Promise<void> {
    await ensureDir(this.baseDir);
    await writeFileAtomic(this.path, `${JSON.stringify(session, null, 2)}\n`);
  }
}

function parseSession(raw: string, path: string): OpenAiSession {
  let parsed: Partial<OpenAiSession> | null = null;
  try {
    parsed = JSON.parse(raw) as Partial<OpenAiSession> | null;
  } catch {
    parsed = null;
  }
  if (typeof parsed?.hostId !== "string") {
    throw new OAuthError(`${path} is damaged. Delete it and run \`${OPENAI_LOGIN_COMMAND}\`.`, "login_required");
  }
  return {
    hostId: parsed.hostId,
    clientId: parsed.clientId ?? null,
    account: parsed.account ?? null,
    tokens: parsed.tokens ?? null,
  };
}
