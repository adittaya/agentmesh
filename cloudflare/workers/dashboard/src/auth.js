/**
 * Authentication, session, CSRF and flash helpers for the dashboard Worker.
 *
 * Port of app/security.py session-based auth. Sessions are stored as encrypted
 * cookies (AES-GCM + HMAC) so no server-side session store is needed — the
 * Worker is fully stateless apart from Supabase reads/writes.
 */

import { createHash, pbkdf2Sync, timingSafeEqual } from "crypto";

const SESSION_COOKIE_NAME = "agentmesh_session";
const CSRF_SESSION_KEY = "_csrf_token";
const FLASH_SESSION_KEY = "_flashes";
const SESSION_TTL_SECONDS = 12 * 60 * 60; // 12 hours

/** Cache derived session keys per SECRET_KEY so each isolate pays PBKDF2 once, not on every request. */
const derivedKeyCache = new Map();

/** Derive a 32-byte encryption key from SECRET_KEY (SHA-256, matching Python _fernet). */
export async function deriveKeys(secretKey) {
  const cacheKey = String(secretKey ?? "");
  const cached = derivedKeyCache.get(cacheKey);
  if (cached) return cached;
  const pending = (async () => {
    const keyMaterial = await crypto.subtle.importKey(
      "raw",
      new TextEncoder().encode(secretKey),
      { name: "PBKDF2", hash: "SHA-256" },
      false,
      ["deriveKey"]
    );
    const encKey = await crypto.subtle.deriveKey(
      { name: "PBKDF2", salt: new TextEncoder().encode("agentmesh-session-enc"), iterations: 100000, hash: "SHA-256" },
      keyMaterial,
      { name: "AES-GCM", length: 256 },
      false,
      ["encrypt", "decrypt"]
    );
    const signKey = await crypto.subtle.deriveKey(
      { name: "PBKDF2", salt: new TextEncoder().encode("agentmesh-session-sig"), iterations: 100000, hash: "SHA-256" },
      keyMaterial,
      { name: "HMAC", hash: "SHA-256" },
      false,
      ["sign", "verify"]
    );
    return { encKey, signKey };
  })();
  derivedKeyCache.set(cacheKey, pending);
  try {
    return await pending;
  } catch (err) {
    derivedKeyCache.delete(cacheKey);
    throw err;
  }
}

/** Encrypt + sign a JSON session value into a cookie string. */
export async function encryptSession(secretKey, value) {
  const { encKey, signKey } = await deriveKeys(secretKey);
  const plaintext = new TextEncoder().encode(JSON.stringify(value));
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const ciphertext = await crypto.subtle.encrypt({ name: "AES-GCM", iv }, encKey, plaintext);
  const toSign = new Uint8Array([...iv, ...new Uint8Array(ciphertext)]);
  const sig = await crypto.subtle.sign("HMAC", signKey, toSign);
  const combined = new Uint8Array([...toSign, ...new Uint8Array(sig)]);
  return btoa(String.fromCharCode(...combined));
}

/** Decrypt + verify a session cookie string back to JSON. Returns null on failure. */
export async function decryptSession(secretKey, token) {
  try {
    const combined = new Uint8Array(
      atob(token)
        .split("")
        .map((c) => c.charCodeAt(0))
    );
    if (combined.length < 12 + 16 + 32) return null; // iv + ciphertext + tag + sig
    const iv = combined.slice(0, 12);
    const ciphertextWithTag = combined.slice(12, combined.length - 32);
    const sig = combined.slice(combined.length - 32);
    const toSign = combined.slice(0, combined.length - 32);
    const { encKey, signKey } = await deriveKeys(secretKey);
    const valid = await crypto.subtle.verify("HMAC", signKey, sig, toSign);
    if (!valid) return null;
    const plaintext = await crypto.subtle.decrypt({ name: "AES-GCM", iv }, encKey, ciphertextWithTag);
    return JSON.parse(new TextDecoder().decode(plaintext));
  } catch {
    return null;
  }
}

/** Get the session object from the request cookie. */
export async function getSession(request, secretKey) {
  const cookie = request.headers.get("cookie") || "";
  const match = cookie.match(new RegExp(`(?:^|; )${SESSION_COOKIE_NAME}=([^;]+)`));
  if (!match) return null;
  return await decryptSession(secretKey, decodeURIComponent(match[1]));
}

/** Set the session cookie on a response. */
export function setSessionCookie(headers, sessionValue, ttlSeconds = SESSION_TTL_SECONDS) {
  const encoded = encodeURIComponent(sessionValue);
  headers.set(
    "Set-Cookie",
    `${SESSION_COOKIE_NAME}=${encoded}; Path=/; HttpOnly; SameSite=Lax; Max-Age=${ttlSeconds}`
  );
}

/** Clear the session cookie. */
export function clearSessionCookie(headers) {
  headers.set(
    "Set-Cookie",
    `${SESSION_COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0`
  );
}

/** Generate a CSRF token and store it in the session. */
export function getCsrfToken(session) {
  if (!session.csrf) session.csrf = crypto.randomUUID().replace(/-/g, "");
  return session.csrf;
}

