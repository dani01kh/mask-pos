import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import worker, { atomicWrite } from '../cloudflare-pos-api/src/index.js';

class D1 {
  constructor() {
    this.sqlite = new DatabaseSync(':memory:');
    this.sqlite.exec(readFileSync(new URL('../cloudflare-pos-api/schema.sql', import.meta.url), 'utf8'));
    for (const file of ['schema_upgrade_brand_location.sql', 'schema_upgrade_discount_history.sql', 'schema_upgrade_2026_07_11.sql', 'schema_upgrade_2026_11_20.sql']) {
      for (const sql of readFileSync(new URL('../cloudflare-pos-api/' + file, import.meta.url), 'utf8').split(';')) {
        if (!sql.trim()) continue;
        try { this.sqlite.exec(sql); } catch (error) {
          if (!error.message.includes('duplicate column name')) throw error;
        }
      }
    }
    this.failOn = '';
  }
  prepare(sql) {
    const db = this;
    return {
      sql, values: [],
      bind(...values) { this.values = values; return this; },
      async first() { return db.sqlite.prepare(sql).get(...this.values) || null; },
      async all() { return { results: db.sqlite.prepare(sql).all(...this.values) }; },
      async run() {
        if (db.failOn && sql.includes(db.failOn)) throw new Error('Injected write failure');
        const result = db.sqlite.prepare(sql).run(...this.values);
        return { meta: { changes: Number(result.changes), last_row_id: Number(result.lastInsertRowid) } };
      },
    };
  }
  async batch(statements) {
    this.sqlite.exec('BEGIN IMMEDIATE');
    try {
      const results = [];
      for (const statement of statements) results.push(await statement.run());
      this.sqlite.exec('COMMIT');
      return results;
    } catch (error) {
      this.sqlite.exec('ROLLBACK');
      throw error;
    }
  }
  count(table) { return this.sqlite.prepare(`SELECT count(*) AS n FROM ${table}`).get().n; }
}

const event = () => ({
  event_id: 'sale-event-1', device_id: 'register-1', event_type: 'create', entity_type: 'sale', entity_id: '1',
  payload: {
    sale: { total_amount: 5, total_sales: 5, receipt_date: '2026-11-11', receipt_code: '0001' },
    items: [{ id: 1, name: 'Test', price: 2.5, qty: 2, line_total: 5 }],
  },
});
const post = (db, body) => worker.fetch(new Request('https://test.invalid/rest/v1/pos_sync_events', {
  method: 'POST', headers: { authorization: 'Bearer test-token', 'content-type': 'application/json' }, body: JSON.stringify(body),
}), { DB: db, POS_API_TOKEN: 'test-token' });

test('product synchronization preserves negative stock', async () => {
  const db = new D1();
  try {
    const health = await worker.fetch(new Request('https://test.invalid/health'), { DB: db, POS_API_TOKEN: 'test-token' });
    assert.equal((await health.json()).negative_stock, true);
    const barcode = '1234567890128';
    for (const [id, stock] of [['create', 0], ['sale', -2], ['restock', -1]]) {
      const response = await post(db, {
        event_id: id, device_id: 'register-1', event_type: 'update', entity_type: 'product', entity_id: barcode,
        payload: { barcode, name: 'Item', sell_price: 5, stock_qty: stock },
      });
      assert.equal(response.status, 201, await response.text());
      assert.equal(db.sqlite.prepare('SELECT stock_qty FROM products WHERE barcode=?').get(barcode).stock_qty, stock);
    }
  } finally { db.sqlite.close(); }
});

