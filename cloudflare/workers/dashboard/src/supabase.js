/**
 * Supabase REST client for the dashboard Worker.
 *
 * Mirrors the SQLAlchemy queries the Python backend used, but calls the
 * Supabase REST API directly. All table/column names match the existing
 * schema so data shapes are identical.
 */

const SUPABASE_HEADERS = (serviceRoleKey) => ({
  apikey: serviceRoleKey,
  Authorization: `Bearer ${serviceRoleKey}`,
  "Content-Type": "application/json",
  Accept: "application/json",
  Prefer: "return=representation",
});

/** Build a Supabase REST URL with query params. */
export function sbUrl(supabaseUrl, table, params = {}) {
  const base = supabaseUrl.replace(/\/+$/, "") + "/rest/v1/" + table;
  const url = new URL(base);
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== null && v !== "") url.searchParams.set(k, String(v));
  }
  return url.toString();
}

/** Fetch a single row by id. */
export async function sbGetById(supabaseUrl, serviceRoleKey, table, id) {
  const resp = await fetch(sbUrl(supabaseUrl, table, { id: `eq.${id}` }), {
    headers: SUPABASE_HEADERS(serviceRoleKey),
  });
  if (!resp.ok) throw new Error(`Supabase GET ${table} ${id}: ${resp.status}`);
  const rows = await resp.json();
  return rows[0] || null;
}

/** Fetch multiple rows with optional filters, order, limit. */
export async function sbSelect(supabaseUrl, serviceRoleKey, table, {
  select = "*",
  filters = {},
  order = null,
  limit = null,
} = {}) {
  const params = { select };
  for (const [k, v] of Object.entries(filters)) params[k] = v;
  if (order) params.order = order;
  if (limit) params.limit = String(limit);
  const resp = await fetch(sbUrl(supabaseUrl, table, params), {
    headers: SUPABASE_HEADERS(serviceRoleKey),
  });
  if (!resp.ok) throw new Error(`Supabase SELECT ${table}: ${resp.status}`);
  return resp.json();
}

/** Insert a row and return it. */
export async function sbInsert(supabaseUrl, serviceRoleKey, table, record) {
  const resp = await fetch(sbUrl(supabaseUrl, table), {
    method: "POST",
    headers: SUPABASE_HEADERS(serviceRoleKey),
    body: JSON.stringify(record),
  });
  if (!resp.ok) throw new Error(`Supabase INSERT ${table}: ${resp.status} ${await resp.text()}`);
  const rows = await resp.json();
  return rows[0];
}

/** Update a row by id. */
export async function sbUpdate(supabaseUrl, serviceRoleKey, table, id, record) {
  const resp = await fetch(sbUrl(supabaseUrl, table, { id: `eq.${id}` }), {
    method: "PATCH",
    headers: SUPABASE_HEADERS(serviceRoleKey),
    body: JSON.stringify(record),
  });
  if (!resp.ok) throw new Error(`Supabase UPDATE ${table} ${id}: ${resp.status}`);
  const rows = await resp.json();
  return rows[0] || null;
}

/** Delete a row by id. */
export async function sbDelete(supabaseUrl, serviceRoleKey, table, id) {
  const resp = await fetch(sbUrl(supabaseUrl, table, { id: `eq.${id}` }), {
    method: "DELETE",
    headers: SUPABASE_HEADERS(serviceRoleKey),
  });
  if (!resp.ok) throw new Error(`Supabase DELETE ${table} ${id}: ${resp.status}`);
  return resp.ok;
}

/** Delete rows matching arbitrary PostgREST filters. */
export async function sbDeleteWhere(supabaseUrl, serviceRoleKey, table, filters = {}) {
  const resp = await fetch(sbUrl(supabaseUrl, table, filters), {
    method: "DELETE",
    headers: SUPABASE_HEADERS(serviceRoleKey),
  });
  if (!resp.ok) throw new Error(`Supabase DELETE ${table}: ${resp.status}`);
  return resp.ok;
}

/** Update rows matching arbitrary PostgREST filters. */
export async function sbUpdateWhere(supabaseUrl, serviceRoleKey, table, filters = {}, record = {}) {
  const resp = await fetch(sbUrl(supabaseUrl, table, filters), {
    method: "PATCH",
    headers: SUPABASE_HEADERS(serviceRoleKey),
    body: JSON.stringify(record),
  });
  if (!resp.ok) throw new Error(`Supabase UPDATE ${table}: ${resp.status}`);
  return resp.json();
}

/** Count rows matching filters. */
export async function sbCount(supabaseUrl, serviceRoleKey, table, filters = {}) {
  const params = { select: "*" };
  for (const [k, v] of Object.entries(filters)) params[k] = v;
  params.head = "true"; // we only need the count header
  const resp = await fetch(sbUrl(supabaseUrl, table, params), {
    headers: { ...SUPABASE_HEADERS(serviceRoleKey), Prefer: "count=exact" },
  });
  if (!resp.ok) throw new Error(`Supabase COUNT ${table}: ${resp.status}`);
  const contentRange = resp.headers.get("Content-Range");
  if (contentRange) {
    const match = contentRange.match(/\/(\d+)$/);
    if (match) return parseInt(match[1], 10);
  }
  const rows = await resp.json();
  return rows.length;
}
