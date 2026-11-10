import { config } from "./config.js";

/**
 * In-memory CodeSandbox simulation for local development.
 * It NEVER executes commands on the host. It only returns synthetic output so
 * the FastAPI routes, UI and orchestration can be tested without credentials.
 */

const sandboxes = new Map();

function getSandbox(id) {
  if (!sandboxes.has(id)) {
    sandboxes.set(id, {
      status: "active",
      files: new Map(),
      bootupType: "RUNNING",
      createdAt: new Date().toISOString(),
    });
  }
  return sandboxes.get(id);
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function fakeSpecs() {
  return {
    cpu: { cores: 4, raw: "4" },
    memory: {
      raw:
        "               total        used        free      shared  buff/cache   available\n" +
        "Mem:           7.8Gi       1.1Gi       5.9Gi        12Mi       924Mi       6.4Gi\n" +
        "Swap:             0B          0B          0B",
    },
    disk: {
      raw:
        "Filesystem      Size  Used Avail Use% Mounted on\n" +
        "/dev/vda1        40G  7.2G   31G  19% /",
    },
    raw:
      "###CPU###\n4\n###MEMORY###\n" +
      "               total        used        free      shared  buff/cache   available\n" +
      "Mem:           7.8Gi       1.1Gi       5.9Gi        12Mi       924Mi       6.4Gi\n" +
      "Swap:             0B          0B          0B\n" +
      "###DISK###\n" +
      "Filesystem      Size  Used Avail Use% Mounted on\n" +
      "/dev/vda1        40G  7.2G   31G  19% /",
  };
}

export async function mockStatus(sandboxId) {
  const box = getSandbox(sandboxId);
  return { status: box.status, detail: "Mock mode", sandbox_id: sandboxId };
}

export async function mockResume(sandboxId) {
  const box = getSandbox(sandboxId);
  const bootupType = box.status === "sleeping" ? "RESUME" : "RUNNING";
  box.status = "active";
  box.bootupType = bootupType;
  await sleep(config.mockDelayMs);
  return {
    status: "active",
    bootup_type: bootupType,
    resumed: true,
    sandbox_id: sandboxId,
  };
}

export async function mockHibernate(sandboxId) {
  const box = getSandbox(sandboxId);
  box.status = "sleeping";
  return { status: "sleeping", sandbox_id: sandboxId };
}

export async function mockExecute(sandboxId, { command, mode, cwd, timeoutMs }) {
  const box = getSandbox(sandboxId);
  const woke = box.bootupType === "RESUME";
  box.status = "active";
  box.bootupType = "RUNNING";
  const started = Date.now();
  const effectiveTimeout = Math.min(Number(timeoutMs) || 120000, 1800000);
  const delay = Math.min(config.mockDelayMs, effectiveTimeout);
  await sleep(delay);

  const sleepMatch = String(command).match(/sleep\s+(\d+)/);
  const requestedSleepMs = sleepMatch ? Number(sleepMatch[1]) * 1000 : 0;
  if (requestedSleepMs > effectiveTimeout) {
    return {
      stdout: "",
      stderr: "mock command killed by timeout",
      exit_code: 124,
      timed_out: true,
      duration_ms: Date.now() - started,
      woke,
    };
  }

  let exitCode = 0;
  const explicitExit = command.match(/(?:mock-exit|exit)\s+(\d{1,3})/);
  if (explicitExit) exitCode = Number(explicitExit[1]);
  const stdout = [
    `[mock] sandbox ${sandboxId} executed a ${mode || "shell"} command`,
    cwd ? `[mock] cwd ${cwd}` : null,
    "-----",
    command,
    "-----",
    "Mock mode is enabled. No host process was executed.",
  ]
    .filter(Boolean)
    .join("\n");

  return {
    stdout: exitCode === 0 ? stdout : `${stdout}\n`,
    stderr: exitCode === 0 ? "" : `mock command exited with ${exitCode}\n`,
    exit_code: exitCode,
    timed_out: false,
    duration_ms: Date.now() - started,
    woke,
  };
}

export async function mockWriteFile(sandboxId, { path, content, encoding }) {
  const box = getSandbox(sandboxId);
  const woke = box.bootupType === "RESUME";
  box.status = "active";
  box.bootupType = "RUNNING";
  const buffer =
    encoding === "base64" ? Buffer.from(content || "", "base64") : Buffer.from(content || "", "utf8");
  box.files.set(path, buffer);
  return {
    path,
    bytes_written: buffer.byteLength,
    duration_ms: Math.max(1, config.mockDelayMs),
    woke,
  };
}

export async function mockReadFile(sandboxId, { path, encoding, maxBytes }) {
  const box = getSandbox(sandboxId);
  const woke = box.bootupType === "RESUME";
  box.status = "active";
  box.bootupType = "RUNNING";
  const data = box.files.get(path);
  if (!data) {
    const error = new Error(`No such file or directory: ${path}`);
    error.code = "ENOENT";
    throw error;
  }
  const limit = Math.max(1, Math.min(Number(maxBytes) || 2000000, 5000000));
  const truncated = data.byteLength > limit;
  const slice = data.subarray(0, limit);
  return {
    path,
    content: encoding === "base64" ? slice.toString("base64") : slice.toString("utf8"),
    encoding: encoding || "text",
    size_bytes: data.byteLength,
    truncated,
    duration_ms: Math.max(1, config.mockDelayMs),
    woke,
  };
}

export async function mockSpecs(sandboxId) {
  const box = getSandbox(sandboxId);
  const woke = box.bootupType === "RESUME";
  box.status = "active";
  box.bootupType = "RUNNING";
  return {
    ...fakeSpecs(),
    duration_ms: Math.max(1, config.mockDelayMs),
    woke,
    sandbox_id: sandboxId,
  };
}

export async function mockCreateSandbox(vmTier) {
  const sandboxId = `mock-sandbox-${Math.random().toString(36).slice(2, 10)}`;
  getSandbox(sandboxId);
  return {
    sandbox_id: sandboxId,
    bootup_type: "RUNNING",
    status: "active",
    machine_tier: vmTier || null,
  };
}

export function mockHealth() {
  return {
    status: "ok",
    mock: true,
    sandboxes: sandboxes.size,
    version: "1.0.0",
    uptime_seconds: Math.round(process.uptime()),
  };
}
