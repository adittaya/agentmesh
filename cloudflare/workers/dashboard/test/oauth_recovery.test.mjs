import assert from "node:assert/strict";
import test from "node:test";

import { CredentialError, fernetDecrypt, fernetEncrypt, encryptSession, decryptSession } from "../src/auth.js";
import { handleGoogleOAuthStart, handleGoogleOAuthCallback } from "../src/views/google_oauth.js";
import { handleTokenManagerAction } from "../src/views/token_manager.js";
import { renderConnections } from "../src/views/connections.js";
import dashboardWorker from "../src/index.js";

const CURRENT_KEY = "current-cloudflare-secret-key";
const OLD_KEY = "previous-lost-secret-key";
const BASE_URL = "https://agentmesh-aoq.pages.dev";
const SUPABASE_URL = "https://supabase.test";

function jsonResponse(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function withMockFetch(handler) {
  const original = globalThis.fetch;
  globalThis.fetch = async (input, init = {}) => {
    const url = typeof input === "string" ? input : input.url;
    const method = (init.method || "GET").toUpperCase();
    return handler(url, method, init);
  };
  return () => {
    globalThis.fetch = original;
  };
}

function baseEnv(secretKey = CURRENT_KEY) {
  return {
    SUPABASE_URL,
    SUPABASE_SERVICE_ROLE_KEY: "service-role-test",
    SECRET_KEY: secretKey,
  };
}

function baseSession(extra = {}) {
  return { flashes: [], ...extra };
}

function lastFlash(session) {
  return session.flashes?.[session.flashes.length - 1] || {};
}

test("fernetDecrypt reports a re-entry credential error instead of raw crypto details", async () => {
  const stale = await fernetEncrypt("google-client-secret", OLD_KEY);
  await assert.rejects(
    () => fernetDecrypt(stale, CURRENT_KEY),
    (err) => {
      assert.ok(err instanceof CredentialError);
      assert.equal(err.code, "credential_decrypt_failed");
      assert.match(err.message, /could not be decrypted/i);
      assert.doesNotMatch(err.message, /signature verification failed/i);
      return true;
    }
  );
  assert.equal(await fernetDecrypt(stale, OLD_KEY), "google-client-secret");
});

test("Google OAuth start blocks stale ciphertext and points to re-entry", async () => {
  const stale = await fernetEncrypt("old-client-secret", OLD_KEY);
  let googleCalls = 0;
  const restore = withMockFetch(async (url) => {
    if (url.includes("/rest/v1/oauth_client_configs")) {
      return jsonResponse([
        {
          id: "cfg-1",
          client_id: "google-client-id",
          client_secret_encrypted: stale,
          redirect_uri: `${BASE_URL}/auth/google/callback`,
          scopes: "",
        },
      ]);
    }
    if (url.startsWith("https://accounts.google.com/")) googleCalls += 1;
    throw new Error(`Unexpected fetch: ${url}`);
  });
  try {
    const session = baseSession();
    const request = new Request(`${BASE_URL}/auth/google/start`);
    const response = await handleGoogleOAuthStart(request, baseEnv(), session, "default", {
      projectPrefix: "",
      baseUrl: BASE_URL,
    });
    assert.equal(response.status, 303);
    assert.equal(response.headers.get("location"), "/connections#google-config");
    assert.equal(googleCalls, 0);
    assert.equal(session.oauth_state, undefined);
    const fl = lastFlash(session);
    assert.equal(fl.category, "error");
    assert.match(fl.message, /Re-enter the Client secret/i);
    assert.doesNotMatch(fl.message, /signature verification failed/i);
  } finally {
    restore();
  }
});

test("Google OAuth callback catches stale ciphertext before token exchange", async () => {
  const stale = await fernetEncrypt("old-client-secret", OLD_KEY);
  let tokenCalls = 0;
  const restore = withMockFetch(async (url) => {
    if (url.includes("/rest/v1/oauth_client_configs")) {
      return jsonResponse([
        {
          client_id: "google-client-id",
          client_secret_encrypted: stale,
          redirect_uri: `${BASE_URL}/auth/google/callback`,
        },
      ]);
    }
    if (url.startsWith("https://oauth2.googleapis.com/")) tokenCalls += 1;
    throw new Error(`Unexpected fetch: ${url}`);
  });
  try {
    const session = baseSession({
      oauth_state: "state-123",
      oauth_project_id: "default",
      oauth_redirect_uri: `${BASE_URL}/auth/google/callback`,
      oauth_created_at: Date.now(),
    });
    const request = new Request(`${BASE_URL}/auth/google/callback?code=code-1&state=state-123`);
    const response = await handleGoogleOAuthCallback(request, baseEnv(), session, "default", {
      projectPrefix: "",
      baseUrl: BASE_URL,
    });
    assert.equal(response.status, 303);
    assert.equal(response.headers.get("location"), "/connections#google-config");
    assert.equal(tokenCalls, 0);
    const fl = lastFlash(session);
    assert.match(fl.message, /Re-enter the Client secret/i);
    assert.doesNotMatch(fl.message, /signature verification failed/i);
  } finally {
    restore();
  }
});

test("Google OAuth callback reconnects in place, deactivates other Google rows first, and stores ISO expiry", async () => {
  const configSecret = await fernetEncrypt("current-client-secret", CURRENT_KEY);
  const rows = [
    {
      id: "other-google-row",
      provider: "google",
      label: "other@example.com",
      account: "other@example.com",
      is_active: true,
      is_enabled: true,
      updated_at: "2026-12-20T00:00:00Z",
    },
    {
      id: "user-row",
      provider: "colab",
      label: "user@example.com",
      account: "user@example.com",
      is_active: false,
      is_enabled: true,
      updated_at: "2026-12-21T00:00:00Z",
    },
    {
      id: "user-dup",
      provider: "colab",
      label: "user@example.com",
      account: "user@example.com",
      is_active: false,
      is_enabled: true,
      updated_at: "2026-12-19T00:00:00Z",
    },
  ];
  const patches = [];
  let inserted = null;
  const restore = withMockFetch(async (url, method, init) => {
    if (url.startsWith("https://oauth2.googleapis.com/token")) {
      return jsonResponse({
        access_token: "new-access-token",
        refresh_token: "new-refresh-token",
        expires_in: 3600,
        scope: "openid https://www.googleapis.com/auth/colaboratory",
        token_type: "Bearer",
      });
    }
    if (url.startsWith("https://openidconnect.googleapis.com/")) {
      return jsonResponse({ email: "user@example.com", sub: "google-sub-123" });
    }
    if (url.includes("/rest/v1/oauth_client_configs")) {
      return jsonResponse([
        {
          client_id: "google-client-id",
          client_secret_encrypted: configSecret,
          redirect_uri: `${BASE_URL}/auth/google/callback`,
        },
      ]);
    }
    if (url.includes("/rest/v1/provider_connections?")) {
      if (method === "GET") return jsonResponse(rows);
      if (method === "PATCH") {
        const id = new URL(url).searchParams.get("id")?.replace(/^eq\./, "");
        const body = JSON.parse(init.body);
        patches.push({ id, body });
        return jsonResponse([{}]);
      }
    }
    if (url.endsWith("/rest/v1/provider_connections") && method === "POST") {
      inserted = JSON.parse(init.body);
      return jsonResponse([{}], 201);
    }
    throw new Error(`Unexpected fetch: ${method} ${url}`);
  });
  try {
    const session = baseSession({
      oauth_state: "state-ok",
      oauth_project_id: "default",
      oauth_redirect_uri: `${BASE_URL}/auth/google/callback`,
      oauth_created_at: Date.now(),
    });
    const request = new Request(`${BASE_URL}/auth/google/callback?code=code-ok&state=state-ok`);
    const response = await handleGoogleOAuthCallback(request, baseEnv(), session, "default", {
      projectPrefix: "",
      baseUrl: BASE_URL,
    });
    assert.equal(response.status, 303);
    assert.equal(response.headers.get("location"), "/connections");
    assert.equal(inserted, null);
    const deactivateOther = patches.findIndex((p) => p.id === "other-google-row");
    const activateUser = patches.findIndex((p) => p.id === "user-row" && p.body.is_active === true);
    assert.ok(deactivateOther >= 0);
    assert.ok(activateUser >= 0);
    assert.ok(deactivateOther < activateUser, "other active row must be deactivated before activation");
    assert.equal(patches.find((p) => p.id === "other-google-row").body.is_active, false);
    const userPatch = patches.find((p) => p.id === "user-row");
    assert.equal(userPatch.body.provider, "colab");
    assert.equal(userPatch.body.is_active, true);
    const dupPatch = patches.find((p) => p.id === "user-dup");
    assert.equal(dupPatch.body.is_active, false);
    assert.equal(dupPatch.body.provider, "colab");
    const stored = JSON.parse(await fernetDecrypt(userPatch.body.credential_encrypted, CURRENT_KEY));
    assert.equal(stored.refresh_token, "new-refresh-token");
    assert.equal(stored.account_id, "google-sub-123");
    assert.match(stored.expires_at, /^\d{4}-\d{2}-\d{2}T/);
    const fl = lastFlash(session);
    assert.equal(fl.category, "success");
    assert.match(fl.message, /Connected Google account user@example\.com/);
  } finally {
    restore();
  }
});

test("Google OAuth callback inserts new connections as provider colab", async () => {
  const configSecret = await fernetEncrypt("current-client-secret", CURRENT_KEY);
  let inserted = null;
  const restore = withMockFetch(async (url, method, init) => {
    if (url.startsWith("https://oauth2.googleapis.com/token")) {
      return jsonResponse({ access_token: "a", refresh_token: "r", expires_in: 3600, scope: "" });
    }
    if (url.startsWith("https://openidconnect.googleapis.com/")) {
      return jsonResponse({ email: "new@example.com", sub: "sub-new" });
    }
    if (url.includes("/rest/v1/oauth_client_configs")) {
      return jsonResponse([
        { client_id: "cid", client_secret_encrypted: configSecret, redirect_uri: `${BASE_URL}/auth/google/callback` },
      ]);
    }
    if (url.includes("/rest/v1/provider_connections?")) return jsonResponse([]);
    if (url.endsWith("/rest/v1/provider_connections") && method === "POST") {
      inserted = JSON.parse(init.body);
      return jsonResponse([{}], 201);
    }
    throw new Error(`Unexpected fetch: ${method} ${url}`);
  });
  try {
    const session = baseSession({
      oauth_state: "state-new",
      oauth_project_id: "default",
      oauth_redirect_uri: `${BASE_URL}/auth/google/callback`,
      oauth_created_at: Date.now(),
    });
    const request = new Request(`${BASE_URL}/auth/google/callback?code=c&state=state-new`);
    const response = await handleGoogleOAuthCallback(request, baseEnv(), session, "default", {
      projectPrefix: "",
      baseUrl: BASE_URL,
    });
    assert.equal(response.status, 303);
    assert.ok(inserted);
    assert.equal(inserted.provider, "colab");
    assert.equal(inserted.is_active, true);
    assert.equal(inserted.account, "new@example.com");
    const stored = JSON.parse(await fernetDecrypt(inserted.credential_encrypted, CURRENT_KEY));
    assert.equal(stored.account_id, "sub-new");
    assert.match(stored.expires_at, /^\d{4}-\d{2}-\d{2}T/);
  } finally {
    restore();
  }
});

test("token manager refresh start blocks stale OAuth client secret", async () => {
  const stale = await fernetEncrypt("old-client-secret", OLD_KEY);
  const restore = withMockFetch(async (url) => {
    if (url.includes("/rest/v1/oauth_client_configs")) {
      return jsonResponse([
        {
          id: "cfg-1",
          client_id: "cid",
          client_secret_encrypted: stale,
          redirect_uri: `${BASE_URL}/auth/google/callback`,
          scopes: "",
        },
      ]);
    }
    throw new Error(`Unexpected fetch: ${url}`);
  });
  try {
    const session = baseSession({ csrf: "csrf-1" });
    const form = new URLSearchParams({ csrf_token: "csrf-1" });
    const request = new Request(`${BASE_URL}/dashboard/google/token/refresh-token/start`, {
      method: "POST",
      headers: { "content-type": "application/x-www-form-urlencoded" },
      body: form,
    });
    const response = await handleTokenManagerAction(request, baseEnv(), session, "default", {
      projectPrefix: "",
      baseUrl: BASE_URL,
    }, "refresh-token");
    assert.equal(response.status, 303);
    assert.equal(response.headers.get("location"), "/connections#google-config");
    assert.match(lastFlash(session).message, /Re-enter the Client secret/i);
  } finally {
    restore();
  }
});

test("connections page flags unreadable OAuth secret and provider credentials", async () => {
  const staleOauth = await fernetEncrypt("old-client-secret", OLD_KEY);
  const staleGoogle = await fernetEncrypt(JSON.stringify({ access_token: "old" }), OLD_KEY);
  const staleGithub = await fernetEncrypt(JSON.stringify({ token: "old" }), OLD_KEY);
  const restore = withMockFetch(async (url) => {
    if (url.includes("/rest/v1/provider_connections")) {
      return jsonResponse([
        {
          id: "g1",
          provider: "colab",
          label: "user@example.com",
          account: "user@example.com",
          status: "connected",
          is_active: true,
          is_enabled: true,
          credential_encrypted: staleGoogle,
          expires_at: null,
        },
        {
          id: "gh1",
          provider: "github",
          label: "GitHub",
          account: "octocat",
          status: "connected",
          is_active: true,
          is_enabled: true,
          credential_encrypted: staleGithub,
        },
      ]);
    }
    if (url.includes("/rest/v1/oauth_client_configs")) {
      return jsonResponse([
        {
          id: "cfg-1",
          project_id: "default",
          client_id: "cid",
          client_secret_encrypted: staleOauth,
          redirect_uri: `${BASE_URL}/auth/google/callback`,
          scopes: "",
        },
      ]);
    }
    throw new Error(`Unexpected fetch: ${url}`);
  });
  try {
    const html = await renderConnections({
      supabaseUrl: SUPABASE_URL,
      serviceRoleKey: "service-role-test",
      projectId: "default",
      csrfToken: "csrf",
      baseUrl: BASE_URL,
      projectPrefix: "",
      secretKey: CURRENT_KEY,
    });
    assert.match(html, /Needs secret re-entry/);
    assert.match(html, /Needs re-entry/);
    assert.match(html, /Paste client secret again/);
    assert.match(html, /Reconnect required/);
    assert.match(html, /Stored credential can't be decrypted/);
    assert.match(html, /Stored token can't be decrypted/);
    assert.match(html, /<input id="client_secret"[^>]*required/);
    assert.doesNotMatch(html, /\*\*\*configured\*\*\*/);
  } finally {
    restore();
  }
});

async function sessionCookieFor(secretKey, session) {
  const token = await encryptSession(secretKey, session);
  return `agentmesh_session=${encodeURIComponent(token)}`;
}

async function flashedFromResponse(response, secretKey) {
  const setCookie = response.headers.get("set-cookie") || "";
  const match = setCookie.match(/agentmesh_session=([^;]+)/);
  if (!match) return null;
  return await decryptSession(secretKey, decodeURIComponent(match[1]));
}

function oauthSaveForm(fields) {
  const body = new URLSearchParams({ csrf_token: "csrf-save", ...fields });
  return new Request(`${BASE_URL}/dashboard/oauth/config`, {
    method: "POST",
    headers: { "content-type": "application/x-www-form-urlencoded" },
    body: body.toString(),
  });
}

test("oauth config save refuses to silently keep stale ciphertext when secret is empty", async () => {
  const stale = await fernetEncrypt("old-client-secret", OLD_KEY);
  const patches = [];
  const restore = withMockFetch(async (url, method, init) => {
    if (url.includes("/rest/v1/agentmesh_projects")) return jsonResponse([]);
    if (url.includes("/rest/v1/oauth_client_configs?")) {
      return jsonResponse([{ id: "cfg-1", client_secret_encrypted: stale }]);
    }
    if (url.includes("/rest/v1/oauth_client_configs?") && method === "PATCH") {
      patches.push(JSON.parse(init.body));
      return jsonResponse([{}]);
    }
    if (url.includes("/rest/v1/oauth_client_configs") && method === "PATCH") {
      patches.push(JSON.parse(init.body));
      return jsonResponse([{}]);
    }
    throw new Error(`Unexpected fetch: ${method} ${url}`);
  });
  try {
    const cookie = await sessionCookieFor(CURRENT_KEY, {
      user_id: "user-1",
      csrf: "csrf-save",
      project_id: "default",
      flashes: [],
    });
    const request = oauthSaveForm({ client_id: "cid", redirect_uri: `${BASE_URL}/auth/google/callback`, scopes: "" });
    request.headers.set("cookie", cookie);
    const response = await dashboardWorker.fetch(request, baseEnv(), {});
    assert.equal(response.status, 303);
    assert.equal(response.headers.get("location"), "/connections#google-config");
    assert.equal(patches.length, 0);
    const savedSession = await flashedFromResponse(response, CURRENT_KEY);
    const fl = savedSession?.flashes?.at(-1) || {};
    assert.equal(fl.category, "error");
    assert.match(fl.message, /not updated/i);
  } finally {
    restore();
  }
});

test("oauth config save re-encrypts a new secret with the current key", async () => {
  const stale = await fernetEncrypt("old-client-secret", OLD_KEY);
  const patches = [];
  const restore = withMockFetch(async (url, method, init) => {
    if (url.includes("/rest/v1/agentmesh_projects")) return jsonResponse([]);
    if (url.includes("/rest/v1/oauth_client_configs") && method === "GET") {
      return jsonResponse([{ id: "cfg-1", client_secret_encrypted: stale }]);
    }
    if (url.includes("/rest/v1/oauth_client_configs") && method === "PATCH") {
      patches.push(JSON.parse(init.body));
      return jsonResponse([{}]);
    }
    throw new Error(`Unexpected fetch: ${method} ${url}`);
  });
  try {
    const cookie = await sessionCookieFor(CURRENT_KEY, {
      user_id: "user-1",
      csrf: "csrf-save",
      project_id: "default",
      flashes: [],
    });
    const request = oauthSaveForm({
      client_id: "cid",
      client_secret: "new-google-client-secret",
      redirect_uri: `${BASE_URL}/auth/google/callback`,
      scopes: "openid",
    });
    request.headers.set("cookie", cookie);
    const response = await dashboardWorker.fetch(request, baseEnv(), {});
    assert.equal(response.status, 303);
    assert.equal(response.headers.get("location"), "/connections");
    assert.equal(patches.length, 1);
    assert.equal(await fernetDecrypt(patches[0].client_secret_encrypted, CURRENT_KEY), "new-google-client-secret");
    assert.match(patches[0].updated_at, /^\d{4}-\d{2}-\d{2}T/);
    const savedSession = await flashedFromResponse(response, CURRENT_KEY);
    const fl = savedSession?.flashes?.at(-1) || {};
    assert.equal(fl.category, "success");
    assert.match(fl.message, /now encrypted with the current server key/i);
  } finally {
    restore();
  }
});
