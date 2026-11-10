import { createHash, randomUUID } from "node:crypto";
import path from "node:path";
import { CodeSandbox, VMTier } from "@codesandbox/sdk";
import { config } from "./config.js";
import { isSuspendedError } from "./errors.js";

const sessions = new Map();
const pendingConnections = new Map();
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function sessionKey(apiKey, sandboxId) {
  return createHash("sha256").update(`${apiKey}\u0000${sandboxId}`).digest("hex");
}

function shellQuote(value) {
  return `'${String(value).replace(/'/g, `'\"'\"'`)}'`;
}

function validateEnv(env) {
  if (env == null) return undefined;
  if (typeof env !== "object" || Array.isArray(env)) {
    throw new Error("env must be an object of string values.");
  }
  const output = {};
  for (const [key, value] of Object.entries(env)) {
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(key)) {
      throw new Error(`Invalid environment variable name: ${key}`);
    }
    output[key] = String(value);
  }
  return output;
}

async function closeEntryNow(entry) {
  if (!entry || entry.closed) return;
  entry.closed = true;
  try {
    await entry.client.disconnect();
  } catch {
    // already gone
  }
  try {
    entry.client.dispose();
  } catch {
    // already disposed
  }
}

function retireEntry(entry) {
  if (!entry) return;
  entry.retired = true;
  if (sessions.get(entry.key) === entry) {
    sessions.delete(entry.key);
  }
  if (entry.busy === 0) {
    void closeEntryNow(entry);
  }
}

async function enforceSessionLimit() {
  if (sessions.size < config.maxSessions) return;
  const idle = [...sessions.values()]
    .filter((entry) => !entry.retired && entry.busy === 0)
    .sort((a, b) => a.lastUsed - b.lastUsed);
  while (sessions.size >= config.maxSessions && idle.length > 0) {
    const entry = idle.shift();
    retireEntry(entry);
    await closeEntryNow(entry);
  }
}

async function connectNew(apiKey, sandboxId) {
  const sdk = new CodeSandbox(apiKey);
  // resume() is idempotent: it starts a hibernated VM and returns quickly for
  // a running one. connect() waits for the in-sandbox agent to be ready.
  const sandbox = await sdk.sandboxes.resume(sandboxId);
  const client = await sandbox.connect();
  const entry = {
    key: sessionKey(apiKey, sandboxId),
    sandboxId,
    sdk,
    sandbox,
    client,
    bootupType: sandbox.bootupType || "RUNNING",
    lastUsed: Date.now(),
    busy: 0,
    retired: false,
    closed: false,
  };
  await enforceSessionLimit();
  sessions.set(entry.key, entry);
  return entry;
}

async function getOrConnect(apiKey, sandboxId) {
  const key = sessionKey(apiKey, sandboxId);
  const existing = sessions.get(key);
  if (existing && !existing.retired && existing.client.state === "CONNECTED") {
    existing.lastUsed = Date.now();
    return existing;
  }

  if (pendingConnections.has(key)) {
    return pendingConnections.get(key);
  }

  const promise = (async () => {
    if (existing && !existing.retired) {
      try {
        await existing.client.reconnect();
        if (existing.client.state === "CONNECTED") {
          existing.lastUsed = Date.now();
          return existing;
        }
      } catch {
        // Fall through to a fresh resume/connect below.
      }
      retireEntry(existing);
    }
    return connectNew(apiKey, sandboxId);
  })();

  pendingConnections.set(key, promise);
  try {
    return await promise;
  } finally {
    pendingConnections.delete(key);
  }
}

/**
 * Run a function with a cached, auto-waking sandbox client.
 * A suspended/hibernated connection is resumed and the operation retried once.
 */
