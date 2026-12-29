/**
 * Authentication, session, CSRF and flash helpers for the dashboard Worker.
 *
 * Port of app/security.py session-based auth. Sessions are stored as encrypted
 * cookies (AES-GCM + HMAC) so no server-side session store is needed — the
 * Worker is fully stateless apart from Supabase reads/writes.
 */

import { createHash, timingSafeEqual } from "crypto";

const SESSION_COOKIE_NAME = "agentmesh_session";
const CSRF_SESSION_KEY = "_csrf_token";
const FLASH_SESSION_KEY = "_flashes";
const SESSION_TTL_SECONDS = 12 * 60 * 60; // 12 hours

/** Derive a 32-byte encryption key from SECRET_KEY (SHA-256, matching Python _fernet). */
export async function deriveKeys(secretKey) {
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

/** Validate a CSRF token against the session. */
export function validateCsrf(session, supplied) {
  if (!session || !session.csrf || !supplied) return false;
  return timingSafeEqual(
    new TextEncoder().encode(session.csrf),
    new TextEncoder().encode(supplied)
  );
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

/** Simple constant-time string compare fallback (crypto timingSafeEqual works on buffers). */
export function safeCompare(a, b) {
  if (a.length !== b.length) return false;
  let result = 0;
  for (let i = 0; i < a.length; i++) result |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return result === 0;
}
