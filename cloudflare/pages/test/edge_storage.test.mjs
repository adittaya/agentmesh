import assert from 'node:assert/strict';
import test from 'node:test';

import {
  applyStorageQuery,
  isExpiredRow,
  isExpiringSoonRow,
  parseStorageExpiry,
  storageSortClause,
} from '../lib/edge_storage.js';

const NOW = Date.parse('2026-12-11T12:00:00.000Z');
const DAY = 86400000;

function row(overrides = {}) {
  return {
    token: 'tok1',
    original_name: 'report.pdf',
    content_type: 'application/pdf',
    size_bytes: 1000,
    sha256: 'abc',
    expires_at: new Date(NOW + 7 * DAY).toISOString(),
    created_at: '2026-12-10T00:00:00.000Z',
    download_count: 2,
    last_downloaded_at: null,
    project_id: 'default',
    ...overrides,
  };
}

test('parseStorageExpiry handles durations and never', () => {
  assert.equal(parseStorageExpiry('7d', NOW), new Date(NOW + 7 * DAY).toISOString());
  assert.equal(parseStorageExpiry('24h', NOW), new Date(NOW + 3600000 * 24).toISOString());
  assert.equal(parseStorageExpiry('never', NOW), null);
  assert.equal(parseStorageExpiry('', NOW), null);
  assert.throws(() => parseStorageExpiry('soon', NOW));
});

test('expiry predicates', () => {
  assert.equal(isExpiredRow(row({ expires_at: new Date(NOW - 1000).toISOString() }), NOW), true);
  assert.equal(isExpiredRow(row({ expires_at: null }), NOW), false);
  assert.equal(isExpiringSoonRow(row({ expires_at: new Date(NOW + 3600000).toISOString() }), NOW), true);
  assert.equal(isExpiringSoonRow(row({ expires_at: new Date(NOW + 9 * DAY).toISOString() }), NOW), false);
  assert.equal(isExpiringSoonRow(row({ expires_at: new Date(NOW - 1000).toISOString() }), NOW), false);
});

test('storageSortClause whitelists sorts', () => {
  assert.equal(storageSortClause('size_desc'), 'size_desc');
  assert.equal(storageSortClause('downloads_desc'), 'downloads_desc');
  assert.equal(storageSortClause('bogus; DROP TABLE'), 'date_desc');
  assert.equal(storageSortClause(undefined), 'date_desc');
});

test('applyStorageQuery filters, sorts, paginates and computes stats', () => {
  const rows = [
    row({ token: 'a', original_name: 'alpha.txt', size_bytes: 10, download_count: 1 }),
    row({ token: 'b', original_name: 'beta.txt', size_bytes: 9999, download_count: 9, expires_at: new Date(NOW - 1000).toISOString() }),
    row({ token: 'c', original_name: 'gamma.log', size_bytes: 500, download_count: 3, expires_at: new Date(NOW + 3600000).toISOString() }),
    row({ token: 'd', original_name: 'delta.txt', size_bytes: 50, expires_at: null }),
  ];

  const all = applyStorageQuery(rows, { nowMs: NOW, sort: 'size_desc', limit: 2, offset: 0 });
  assert.equal(all.total, 4);
  assert.deepEqual(all.items.map((i) => i.token), ['b', 'c']);
  assert.equal(all.stats.count, 4);
  assert.equal(all.stats.total_bytes, 10 + 9999 + 500 + 50);
  assert.equal(all.stats.expired_count, 1);
  assert.equal(all.stats.expiring_count, 1);
  assert.equal(all.stats.total_downloads, 15);

  const search = applyStorageQuery(rows, { nowMs: NOW, q: 'TXT' });
  assert.deepEqual(search.items.map((i) => i.token).sort(), ['a', 'b', 'd']);

  const expired = applyStorageQuery(rows, { nowMs: NOW, status: 'expired' });
  assert.deepEqual(expired.items.map((i) => i.token), ['b']);
  assert.equal(expired.items[0].expired, true);

  const active = applyStorageQuery(rows, { nowMs: NOW, status: 'active' });
  assert.equal(active.total, 3);

  const page2 = applyStorageQuery(rows, { nowMs: NOW, sort: 'size_asc', limit: 2, offset: 2 });
  assert.deepEqual(page2.items.map((i) => i.token), ['c', 'b']);
  assert.equal(page2.items[0].filename, 'gamma.log');
});
