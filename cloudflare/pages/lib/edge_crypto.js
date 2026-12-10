/* Edge crypto helpers for the Worker-native auth layer.
 *
 * Uses only Web Crypto (available in Cloudflare Workers and Node >= 20), so the
 * same code runs under `node --test` without extra dependencies.
 */

const encoder = new TextEncoder();
const decoder = new TextDecoder();

export function b64urlEncode(input) {
  const bytes = typeof input === 'string' ? encoder.encode(input) : new Uint8Array(input);
  let binary = '';
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/g, '');
}

export function b64urlDecode(value) {
  const text = String(value).replace(/-/g, '+').replace(/_/g, '/');
  const padded = text + '='.repeat((4 - (text.length % 4)) % 4);
  const binary = atob(padded);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
  return bytes;
}

export function utf8(bytes) {
  return decoder.decode(bytes);
}

export async function sha256Hex(value) {
  const bytes = typeof value === 'string' ? encoder.encode(value) : new Uint8Array(value);
  const digest = await crypto.subtle.digest('SHA-256', bytes);
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, '0')).join('');
}

export function randomToken(bytes = 32) {
  const buffer = new Uint8Array(bytes);
  crypto.getRandomValues(buffer);
  return b64urlEncode(buffer);
}

export function timingSafeEqual(a, b) {
  const left = String(a || '');
  const right = String(b || '');
  if (left.length !== right.length) return false;
  let diff = 0;
  for (let i = 0; i < left.length; i += 1) diff |= left.charCodeAt(i) ^ right.charCodeAt(i);
  return diff === 0;
}

function authSecret(env) {
  const secret = String((env && (env.AUTH_SECRET || env.SECRET_KEY)) || '');
  if (secret.length < 16) {
    throw new Error('AUTH_SECRET is not configured (set it with `wrangler pages secret put AUTH_SECRET`).');
  }
  return secret;
}

export function edgeSecret(env) {
  return authSecret(env);
}

async function aesKey(env) {
  const digest = await crypto.subtle.digest('SHA-256', encoder.encode(authSecret(env)));
  return crypto.subtle.importKey('raw', digest, { name: 'AES-GCM' }, false, ['encrypt', 'decrypt']);
}

export async function encryptSecret(env, plaintext) {
  if (!plaintext) return '';
  const iv = new Uint8Array(12);
  crypto.getRandomValues(iv);
  const key = await aesKey(env);
  const ciphertext = await crypto.subtle.encrypt({ name: 'AES-GCM', iv }, key, encoder.encode(String(plaintext)));
  return `v1:${b64urlEncode(iv)}:${b64urlEncode(ciphertext)}`;
}

export async function decryptSecret(env, value) {
  if (!value) return '';
  if (!String(value).startsWith('v1:')) {
    // Legacy Fernet ciphertext written by the Python app. The edge cannot read
    // it; the owner re-enters the secret once in the console.
    throw new Error('legacy-secret');
  }
  const parts = String(value).split(':');
  if (parts.length !== 3) throw new Error('invalid-secret');
  const iv = b64urlDecode(parts[1]);
  const ciphertext = b64urlDecode(parts[2]);
  const key = await aesKey(env);
  const plaintext = await crypto.subtle.decrypt({ name: 'AES-GCM', iv }, key, ciphertext);
  return utf8(new Uint8Array(plaintext));
}

export async function hashPassword(password) {
  const salt = new Uint8Array(16);
  crypto.getRandomValues(salt);
  const iterations = 100000; // Cloudflare WebCrypto caps PBKDF2 at 100k.
  const digest = await pbkdf2(password, salt, iterations);
  return `pbkdf2_sha256$${iterations}$${b64urlEncode(salt)}$${b64urlEncode(digest)}`;
}

export async function verifyPassword(password, encoded) {
  try {
    const [algorithm, iterationsRaw, saltRaw, digestRaw] = String(encoded || '').split('$');
    if (algorithm !== 'pbkdf2_sha256') return false;
    const salt = b64urlDecode(saltRaw);
    const expected = b64urlEncode(await pbkdf2(password, salt, parseInt(iterationsRaw, 10)));
    return timingSafeEqual(expected, digestRaw);
  } catch (_) {
    return false;
  }
}

async function pbkdf2(password, salt, iterations) {
  const key = await crypto.subtle.importKey('raw', encoder.encode(String(password)), 'PBKDF2', false, ['deriveBits']);
  const bits = await crypto.subtle.deriveBits(
    { name: 'PBKDF2', salt, iterations, hash: 'SHA-256' },
    key,
    256,
  );
  return new Uint8Array(bits);
}