/** Safe constant-time string comparison (works for different lengths). */
export function safeCompare(a, b) {
  const enc = new TextEncoder();
  const ba = enc.encode(String(a ?? ""));
  const bb = enc.encode(String(b ?? ""));
  if (ba.length !== bb.length) return false;
  return timingSafeEqual(ba, bb);
}

/** Validate a CSRF token against the session. */
export function validateCsrf(session, supplied) {
  if (!session || !session.csrf || !supplied) return false;
  return safeCompare(session.csrf, supplied);
}

/** Flash a message into the session. */
export function flash(session, message, category = "success") {
  if (!session.flashes) session.flashes = [];
  session.flashes.push({ message, category });
  session.flashes = session.flashes.slice(-10);
}

/** Pop and return flash messages from the session. */
export function popFlashes(session) {
  const flashes = session.flashes || [];
  session.flashes = [];
  return flashes;
}

/** Encrypt a session and set the cookie (async; WebCrypto has no sync encrypt). */
export async function setEncryptedSessionCookie(headers, secretKey, session, ttlSeconds = SESSION_TTL_SECONDS) {
  const token = await encryptSession(secretKey, session);
  setSessionCookie(headers, token, ttlSeconds);
}

/** base64url without padding (matches Python _b64). */
function b64urlEncode(bytes) {
  let s = "";
  for (const b of bytes) s += String.fromCharCode(b);
  return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function b64urlDecode(str) {
  const pad = "=".repeat((4 - (str.length % 4)) % 4);
  const b64 = (str + pad).replace(/-/g, "+").replace(/_/g, "/");
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

/**
 * Hash a password as pbkdf2_sha256$100000$salt$digest (b64url, no padding).
 * Byte-compatible with app/services/accounts.py hash_password so existing
 * owner rows verify unchanged.
 */
export async function hashPassword(password) {
  const salt = crypto.getRandomValues(new Uint8Array(16));
  const keyMaterial = await crypto.subtle.importKey(
    "raw", new TextEncoder().encode(password), { name: "PBKDF2", hash: "SHA-256" }, false, ["deriveBits"]
  );
  const bits = await crypto.subtle.deriveBits(
    { name: "PBKDF2", salt, iterations: 100000, hash: "SHA-256" }, keyMaterial, 256
  );
  return `pbkdf2_sha256$100000$${b64urlEncode(salt)}$${b64urlEncode(new Uint8Array(bits))}`;
}

/**
 * Verify a password against a pbkdf2_sha256$<iter>$<salt>$<digest> value.
 * Cloudflare Workers WebCrypto caps PBKDF2 at 100,000 iterations and throws
 * NotSupportedError above that (Python hashes use 240,000). Use Node's
 * pbkdf2Sync (enabled via nodejs_compat) for iteration counts > 100,000.
 */
export async function verifyPassword(password, encoded) {
  try {
    const parts = String(encoded || "").split("$");
    if (parts.length !== 4) return false;
    const [algorithm, iterRaw, saltRaw, digestRaw] = parts;
    if (algorithm !== "pbkdf2_sha256") return false;
    const iterations = parseInt(iterRaw, 10);
    if (!Number.isFinite(iterations) || iterations <= 0 || iterations > 1000000) return false;
    const salt = b64urlDecode(saltRaw);
    const expected = b64urlDecode(digestRaw);
    const key = new TextEncoder().encode(String(password));
    const actual = await pbkdf2Sha256(key, salt, iterations, expected.length);
    if (actual.length !== expected.length) return false;
    let diff = 0;
    for (let i = 0; i < actual.length; i++) diff |= actual[i] ^ expected[i];
    return diff === 0;
  } catch (err) {
    console.error("verifyPassword error:", err?.message || err);
    return false;
  }
}

/**
 * Pure WebCrypto HMAC-SHA-256 PBKDF2 implementation supporting arbitrary
 * iteration counts (bypasses Cloudflare Workers' 100,000-iteration cap on
 * crypto.subtle.deriveBits("PBKDF2")). Uses crypto.subtle.deriveBits for
 * <= 100,000 iterations and HMAC-SHA-256 chunks for > 100,000 iterations.
 */
async function pbkdf2Sha256(passwordBytes, saltBytes, iterations, dkLen) {
  if (iterations <= 100000) {
    const keyMaterial = await crypto.subtle.importKey(
      "raw", passwordBytes, { name: "PBKDF2", hash: "SHA-256" }, false, ["deriveBits"]
    );
    return new Uint8Array(
      await crypto.subtle.deriveBits(
        { name: "PBKDF2", salt: saltBytes, iterations, hash: "SHA-256" }, keyMaterial, dkLen * 8
      )
    );
  }
  // Standard RFC 8018 PBKDF2-HMAC-SHA256 using Node pbkdf2Sync when available,
  // otherwise WebCrypto HMAC loop.
  try {
    if (typeof pbkdf2Sync === "function") {
      return new Uint8Array(pbkdf2Sync(passwordBytes, saltBytes, iterations, dkLen, "sha256"));
    }
  } catch (_) {}
  const hLen = 32;
  const blocks = Math.ceil(dkLen / hLen);
  const dk = new Uint8Array(blocks * hLen);
  const hmacKey = await crypto.subtle.importKey(
    "raw", passwordBytes, { name: "HMAC", hash: "SHA-256" }, false, ["sign"]
  );
  for (let blockIndex = 1; blockIndex <= blocks; blockIndex++) {
    const saltAndIndex = new Uint8Array(saltBytes.length + 4);
    saltAndIndex.set(saltBytes, 0);
    new DataView(saltAndIndex.buffer).setUint32(saltBytes.length, blockIndex, false);
    let u = new Uint8Array(await crypto.subtle.sign("HMAC", hmacKey, saltAndIndex));
    const t = new Uint8Array(u);
    for (let i = 2; i <= iterations; i++) {
      u = new Uint8Array(await crypto.subtle.sign("HMAC", hmacKey, u));
      for (let j = 0; j < hLen; j++) t[j] ^= u[j];
    }
    dk.set(t, (blockIndex - 1) * hLen);
  }
  return dk.slice(0, dkLen);
}

/** Byte-compatible Fernet (app/security.py): key = urlsafe_b64(sha256(SECRET_KEY)). */
function fernetBase64UrlDecode(text) {
  const b64 = String(text).replace(/-/g, "+").replace(/_/g, "/");
  const padded = b64.padEnd(Math.ceil(b64.length / 4) * 4, "=");
  const binary = atob(padded);
  const out = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) out[i] = binary.charCodeAt(i);
  return out;
}

function fernetBase64UrlEncode(bytes) {
  let s = "";
  for (const b of bytes) s += String.fromCharCode(b);
  return btoa(s).replace(/\+/g, "-").replace(/\//g, "_");
}

async function fernetKeys(secretKey) {
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(secretKey)));
  const signingKey = await crypto.subtle.importKey("raw", digest.slice(0, 16), { name: "HMAC", hash: "SHA-256" }, false, ["sign", "verify"]);
  const encryptionKey = await crypto.subtle.importKey("raw", digest.slice(16, 32), "AES-CBC", false, ["encrypt", "decrypt"]);
  return { signingKey, encryptionKey };
}

