import path from "node:path";
import { fileURLToPath } from "node:url";
import dotenv from "dotenv";

const rootEnv = fileURLToPath(new URL("../../.env", import.meta.url));
dotenv.config({ path: rootEnv });
dotenv.config({ path: path.resolve(process.cwd(), ".env") });

function intEnv(name, fallback) {
  const value = Number.parseInt(process.env[name] ?? "", 10);
  return Number.isFinite(value) ? value : fallback;
}

function boolEnv(name, fallback = false) {
  const value = (process.env[name] ?? "").trim().toLowerCase();
  if (!value) return fallback;
  return ["1", "true", "yes", "on"].includes(value);
}

export const config = {
  host: process.env.BRIDGE_HOST || "127.0.0.1",
  port: intEnv("BRIDGE_PORT", 8787),
  sharedSecret: process.env.BRIDGE_SHARED_SECRET || "dev-bridge-secret",
  mock: boolEnv("MOCK_CODESANDBOX", false),
  sessionIdleMs: intEnv("BRIDGE_SESSION_IDLE_MS", 10 * 60 * 1000),
  maxSessions: intEnv("BRIDGE_MAX_SESSIONS", 50),
  jsonLimit: process.env.BRIDGE_JSON_LIMIT || "32mb",
  maxOutputBytes: intEnv("BRIDGE_MAX_OUTPUT_BYTES", 4 * 1024 * 1024),
  requestTimeoutMs: intEnv("BRIDGE_REQUEST_TIMEOUT_MS", 30 * 60 * 1000),
  mockDelayMs: intEnv("MOCK_DELAY_MS", 120),
};
