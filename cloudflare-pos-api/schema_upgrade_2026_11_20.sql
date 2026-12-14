-- Apply to existing D1 databases before deploying the updated Worker.
ALTER TABLE sales ADD COLUMN sale_uid TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS idx_sales_uid ON sales(sale_uid);

CREATE TABLE IF NOT EXISTS customers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL DEFAULT '',
            phone_e164 TEXT NOT NULL UNIQUE,
            phone_display TEXT NOT NULL DEFAULT '',
            country_code TEXT NOT NULL DEFAULT '+961',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        , points_balance INTEGER NOT NULL DEFAULT 0, points_expires_at TEXT, sync_revision INTEGER NOT NULL DEFAULT 0);

CREATE TABLE IF NOT EXISTS loyalty_program (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            enrollment_enabled INTEGER NOT NULL DEFAULT 0,
            spend_threshold REAL NOT NULL DEFAULT 100,
            discount_pct REAL NOT NULL DEFAULT 10,
            benefit_uses INTEGER NOT NULL DEFAULT 3,
            benefit_days INTEGER NOT NULL DEFAULT 30,
            updated_at TEXT NOT NULL
        , program_type TEXT NOT NULL DEFAULT 'DISCOUNT', points_per_dollar REAL NOT NULL DEFAULT 1, points_spend_per_point REAL NOT NULL DEFAULT 1, points_threshold INTEGER NOT NULL DEFAULT 100, points_reward_value REAL NOT NULL DEFAULT 5, points_min_purchase REAL NOT NULL DEFAULT 20, points_max_redemption REAL NOT NULL DEFAULT 10, points_expiry_days INTEGER NOT NULL DEFAULT 365, points_reward_uses INTEGER NOT NULL DEFAULT 1);

CREATE TABLE IF NOT EXISTS customer_loyalty_benefits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id INTEGER NOT NULL,
            activated_at TEXT NOT NULL,
            expires_at TEXT,
            uses_limit INTEGER,
            uses_used INTEGER NOT NULL DEFAULT 0,
            discount_pct REAL NOT NULL,
            spend_threshold REAL NOT NULL,
            source_sale_id INTEGER UNIQUE,
            status TEXT NOT NULL DEFAULT 'ACTIVE', reward_source TEXT NOT NULL DEFAULT 'PURCHASE_THRESHOLD', points_cost INTEGER NOT NULL DEFAULT 0, benefit_uid TEXT,
            FOREIGN KEY(customer_id) REFERENCES customers(id),
            FOREIGN KEY(source_sale_id) REFERENCES sales(id)
        );

CREATE TABLE IF NOT EXISTS customer_points_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id INTEGER NOT NULL,
            sale_id INTEGER,
            return_id INTEGER,
            created_at TEXT NOT NULL,
            points_delta INTEGER NOT NULL,
            reason TEXT NOT NULL DEFAULT '', ledger_uid TEXT,
            FOREIGN KEY(customer_id) REFERENCES customers(id),
            FOREIGN KEY(sale_id) REFERENCES sales(id),
            FOREIGN KEY(return_id) REFERENCES returns(id)
        );
CREATE UNIQUE INDEX IF NOT EXISTS idx_benefits_uid ON customer_loyalty_benefits(benefit_uid);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ledger_uid ON customer_points_ledger(ledger_uid);

ALTER TABLE sales ADD COLUMN customer_id INTEGER;
ALTER TABLE sales ADD COLUMN customer_phone TEXT NOT NULL DEFAULT '';
ALTER TABLE sales ADD COLUMN loyalty_benefit_id INTEGER;
ALTER TABLE sales ADD COLUMN loyalty_benefit_uid TEXT;
ALTER TABLE sales ADD COLUMN loyalty_discount_pct REAL NOT NULL DEFAULT 0;
ALTER TABLE sales ADD COLUMN loyalty_discount_amount REAL NOT NULL DEFAULT 0;
ALTER TABLE sales ADD COLUMN loyalty_points_earned INTEGER NOT NULL DEFAULT 0;
ALTER TABLE sales ADD COLUMN loyalty_points_redeemed INTEGER NOT NULL DEFAULT 0;
ALTER TABLE sales ADD COLUMN loyalty_points_discount_amount REAL NOT NULL DEFAULT 0;
ALTER TABLE sales ADD COLUMN loyalty_earned_benefit_id INTEGER;
ALTER TABLE sales ADD COLUMN loyalty_reward_message TEXT NOT NULL DEFAULT '';