test('bounded event cursor uses index and preserves timestamp ties', async () => {
  const db = new D1();
  try {
    const insert = db.sqlite.prepare("INSERT INTO pos_sync_events (event_id,device_id,event_type,entity_type,created_at,inserted_at) VALUES (?, 'device', 'update', 'product', '2026', ?)");
    for (const [id, stamp] of [['a', '2026-01'], ['b', '2026-02'], ['c', '2026-02'], ['d', '2026-03']]) insert.run(id, stamp);
    const url = new URL('https://test.invalid/rest/v1/pos_sync_events');
    url.searchParams.set('inserted_at', 'gte.2026-02');
    url.searchParams.set('or', '(inserted_at.gt.2026-02,and(inserted_at.eq.2026-02,event_id.gt.b))');
    url.searchParams.set('order', 'inserted_at.asc,event_id.asc');
    const result = await worker.fetch(new Request(url, {headers: {authorization: 'Bearer test-token'}}), {DB: db, POS_API_TOKEN: 'test-token'});
    assert.equal(result.status, 200);
    assert.deepEqual((await result.json()).map(row => row.event_id), ['c', 'd']);
    const plan = db.sqlite.prepare('EXPLAIN QUERY PLAN SELECT event_id FROM pos_sync_events WHERE inserted_at >= ? AND (inserted_at > ? OR (inserted_at = ? AND event_id > ?)) ORDER BY inserted_at,event_id LIMIT 250').all('2026-02', '2026-02', '2026-02', 'b');
    assert.match(plan.map(row => row.detail).join(' '), /SEARCH.*idx_pos_sync_events_cursor/);
  } finally { db.sqlite.close(); }
});

test('event application and marker roll back together; retry creates one complete sale', async () => {
  const db = new D1();
  try {
    db.failOn = 'INSERT INTO sale_items';
    assert.equal((await post(db, event())).status, 400);
    assert.equal(db.count('sales'), 0);
    assert.equal(db.count('sale_items'), 0);
    assert.equal(db.count('pos_sync_events'), 0);
    db.failOn = '';
    const retry = await post(db, event());
    assert.equal(retry.status, 201, await retry.text());
    assert.equal((await post(db, event())).status, 201);
    assert.equal(db.count('sales'), 1);
    assert.equal(db.count('sale_items'), 1);
    assert.equal(db.count('pos_sync_events'), 1);
    const item = db.sqlite.prepare('SELECT sale_id FROM sale_items').get();
    assert.ok(db.sqlite.prepare('SELECT id FROM sales WHERE id=?').get(item.sale_id));
  } finally { db.sqlite.close(); }
});

test('stale concurrent plans fail the revision fence without applying writes', async () => {
  const db = new D1();
  try {
    let release;
    let ready;
    const waiting = new Promise(resolve => { ready = resolve; });
    const stale = atomicWrite(db, async tx => {
      ready();
      await new Promise(resolve => { release = resolve; });
      await tx.prepare("INSERT INTO products (barcode,name,created_at) VALUES (?,?,'2026-11-11')").bind('stale', 'Stale').run();
    });
    await waiting;
    await atomicWrite(db, tx => tx.prepare("INSERT INTO products (barcode,name,created_at) VALUES (?,?,'2026-11-11')").bind('fresh', 'Fresh').run());
    release();
    await assert.rejects(stale, /NOT NULL/);
    assert.equal(db.count('products'), 1);
    assert.equal(db.sqlite.prepare('SELECT barcode FROM products').get().barcode, 'fresh');
  } finally { db.sqlite.close(); }
});

test('malformed event is rejected instead of acknowledged and dropped', async () => {
  const db = new D1();
  try {
    assert.equal((await post(db, { ...event(), event_id: '' })).status, 400);
    assert.equal(db.count('sales'), 0);
    assert.equal(db.count('pos_sync_events'), 0);
  } finally { db.sqlite.close(); }
});

test('different registers keep both sales when receipt numbers collide', async () => {
  const db = new D1();
  try {
    const first = event();
    first.payload.sale.sale_uid = 'sale-uid-A';
    const second = structuredClone(first);
    second.event_id = 'sale-event-2'; second.device_id = 'register-2';
    second.payload.sale.sale_uid = 'sale-uid-B';
    second.payload.sale.total_amount = second.payload.sale.total_sales = 9;
    assert.equal((await post(db, first)).status, 201);
    assert.equal((await post(db, second)).status, 201);
    assert.equal(db.count('sales'), 2);
    assert.equal(db.count('sale_items'), 2);
    assert.equal(db.count('pos_sync_events'), 2);
  } finally { db.sqlite.close(); }
});

test('persisted sale identity prevents duplicates after device recovery', async () => {
  const db = new D1();
  try {
    const original = event(); original.payload.sale.sale_uid = 'persisted-sale';
    assert.equal((await post(db, original)).status, 201);
    const recovered = structuredClone(original);
    recovered.event_id = 'recovered-event'; recovered.device_id = 'recovered-register';
    assert.equal((await post(db, recovered)).status, 201);
    assert.equal(db.count('sales'), 1);
    assert.equal(db.count('sale_items'), 1);
  } finally { db.sqlite.close(); }
});

