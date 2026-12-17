-- All money columns are INTEGER x100, quantities x1000, rates x10000 (see money.py).
-- All dates are ISO Gregorian 'YYYY-MM-DD'.

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY,
    username      TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    full_name     TEXT NOT NULL DEFAULT '',
    is_active     INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS audit_log (
    id        INTEGER PRIMARY KEY,
    ts        TEXT NOT NULL DEFAULT (datetime('now')),
    user_id   INTEGER,
    action    TEXT NOT NULL,
    entity    TEXT NOT NULL,
    entity_id INTEGER,
    details   TEXT
);

-- ---------------------------------------------------------------- currencies
CREATE TABLE IF NOT EXISTS currencies (
    code     TEXT PRIMARY KEY,
    name     TEXT NOT NULL,
    symbol   TEXT NOT NULL DEFAULT '',
    decimals INTEGER NOT NULL DEFAULT 2 CHECK (decimals BETWEEN 0 AND 2),
    is_base  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS exchange_rates (
    id        INTEGER PRIMARY KEY,
    currency  TEXT NOT NULL REFERENCES currencies(code),
    rate_date TEXT NOT NULL,
    rate      INTEGER NOT NULL CHECK (rate > 0),   -- rials per 1 unit
    UNIQUE (currency, rate_date)
);

-- ---------------------------------------------------------- chart of accounts
-- level 1 = گروه, level 2 = کل, level 3 = معین (posting level)
CREATE TABLE IF NOT EXISTS accounts (
    id            INTEGER PRIMARY KEY,
    code          TEXT NOT NULL UNIQUE,
    name          TEXT NOT NULL,
    level         INTEGER NOT NULL CHECK (level IN (1, 2, 3)),
    parent_id     INTEGER REFERENCES accounts(id),
    type          TEXT NOT NULL CHECK (type IN ('asset','liability','equity','revenue','expense')),
    nature        TEXT NOT NULL DEFAULT 'none' CHECK (nature IN ('debit','credit','none')),
    needs_tafsili INTEGER NOT NULL DEFAULT 0,
    is_active     INTEGER NOT NULL DEFAULT 1,
    CHECK ((level = 1 AND parent_id IS NULL) OR (level > 1 AND parent_id IS NOT NULL))
);

-- حساب‌های تفصیلی (persons, companies, banks, projects, cost centres, ...)
CREATE TABLE IF NOT EXISTS tafsili (
    id          INTEGER PRIMARY KEY,
    code        TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    kind        TEXT NOT NULL DEFAULT 'person'
                CHECK (kind IN ('person','company','bank','cash','project','cost_center','employee','other')),
    phone       TEXT NOT NULL DEFAULT '',
    national_id TEXT NOT NULL DEFAULT '',
    address     TEXT NOT NULL DEFAULT '',
    is_active   INTEGER NOT NULL DEFAULT 1
);

-- ------------------------------------------------------------------ vouchers
CREATE TABLE IF NOT EXISTS vouchers (
    id             INTEGER PRIMARY KEY,
    number         INTEGER NOT NULL UNIQUE,
    date           TEXT NOT NULL,
    description    TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','posted')),
    source         TEXT NOT NULL DEFAULT 'manual',
    source_id      INTEGER,
    reversal_of_id INTEGER REFERENCES vouchers(id),
    created_by     INTEGER,
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    posted_at      TEXT
);
CREATE INDEX IF NOT EXISTS ix_vouchers_date ON vouchers(date);
CREATE INDEX IF NOT EXISTS ix_vouchers_source ON vouchers(source, source_id);

CREATE TABLE IF NOT EXISTS voucher_lines (
    id          INTEGER PRIMARY KEY,
    voucher_id  INTEGER NOT NULL REFERENCES vouchers(id) ON DELETE CASCADE,
    line_no     INTEGER NOT NULL,
    account_id  INTEGER NOT NULL REFERENCES accounts(id),
    tafsili_id  INTEGER REFERENCES tafsili(id),
    description TEXT NOT NULL DEFAULT '',
    debit       INTEGER NOT NULL DEFAULT 0 CHECK (debit >= 0),
    credit      INTEGER NOT NULL DEFAULT 0 CHECK (credit >= 0),
    currency    TEXT NOT NULL DEFAULT 'IRR' REFERENCES currencies(code),
    fx_amount   INTEGER NOT NULL DEFAULT 0 CHECK (fx_amount >= 0),
    fx_rate     INTEGER NOT NULL DEFAULT 0,
    CHECK ((debit > 0 AND credit = 0) OR (credit > 0 AND debit = 0))
);
CREATE INDEX IF NOT EXISTS ix_vlines_account ON voucher_lines(account_id);
CREATE INDEX IF NOT EXISTS ix_vlines_tafsili ON voucher_lines(tafsili_id);
CREATE INDEX IF NOT EXISTS ix_vlines_voucher ON voucher_lines(voucher_id);

-- ----------------------------------------------------------------- inventory
CREATE TABLE IF NOT EXISTS item_categories (
    id         INTEGER PRIMARY KEY,
    code       TEXT NOT NULL UNIQUE,
    name       TEXT NOT NULL,
    parent_id  INTEGER REFERENCES item_categories(id),
    markup_pct INTEGER NOT NULL DEFAULT 0          -- x100
);

CREATE TABLE IF NOT EXISTS items (
    id          INTEGER PRIMARY KEY,
    code        TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    category_id INTEGER REFERENCES item_categories(id),
    unit        TEXT NOT NULL DEFAULT 'عدد',
    sale_price  INTEGER NOT NULL DEFAULT 0,         -- rial, x100
    markup_pct  INTEGER,                            -- x100, NULL = use category
    barcode     TEXT NOT NULL DEFAULT '',
    is_active   INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS warehouses (
    id        INTEGER PRIMARY KEY,
    code      TEXT NOT NULL UNIQUE,
    name      TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1
);

-- every stock movement; qty is signed (+ in, - out); total_cost in rials
CREATE TABLE IF NOT EXISTS stock_moves (
    id           INTEGER PRIMARY KEY,
    item_id      INTEGER NOT NULL REFERENCES items(id),
    warehouse_id INTEGER NOT NULL REFERENCES warehouses(id),
    move_date    TEXT NOT NULL,
    qty          INTEGER NOT NULL CHECK (qty <> 0),
    total_cost   INTEGER NOT NULL DEFAULT 0,
    kind         TEXT NOT NULL CHECK (kind IN ('purchase','sale','opening','adjust_in','adjust_out',
                                               'transfer_in','transfer_out')),
    doc_type     TEXT NOT NULL,      -- 'invoice' | 'stock_doc'
    doc_id       INTEGER NOT NULL,
    doc_line_id  INTEGER,
    pair_id      INTEGER REFERENCES stock_moves(id)   -- transfer_in -> its transfer_out
);
CREATE INDEX IF NOT EXISTS ix_moves_item ON stock_moves(item_id, move_date);
CREATE INDEX IF NOT EXISTS ix_moves_doc ON stock_moves(doc_type, doc_id);

-- اسناد انبار: موجودی اول دوره، اضافی/کسری انبار، انتقال بین انبارها
CREATE TABLE IF NOT EXISTS stock_docs (
    id                 INTEGER PRIMARY KEY,
    kind               TEXT NOT NULL CHECK (kind IN ('opening','adjust_in','adjust_out','transfer')),
    number             INTEGER NOT NULL,
    date               TEXT NOT NULL,
    warehouse_id       INTEGER NOT NULL REFERENCES warehouses(id),
    to_warehouse_id    INTEGER REFERENCES warehouses(id),
    counter_account_id INTEGER REFERENCES accounts(id),
    counter_tafsili_id INTEGER REFERENCES tafsili(id),
    description        TEXT NOT NULL DEFAULT '',
    voucher_id         INTEGER REFERENCES vouchers(id),
    status             TEXT NOT NULL DEFAULT 'posted' CHECK (status IN ('posted','cancelled')),
    UNIQUE (kind, number)
);

CREATE TABLE IF NOT EXISTS stock_doc_lines (
    id         INTEGER PRIMARY KEY,
    doc_id     INTEGER NOT NULL REFERENCES stock_docs(id) ON DELETE CASCADE,
    item_id    INTEGER NOT NULL REFERENCES items(id),
    qty        INTEGER NOT NULL CHECK (qty > 0),
    unit_cost  INTEGER NOT NULL DEFAULT 0,
    total_cost INTEGER NOT NULL DEFAULT 0
);

-- ------------------------------------------------------------------ invoices
CREATE TABLE IF NOT EXISTS invoices (
    id                   INTEGER PRIMARY KEY,
    kind                 TEXT NOT NULL CHECK (kind IN ('sale','purchase')),
    number               TEXT NOT NULL,
    date                 TEXT NOT NULL,
    party_id             INTEGER NOT NULL REFERENCES tafsili(id),
    warehouse_id         INTEGER NOT NULL REFERENCES warehouses(id),
    currency             TEXT NOT NULL DEFAULT 'IRR' REFERENCES currencies(code),
    fx_rate              INTEGER NOT NULL DEFAULT 0,
    vat_pct              INTEGER NOT NULL DEFAULT 0,         -- x100
    extra_cost           INTEGER NOT NULL DEFAULT 0,         -- rial; purchase landed costs
    extra_cost_account_id INTEGER REFERENCES accounts(id),
    extra_cost_tafsili_id INTEGER REFERENCES tafsili(id),
    description          TEXT NOT NULL DEFAULT '',
    status               TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','posted','cancelled')),
    subtotal             INTEGER NOT NULL DEFAULT 0,         -- invoice currency
    discount             INTEGER NOT NULL DEFAULT 0,         -- invoice currency (sum of lines)
    vat_amount           INTEGER NOT NULL DEFAULT 0,         -- invoice currency
    total                INTEGER NOT NULL DEFAULT 0,         -- invoice currency
    total_irr            INTEGER NOT NULL DEFAULT 0,
    voucher_id           INTEGER REFERENCES vouchers(id),
    source               TEXT NOT NULL DEFAULT 'manual',
    import_key           TEXT,
    created_at           TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (kind, number)
);

CREATE TABLE IF NOT EXISTS invoice_lines (
    id         INTEGER PRIMARY KEY,
    invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    line_no    INTEGER NOT NULL,
    item_id    INTEGER NOT NULL REFERENCES items(id),
    qty        INTEGER NOT NULL CHECK (qty > 0),
    unit_price INTEGER NOT NULL CHECK (unit_price >= 0),     -- invoice currency
    discount   INTEGER NOT NULL DEFAULT 0 CHECK (discount >= 0),
    net        INTEGER NOT NULL DEFAULT 0,                    -- invoice currency
    net_irr    INTEGER NOT NULL DEFAULT 0,
    cost_total INTEGER NOT NULL DEFAULT 0                     -- rial: COGS (sale) / landed cost (purchase)
);

-- ------------------------------------------------------------- fixed assets
CREATE TABLE IF NOT EXISTS asset_categories (
    id                 INTEGER PRIMARY KEY,
    code               TEXT NOT NULL UNIQUE,
    name               TEXT NOT NULL,
    method             TEXT NOT NULL DEFAULT 'straight' CHECK (method IN ('straight','declining')),
    useful_life_months INTEGER NOT NULL DEFAULT 0,
    rate_pct           INTEGER NOT NULL DEFAULT 0,          -- x100, annual, for declining
    asset_account_id   INTEGER NOT NULL REFERENCES accounts(id),
    accum_account_id   INTEGER NOT NULL REFERENCES accounts(id),
    expense_account_id INTEGER NOT NULL REFERENCES accounts(id)
);

CREATE TABLE IF NOT EXISTS assets (
    id                 INTEGER PRIMARY KEY,
    code               TEXT NOT NULL UNIQUE,
    tag_no             TEXT NOT NULL DEFAULT '',
    name               TEXT NOT NULL,
    category_id        INTEGER NOT NULL REFERENCES asset_categories(id),
    acquisition_date   TEXT NOT NULL,
    cost               INTEGER NOT NULL CHECK (cost > 0),
    salvage            INTEGER NOT NULL DEFAULT 0 CHECK (salvage >= 0),
    method             TEXT NOT NULL CHECK (method IN ('straight','declining')),
    useful_life_months INTEGER NOT NULL DEFAULT 0,
    rate_pct           INTEGER NOT NULL DEFAULT 0,
    opening_accum      INTEGER NOT NULL DEFAULT 0,          -- depreciation before using this system
    location           TEXT NOT NULL DEFAULT '',
    custodian_id       INTEGER REFERENCES tafsili(id),
    serial_no          TEXT NOT NULL DEFAULT '',
    description        TEXT NOT NULL DEFAULT '',
    status             TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','disposed')),
    disposed_date      TEXT
);

CREATE TABLE IF NOT EXISTS depreciation_runs (
    id           INTEGER PRIMARY KEY,
    jyear        INTEGER NOT NULL,
    jmonth       INTEGER NOT NULL,
    period_start TEXT NOT NULL,
    period_end   TEXT NOT NULL,
    voucher_id   INTEGER REFERENCES vouchers(id),
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (jyear, jmonth)
);

CREATE TABLE IF NOT EXISTS depreciation_entries (
    id       INTEGER PRIMARY KEY,
    run_id   INTEGER NOT NULL REFERENCES depreciation_runs(id) ON DELETE CASCADE,
    asset_id INTEGER NOT NULL REFERENCES assets(id),
    amount   INTEGER NOT NULL CHECK (amount > 0),
    UNIQUE (run_id, asset_id)
);

-- ----------------------------------------------------------- bank statements
CREATE TABLE IF NOT EXISTS bank_lines (
    id                 INTEGER PRIMARY KEY,
    bank_account_id    INTEGER NOT NULL REFERENCES accounts(id),
    bank_tafsili_id    INTEGER REFERENCES tafsili(id),
    date               TEXT NOT NULL,
    description        TEXT NOT NULL DEFAULT '',
    reference          TEXT NOT NULL DEFAULT '',
    deposit            INTEGER NOT NULL DEFAULT 0,
    withdrawal         INTEGER NOT NULL DEFAULT 0,
    currency           TEXT NOT NULL DEFAULT 'IRR',
    fx_rate            INTEGER NOT NULL DEFAULT 0,
    fingerprint        TEXT NOT NULL UNIQUE,
    counter_account_id INTEGER REFERENCES accounts(id),
    counter_tafsili_id INTEGER REFERENCES tafsili(id),
    voucher_id         INTEGER REFERENCES vouchers(id),
    status             TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','posted','ignored')),
    import_batch       TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS bank_rules (
    id         INTEGER PRIMARY KEY,
    keyword    TEXT NOT NULL,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    tafsili_id INTEGER REFERENCES tafsili(id)
);

-- ------------------------------------------------- live Google Sheets links
CREATE TABLE IF NOT EXISTS sheet_links (
    id            INTEGER PRIMARY KEY,
    name          TEXT NOT NULL,
    kind          TEXT NOT NULL CHECK (kind IN ('bank','sales','purchases','items','tafsili','accounts','rates')),
    url           TEXT NOT NULL,
    auth          TEXT NOT NULL DEFAULT 'link' CHECK (auth IN ('link','service')),
    tab_name      TEXT NOT NULL DEFAULT '',
    options       TEXT NOT NULL DEFAULT '{}',          -- JSON: bank account, currency, post, ...
    interval_min  INTEGER NOT NULL DEFAULT 0,          -- 0 = manual only
    is_active     INTEGER NOT NULL DEFAULT 1,
    last_sync     TEXT,
    last_status   TEXT NOT NULL DEFAULT '',           -- '', 'ok', 'error'
    last_message  TEXT NOT NULL DEFAULT ''
);