async function withSandbox(apiKey, sandboxId, operation) {
  let lastError;
  for (let attempt = 0; attempt < 2; attempt += 1) {
    let entry;
    try {
      entry = await getOrConnect(apiKey, sandboxId);
      entry.busy += 1;
      const result = await operation(entry);
      return {
        result,
        bootup_type: entry.bootupType,
        woke: entry.bootupType !== "RUNNING",
      };
    } catch (error) {
      lastError = error;
      if (entry && isSuspendedError(error)) {
        retireEntry(entry);
      }
      if (attempt === 0 && isSuspendedError(error)) {
        console.warn(`[bridge] sandbox ${sandboxId} was suspended; resuming and retrying`);
        await sleep(400);
        continue;
      }
      throw error;
    } finally {
      if (entry) {
        entry.busy = Math.max(0, entry.busy - 1);
        entry.lastUsed = Date.now();
        if (entry.retired && entry.busy === 0) {
          await closeEntryNow(entry);
        }
      }
    }
  }
  throw lastError;
}

async function readOutputFile(client, filePath, maxBytes) {
  try {
    const stat = await client.fs.stat(filePath);
    if (stat.type !== "file") return { text: "", truncated: false };
    if (stat.size > maxBytes) {
      const text = await client.commands.run(
        `head -c ${maxBytes} -- ${shellQuote(filePath)}`,
      );
      return { text: text || "", truncated: true };
    }
    const bytes = await client.fs.readFile(filePath);
    return { text: Buffer.from(bytes).toString("utf8"), truncated: false };
  } catch {
    return { text: "", truncated: false };
  }
}

const MACHINE_TIERS = new Map(
  VMTier.All.map((tier) => [tier.name.toLowerCase(), tier]),
);

export function resolveMachineTier(value) {
  if (value == null || value === "") return undefined;
  const tier = MACHINE_TIERS.get(String(value).trim().toLowerCase());
  if (!tier) {
    throw new Error(
      `Unknown machine tier '${value}'. Choose one of: ${VMTier.All.map((t) => t.name).join(", ")}.`,
    );
  }
  return tier;
}

export async function createSandbox(apiKey, { vmTier } = {}) {
  const sdk = new CodeSandbox(apiKey);
  const tier = resolveMachineTier(vmTier);
  const sandbox = await sdk.sandboxes.create({
    title: "Sandbox Commander",
    privacy: "public-hosts",
    ...(tier ? { vmTier: tier } : {}),
  });
  if (!sandbox || !sandbox.id) {
    throw new Error("CodeSandbox did not return a sandbox id.");
  }
  return {
    sandbox_id: sandbox.id,
    bootup_type: sandbox.bootupType || "RUNNING",
    machine_tier: tier?.name || null,
  };
}

