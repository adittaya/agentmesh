import assert from 'node:assert/strict';
import test from 'node:test';

import {
  b64urlDecode,
  b64urlEncode,
  decryptSecret,
  encryptSecret,
  hashPassword,
  randomToken,
  sha256Hex,
  timingSafeEqual,
  verifyPassword,
} from '../lib/edge_crypto.js';
import {
  buildAuthorizeUrl,
  defaultRedirectUri,
  getOAuthConfig,
  getOAuthSecret,
  mergeGoogleScopes,
  oauthStateValid,
  readCookie,
  sessionCookie,
  clearSessionCookie,
  DEFAULT_GOOGLE_SCOPES,
} from '../lib/edge_auth.js';

const env = { AUTH_SECRET: 'test-secret-that-is-long-enough-for-edge-crypto' };

test('base64url round-trips binary data', () => {
  const bytes = new Uint8Array([0, 1, 2, 250, 251, 252, 253, 254, 255]);
  const encoded = b64urlEncode(bytes);
  assert.match(encoded, /^[A-Za-z0-9_-]+$/);
  assert.deepEqual([...b64urlDecode(encoded)], [...bytes]);
});

test('sha256 and random tokens are stable shapes', async () => {
  assert.equal(
    await sha256Hex('abc'),
    'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad',
  );
  const first = randomToken(16);
  const second = randomToken(16);
  assert.notEqual(first, second);
  assert.equal(b64urlDecode(first).length, 16);
});

test('AES-GCM secrets round-trip and reject tampering', async () => {
  const ciphertext = await encryptSecret(env, 'GOCSPX-example-secret');
  assert.match(ciphertext, /^v1:/);
  assert.equal(await decryptSecret(env, ciphertext), 'GOCSPX-example-secret');
  const parts = ciphertext.split(':');
  const tampered = [parts[0], parts[1], `${parts[2].slice(0, -2)}AA`].join(':');
  await assert.rejects(() => decryptSecret(env, tampered));
  await assert.rejects(() => decryptSecret(env, 'fernet-legacy-value'), /legacy-secret/);
});

test('PBKDF2 hashes verify and stay within the Worker iteration cap', async () => {
  const hash = await hashPassword('correct horse battery staple');
  const [algorithm, iterations] = hash.split('$');
  assert.equal(algorithm, 'pbkdf2_sha256');
  assert.ok(Number(iterations) <= 100000);
  assert.equal(await verifyPassword('correct horse battery staple', hash), true);
  assert.equal(await verifyPassword('wrong password', hash), false);
  assert.equal(await verifyPassword('anything', 'not-a-hash'), false);
});

test('timingSafeEqual compares equal-length strings', () => {
  assert.equal(timingSafeEqual('state-token', 'state-token'), true);
  assert.equal(timingSafeEqual('state-token', 'state-tokeN'), false);
  assert.equal(timingSafeEqual('short', 'longer'), false);
});

test('cookies are parsed and scoped securely', () => {
  const request = new Request('https://example.test/', {
    headers: { cookie: 'a=1; agentmesh_edge_session=abc%2Fdef; b=2' },
  });
  assert.equal(readCookie(request, 'agentmesh_edge_session'), 'abc/def');
  assert.equal(readCookie(request, 'missing'), '');
  const cookie = sessionCookie('token-value', 60);
  assert.match(cookie, /HttpOnly/);
  assert.match(cookie, /Secure/);
  assert.match(cookie, /SameSite=Lax/);
  assert.match(cookie, /Max-Age=60/);
  assert.match(clearSessionCookie(), /Max-Age=0/);
});