test('cloned device configuration cannot collapse distinct persisted sale identities', async () => {
  const db = new D1();
  try {
    const first = event(); first.payload.sale.sale_uid = 'first-sale';
    const second = structuredClone(first);
    second.event_id = 'second-event'; second.payload.sale.sale_uid = 'second-sale';
    assert.equal((await post(db, first)).status, 201);
    assert.equal((await post(db, second)).status, 201);
    assert.equal(db.count('sales'), 2);
    assert.equal(db.count('sale_items'), 2);
  } finally { db.sqlite.close(); }
});

const customerEvent = () => ({event_id: 'customer-1', device_id: 'register-1', event_type: 'update', entity_type: 'customer', entity_id: '+15555550123', payload: {
  expected_revision: 0,
  customer: {name: 'Test customer', phone_e164: '+15555550123', phone_display: '+15555550123', country_code: '+1', created_at: '2026-11-20', updated_at: '2026-11-20', points_balance: 10, sync_revision: 1},
  benefits: [], ledger: [{ledger_uid: 'points-entry-1', created_at: '2026-11-20', points_delta: 10, reason: 'Earned', sale_id: null, return_id: null}],
}});

test('customer snapshots synchronize points idempotently and reject stale overwrites', async () => {
  const db = new D1();
  try {
    const customer = customerEvent();
    let result = await post(db, customer);
    assert.equal(result.status, 201, await result.text());
    assert.equal((await post(db, customer)).status, 201);
    assert.equal(db.count('customers'), 1);
    assert.equal(db.count('customer_points_ledger'), 1);
    const conflicting = structuredClone(customer);
    conflicting.event_id = 'customer-stale'; conflicting.device_id = 'register-2';
    conflicting.payload.customer.points_balance = 999;
    result = await post(db, conflicting);
    assert.equal(result.status, 400);
    assert.match(await result.text(), /loyalty conflict/);
    assert.equal(db.sqlite.prepare('SELECT points_balance FROM customers').get().points_balance, 10);
    assert.equal(db.count('pos_sync_events'), 1);
  } finally { db.sqlite.close(); }
});

test('customer links and rewards use cloud IDs rather than terminal IDs', async () => {
  const db = new D1();
  try {
    assert.equal((await post(db, customerEvent())).status, 201);
    const sale = event();
    Object.assign(sale.payload.sale, {sale_uid: 'customer-sale', customer_id: 1, customer_phone: '+15555550123', created_at: '2026-11-20'});
    assert.equal((await post(db, sale)).status, 201);
    const customerId = db.sqlite.prepare('SELECT id FROM customers').get().id;
    const saved = db.sqlite.prepare('SELECT id,customer_id FROM sales').get();
    assert.equal(saved.customer_id, customerId);
    const update = customerEvent(); update.event_id = 'customer-2';
    update.payload.expected_revision = 1;
    update.payload.benefits = [{benefit_uid: 'reward-1', activated_at: '2026-11-20', uses_used: 0, discount_pct: 10, spend_threshold: 5, source_sale_id: 1, source_sale_uid: 'customer-sale', status: 'ACTIVE', reward_source: 'PURCHASE_THRESHOLD', points_cost: 0}];
    const result = await post(db, update);
    assert.equal(result.status, 201, await result.text());
    const benefit = db.sqlite.prepare('SELECT * FROM customer_loyalty_benefits').get();
    assert.equal(benefit.customer_id, customerId);
    assert.equal(benefit.source_sale_id, saved.id);
    assert.equal(db.sqlite.prepare('SELECT loyalty_earned_benefit_id FROM sales').get().loyalty_earned_benefit_id, benefit.id);
  } finally { db.sqlite.close(); }
});

test('returns with a missing source sale remain retryable instead of creating orphan records', async () => {
  const db = new D1();
  try {
    const result = await post(db, {event_id: 'orphan-return', device_id: 'register-1', entity_type: 'return', event_type: 'create', entity_id: '1', payload: {original_sale_id: 123, returned_lines: [], expected_total: 5}});
    assert.equal(result.status, 400);
    assert.equal(db.count('returns'), 0);
    assert.equal(db.count('pos_sync_events'), 0);
  } finally { db.sqlite.close(); }
});