export async function runCommand(
  apiKey,
  sandboxId,
  { command, mode = "shell", cwd, env, timeoutMs = 120000 },
) {
  const started = Date.now();
  const effectiveTimeout = Math.max(1000, Math.min(Number(timeoutMs) || 120000, 1800000));
  const maxOutput = config.maxOutputBytes;
  const tmpDir = `/tmp/sandbox-commander/${randomUUID()}`;

  const { result, bootup_type, woke } = await withSandbox(
    apiKey,
    sandboxId,
    async ({ client }) => {
      let timedOut = false;
      let waitError = null;
      let scriptPath = null;

      try {
        await client.fs.mkdir(tmpDir, true);
        let source = command;
        if (mode === "python") {
          scriptPath = `${tmpDir}/main.py`;
          await client.fs.writeTextFile(scriptPath, command, {
            create: true,
            overwrite: true,
          });
          source = `python3 ${shellQuote(scriptPath)}`;
        }

        const cwdLine = cwd
          ? `cd ${shellQuote(cwd)} || { echo "Sandbox Commander: cwd not found: ${String(
              cwd,
            ).replace(/"/g, '\\"')}" >&2; exit 96; }`
          : "";

        const script = [
          "set +e",
          `__sc_dir=${shellQuote(tmpDir)}`,
          `mkdir -p "$__sc_dir"`,
          "(",
          cwdLine,
          source,
          `) >"$__sc_dir/out" 2>"$__sc_dir/err"`,
          "__sc_code=$?",
          'printf "%s" "$__sc_code" > "$__sc_dir/code"',
          "exit 0",
        ]
          .filter((line) => line !== "")
          .join("\n");

        const background = await client.commands.runBackground(script, {
          env: validateEnv(env),
        });

        let timer;
        try {
          await Promise.race([
            background.waitUntilComplete(),
            new Promise((_, reject) => {
              timer = setTimeout(() => reject(new Error("__SC_TIMEOUT__")), effectiveTimeout);
            }),
          ]);
        } catch (error) {
          if (error?.message === "__SC_TIMEOUT__") {
            timedOut = true;
            try {
              await background.kill();
            } catch {
              // best effort
            }
          } else {
            waitError = error;
          }
        } finally {
          clearTimeout(timer);
        }

        const [stdout, stderr, codeRaw] = await Promise.all([
          readOutputFile(client, `${tmpDir}/out`, maxOutput),
          readOutputFile(client, `${tmpDir}/err`, maxOutput),
          readOutputFile(client, `${tmpDir}/code`, 64),
        ]);

        let exitCode = Number.parseInt(codeRaw.text.trim(), 10);
        if (!Number.isFinite(exitCode)) {
          if (waitError) throw waitError;
          exitCode = timedOut ? 124 : 1;
        }
        if (timedOut) exitCode = 124;

        return {
          stdout: stdout.text,
          stderr: stderr.text,
          stdout_truncated: stdout.truncated,
          stderr_truncated: stderr.truncated,
          exit_code: exitCode,
          timed_out: timedOut,
          duration_ms: Date.now() - started,
        };
      } finally {
        try {
          await client.fs.remove(tmpDir, true);
        } catch {
          // temp files are outside the workspace and harmless if cleanup fails
        }
      }
    },
  );

  return {
    ...result,
    sandbox_id: sandboxId,
    bootup_type,
    woke,
    mode,
  };
}

export async function writeSandboxFile(
  apiKey,
  sandboxId,
  { filePath, content, encoding = "text", createDirs = true, overwrite = true },
) {
  const started = Date.now();
  const { result, bootup_type, woke } = await withSandbox(
    apiKey,
    sandboxId,
    async ({ client }) => {
      if (createDirs) {
        const parent = path.posix.dirname(filePath);
        if (parent && parent !== ".") {
          await client.fs.mkdir(parent, true);
        }
      }
      if (encoding === "base64") {
        const bytes = Buffer.from(content || "", "base64");
        await client.fs.writeFile(filePath, bytes, { create: true, overwrite });
        return { path: filePath, bytes_written: bytes.byteLength };
      }
      const text = String(content ?? "");
      await client.fs.writeTextFile(filePath, text, { create: true, overwrite });
      return { path: filePath, bytes_written: Buffer.byteLength(text, "utf8") };
    },
  );
  return {
    ...result,
    sandbox_id: sandboxId,
    duration_ms: Date.now() - started,
    bootup_type,
    woke,
  };
}

export async function readSandboxFile(
  apiKey,
  sandboxId,
  { filePath, encoding = "text", maxBytes = 2000000 },
) {
  const started = Date.now();
  const limit = Math.max(1, Math.min(Number(maxBytes) || 2000000, 5000000));
  const { result, bootup_type, woke } = await withSandbox(
    apiKey,
    sandboxId,
    async ({ client }) => {
      const stat = await client.fs.stat(filePath);
      if (stat.type !== "file") {
        throw new Error(`Not a regular file: ${filePath}`);
      }

      const size = Number(stat.size) || 0;
      if (size > limit) {
        // Avoid loading a huge file into the bridge process. For binary reads,
        // base64-encode the truncated slice inside the sandbox as well.
        const command =
          encoding === "base64"
            ? `head -c ${limit} -- ${shellQuote(filePath)} | base64 | tr -d '\\n'`
            : `head -c ${limit} -- ${shellQuote(filePath)}`;
        const content = await client.commands.run(command);
        return {
          path: filePath,
          content: content || "",
          encoding,
          size_bytes: size,
          truncated: true,
        };
      }

      const bytes = await client.fs.readFile(filePath);
      return {
        path: filePath,
        content:
          encoding === "base64"
            ? Buffer.from(bytes).toString("base64")
            : Buffer.from(bytes).toString("utf8"),
        encoding,
        size_bytes: bytes.byteLength,
        truncated: false,
      };
    },
  );
  return {
    ...result,
    sandbox_id: sandboxId,
    duration_ms: Date.now() - started,
    bootup_type,
    woke,
  };
}

