/** Shared Google OAuth scope and server-client helpers. */

/**
 * Exact scope set requested by the app. This matches the verified scope list
 * and must not be widened per project. Full `auth/drive` is intentionally
 * excluded; Drive access uses read-only and file-scoped permissions.
 */
export const GOOGLE_SCOPES = [
  "openid",
  "https://www.googleapis.com/auth/userinfo.email",
  "https://www.googleapis.com/auth/colaboratory",
  "https://www.googleapis.com/auth/drive.readonly",
  "https://www.googleapis.com/auth/drive.file",
];

export const GOOGLE_SCOPE_STRING = GOOGLE_SCOPES.join(" ");

export const GOOGLE_OAUTH_NOT_CONFIGURED_MESSAGE =
  "Google OAuth is not configured on the server. Add GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET as Cloudflare Worker secrets, then try again.";

/**
 * Deployment-wide OAuth client configured once in Cloudflare Worker secrets.
 * Every project uses this client; per-project client IDs and secrets are not
 * stored or required.
 */
export function getSharedGoogleClient(env) {
  const clientId = String(env?.GOOGLE_CLIENT_ID || "").trim();
  const clientSecret = String(env?.GOOGLE_CLIENT_SECRET || "").trim();
  if (!clientId || !clientSecret) return null;
  return { clientId, clientSecret };
}

export const GOOGLE_CALLBACK_PATH = "/auth/google/callback";

/**
 * One canonical callback URL shared by every project. Google OAuth requires
 * exact redirect URI matching and does not support wildcards, so per-project
 * callback paths would require editing Google Cloud for every new project.
 * The project is carried in the signed OAuth session/state instead.
 */
export function defaultGoogleRedirectUri(baseUrl) {
  return `${baseUrl}${GOOGLE_CALLBACK_PATH}`;
}
