import crypto from "node:crypto";
import { fileURLToPath } from "node:url";
import express from "express";
import { config } from "./config.js";
import { BridgeError, toBridgeError } from "./errors.js";
import {
  closeBridgeSessions,
  createSandbox,
  getSandboxSpecs,
  getSandboxStatus,
  hibernateSandbox,
  readSandboxFile,
  resumeSandbox,
  runCommand,
  sessionStats,
  writeSandboxFile,
} from "./codesandbox.js";
import {
  mockCreateSandbox,
  mockExecute,
  mockHealth,
  mockHibernate,
  mockReadFile,
  mockResume,
  mockSpecs,
  mockStatus,
  mockWriteFile,
} from "./mock.js";

const app = express();
app.disable("x-powered-by");
app.use(express.json({ limit: config.jsonLimit, strict: true }));

app.use((req, res, next) => {
  req.requestId = crypto.randomUUID();
  res.setHeader("X-Request-Id", req.requestId);
  const started = Date.now();
  res.on("finish", () => {
    console.log(
      `${req.method} ${req.path} ${res.statusCode} ${Date.now() - started}ms id=${req.requestId}`,
    );
  });
  next();
});

function safeEqual(left, right) {
  const a = Buffer.from(String(left || ""));
  const b = Buffer.from(String(right || ""));
  if (a.length !== b.length) return false;
  return crypto.timingSafeEqual(a, b);
}

function requireBridgeSecret(req, res, next) {
  if (!safeEqual(req.get("x-bridge-secret"), config.sharedSecret)) {
    res.status(401).json({
      error: {
        code: "bridge_unauthorized",
        message: "Missing or invalid X-Bridge-Secret.",
        details: { request_id: req.requestId },
      },
    });
    return;
  }
  next();
}

const asyncHandler = (fn) => (req, res, next) =>
  Promise.resolve(fn(req, res, next)).catch(next);

function requireString(body, key, { max = 1_000_000, allowEmpty = false } = {}) {
  const value = body?.[key];
  if (typeof value !== "string" || (!allowEmpty && !value.trim())) {
    throw new BridgeError("invalid_request", `'${key}' must be a non-empty string.`, 400);
  }
  if (value.length > max) {
    throw new BridgeError("invalid_request", `'${key}' is too long.`, 400);
  }
  return value;
}

function optionalString(body, key, { max = 100_000 } = {}) {
  const value = body?.[key];
  if (value == null) return undefined;
  if (typeof value !== "string") {
    throw new BridgeError("invalid_request", `'${key}' must be a string.`, 400);
  }
  if (value.length > max) {
    throw new BridgeError("invalid_request", `'${key}' is too long.`, 400);
  }
  return value;
}

function validateCommon(body) {
  const apiKey = requireString(body, "apiKey", { max: 2000 });
  const sandboxId = requireString(body, "sandboxId", { max: 200 });
  return { apiKey, sandboxId };
}

app.get("/health", (_req, res) => {
  const info = config.mock ? mockHealth() : { status: "ok", mock: false, ...sessionStats() };
  res.json({ ...info, version: "1.0.0", uptime_seconds: Math.round(process.uptime()) });
});

app.use("/v1", requireBridgeSecret);

app.get("/v1/health", (_req, res) => {
  res.json({
    status: "ok",
    mock: config.mock,
    ...sessionStats(),
    uptime_seconds: Math.round(process.uptime()),
  });
});

app.post(
  "/v1/sandboxes",
  asyncHandler(async (req, res) => {
    const apiKey = requireString(req.body, "apiKey", { max: 2000 });
    const vmTier = optionalString(req.body, "vmTier", { max: 40 });
    const result = config.mock
      ? await mockCreateSandbox(vmTier)
      : await createSandbox(apiKey, { vmTier });
    res.json({ ok: true, ...result });
  }),
);

app.post(
  "/v1/execute",
  asyncHandler(async (req, res) => {
    const { apiKey, sandboxId } = validateCommon(req.body);
    const command = requireString(req.body, "command", { max: 200_000 });
    const mode = req.body?.mode === "python" ? "python" : "shell";
    const cwd = optionalString(req.body, "cwd", { max: 4096 });
    const env = req.body?.env;
    if (env != null && (typeof env !== "object" || Array.isArray(env))) {
      throw new BridgeError("invalid_request", "'env' must be an object.", 400);
    }
    const timeoutMs = Number(req.body?.timeoutMs ?? 120_000);
    if (!Number.isFinite(timeoutMs) || timeoutMs < 1000 || timeoutMs > 1_800_000) {
      throw new BridgeError("invalid_request", "timeoutMs must be 1s–30min.", 400);
    }

    const result = config.mock
      ? await mockExecute(sandboxId, { command, mode, cwd, timeoutMs })
      : await runCommand(apiKey, sandboxId, { command, mode, cwd, env, timeoutMs });
    res.json({ ok: true, sandbox_id: sandboxId, mode, ...result });
  }),
);

