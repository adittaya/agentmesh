export class BridgeError extends Error {
  constructor(code, message, status = 500, details = {}) {
    super(message);
    this.name = "BridgeError";
    this.code = code;
    this.status = status;
    this.details = details;
  }
}

const SUSPENDED_PATTERNS = [
  /suspend/i,
  /hibernat/i,
  /not running/i,
  /vm .*stopped/i,
  /no active session/i,
  /sandbox .*sleep/i,
  /connection (?:closed|lost)/i,
];

const AUTH_PATTERNS = [/unauthori[sz]ed/i, /\b401\b/i, /invalid (?:api )?(?:key|token)/i];
const FILE_NOT_FOUND_PATTERNS = [/no such file/i, /\bENOENT\b/i];
const NOT_FOUND_PATTERNS = [/not found/i, /\b404\b/i];

export function isSuspendedError(error) {
  const message = `${error?.message || error || ""} ${error?.code || ""}`;
  return SUSPENDED_PATTERNS.some((pattern) => pattern.test(message));
}

export function toBridgeError(error) {
  if (error instanceof BridgeError) return error;
  const message = String(error?.message || error || "Unknown CodeSandbox error").slice(0, 2000);
  if (isSuspendedError(error)) {
    return new BridgeError("sandbox_suspended", message, 409);
  }
  if (AUTH_PATTERNS.some((pattern) => pattern.test(message))) {
    return new BridgeError(
      "codesandbox_auth_failed",
      "CodeSandbox rejected the API token. Check the sandbox profile credentials.",
      401,
    );
  }
  if (FILE_NOT_FOUND_PATTERNS.some((pattern) => pattern.test(message))) {
    return new BridgeError("file_not_found", "The requested file does not exist.", 404);
  }
  if (NOT_FOUND_PATTERNS.some((pattern) => pattern.test(message))) {
    return new BridgeError(
      "sandbox_not_found",
      "CodeSandbox could not find that sandbox ID in this workspace.",
      404,
    );
  }
  return new BridgeError("codesandbox_error", message, 502);
}