function parseSpecs(raw) {
  const cpuMatch = raw.match(/###CPU###\s*([\s\S]*?)###MEMORY###/);
  const memoryMatch = raw.match(/###MEMORY###\s*([\s\S]*?)###DISK###/);
  const diskMatch = raw.match(/###DISK###\s*([\s\S]*)$/);
  const cpuText = cpuMatch?.[1]?.trim() || "";
  const cores = Number.parseInt(cpuText, 10);
  return {
    cpu: { cores: Number.isFinite(cores) ? cores : null, raw: cpuText },
    memory: { raw: memoryMatch?.[1]?.trim() || "" },
    disk: { raw: diskMatch?.[1]?.trim() || "" },
    raw,
  };
}

export async function getSandboxSpecs(apiKey, sandboxId) {
  const started = Date.now();
  const { result, bootup_type, woke } = await withSandbox(
    apiKey,
    sandboxId,
    async ({ client }) => {
      const script = [
        "set +e",
        "printf '###CPU###\\n'",
        "nproc 2>/dev/null || echo unknown",
        "printf '###MEMORY###\\n'",
        "free -h 2>/dev/null || echo 'free is unavailable'",
        "printf '###DISK###\\n'",
        "df -h / 2>/dev/null || echo 'df is unavailable'",
      ].join("\n");
      const raw = await client.commands.run(script);
      return parseSpecs(raw || "");
    },
  );
  return {
    ...result,
    sandbox_id: sandboxId,
    duration_ms: Date.now() - started,
    bootup_type,
    woke,
  };
}

export async function getSandboxStatus(apiKey, sandboxId) {
  const sdk = new CodeSandbox(apiKey);
  const running = await sdk.sandboxes.listRunning();
  const found = (running.vms || []).find((vm) => vm.id === sandboxId);
  if (found) {
    return {
      sandbox_id: sandboxId,
      status: "active",
      specs: found.specs || null,
      last_active_at: found.lastActiveAt || null,
    };
  }
  // Verify that the sandbox exists in this workspace before calling it asleep.
  await sdk.sandboxes.get(sandboxId);
  return { sandbox_id: sandboxId, status: "sleeping", specs: null };
}

export async function resumeSandbox(apiKey, sandboxId) {
  const started = Date.now();
  const entry = await getOrConnect(apiKey, sandboxId);
  return {
    sandbox_id: sandboxId,
    status: "active",
    bootup_type: entry.bootupType,
    resumed: true,
    duration_ms: Date.now() - started,
  };
}

export async function hibernateSandbox(apiKey, sandboxId) {
  const key = sessionKey(apiKey, sandboxId);
  const entry = sessions.get(key);
  if (entry) {
    retireEntry(entry);
    await closeEntryNow(entry);
  }
  const sdk = new CodeSandbox(apiKey);
  try {
    await sdk.sandboxes.hibernate(sandboxId);
  } catch (error) {
    // Hibernating an already sleeping sandbox is idempotent from the caller's
    // point of view; only surface genuine auth/not-found failures.
    if (!isSuspendedError(error)) throw error;
  }
  return { sandbox_id: sandboxId, status: "sleeping" };
}

export function sessionStats() {
  return {
    active_sessions: sessions.size,
    max_sessions: config.maxSessions,
  };
}

export async function closeBridgeSessions() {
  const entries = [...sessions.values()];
  sessions.clear();
  await Promise.allSettled(entries.map((entry) => closeEntryNow(entry)));
}

const idleTimer = setInterval(() => {
  const now = Date.now();
  for (const entry of [...sessions.values()]) {
    if (entry.busy === 0 && now - entry.lastUsed > config.sessionIdleMs) {
      retireEntry(entry);
    }
  }
}, 60_000);
idleTimer.unref?.();
