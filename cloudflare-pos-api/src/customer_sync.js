const customerColumns = ['id', 'name', 'phone_e164', 'phone_display', 'country_code', 'created_at', 'updated_at', 'points_balance', 'points_expires_at', 'sync_revision'];
const benefitColumns = ['id', 'customer_id', 'activated_at', 'expires_at', 'uses_limit', 'uses_used', 'discount_pct', 'spend_threshold', 'source_sale_id', 'status', 'reward_source', 'points_cost', 'benefit_uid'];
const ledgerColumns = ['id', 'customer_id', 'sale_id', 'return_id', 'created_at', 'points_delta', 'reason', 'ledger_uid'];
const programColumns = ['id', 'enrollment_enabled', 'spend_threshold', 'discount_pct', 'benefit_uses', 'benefit_days', 'updated_at', 'program_type', 'points_per_dollar', 'points_spend_per_point', 'points_threshold', 'points_reward_value', 'points_min_purchase', 'points_max_redemption', 'points_expiry_days', 'points_reward_uses'];

export const CUSTOMER_TABLES = {
  customers: {columns: customerColumns},
  customer_loyalty_benefits: {columns: benefitColumns},
  customer_points_ledger: {columns: ledgerColumns},
  loyalty_program: {columns: programColumns},
};

export const SALE_CUSTOMER_COLUMNS = ['customer_id', 'customer_phone', 'loyalty_benefit_id', 'loyalty_benefit_uid', 'loyalty_discount_pct', 'loyalty_discount_amount', 'loyalty_points_earned', 'loyalty_points_redeemed', 'loyalty_points_discount_amount', 'loyalty_earned_benefit_id', 'loyalty_reward_message'];

async function save(db, table, columns, value, id) {
  const fields = columns.filter(key => key !== 'id' && Object.hasOwn(value, key));
  if (id !== null && id !== undefined) {
    await db.prepare(`UPDATE ${table} SET ${fields.map(key => `${key}=?`).join(',')} WHERE id=?`)
      .bind(...fields.map(key => value[key] ?? null), id).run();
    return id;
  }
  const result = await db.prepare(`INSERT INTO ${table} (${fields.join(',')}) VALUES (${fields.map(() => '?').join(',')})`)
    .bind(...fields.map(key => value[key] ?? null)).run();
  return result.meta.last_row_id;
}

async function related(db, table, event, localId, uid) {
  if (uid && table === 'sales') {
    const row = await db.prepare('SELECT id FROM sales WHERE sale_uid=?').bind(uid).first();
    if (row) return row.id;
  }
  if (localId === null || localId === undefined) return null;
  const row = await db.prepare(`SELECT id FROM ${table} WHERE cloud_device_id=? AND cloud_local_id=?`)
    .bind(event.device_id, String(localId)).first();
  return row?.id ?? null;
}

export async function applyCustomer(db, event, payload) {
  const customer = payload.customer;
  if (!customer || !/^\+\d{7,15}$/.test(String(customer.phone_e164 || ''))) throw new Error('Invalid customer snapshot');
  const existing = await db.prepare('SELECT id,sync_revision FROM customers WHERE phone_e164=?').bind(customer.phone_e164).first();
  const expected = Number(payload.expected_revision);
  if (!Number.isSafeInteger(expected) || expected < 0 || Number(existing?.sync_revision || 0) !== expected) {
    throw new Error('Customer loyalty conflict: another register changed this account. Refresh and reconcile the pending customer update.');
  }
  const id = await save(db, 'customers', customerColumns, {...customer, sync_revision: expected + 1}, existing?.id);
  if (!Array.isArray(payload.benefits) || !Array.isArray(payload.ledger)) throw new Error('Incomplete customer reward snapshot');
  for (const benefit of payload.benefits) {
    if (!benefit.benefit_uid) throw new Error('Reward identity is missing');
    const old = await db.prepare('SELECT id FROM customer_loyalty_benefits WHERE benefit_uid=?').bind(benefit.benefit_uid).first();
    const sourceSale = await related(db, 'sales', event, benefit.source_sale_id, benefit.source_sale_uid);
    const benefitId = await save(db, 'customer_loyalty_benefits', benefitColumns,
      {...benefit, customer_id: id, source_sale_id: sourceSale}, old?.id);
    if (sourceSale) await db.prepare('UPDATE sales SET loyalty_earned_benefit_id=? WHERE id=?').bind(benefitId, sourceSale).run();
  }
  for (const entry of payload.ledger) {
    if (!entry.ledger_uid) throw new Error('Points entry identity is missing');
    const old = await db.prepare('SELECT id FROM customer_points_ledger WHERE ledger_uid=?').bind(entry.ledger_uid).first();
    if (old) continue; // The points ledger is append-only.
    await save(db, 'customer_points_ledger', ledgerColumns, {...entry, customer_id: id,
      sale_id: await related(db, 'sales', event, entry.sale_id, entry.sale_uid),
      return_id: await related(db, 'returns', event, entry.return_id)}, null);
  }
}

export async function applyLoyaltyProgram(db, payload) {
  const existing = await db.prepare('SELECT id FROM loyalty_program WHERE id=1').first();
  if (!existing) {
    const fields = programColumns.filter(key => key !== 'id' && Object.hasOwn(payload, key));
    await db.prepare(`INSERT INTO loyalty_program (id,${fields.join(',')}) VALUES (1,${fields.map(() => '?').join(',')})`)
      .bind(...fields.map(key => payload[key] ?? null)).run();
  } else {
    await save(db, 'loyalty_program', programColumns, payload, 1);
  }
}

export async function attachSaleCustomer(db, saleId, sale) {
  if (!sale.customer_phone) return;
  let customer = await db.prepare('SELECT id FROM customers WHERE phone_e164=?').bind(sale.customer_phone).first();
  if (!customer) {
    const id = await save(db, 'customers', customerColumns, {name: sale.customer_name || '',
      phone_e164: sale.customer_phone, phone_display: sale.customer_phone, country_code: '',
      created_at: sale.created_at || new Date().toISOString(), updated_at: sale.created_at || new Date().toISOString(), points_balance: 0, sync_revision: 0}, null);
    customer = {id};
  }
  const benefit = sale.loyalty_benefit_uid ? await db.prepare('SELECT id FROM customer_loyalty_benefits WHERE benefit_uid=?').bind(sale.loyalty_benefit_uid).first() : null;
  const metadata = Object.fromEntries(SALE_CUSTOMER_COLUMNS.filter(key => Object.hasOwn(sale, key)).map(key => [key, sale[key]]));
  metadata.customer_id = customer.id;
  metadata.loyalty_benefit_id = benefit?.id ?? null;
  metadata.loyalty_earned_benefit_id = null; // Filled by the reward snapshot.
  await save(db, 'sales', ['id', ...SALE_CUSTOMER_COLUMNS], metadata, saleId);
}
