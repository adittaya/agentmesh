import assert from "node:assert/strict";
import test from "node:test";

import { CredentialError, fernetDecrypt, fernetEncrypt, encryptSession, decryptSession } from "../src/auth.js";
import { handleGoogleOAuthStart, handleGoogleOAuthCallback } from "../src/views/google_oauth.js";
import { handleTokenManagerAction } from "../src/views/token_manager.js";
import { renderConnections } from "../src/views/connections.js";
import { GOOGLE_SCOPES, GOOGLE_SCOPE_STRING } from "../src/google_config.js";
import dashboardWorker from "../src/index.js";

const CURRENT_KEY = "current-cloudflare-secret-key";
const OLD_KEY = "previous-lost-secret-key";
const BASE_URL = "https://agentmesh-aoq.pages.dev";
const SUPABASE_URL = "https://supabase.test";
const SHARED_CLIENT_ID = "shared-google-client-id";
const SHARED_CLIENT_SECRET = "shared-google-client-secret";
const FULL_DRIVE_SCOPE = "https://www.googleapis.com/auth/drive";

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
    GOOGLE_CLIENT_ID: SHARED_CLIENT_ID,
    GOOGLE_CLIENT_SECRET: SHARED_CLIENT_SECRET,
  };
}

function envWithoutGoogle() {
  const env = baseEnv();
  delete env.GOOGLE_CLIENT_ID;
  delete env.GOOGLE_CLIENT_SECRET;
  return env;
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

test("Google OAuth scopes are fixed and never request full Drive access", () => {
  assert.ok(GOOGLE_SCOPES.includes("https://www.googleapis.com/auth/colaboratory"));
  assert.ok(GOOGLE_SCOPES.includes("https://www.googleapis.com/auth/drive.readonly"));
  assert.ok(GOOGLE_SCOPES.includes("https://www.googleapis.com/auth/drive.file"));
  assert.ok(!GOOGLE_SCOPES.includes(FULL_DRIVE_SCOPE));
  assert.equal(GOOGLE_SCOPE_STRING, GOOGLE_SCOPES.join(" "));
});

test("Google OAuth start uses shared Worker secrets and ignores project-level config", async () => {
  const restore = withMockFetch(async (url) => {
    throw new Error(`Unexpected fetch: ${url}`);
  });
  try {
    const session = baseSession();
    const request = new Request(`${BASE_URL}/auth/google/start`);
    const response = await handleGoogleOAuthStart(request, baseEnv(), session, "default", {
      projectPrefix: "",
      baseUrl: BASE_URL,
    });
    assert.equal(response.status, 302);
    const location = new URL(response.headers.get("location"));
    assert.equal(location.origin, "https://accounts.google.com");
    assert.equal(location.searchParams.get("client_id"), SHARED_CLIENT_ID);
    assert.equal(location.searchParams.get("redirect_uri"), `${BASE_URL}/auth/google/callback`);
    assert.equal(location.searchParams.get("response_type"), "code");
    assert.equal(location.searchParams.get("access_type"), "offline");
    assert.equal(location.searchParams.get("prompt"), "consent");
    assert.equal(location.searchParams.get("state"), session.oauth_state);
    const scopes = location.searchParams.get("scope").split(" ");
    assert.ok(scopes.includes("https://www.googleapis.com/auth/colaboratory"));
    assert.ok(scopes.includes("https://www.googleapis.com/auth/drive.readonly"));
    assert.ok(scopes.includes("https://www.googleapis.com/auth/drive.file"));
    assert.ok(!scopes.includes(FULL_DRIVE_SCOPE));
  } finally {
    restore();
  }
});

test("Google OAuth start is project scoped but shares the deployment client and callback", async () => {
  const restore = withMockFetch(async (url) => {
    throw new Error(`Unexpected fetch: ${url}`);
  });
  try {
    const session = baseSession();
    const request = new Request(`${BASE_URL}/ritam-gaming/auth/google/start`);
    const response = await handleGoogleOAuthStart(request, baseEnv(), session, "ritam-gaming", {
      projectPrefix: "/ritam-gaming",
      baseUrl: BASE_URL,
    });
    assert.equal(response.status, 302);
    const location = new URL(response.headers.get("location"));
    assert.equal(location.searchParams.get("client_id"), SHARED_CLIENT_ID);
    assert.equal(location.searchParams.get("redirect_uri"), `${BASE_URL}/auth/google/callback`);
    assert.equal(session.oauth_project_id, "ritam-gaming");
    assert.equal(session.oauth_return_path, "/ritam-gaming/connections");
    assert.equal(session.oauth_redirect_uri, `${BASE_URL}/auth/google/callback`);
  } finally {
    restore();
  }
});

test("shared Google callback finishes the flow for the originating project", async () => {
  let inserted = null;
  let tokenBody = null;
  let connQuery = "";
  const restore = withMockFetch(async (url, method, init) => {
    if (url.startsWith("https://oauth2.googleapis.com/token")) {
      tokenBody = new URLSearchParams(String(init.body));
      return jsonResponse({ access_token: "a", refresh_token: "r", expires_in: 3600, scope: "" });
    }
    if (url.startsWith("https://openidconnect.googleapis.com/")) {
      return jsonResponse({ email: "project@example.com", sub: "sub-project" });
    }
    if (url.includes("/rest/v1/provider_connections?")) {
      connQuery = url;
      return jsonResponse([]);
    }
    if (url.endsWith("/rest/v1/provider_connections") && method === "POST") {
      inserted = JSON.parse(init.body);
      return jsonResponse([{}], 201);
    }
    throw new Error(`Unexpected fetch: ${method} ${url}`);
  });
  try {
    const session = baseSession({
      oauth_state: "state-project",
      oauth_project_id: "ritam-gaming",
      oauth_return_path: "/ritam-gaming/connections",
      oauth_redirect_uri: `${BASE_URL}/auth/google/callback`,
      oauth_created_at: Date.now(),
    });
    const request = new Request(`${BASE_URL}/auth/google/callback?code=code-project&state=state-project`);
    const response = await handleGoogleOAuthCallback(request, baseEnv(), session, "default", {
      projectPrefix: "",
      baseUrl: BASE_URL,
    });
    assert.equal(response.status, 303);
    assert.equal(response.headers.get("location"), "/ritam-gaming/connections");
    assert.match(connQuery, /project_id=eq\.ritam-gaming/);
    assert.ok(inserted);
    assert.equal(inserted.project_id, "ritam-gaming");
    assert.equal(inserted.account, "project@example.com");
    assert.equal(tokenBody.get("redirect_uri"), `${BASE_URL}/auth/google/callback`);
  } finally {
    restore();
  }
});

test("Google OAuth start explains when shared Worker secrets are missing", async () => {
  const restore = withMockFetch(async (url) => {
    throw new Error(`Unexpected fetch: ${url}`);
  });
  try {
    const session = baseSession();
    const request = new Request(`${BASE_URL}/auth/google/start`);
    const response = await handleGoogleOAuthStart(request, envWithoutGoogle(), session, "default", {
      projectPrefix: "",
      baseUrl: BASE_URL,
    });
    assert.equal(response.status, 303);
    assert.equal(response.headers.get("location"), "/connections#google-config");
    const fl = lastFlash(session);
    assert.equal(fl.category, "error");
    assert.match(fl.message, /GOOGLE_CLIENT_ID/);
    assert.match(fl.message, /GOOGLE_CLIENT_SECRET/);
  } finally {
    restore();
  }
});

test("Google OAuth callback reconnects in place using shared Worker secrets", async () => {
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
  let tokenBody = null;
  const restore = withMockFetch(async (url, method, init) => {
    if (url.startsWith("https://oauth2.googleapis.com/token")) {
      tokenBody = new URLSearchParams(String(init.body));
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
    assert.equal(tokenBody.get("client_id"), SHARED_CLIENT_ID);
    assert.equal(tokenBody.get("client_secret"), SHARED_CLIENT_SECRET);
    assert.equal(tokenBody.get("code"), "code-ok");
    assert.equal(tokenBody.get("redirect_uri"), `${BASE_URL}/auth/google/callback`);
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
  let inserted = null;
  const restore = withMockFetch(async (url, method, init) => {
    if (url.startsWith("https://oauth2.googleapis.com/token")) {
      return jsonResponse({ access_token: "a", refresh_token: "r", expires_in: 3600, scope: "" });
    }
    if (url.startsWith("https://openidconnect.googleapis.com/")) {
      return jsonResponse({ email: "new@example.com", sub: "sub-new" });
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

test("Google OAuth callback blocks exchange when shared Worker secrets are missing", async () => {
  let calls = 0;
  const restore = withMockFetch(async (url) => {
    calls += 1;
    throw new Error(`Unexpected fetch: ${url}`);
  });
  try {
    const session = baseSession({
      oauth_state: "state-missing",
      oauth_project_id: "default",
      oauth_redirect_uri: `${BASE_URL}/auth/google/callback`,
      oauth_created_at: Date.now(),
    });
    const request = new Request(`${BASE_URL}/auth/google/callback?code=c&state=state-missing`);
    const response = await handleGoogleOAuthCallback(request, envWithoutGoogle(), session, "default", {
      projectPrefix: "",
      baseUrl: BASE_URL,
    });
    assert.equal(response.status, 303);
    assert.equal(response.headers.get("location"), "/connections#google-config");
    assert.equal(calls, 0);
    const fl = lastFlash(session);
    assert.equal(fl.category, "error");
    assert.match(fl.message, /GOOGLE_CLIENT_ID/);
    assert.match(fl.message, /GOOGLE_CLIENT_SECRET/);
  } finally {
    restore();
  }
});

test("token manager refresh start uses shared Worker secrets", async () => {
  const restore = withMockFetch(async (url) => {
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
    assert.equal(response.status, 302);
    const location = new URL(response.headers.get("location"));
    assert.equal(location.searchParams.get("client_id"), SHARED_CLIENT_ID);
    assert.equal(location.searchParams.get("redirect_uri"), `${BASE_URL}/auth/google/callback`);
    const scopes = location.searchParams.get("scope").split(" ");
    assert.ok(scopes.includes("https://www.googleapis.com/auth/colaboratory"));
    assert.ok(scopes.includes("https://www.googleapis.com/auth/drive.readonly"));
    assert.ok(!scopes.includes(FULL_DRIVE_SCOPE));
  } finally {
    restore();
  }
});

test("token manager refresh start explains when shared Worker secrets are missing", async () => {
  const restore = withMockFetch(async (url) => {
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
    const response = await handleTokenManagerAction(request, envWithoutGoogle(), session, "default", {
      projectPrefix: "",
      baseUrl: BASE_URL,
    }, "refresh-token");
    assert.equal(response.status, 303);
    assert.equal(response.headers.get("location"), "/connections#google-config");
    const fl = lastFlash(session);
    assert.match(fl.message, /GOOGLE_CLIENT_ID/);
    assert.match(fl.message, /GOOGLE_CLIENT_SECRET/);
  } finally {
    restore();
  }
});

test("connections page uses shared OAuth config and flags unreadable provider credentials", async () => {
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
      sharedOAuthConfigured: true,
      sharedOAuthClientId: SHARED_CLIENT_ID,
    });
    assert.match(html, /Needs reconnect/);
    assert.match(html, /Reconnect required/);
    assert.match(html, /Stored credential can't be decrypted/);
    assert.match(html, /Stored token can't be decrypted/);
    assert.match(html, /One Google OAuth client is configured for the whole deployment in Cloudflare Worker secrets/);
    assert.match(html, /GOOGLE_CLIENT_ID/);
    assert.match(html, /GOOGLE_CLIENT_SECRET/);
    assert.match(html, /https:\/\/agentmesh-aoq\.pages\.dev\/auth\/google\/callback/);
    assert.match(html, /drive\.readonly/);
    assert.doesNotMatch(html, /<input id="client_secret"/);
    assert.doesNotMatch(html, /name="client_id"/);
    assert.doesNotMatch(html, /Needs secret re-entry/);
    assert.doesNotMatch(html, /Paste client secret again/);
    assert.ok(html.includes("/auth/google/start"));
  } finally {
    restore();
  }
});

test("connections page shows shared client configured when Google connection is healthy", async () => {
  const healthyGoogle = await fernetEncrypt(JSON.stringify({ access_token: "ok", refresh_token: "r" }), CURRENT_KEY);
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
          credential_encrypted: healthyGoogle,
          expires_at: null,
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
      sharedOAuthConfigured: true,
      sharedOAuthClientId: SHARED_CLIENT_ID,
    });
    assert.match(html, /status-label status-ok">Configured/);
    assert.match(html, /Using the shared Google OAuth client configured in Cloudflare Worker secrets/);
    assert.doesNotMatch(html, /Not configured/);
  } finally {
    restore();
  }
});

test("connections page shows the same shared redirect URI for every project", async () => {
  const restore = withMockFetch(async (url) => {
    if (url.includes("/rest/v1/provider_connections")) return jsonResponse([]);
    throw new Error(`Unexpected fetch: ${url}`);
  });
  try {
    const html = await renderConnections({
      supabaseUrl: SUPABASE_URL,
      serviceRoleKey: "service-role-test",
      projectId: "ritam-gaming",
      csrfToken: "csrf",
      baseUrl: BASE_URL,
      projectPrefix: "/ritam-gaming",
      secretKey: CURRENT_KEY,
      sharedOAuthConfigured: true,
      sharedOAuthClientId: SHARED_CLIENT_ID,
    });
    assert.match(html, /Authorized redirect URI \(all projects\)/);
    assert.match(html, /https:\/\/agentmesh-aoq\.pages\.dev\/auth\/google\/callback/);
    assert.doesNotMatch(html, /\/ritam-gaming\/auth\/google\/callback/);
    assert.match(html, /creating a new project does not require changing Google Cloud/);
  } finally {
    restore();
  }
});

test("connections page prompts for Worker secrets when shared OAuth is not configured", async () => {
  const restore = withMockFetch(async (url) => {
    if (url.includes("/rest/v1/provider_connections")) return jsonResponse([]);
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
      sharedOAuthConfigured: false,
      sharedOAuthClientId: "",
    });
    assert.match(html, /Not configured/);
    assert.match(html, /GOOGLE_CLIENT_ID/);
    assert.match(html, /GOOGLE_CLIENT_SECRET/);
    assert.match(html, /Connect Google account<\/button>/);
    assert.match(html, /disabled>Connect Google account/);
    assert.doesNotMatch(html, /<input id="client_secret"/);
    assert.doesNotMatch(html, /name="client_id"/);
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

test("deprecated project OAuth config route does not store client credentials", async () => {
  const restore = withMockFetch(async (url) => {
    if (url.includes("/rest/v1/agentmesh_projects")) return jsonResponse([]);
    throw new Error(`Unexpected fetch: ${url}`);
  });
  try {
    const cookie = await sessionCookieFor(CURRENT_KEY, {
      user_id: "user-1",
      csrf: "csrf-save",
      project_id: "default",
      flashes: [],
    });
    const request = oauthSaveForm({
      client_id: "should-not-be-saved",
      client_secret: "should-not-be-saved",
      redirect_uri: `${BASE_URL}/auth/google/callback`,
      scopes: "openid",
    });
    request.headers.set("cookie", cookie);
    const response = await dashboardWorker.fetch(request, baseEnv(), {});
    assert.equal(response.status, 303);
    assert.equal(response.headers.get("location"), "/connections#google-config");
    const savedSession = await flashedFromResponse(response, CURRENT_KEY);
    const fl = savedSession?.flashes?.at(-1) || {};
    assert.equal(fl.category, "info");
    assert.match(fl.message, /Cloudflare Worker secrets/);
    assert.match(fl.message, /GOOGLE_CLIENT_ID/);
  } finally {
    restore();
  }
});

test("public privacy and terms pages are available without a session", async () => {
  const restore = withMockFetch(async (url) => {
    throw new Error(`Unexpected fetch: ${url}`);
  });
  try {
    const privacy = await dashboardWorker.fetch(new Request(`${BASE_URL}/privacy`), baseEnv(), {});
    assert.equal(privacy.status, 200);
    assert.match(privacy.headers.get("content-type"), /text\/html/);
    const privacyHtml = await privacy.text();
    assert.match(privacyHtml, /Privacy Policy/);
    assert.match(privacyHtml, /href="\/terms"/);
    assert.match(privacyHtml, /Limited Use/);

    const terms = await dashboardWorker.fetch(new Request(`${BASE_URL}/terms`), baseEnv(), {});
    assert.equal(terms.status, 200);
    const termsHtml = await terms.text();
    assert.match(termsHtml, /Terms of Service/);
    assert.match(termsHtml, /href="\/privacy"/);
  } finally {
    restore();
  }
});

test("public homepage is shown to visitors and signed-in owners go to dashboard", async () => {
  const restore = withMockFetch(async (url) => {
    throw new Error(`Unexpected fetch: ${url}`);
  });
  try {
    const home = await dashboardWorker.fetch(new Request(`${BASE_URL}/`), baseEnv(), {});
    assert.equal(home.status, 200);
    const html = await home.text();
    assert.match(html, /AgentMesh/);
    assert.match(html, /href="\/privacy"/);
    assert.match(html, /href="\/terms"/);
    assert.match(html, /href="\/login"/);

    const cookie = await sessionCookieFor(CURRENT_KEY, {
      user_id: "user-1",
      csrf: "csrf",
      project_id: "default",
      flashes: [],
    });
    const request = new Request(`${BASE_URL}/`, { headers: { cookie } });
    const signedIn = await dashboardWorker.fetch(request, baseEnv(), {});
    assert.equal(signedIn.status, 303);
    assert.equal(signedIn.headers.get("location"), `${BASE_URL}/dashboard`);
  } finally {
    restore();
  }
});