app.post(
  "/v1/fs/write",
  asyncHandler(async (req, res) => {
    const { apiKey, sandboxId } = validateCommon(req.body);
    const filePath = requireString(req.body, "path", { max: 4096 });
    const content = requireString(req.body, "content", {
      max: 25_000_000,
      allowEmpty: true,
    });
    const encoding = req.body?.encoding === "base64" ? "base64" : "text";
    const createDirs = req.body?.createDirs !== false;
    const overwrite = req.body?.overwrite !== false;

    const result = config.mock
      ? await mockWriteFile(sandboxId, { path: filePath, content, encoding })
      : await writeSandboxFile(apiKey, sandboxId, {
          filePath,
          content,
          encoding,
          createDirs,
          overwrite,
        });
    res.json({ ok: true, sandbox_id: sandboxId, ...result });
  }),
);

app.post(
  "/v1/fs/read",
  asyncHandler(async (req, res) => {
    const { apiKey, sandboxId } = validateCommon(req.body);
    const filePath = requireString(req.body, "path", { max: 4096 });
    const encoding = req.body?.encoding === "base64" ? "base64" : "text";
    const maxBytes = Number(req.body?.maxBytes ?? 2_000_000);
    if (!Number.isFinite(maxBytes) || maxBytes < 1 || maxBytes > 5_000_000) {
      throw new BridgeError("invalid_request", "maxBytes must be 1–5,000,000.", 400);
    }

    const result = config.mock
      ? await mockReadFile(sandboxId, { path: filePath, encoding, maxBytes })
      : await readSandboxFile(apiKey, sandboxId, { filePath, encoding, maxBytes });
    res.json({ ok: true, sandbox_id: sandboxId, ...result });
  }),
);

app.post(
  "/v1/specs",
  asyncHandler(async (req, res) => {
    const { apiKey, sandboxId } = validateCommon(req.body);
    const result = config.mock
      ? await mockSpecs(sandboxId)
      : await getSandboxSpecs(apiKey, sandboxId);
    res.json({ ok: true, sandbox_id: sandboxId, ...result });
  }),
);

app.post(
  "/v1/status",
  asyncHandler(async (req, res) => {
    const { apiKey, sandboxId } = validateCommon(req.body);
    const result = config.mock
      ? await mockStatus(sandboxId)
      : await getSandboxStatus(apiKey, sandboxId);
    res.json({ ok: true, ...result });
  }),
);

app.post(
  "/v1/resume",
  asyncHandler(async (req, res) => {
    const { apiKey, sandboxId } = validateCommon(req.body);
    const result = config.mock
      ? await mockResume(sandboxId)
      : await resumeSandbox(apiKey, sandboxId);
    res.json({ ok: true, ...result });
  }),
);

app.post(
  "/v1/hibernate",
  asyncHandler(async (req, res) => {
    const { apiKey, sandboxId } = validateCommon(req.body);
    const result = config.mock
      ? await mockHibernate(sandboxId)
      : await hibernateSandbox(apiKey, sandboxId);
    res.json({ ok: true, ...result });
  }),
);

app.use((_req, res) => {
  res.status(404).json({
    error: { code: "not_found", message: "Bridge route not found.", details: {} },
  });
});

app.use((error, req, res, _next) => {
  let bridgeError;
  if (error?.type === "entity.too.large") {
    bridgeError = new BridgeError("payload_too_large", "Request body is too large.", 413);
  } else if (error instanceof SyntaxError && "body" in error) {
    bridgeError = new BridgeError("invalid_json", "Request body is not valid JSON.", 400);
  } else {
    bridgeError = toBridgeError(error);
  }

  if (bridgeError.status >= 500) {
    console.error(`[bridge] ${req.method} ${req.path} failed: ${bridgeError.message}`);
  }
  res.status(bridgeError.status).json({
    error: {
      code: bridgeError.code,
      message: bridgeError.message,
      details: { ...bridgeError.details, request_id: req.requestId },
    },
  });
});

let server;
let shuttingDown = false;

function start() {
  const weakSecret =
    !config.mock &&
    (config.sharedSecret.length < 24 ||
      config.sharedSecret === "dev-bridge-secret" ||
      /change[-_]?me|example-secret/i.test(config.sharedSecret));
  if (weakSecret) {
    console.error(
      "Refusing to start: set BRIDGE_SHARED_SECRET to a strong value (shared with FastAPI).",
    );
    process.exit(1);
  }
  if (config.sharedSecret.length < 24) {
    console.warn("[bridge] Warning: BRIDGE_SHARED_SECRET is short. Use at least 32 characters.");
  }
  if (config.mock) {
    console.warn("[bridge] MOCK_CODESANDBOX=true — commands are simulated, not executed.");
  }

  server = app.listen(config.port, config.host, () => {
    console.log(`Sandbox Commander bridge listening on http://${config.host}:${config.port}`);
    console.log(`Mode: ${config.mock ? "mock" : "CodeSandbox SDK"} | sessions max=${config.maxSessions}`);
  });
  // Node's default request timeout would kill long-running commands. Keep a
  // generous upper bound while each operation enforces its own timeout.
  server.requestTimeout = config.requestTimeoutMs;
  server.headersTimeout = 120_000;
  server.timeout = 0;

  const shutdown = async (signal) => {
    if (shuttingDown) return;
    shuttingDown = true;
    console.log(`[bridge] ${signal} received, closing sessions...`);
    if (server) server.close();
    await closeBridgeSessions();
    setTimeout(() => process.exit(0), 100).unref();
  };
  process.on("SIGTERM", () => void shutdown("SIGTERM"));
  process.on("SIGINT", () => void shutdown("SIGINT"));
}

const isMain = process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1];
if (isMain) start();

export { app, start };