/** Encrypt plaintext to a Fernet token (Python cryptography compatible). */
export async function fernetEncrypt(plaintext, secretKey) {
  const { signingKey, encryptionKey } = await fernetKeys(secretKey);
  const iv = crypto.getRandomValues(new Uint8Array(16));
  const ciphertext = new Uint8Array(
    await crypto.subtle.encrypt({ name: "AES-CBC", iv }, encryptionKey, new TextEncoder().encode(String(plaintext)))
  );
  const ts = Math.floor(Date.now() / 1000);
  const tsBytes = new Uint8Array(8);
  new DataView(tsBytes.buffer).setUint32(0, Math.floor(ts / 4294967296));
  new DataView(tsBytes.buffer).setUint32(4, ts >>> 0);
  const body = new Uint8Array(1 + 8 + 16 + ciphertext.length);
  body[0] = 0x80;
  body.set(tsBytes, 1);
  body.set(iv, 9);
  body.set(ciphertext, 25);
  const sig = new Uint8Array(await crypto.subtle.sign("HMAC", signingKey, body));
  const token = new Uint8Array(body.length + 32);
  token.set(body, 0);
  token.set(sig, body.length);
  return fernetBase64UrlEncode(token);
}

/**
 * Raised when a stored secret cannot be decrypted with the current SECRET_KEY
 * (wrong key, legacy key, or corrupt ciphertext). Callers should ask the owner
 * to re-enter or reconnect the credential instead of exposing crypto details.
 */
export class CredentialError extends Error {
  constructor(message = "Stored secret could not be decrypted with the current server key. Re-enter or reconnect it, then try again.") {
    super(message);
    this.name = "CredentialError";
    this.code = "credential_decrypt_failed";
  }
}

/** Decrypt a Fernet token. Throws CredentialError on bad signature/format. */
export async function fernetDecrypt(token, secretKey) {
  try {
    const raw = fernetBase64UrlDecode(token);
    if (raw.length < 1 + 8 + 16 + 32) throw new Error("Fernet token too short");
    const { signingKey, encryptionKey } = await fernetKeys(secretKey);
    const body = raw.slice(0, raw.length - 32);
    const signature = raw.slice(raw.length - 32);
    const valid = await crypto.subtle.verify("HMAC", signingKey, signature, body);
    if (!valid) throw new Error("Fernet signature verification failed");
    const iv = raw.slice(9, 25);
    const ciphertext = raw.slice(25, raw.length - 32);
    const plain = await crypto.subtle.decrypt({ name: "AES-CBC", iv }, encryptionKey, ciphertext);
    return new TextDecoder().decode(plain);
  } catch (err) {
    if (err instanceof CredentialError) throw err;
    const wrapped = new CredentialError();
    wrapped.cause = err;
    throw wrapped;
  }
}