test('Google scopes are fixed and never request full Drive access', () => {
  const merged = mergeGoogleScopes('https://www.googleapis.com/auth/drive.readonly https://www.googleapis.com/auth/drive');
  for (const scope of DEFAULT_GOOGLE_SCOPES.split(' ')) {
    assert.ok(merged.split(' ').includes(scope), `missing ${scope}`);
  }
  assert.equal(merged, DEFAULT_GOOGLE_SCOPES);
  assert.ok(DEFAULT_GOOGLE_SCOPES.includes('https://www.googleapis.com/auth/colaboratory'));
  assert.ok(DEFAULT_GOOGLE_SCOPES.includes('https://www.googleapis.com/auth/drive.readonly'));
  assert.ok(DEFAULT_GOOGLE_SCOPES.includes('https://www.googleapis.com/auth/drive.file'));
  assert.ok(!DEFAULT_GOOGLE_SCOPES.split(' ').includes('https://www.googleapis.com/auth/drive'));
});

test('shared Google OAuth client comes from Worker secrets and ignores project rows', () => {
  const sharedEnv = {
    ...env,
    GOOGLE_CLIENT_ID: 'shared-client.apps.googleusercontent.com',
    GOOGLE_CLIENT_SECRET: 'shared-client-secret',
  };
  const config = getOAuthConfig(sharedEnv, 'project-a', 'agentmesh.example');
  assert.equal(config.client_id, 'shared-client.apps.googleusercontent.com');
  assert.equal(config.configured, true);
  assert.equal(config.secret_configured, true);
  assert.equal(config.shared, true);
  assert.equal(config.scopes, DEFAULT_GOOGLE_SCOPES);
  assert.equal(
    config.redirect_uri,
    'https://agentmesh.example/project-a/auth/google/callback',
  );
  assert.equal(getOAuthSecret(sharedEnv), 'shared-client-secret');

  const missing = getOAuthConfig(env, 'project-a', 'agentmesh.example');
  assert.equal(missing.configured, false);
  assert.equal(missing.client_id, '');
  assert.throws(() => getOAuthSecret(env), /GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET/);
});

test('OAuth state is bound to the session and expires', () => {
  const session = {
    oauthState: 'expected-state',
    oauthStateAt: new Date().toISOString(),
  };
  assert.equal(oauthStateValid(session, 'expected-state'), true);
  assert.equal(oauthStateValid(session, 'other-state'), false);
  assert.equal(oauthStateValid({ ...session, oauthStateAt: '2000-01-01T00:00:00Z' }, 'expected-state'), false);
  assert.equal(oauthStateValid(null, 'expected-state'), false);
});

test('authorize URL uses PKCE-free offline consent with a state', () => {
  const url = new URL(
    buildAuthorizeUrl(
      {
        client_id: 'client.apps.googleusercontent.com',
        redirect_uri: 'https://agentmesh.example/auth/google/callback',
        scopes: 'openid',
      },
      'state-token',
    ),
  );
  assert.equal(url.origin, 'https://accounts.google.com');
  assert.equal(url.searchParams.get('client_id'), 'client.apps.googleusercontent.com');
  assert.equal(url.searchParams.get('access_type'), 'offline');
  assert.equal(url.searchParams.get('prompt'), 'consent');
  assert.equal(url.searchParams.get('state'), 'state-token');
  assert.equal(url.searchParams.get('redirect_uri'), 'https://agentmesh.example/auth/google/callback');
});

test('default redirect URIs are project scoped', () => {
  assert.equal(
    defaultRedirectUri('agentmesh.example', 'default'),
    'https://agentmesh.example/auth/google/callback',
  );
  assert.equal(
    defaultRedirectUri('agentmesh.example', 'project-a'),
    'https://agentmesh.example/project-a/auth/google/callback',
  );
});

test('client ids normalize pasted URL prefixes', async () => {
  const { normalizeClientId } = await import('../lib/edge_auth.js');
  assert.equal(normalizeClientId('http://123-abc.apps.googleusercontent.com'), '123-abc.apps.googleusercontent.com');
  assert.equal(normalizeClientId('https://123-abc.apps.googleusercontent.com/'), '123-abc.apps.googleusercontent.com');
  assert.equal(normalizeClientId('  123-abc.apps.googleusercontent.com  '), '123-abc.apps.googleusercontent.com');
  assert.equal(normalizeClientId(''), '');
});
