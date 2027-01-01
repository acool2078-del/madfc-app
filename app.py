"""MADFC inventory demo, single file, standard library only."""
import gzip
import json
import os
import shutil
import sys
import urllib.parse
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

"""Engine plumbing: connection, ids, time, document numbering."""

import json
import os
import sqlite3
import uuid
from datetime import date, datetime, timezone

SCHEMA_SQL = r"""-- MADFC inventory engine - schema v1
-- Every balance is derived from stock_move rows. Every stock_move row is
-- produced by posting a document. Nothing else may touch a balance.
PRAGMA foreign_keys = ON;

-- ---------------------------------------------------------------- master data

CREATE TABLE IF NOT EXISTS policy (
  id                  TEXT PRIMARY KEY,
  name                TEXT NOT NULL,
  shelf_life_days     INTEGER,            -- production -> expiry default
  return_window_days  INTEGER NOT NULL DEFAULT 0,
  return_basis        TEXT NOT NULL DEFAULT 'expiry'
                      CHECK (return_basis IN ('received','production','expiry')),
  min_remaining_days  INTEGER NOT NULL DEFAULT 0,
  note                TEXT,
  created_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS item (
  id               TEXT PRIMARY KEY,
  code             TEXT NOT NULL UNIQUE,   -- internal SKU
  name             TEXT NOT NULL,
  name_ar          TEXT,
  category         TEXT,
  unit             TEXT NOT NULL DEFAULT 'piece',
  units_per_carton INTEGER,
  is_lot_tracked   INTEGER NOT NULL DEFAULT 1,
  policy_id        TEXT REFERENCES policy(id),
  active           INTEGER NOT NULL DEFAULT 1,
  created_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS item_barcode (
  barcode TEXT PRIMARY KEY,
  item_id TEXT NOT NULL REFERENCES item(id),
  kind    TEXT NOT NULL DEFAULT 'unit' CHECK (kind IN ('unit','inner','case'))
);

CREATE TABLE IF NOT EXISTS supplier (
  id         TEXT PRIMARY KEY,
  code       TEXT UNIQUE,
  name       TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS location (
  id          TEXT PRIMARY KEY,
  code        TEXT NOT NULL UNIQUE,
  name        TEXT,
  kind        TEXT NOT NULL CHECK (kind IN
              ('warehouse','rack','shelf','fridge','freezer','staging',
               'quarantine','supplier','customer','scrap','adjustment')),
  parent_id   TEXT REFERENCES location(id),
  is_internal INTEGER NOT NULL DEFAULT 1,
  active      INTEGER NOT NULL DEFAULT 1
);

-- ---------------------------------------------------------------------- lots
-- A lot's identity is barcode + production date + expiry date. Never a row
-- number, never a position in a list. Two register rows with the same triple
-- stay two lot records: the later one carries duplicate_of, and both keep
-- their own quantity. identity_key is derived, never edited.

CREATE TABLE IF NOT EXISTS lot (
  id               TEXT PRIMARY KEY,
  item_id          TEXT NOT NULL REFERENCES item(id),
  barcode          TEXT NOT NULL,
  production_date  TEXT NOT NULL,          -- YYYY-MM-DD
  expiry_date      TEXT NOT NULL,          -- YYYY-MM-DD
  identity_key     TEXT NOT NULL,
  return_due_date  TEXT,
  policy_id        TEXT REFERENCES policy(id),
  policy_snapshot  TEXT NOT NULL,          -- JSON of the policy values used
  supplier_id      TEXT REFERENCES supplier(id),
  duplicate_of     TEXT REFERENCES lot(id),
  source_ref       TEXT,                   -- register/Odoo reference, informational
  -- What the register itself says about this lot, carried verbatim so the
  -- register page can show it exactly as people are used to reading it.
  register_location TEXT,                  -- DC, FC or Exp as the register writes it
  vendor_text       TEXT,                  -- supplier name as the register writes it
  policy_text       TEXT,                  -- "30 Days EXP", "45 Days to DC", ...
  register_count    TEXT,                  -- the sheet's own count for this row, verbatim
  -- A lot the register no longer lists, kept because documents were posted
  -- against it. Never deleted while it carries a movement.
  retired_at        TEXT,
  retired_reason    TEXT,
  created_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS lot_identity_idx ON lot(identity_key);
CREATE INDEX IF NOT EXISTS lot_item_idx     ON lot(item_id);
CREATE INDEX IF NOT EXISTS lot_expiry_idx   ON lot(expiry_date);
CREATE INDEX IF NOT EXISTS lot_list_idx     ON lot(barcode, expiry_date, id);
CREATE INDEX IF NOT EXISTS lot_return_idx   ON lot(return_due_date);

-- ---------------------------------------------------------------- documents
-- receipt | transfer | issue | count | reversal
-- draft -> posted -> reversed (a reversal is its own document)

CREATE TABLE IF NOT EXISTS document (
  id                    TEXT PRIMARY KEY,
  doc_type              TEXT NOT NULL CHECK (doc_type IN
                        ('receipt','transfer','issue','count','reversal')),
  number                TEXT NOT NULL UNIQUE,
  business_date         TEXT NOT NULL,     -- YYYY-MM-DD, warehouse local date
  created_at            TEXT NOT NULL,     -- UTC ISO-8601
  author                TEXT NOT NULL,
  reason                TEXT,
  status                TEXT NOT NULL DEFAULT 'draft'
                        CHECK (status IN ('draft','posted','reversed')),
  idempotency_key       TEXT UNIQUE,
  reverses_document_id  TEXT REFERENCES document(id),
  source_ref            TEXT,
  posted_at             TEXT
);
CREATE INDEX IF NOT EXISTS document_type_idx ON document(doc_type, business_date);

CREATE TABLE IF NOT EXISTS document_line (
  id                  TEXT PRIMARY KEY,
  document_id         TEXT NOT NULL REFERENCES document(id),
  line_no             INTEGER NOT NULL,
  item_id             TEXT NOT NULL REFERENCES item(id),
  lot_id              TEXT REFERENCES lot(id),   -- filled at posting when created
  -- A line can name a lot by its identity instead of its id. A receipt or a
  -- count then creates the lot while posting, so a lot cannot exist without
  -- the document that brought it in.
  lot_barcode         TEXT,
  lot_production_date TEXT,
  lot_expiry_date     TEXT,
  lot_supplier_id     TEXT REFERENCES supplier(id),
  lot_allow_duplicate INTEGER NOT NULL DEFAULT 0,
  from_location_id    TEXT REFERENCES location(id),
  to_location_id      TEXT REFERENCES location(id),
  qty                 REAL NOT NULL DEFAULT 0,
  counted_qty         REAL,                   -- count documents only
  system_qty          REAL,                   -- count documents only, at posting
  note                TEXT,
  UNIQUE (document_id, line_no)
);
CREATE INDEX IF NOT EXISTS document_line_doc_idx  ON document_line(document_id);
CREATE INDEX IF NOT EXISTS document_line_item_idx ON document_line(item_id);

-- -------------------------------------------------------------------- ledger

CREATE TABLE IF NOT EXISTS stock_move (
  id               TEXT PRIMARY KEY,
  document_id      TEXT NOT NULL REFERENCES document(id),
  line_id          TEXT REFERENCES document_line(id),
  item_id          TEXT NOT NULL REFERENCES item(id),
  lot_id           TEXT NOT NULL REFERENCES lot(id),
  from_location_id TEXT REFERENCES location(id),
  to_location_id   TEXT REFERENCES location(id),
  qty              REAL NOT NULL CHECK (qty > 0),
  moved_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS stock_move_lot_idx  ON stock_move(lot_id, from_location_id);
CREATE INDEX IF NOT EXISTS stock_move_item_idx ON stock_move(item_id);
CREATE INDEX IF NOT EXISTS stock_move_doc_idx ON stock_move(document_id);

-- Posting never refuses a lot for its dates; it records what the operator
-- should see. Expired or short-life stock posts and appears under the alerts.
CREATE TABLE IF NOT EXISTS document_alert (
  id          TEXT PRIMARY KEY,
  document_id TEXT NOT NULL REFERENCES document(id),
  line_id     TEXT REFERENCES document_line(id),
  lot_id      TEXT REFERENCES lot(id),
  code        TEXT NOT NULL,
  message     TEXT NOT NULL,
  created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS document_alert_doc_idx ON document_alert(document_id);

-- Odoo gives a total per product and no lots; the register gives lots and
-- dates but no trustworthy quantities. Until a product is counted, its total
-- sits here, unallocated, and the lots carry dates only. The first count
-- allocates the total across the lots the register supplies.
-- When the register was last read, so every screen can show its real age.
CREATE TABLE IF NOT EXISTS register_state (
  id            INTEGER PRIMARY KEY CHECK (id = 1),
  imported_at   TEXT NOT NULL,
  rows          INTEGER NOT NULL,
  barcodes      INTEGER NOT NULL,
  source        TEXT NOT NULL,
  note          TEXT
);

-- The day each register row was first applied, keyed by what the row says.
-- A production date written without a year means the year the row was written,
-- so a row typed in 2027 must not be read as 2026 just because the sheet's
-- older rows are. Rows already in the register when this started are stamped
-- with the register's own year.
CREATE TABLE IF NOT EXISTS register_row (
  row_key    TEXT PRIMARY KEY,          -- barcode|production text|expiry text
  first_seen TEXT NOT NULL,             -- YYYY-MM-DD, the day it was first applied
  last_seen  TEXT NOT NULL              -- YYYY-MM-DD, the day it was last in a read
);
CREATE INDEX IF NOT EXISTS register_row_last_seen_idx ON register_row(last_seen);

-- When Odoo was last read, beside the register's own freshness row.
CREATE TABLE IF NOT EXISTS stock_state (
  id          INTEGER PRIMARY KEY CHECK (id = 1),
  imported_at TEXT,
  rows        INTEGER,
  source      TEXT,
  note        TEXT
);

CREATE TABLE IF NOT EXISTS item_stock (
  item_id   TEXT PRIMARY KEY REFERENCES item(id),
  qty       REAL NOT NULL,
  source    TEXT NOT NULL,
  read_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS allocation (
  id          TEXT PRIMARY KEY,
  document_id TEXT NOT NULL REFERENCES document(id),
  item_id     TEXT NOT NULL REFERENCES item(id),
  lot_id      TEXT NOT NULL REFERENCES lot(id),
  qty         REAL NOT NULL CHECK (qty > 0),
  created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS doc_sequence (
  doc_type TEXT NOT NULL,
  year     TEXT NOT NULL,
  next_no  INTEGER NOT NULL,
  PRIMARY KEY (doc_type, year)
);

-- ------------------------------------------------------------------- guards

CREATE TRIGGER IF NOT EXISTS stock_move_no_update
BEFORE UPDATE ON stock_move
BEGIN SELECT RAISE(ABORT, 'stock_move is append-only'); END;

CREATE TRIGGER IF NOT EXISTS stock_move_no_delete
BEFORE DELETE ON stock_move
BEGIN SELECT RAISE(ABORT, 'stock_move is append-only'); END;

CREATE TRIGGER IF NOT EXISTS document_line_no_update
BEFORE UPDATE ON document_line
WHEN (SELECT status FROM document WHERE id = OLD.document_id) <> 'draft'
BEGIN SELECT RAISE(ABORT, 'lines of a posted document are immutable'); END;

CREATE TRIGGER IF NOT EXISTS document_line_no_delete
BEFORE DELETE ON document_line
WHEN (SELECT status FROM document WHERE id = OLD.document_id) <> 'draft'
BEGIN SELECT RAISE(ABORT, 'lines of a posted document are immutable'); END;

-- A posted document may only change from posted to reversed, and only its
-- status column. Drafts may be edited.
CREATE TRIGGER IF NOT EXISTS document_update_guard
BEFORE UPDATE ON document
WHEN OLD.status = 'posted'
 AND NOT (NEW.status = 'reversed'
          AND NEW.id = OLD.id
          AND NEW.doc_type = OLD.doc_type
          AND NEW.number = OLD.number
          AND NEW.business_date = OLD.business_date
          AND NEW.author = OLD.author
          AND NEW.reason IS OLD.reason
          AND NEW.idempotency_key IS OLD.idempotency_key
          AND NEW.reverses_document_id IS OLD.reverses_document_id
          AND NEW.source_ref IS OLD.source_ref
          AND NEW.posted_at IS OLD.posted_at)
BEGIN SELECT RAISE(ABORT, 'posted documents are immutable'); END;

CREATE TRIGGER IF NOT EXISTS document_delete_guard
BEFORE DELETE ON document
WHEN OLD.status <> 'draft'
BEGIN SELECT RAISE(ABORT, 'only draft documents can be deleted'); END;

CREATE TRIGGER IF NOT EXISTS lot_identity_guard
BEFORE UPDATE OF barcode, production_date, expiry_date, identity_key ON lot
BEGIN SELECT RAISE(ABORT, 'lot identity is immutable'); END;

-- -------------------------------------------------------------- balance views
-- Balances are computed from the ledger, so no code path can write a balance.

-- A reversal leaves no trace in the balance: the reversed document's moves and
-- the reversal's own moves are both left out, so a lot whose only document was a
-- reversed count is uncounted again, not counted at zero.
CREATE VIEW IF NOT EXISTS v_lot_location AS
SELECT lot_id, location_id, SUM(delta) AS qty
FROM (
  SELECT m.lot_id, m.to_location_id   AS location_id,  m.qty AS delta
    FROM stock_move m JOIN document d ON d.id = m.document_id
   WHERE m.to_location_id   IS NOT NULL AND d.status = 'posted' AND d.doc_type <> 'reversal'
  UNION ALL
  SELECT m.lot_id, m.from_location_id AS location_id, -m.qty AS delta
    FROM stock_move m JOIN document d ON d.id = m.document_id
   WHERE m.from_location_id IS NOT NULL AND d.status = 'posted' AND d.doc_type <> 'reversal'
)
GROUP BY lot_id, location_id
HAVING SUM(delta) <> 0;

-- On-hand is what sits inside the warehouse. External locations (supplier,
-- customer, scrap) carry the other side of every move, so across all
-- locations a lot sums to zero.
-- Built from the live moves directly, not from v_lot_location: a lot counted at
-- zero must still have a row here (zero is an answer), while a lot with no live
-- moves must have none (null is the answer).
CREATE VIEW IF NOT EXISTS v_lot_total AS
SELECT lot_id, SUM(delta) AS qty FROM (
  SELECT m.lot_id,  m.qty AS delta
    FROM stock_move m JOIN document d ON d.id = m.document_id
    JOIN location l ON l.id = m.to_location_id
   WHERE m.to_location_id IS NOT NULL AND l.is_internal = 1
     AND d.status = 'posted' AND d.doc_type <> 'reversal'
  UNION ALL
  SELECT m.lot_id, -m.qty AS delta
    FROM stock_move m JOIN document d ON d.id = m.document_id
    JOIN location l ON l.id = m.from_location_id
   WHERE m.from_location_id IS NOT NULL AND l.is_internal = 1
     AND d.status = 'posted' AND d.doc_type <> 'reversal'
  UNION ALL
  -- a posted count is the operator's statement of what is there, including
  -- when it is zero: a count of zero posts no move, so it is carried here
  SELECT dl.lot_id, 0.0 AS delta
    FROM document_line dl JOIN document d ON d.id = dl.document_id
   WHERE d.doc_type = 'count' AND d.status = 'posted' AND dl.lot_id IS NOT NULL
)
GROUP BY lot_id;

CREATE VIEW IF NOT EXISTS v_lot_all_locations AS
SELECT lot_id, SUM(qty) AS qty FROM v_lot_location GROUP BY lot_id;

CREATE TABLE IF NOT EXISTS removal_log (
  id      INTEGER PRIMARY KEY AUTOINCREMENT,
  at      TEXT NOT NULL,
  kind    TEXT NOT NULL CHECK (kind IN ('lot','item')),
  barcode TEXT,
  code    TEXT,
  name    TEXT,
  reason  TEXT NOT NULL,
  detail  TEXT
);
CREATE INDEX IF NOT EXISTS removal_log_at_idx ON removal_log(at);

CREATE VIEW IF NOT EXISTS v_item_total AS
SELECT l.item_id, SUM(b.qty) AS qty
FROM v_lot_total b JOIN lot l ON l.id = b.lot_id
GROUP BY l.item_id;

-- What is on order and what is incoming, published from Odoo's purchase side.
-- Stored whole: the site reads it back as one document with its own freshness.
CREATE TABLE IF NOT EXISTS on_order_state (
  id          INTEGER PRIMARY KEY CHECK (id = 1),
  imported_at TEXT NOT NULL,
  source      TEXT NOT NULL,
  payload     TEXT NOT NULL,
  note        TEXT
);
"""

# The warehouse runs on Cairo time. Zoneinfo is used when the tz database is
# present; the fixed offset is a fallback so the engine never depends on it.
try:  # pragma: no cover - environment dependent
    from zoneinfo import ZoneInfo

    CAIRO = ZoneInfo("Africa/Cairo")
except Exception:  # pragma: no cover
    CAIRO = timezone.utc


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def local_today() -> str:
    return datetime.now(CAIRO).date().isoformat()


def new_id(prefix: str = "") -> str:
    raw = uuid.uuid4().hex[:24]
    return f"{prefix}{raw}" if prefix else raw


def connect(path: str = ":memory:") -> sqlite3.Connection:
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    # Two writers on the same file must queue, not fail: a snapshot apply holds
    # the write lock for seconds, and a second one arriving meanwhile used to
    # die with "database is locked" halfway through its work.
    conn.execute("PRAGMA busy_timeout = 60000")
    schema = SCHEMA_SQL
    conn.executescript(schema)
    _migrate(conn)
    _refresh_views(conn, schema)
    return conn


LOT_COLUMNS = {
    "register_location": "TEXT",
    "vendor_text": "TEXT",
    "policy_text": "TEXT",
    "retired_at": "TEXT",
    "retired_reason": "TEXT",
    "register_count": "TEXT",
}


BALANCE_VIEWS = ("v_item_total", "v_lot_all_locations", "v_lot_total", "v_lot_location")


def _refresh_views(conn: sqlite3.Connection, schema: str) -> None:
    """Rebuild the balance views when their definition predates reversals."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'view' AND name = 'v_lot_location'"
    ).fetchone()
    if row is None or "document" in (row["sql"] or ""):
        return
    for name in BALANCE_VIEWS:
        conn.execute(f"DROP VIEW IF EXISTS {name}")
    conn.executescript(schema)


def _migrate(conn: sqlite3.Connection) -> None:
    """Add columns introduced after a database was created."""
    have = {row["name"] for row in conn.execute("PRAGMA table_info(lot)")}
    for name, kind in LOT_COLUMNS.items():
        if name not in have:
            conn.execute(f"ALTER TABLE lot ADD COLUMN {name} {kind}")


def dumps(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def loads(value):
    return json.loads(value)


def parse_date(value: str) -> date:
    return date.fromisoformat(value)


def next_document_number(conn: sqlite3.Connection, doc_type: str, business_date: str) -> str:
    """Sequential per type and year. Allocated at creation, never renumbered."""
    year = business_date[:4]
    row = conn.execute(
        "SELECT next_no FROM doc_sequence WHERE doc_type = ? AND year = ?", (doc_type, year)
    ).fetchone()
    if row is None:
        n = 1
        conn.execute(
            "INSERT INTO doc_sequence (doc_type, year, next_no) VALUES (?, ?, ?)",
            (doc_type, year, n + 1),
        )
    else:
        n = row["next_no"]
        conn.execute(
            "UPDATE doc_sequence SET next_no = ? WHERE doc_type = ? AND year = ?",
            (n + 1, doc_type, year),
        )
    prefix = {
        "receipt": "RCP",
        "transfer": "TRF",
        "issue": "ISS",
        "count": "CNT",
        "reversal": "REV",
    }[doc_type]
    return f"{prefix}-{year}-{n:06d}"


"""The MADFC inventory engine.

Rules this module enforces:
  * A balance changes only through a posted document (receipt, transfer,
    issue, count, reversal). Balances are views over the move ledger.
  * A lot is identified by barcode + production date + expiry date.
  * Expiry and the supplier return window are set from the item's policy when
    the lot is created and snapshotted onto the lot, so later policy edits do
    not rewrite history.
  * Posted documents and moves are immutable; corrections are new documents.
"""

import hashlib
import sqlite3
from contextlib import contextmanager
from datetime import timedelta


INTERNAL_KINDS = {"warehouse", "rack", "shelf", "fridge", "freezer", "staging", "quarantine"}
OUTBOUND_REASONS = {"sale", "supplier_return", "damage", "expiry", "sample", "other"}


class EngineError(Exception):
    """A rule the operation relies on said no."""

    def __init__(self, code: str, message: str, detail: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail or {}

    def __str__(self) -> str:  # pragma: no cover
        return f"{self.code}: {self.message}"


@contextmanager
def transaction(conn: sqlite3.Connection):
    """BEGIN IMMEDIATE, or join the transaction already open on this connection."""
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def identity_key(barcode: str, production_date: str, expiry_date: str) -> str:
    raw = f"{(barcode or '').strip()}|{production_date}|{expiry_date}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


class Engine:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    # ------------------------------------------------------------ master data
    def add_policy(self, name, *, shelf_life_days=None, return_window_days=0,
                   return_basis="expiry", min_remaining_days=0, note=None) -> str:
        # His register counts the return window back from expiry, so that is
        # the default here; 'received' and 'production' remain available.
        if return_basis not in ("received", "production", "expiry"):
            raise EngineError("bad_policy", "return_basis must be received, production or expiry")
        pid = new_id("pol_")
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO policy (id,name,shelf_life_days,return_window_days,return_basis,"
                "min_remaining_days,note,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (pid, name, shelf_life_days, return_window_days, return_basis,
                 min_remaining_days, note, now_utc()),
            )
        return pid

    def add_item(self, code, name, *, name_ar=None, category=None, unit="piece",
                 units_per_carton=None, policy_id=None, barcodes=()) -> str:
        iid = new_id("itm_")
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO item (id,code,name,name_ar,category,unit,units_per_carton,"
                "policy_id,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (iid, code, name, name_ar, category, unit, units_per_carton, policy_id, now_utc()),
            )
            for bc in barcodes:
                self.add_barcode(bc, iid)
        return iid

    def add_barcode(self, barcode, item_id, kind="unit") -> None:
        barcode = (barcode or "").strip()
        if not barcode:
            raise EngineError("bad_barcode", "empty barcode")
        self.conn.execute(
            "INSERT INTO item_barcode (barcode,item_id,kind) VALUES (?,?,?)",
            (barcode, item_id, kind),
        )

    def item_for_barcode(self, barcode) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT i.*, b.kind AS barcode_kind FROM item_barcode b "
            "JOIN item i ON i.id = b.item_id WHERE b.barcode = ?",
            ((barcode or "").strip(),),
        ).fetchone()

    def add_supplier(self, name, *, code=None) -> str:
        sid = new_id("sup_")
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO supplier (id,code,name,created_at) VALUES (?,?,?,?)",
                (sid, code, name, now_utc()),
            )
        return sid

    def add_location(self, code, kind, *, name=None, parent_id=None) -> str:
        if kind not in INTERNAL_KINDS | {"supplier", "customer", "scrap", "adjustment"}:
            raise EngineError("bad_location_kind", f"unknown location kind {kind}")
        lid = new_id("loc_")
        is_internal = 1 if kind in INTERNAL_KINDS else 0
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO location (id,code,name,kind,parent_id,is_internal) VALUES (?,?,?,?,?,?)",
                (lid, code, name, kind, parent_id, is_internal),
            )
        return lid

    def location(self, code_or_id) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT * FROM location WHERE code = ? OR id = ?", (code_or_id, code_or_id)
        ).fetchone()
        if row is None:
            raise EngineError("no_location", f"unknown location {code_or_id}")
        return row

    def item(self, code_or_id) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT * FROM item WHERE code = ? OR id = ?", (code_or_id, code_or_id)
        ).fetchone()
        if row is None:
            raise EngineError("no_item", f"unknown item {code_or_id}")
        return row

    # ------------------------------------------------------------------- lots
    def derive_expiry(self, item, production_date, expiry_date=None, policy_id=None):
        """Expiry for a lot: given, or production + the item's shelf life."""
        prod = parse_date(production_date)
        if expiry_date:
            exp = parse_date(expiry_date)
        else:
            pol_id = policy_id or item["policy_id"]
            policy = (self.conn.execute("SELECT * FROM policy WHERE id = ?", (pol_id,)).fetchone()
                      if pol_id else None)
            if not policy or policy["shelf_life_days"] is None:
                raise EngineError(
                    "expiry_unknown",
                    "no expiry date and the item's policy has no shelf life to derive one",
                    {"item": item["code"]},
                )
            exp = prod + timedelta(days=policy["shelf_life_days"])
        if exp <= prod:
            raise EngineError("bad_dates", "expiry must be after production",
                              {"production": production_date, "expiry": exp.isoformat()})
        return exp

    def create_lot(self, item_id, barcode, production_date, expiry_date=None, *,
                   policy_id=None, supplier_id=None, received_on=None,
                   allow_duplicate=False, source_ref=None, register_location=None,
                   vendor_text=None, policy_text=None, register_count=None) -> str:
        """Create a lot record. Identity is barcode+production+expiry.

        allow_duplicate keeps a duplicate register row visible as its own lot
        instead of merging it: the new row carries duplicate_of.
        """
        item = self.item(item_id)
        barcode = (barcode or "").strip()
        if not barcode:
            raise EngineError("bad_barcode", "a lot needs a barcode")
        prod = parse_date(production_date)
        exp = self.derive_expiry(item, production_date, expiry_date, policy_id)
        pol_id = policy_id or item["policy_id"]
        policy = None
        if pol_id:
            policy = self.conn.execute("SELECT * FROM policy WHERE id = ?", (pol_id,)).fetchone()

        snapshot = {"policy_id": None}
        return_due = None
        if policy:
            snapshot = {
                "policy_id": policy["id"],
                "name": policy["name"],
                "shelf_life_days": policy["shelf_life_days"],
                "return_window_days": policy["return_window_days"],
                "return_basis": policy["return_basis"],
                "min_remaining_days": policy["min_remaining_days"],
            }
            window = int(policy["return_window_days"] or 0)
            if policy["return_basis"] == "received":
                anchor = parse_date(received_on) if received_on else parse_date(local_today())
                return_due = (anchor + timedelta(days=window)).isoformat()
            elif policy["return_basis"] == "production":
                return_due = (prod + timedelta(days=window)).isoformat()
            else:  # 'expiry': return N days before the lot expires
                return_due = (exp - timedelta(days=window)).isoformat()

        key = identity_key(barcode, prod.isoformat(), exp.isoformat())
        existing = self.conn.execute(
            "SELECT * FROM lot WHERE identity_key = ? ORDER BY created_at", (key,)
        ).fetchall()
        duplicate_of = None
        if existing:
            if not allow_duplicate:
                raise EngineError(
                    "duplicate_lot",
                    "a lot with this barcode, production and expiry already exists",
                    {"identity_key": key, "lots": [r["id"] for r in existing]},
                )
            duplicate_of = existing[0]["id"]

        lot_id = new_id("lot_")
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO lot (id,item_id,barcode,production_date,expiry_date,identity_key,"
                "return_due_date,policy_id,policy_snapshot,supplier_id,duplicate_of,source_ref,"
                "register_location,vendor_text,policy_text,register_count,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (lot_id, item["id"], barcode, prod.isoformat(), exp.isoformat(), key,
                 return_due, snapshot["policy_id"], dumps(snapshot), supplier_id,
                 duplicate_of, source_ref, register_location, vendor_text, policy_text,
                 register_count, now_utc()),
            )
        return lot_id

    def lots_by_identity(self, barcode, production_date, expiry_date) -> list[sqlite3.Row]:
        key = identity_key(barcode, production_date, expiry_date)
        return self.conn.execute(
            "SELECT * FROM lot WHERE identity_key = ? ORDER BY created_at", (key,)
        ).fetchall()

    def resolve_lot(self, item_id, barcode, production_date, expiry_date) -> str:
        lots = self.lots_by_identity(barcode, production_date, expiry_date)
        if not lots:
            raise EngineError("no_lot", "no lot with this identity",
                              {"barcode": barcode, "production": production_date,
                               "expiry": expiry_date})
        if len(lots) > 1:
            raise EngineError(
                "lot_ambiguous",
                "more than one lot carries this identity; choose one explicitly",
                {"lots": [r["id"] for r in lots]},
            )
        return lots[0]["id"]

    def duplicates(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT identity_key, COUNT(*) n, GROUP_CONCAT(id) ids FROM lot "
            "GROUP BY identity_key HAVING COUNT(*) > 1 ORDER BY n DESC"
        ).fetchall()
        return [{"identity_key": r["identity_key"], "count": r["n"],
                 "lot_ids": r["ids"].split(",")} for r in rows]

    # -------------------------------------------------------------- documents
    def _document_row(self, document_id) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM document WHERE id = ?", (document_id,)).fetchone()
        if row is None:
            raise EngineError("no_document", f"unknown document {document_id}")
        return row

    def create_document(self, doc_type, author, business_date, lines, *, reason=None,
                        idempotency_key=None, source_ref=None,
                        reverses_document_id=None) -> str:
        if doc_type not in ("receipt", "transfer", "issue", "count", "reversal"):
            raise EngineError("bad_doc_type", f"unknown document type {doc_type}")
        if not author:
            raise EngineError("no_author", "every document needs an author")
        if not business_date:
            raise EngineError("no_date", "every document needs a business date")
        parse_date(business_date)
        if idempotency_key:
            hit = self.conn.execute(
                "SELECT id, doc_type FROM document WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            if hit:
                if hit["doc_type"] != doc_type:
                    raise EngineError(
                        "idempotency_conflict",
                        "this idempotency key already belongs to a different document type",
                        {"existing_type": hit["doc_type"], "new_type": doc_type})
                return hit["id"]
        if not lines and doc_type not in ("count", "reversal"):
            raise EngineError("no_lines", "a document needs at least one line")

        doc_id = new_id("doc_")
        with transaction(self.conn):
            number = next_document_number(self.conn, doc_type, business_date)
            self.conn.execute(
                "INSERT INTO document (id,doc_type,number,business_date,created_at,author,"
                "reason,status,idempotency_key,reverses_document_id,source_ref) "
                "VALUES (?,?,?,?,?,?,?, 'draft', ?,?,?)",
                (doc_id, doc_type, number, business_date, now_utc(), author, reason,
                 idempotency_key, reverses_document_id, source_ref),
            )
            for n, line in enumerate(lines, start=1):
                norm = self._normalize_line(line)
                self.conn.execute(
                    "INSERT INTO document_line (id,document_id,line_no,item_id,lot_id,"
                    "lot_barcode,lot_production_date,lot_expiry_date,lot_supplier_id,"
                    "lot_allow_duplicate,from_location_id,to_location_id,qty,counted_qty,note) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (new_id("ln_"), doc_id, n, norm["item_id"], norm["lot_id"],
                     norm["lot_barcode"], norm["lot_production_date"], norm["lot_expiry_date"],
                     norm["lot_supplier_id"], norm["lot_allow_duplicate"],
                     norm["from_location_id"], norm["to_location_id"],
                     float(norm["qty"] or 0), norm["counted_qty"], norm["note"]),
                )
        return doc_id

    def _normalize_line(self, line: dict) -> dict:
        """Accept friendly keys: item/item_id, location/from/to, lot/lot_id."""
        item_ref = line.get("item") or line.get("item_id")
        if not item_ref:
            raise EngineError("no_item", "line is missing an item")
        item = self.item(item_ref)
        lot_id = line.get("lot_id") or line.get("lot")
        if lot_id:
            # a lot is referenced by its id; a barcode alone is not a lot
            lot = self.conn.execute("SELECT id, item_id FROM lot WHERE id = ?",
                                    (lot_id,)).fetchone()
            if lot is None:
                raise EngineError("no_lot", f"unknown lot {lot_id}")
            if lot["item_id"] != item["id"]:
                raise EngineError("bad_lot", "lot does not belong to this item",
                                  {"lot_id": lot_id, "item": item["code"]})
            lot_id = lot["id"]
        src = line.get("from_location_id") or line.get("from_location") or line.get("from")
        dst = line.get("to_location_id") or line.get("to_location") or line.get("to")
        if line.get("location"):
            dst = line["location"]
        supplier_id = line.get("lot_supplier_id") or line.get("supplier_id")
        return {
            "item_id": item["id"],
            "lot_id": lot_id,
            "lot_barcode": (line.get("lot_barcode") or line.get("barcode") or "").strip() or None,
            "lot_production_date": line.get("lot_production_date") or line.get("production_date"),
            "lot_expiry_date": line.get("lot_expiry_date") or line.get("expiry_date"),
            "lot_supplier_id": supplier_id,
            "lot_allow_duplicate": 1 if line.get("lot_allow_duplicate")
            or line.get("allow_duplicate") else 0,
            "from_location_id": self.location(src)["id"] if src else None,
            "to_location_id": self.location(dst)["id"] if dst else None,
            "qty": line.get("qty"),
            "counted_qty": line.get("counted_qty"),
            "note": line.get("note"),
        }

    def _lot_from_line(self, line, doc, *, create_if_missing=False):
        """Resolve a line's lot, creating it from its identity when allowed.

        Returns (lot_id, created). A receipt or a count may create the lot it
        names, so the document is what brings the lot into existence.
        """
        if line["lot_id"]:
            lot = self.conn.execute("SELECT * FROM lot WHERE id = ?", (line["lot_id"],)).fetchone()
            if lot is None or lot["item_id"] != line["item_id"]:
                raise EngineError("bad_lot", "lot does not belong to this item",
                                  {"line": line["line_no"], "lot_id": line["lot_id"]})
            return lot["id"], False

        barcode = (line["lot_barcode"] or "").strip()
        prod = line["lot_production_date"]
        if not barcode or not prod:
            raise EngineError(
                "no_lot",
                "line needs a lot id, or a barcode and production date to identify one",
                {"line": line["line_no"]})
        item = self.item(line["item_id"])
        exp = self.derive_expiry(item, prod, line["lot_expiry_date"])
        existing = self.lots_by_identity(barcode, prod, exp.isoformat())
        if existing and not line["lot_allow_duplicate"]:
            if len(existing) > 1:
                raise EngineError(
                    "lot_ambiguous",
                    "more than one lot carries this identity; choose one explicitly",
                    {"lots": [r["id"] for r in existing],
                     "barcode": barcode, "production": prod, "expiry": exp.isoformat()})
            return existing[0]["id"], False
        if not create_if_missing:
            raise EngineError(
                "no_lot",
                "no lot with this identity, and this document type cannot create one",
                {"barcode": barcode, "production": prod, "expiry": exp.isoformat()})
        lot_id = self.create_lot(
            item["id"], barcode, prod, exp.isoformat(),
            supplier_id=line["lot_supplier_id"],
            received_on=doc["business_date"],
            allow_duplicate=bool(line["lot_allow_duplicate"]))
        return lot_id, True

    def post_document(self, document_id) -> sqlite3.Row:
        doc = self._document_row(document_id)
        if doc["status"] == "posted":
            return doc
        if doc["status"] != "draft":
            raise EngineError("not_postable", f"document is {doc['status']}")

        with transaction(self.conn):
            # re-read under the write lock, then plan against the locked ledger
            doc = self._document_row(document_id)
            if doc["status"] != "draft":
                raise EngineError("not_postable", f"document is {doc['status']}")
            lines = self.conn.execute(
                "SELECT * FROM document_line WHERE document_id = ? ORDER BY line_no",
                (document_id,),
            ).fetchall()
            moves = []
            line_updates = []
            alerts = []
            if doc["doc_type"] == "receipt":
                moves, line_updates = self._plan_receipt(doc, lines)
            elif doc["doc_type"] == "transfer":
                moves = self._plan_transfer(doc, lines)
            elif doc["doc_type"] == "issue":
                moves, alerts = self._plan_issue(doc, lines)
            elif doc["doc_type"] == "count":
                moves, line_updates = self._plan_count(doc, lines)
            elif doc["doc_type"] == "reversal":
                moves = self._plan_reversal(doc)
            for m in moves:
                self.conn.execute(
                    "INSERT INTO stock_move (id,document_id,line_id,item_id,lot_id,"
                    "from_location_id,to_location_id,qty,moved_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (new_id("mv_"), document_id, m.get("line_id"), m["item_id"], m["lot_id"],
                     m.get("from_location_id"), m.get("to_location_id"), m["qty"], now_utc()),
                )
            if doc["doc_type"] == "count":
                self._allocate(doc, lines, moves)
            for alert in alerts:
                self.conn.execute(
                    "INSERT INTO document_alert (id,document_id,line_id,lot_id,code,message,"
                    "created_at) VALUES (?,?,?,?,?,?,?)",
                    (new_id("al_"), document_id, alert.get("line_id"), alert.get("lot_id"),
                     alert["code"], alert["message"], now_utc()))
            for line_id, values in line_updates:
                columns = ", ".join(f"{col} = ?" for col in values)
                self.conn.execute(
                    f"UPDATE document_line SET {columns} WHERE id = ?",
                    (*values.values(), line_id),
                )
            self.conn.execute(
                "UPDATE document SET status = 'posted', posted_at = ? WHERE id = ?",
                (now_utc(), document_id),
            )
            if doc["doc_type"] == "reversal":
                self.conn.execute(
                    "UPDATE document SET status = 'reversed' WHERE id = ?",
                    (doc["reverses_document_id"],),
                )
        return self._document_row(document_id)

    # ------------------------------------------------------------- plan: types
    def _available(self, lot_id, location_id, pending=None) -> float:
        row = self.conn.execute(
            "SELECT qty FROM v_lot_location WHERE lot_id = ? AND location_id = ?",
            (lot_id, location_id),
        ).fetchone()
        qty = float(row["qty"]) if row else 0.0
        if pending:
            qty -= pending.get((lot_id, location_id), 0.0)
        return qty

    def _loc(self, location_id) -> sqlite3.Row:
        if not location_id:
            raise EngineError("no_location", "line is missing a location")
        return self.location(location_id)

    def _plan_receipt(self, doc, lines):
        if not (doc["reason"] or "").strip():
            raise EngineError("no_reason", "a receipt needs a reason")
        moves, updates = [], []
        for line in lines:
            to_loc = self._loc(line["to_location_id"])
            if not to_loc["is_internal"]:
                raise EngineError("bad_location", "a receipt must land in an internal location",
                                  {"location": to_loc["code"]})
            qty = float(line["qty"])
            if qty <= 0:
                raise EngineError("bad_qty", "receipt quantity must be positive",
                                  {"line": line["line_no"]})
            lot_id, created = self._lot_from_line(line, doc, create_if_missing=True)
            if created:
                updates.append((line["id"], {"lot_id": lot_id}))
            src = line["from_location_id"]
            if src:
                src_loc = self._loc(src)
                if src_loc["is_internal"]:
                    raise EngineError("bad_location",
                                      "a receipt comes from outside the warehouse",
                                      {"from": src_loc["code"]})
            else:
                src = self.external_location_id("supplier")
            moves.append({"item_id": line["item_id"], "lot_id": lot_id,
                          "from_location_id": src, "to_location_id": to_loc["id"], "qty": qty,
                          "line_id": line["id"]})
        return moves, updates

    def _plan_transfer(self, doc, lines):
        if not (doc["reason"] or "").strip():
            raise EngineError("no_reason", "a transfer needs a reason")
        moves = []
        alerts = []
        pending: dict[tuple[str, str], float] = {}
        for line in lines:
            src = self._loc(line["from_location_id"])
            dst = self._loc(line["to_location_id"])
            # A lot-to-lot correction may hand the old units to a non-internal
            # correction location, which is what keeps the old lot at zero while
            # the corrected lot receives the same quantity.
            relabel = (line["note"] or "").startswith("to_lot:")
            if not src["is_internal"] or not (dst["is_internal"] or relabel):
                raise EngineError("bad_location", "transfers stay inside the warehouse",
                                  {"from": src["code"], "to": dst["code"]})
            if src["id"] == dst["id"]:
                raise EngineError("same_location", "transfer source and destination are the same",
                                  {"location": src["code"]})
            qty = float(line["qty"])
            if qty <= 0:
                raise EngineError("bad_qty", "transfer quantity must be positive",
                                  {"line": line["line_no"]})
            lot_id = line["lot_id"]
            if not lot_id:
                raise EngineError("no_lot", "transfer line needs a lot",
                                  {"line": line["line_no"]})
            avail = self._available(lot_id, src["id"], pending)
            if avail + 1e-9 < qty:
                raise EngineError(
                    "insufficient_stock",
                    "not enough of this lot at the source location",
                    {"lot_id": lot_id, "location": src["code"], "available": avail,
                     "requested": qty},
                )
            pending[(lot_id, src["id"])] = pending.get((lot_id, src["id"]), 0.0) + qty
            moves.append({"item_id": line["item_id"], "lot_id": lot_id,
                          "from_location_id": src["id"], "to_location_id": dst["id"],
                          "qty": qty, "line_id": line["id"]})
            # A lot-to-lot correction: the units leave the old lot for the
            # correction location and come back on the corrected lot, in the
            # same document and the same quantity. Nothing is created or lost.
            note = (line["note"] or "")
            if note.startswith("to_lot:"):
                target = note[len("to_lot:"):].strip()
                new_lot = self.conn.execute("SELECT id FROM lot WHERE id = ?",
                                            (target,)).fetchone()
                if new_lot is None:
                    raise EngineError("no_lot", "the corrected lot does not exist",
                                      {"lot_id": target})
                moves.append({"item_id": line["item_id"], "lot_id": target,
                              "from_location_id": dst["id"], "to_location_id": src["id"],
                              "qty": qty, "line_id": line["id"]})
        return moves

    def _plan_issue(self, doc, lines):
        if not doc["reason"] or doc["reason"] not in OUTBOUND_REASONS:
            raise EngineError("no_reason", "an issue needs a reason",
                              {"allowed": sorted(OUTBOUND_REASONS)})
        moves = []
        alerts = []
        pending: dict[tuple[str, str], float] = {}
        for line in lines:
            src = self._loc(line["from_location_id"])
            dst = self._loc(line["to_location_id"])
            if not src["is_internal"]:
                raise EngineError("bad_location", "an issue leaves an internal location",
                                  {"from": src["code"]})
            if dst["is_internal"]:
                raise EngineError("bad_location", "an issue goes to a non-internal destination",
                                  {"to": dst["code"]})
            qty = float(line["qty"])
            if qty <= 0:
                raise EngineError("bad_qty", "issue quantity must be positive",
                                  {"line": line["line_no"]})
            lot = self.conn.execute("SELECT * FROM lot WHERE id = ?", (line["lot_id"],)).fetchone()
            if lot is None:
                raise EngineError("no_lot", "issue line needs a lot", {"line": line["line_no"]})
            if doc["reason"] == "sale":
                alerts.extend(self._sellability_alerts(lot, doc["business_date"],
                                                       line_id=line["id"]))
            avail = self._available(lot["id"], src["id"], pending)
            if avail + 1e-9 < qty:
                raise EngineError(
                    "insufficient_stock",
                    "not enough of this lot at the source location",
                    {"lot_id": lot["id"], "location": src["code"], "available": avail,
                     "requested": qty},
                )
            pending[(lot["id"], src["id"])] = pending.get((lot["id"], src["id"]), 0.0) + qty
            moves.append({"item_id": line["item_id"], "lot_id": lot["id"],
                          "from_location_id": src["id"], "to_location_id": dst["id"],
                          "qty": qty, "line_id": line["id"]})
        return moves, alerts

    def _allocate(self, doc, lines, moves) -> None:
        """The first count on a product turns its Odoo total into lot stock."""
        for line in lines:
            pool = self.conn.execute("SELECT * FROM item_stock WHERE item_id = ?",
                                     (line["item_id"],)).fetchone()
            if pool is None or pool["qty"] <= 0:
                continue
            # A count line may name its lot by barcode and dates, in which case
            # the lot is created while posting and only the moves carry its id.
            by_lot: dict[str, float] = {}
            for m in moves:
                if m.get("line_id") != line["id"] or not m.get("to_location_id"):
                    continue
                by_lot[m["lot_id"]] = by_lot.get(m["lot_id"], 0.0) + m["qty"]
            added = sum(by_lot.values())
            if added <= 0:
                continue
            take = min(added, pool["qty"])
            self.conn.execute("UPDATE item_stock SET qty = qty - ? WHERE item_id = ?",
                              (take, line["item_id"]))
            left = take
            for lot_id, qty in by_lot.items():
                portion = min(qty, left)
                if portion <= 0:
                    continue
                self.conn.execute(
                    "INSERT INTO allocation (id,document_id,item_id,lot_id,qty,created_at) "
                    "VALUES (?,?,?,?,?,?)",
                    (new_id("alc_"), doc["id"], line["item_id"], lot_id, portion, now_utc()))
                left -= portion

    def unallocated(self, item_id) -> float:
        row = self.conn.execute("SELECT qty FROM item_stock WHERE item_id = ?",
                                (item_id,)).fetchone()
        return float(row["qty"]) if row else 0.0

    def _sellability_alerts(self, lot, business_date: str, line_id=None) -> list[dict]:
        """Selling a lot past its dates is allowed; the operator sees why."""
        day = parse_date(business_date)
        exp = parse_date(lot["expiry_date"])
        alerts = []
        if exp < day:
            alerts.append({"code": "lot_expired", "lot_id": lot["id"], "line_id": line_id,
                           "message": f"expired {lot['expiry_date']}"})
            return alerts
        snap = loads(lot["policy_snapshot"] or "{}")
        min_remaining = snap.get("min_remaining_days") or 0
        if min_remaining and (exp - day).days < min_remaining:
            alerts.append({"code": "short_remaining_life", "lot_id": lot["id"],
                           "line_id": line_id,
                           "message": f"{(exp - day).days} days left, policy wants {min_remaining}"})
        return alerts

    def _plan_count(self, doc, lines):
        if not (doc["reason"] or "").strip():
            raise EngineError("no_reason", "a count needs a reason")
        moves = []
        updates = []
        pending: dict[tuple[str, str], float] = {}
        for line in lines:
            loc = self._loc(line["to_location_id"] or line["from_location_id"])
            if not loc["is_internal"]:
                raise EngineError("bad_location", "counts happen inside the warehouse",
                                  {"location": loc["code"]})
            lot_id, created = self._lot_from_line(line, doc, create_if_missing=True)
            counted = line["counted_qty"]
            if counted is None:
                raise EngineError("no_count", "count line needs counted_qty",
                                  {"line": line["line_no"]})
            counted = float(counted)
            if counted < 0:
                raise EngineError("bad_qty", "counted quantity cannot be negative",
                                  {"line": line["line_no"]})
            system = self._available(lot_id, loc["id"], pending)
            delta = counted - system
            values = {"counted_qty": counted, "system_qty": system, "qty": delta}
            if created:
                values["lot_id"] = lot_id
            updates.append((line["id"], values))
            if abs(delta) < 1e-9:
                continue
            if delta > 0:
                moves.append({"item_id": line["item_id"], "lot_id": lot_id,
                              "from_location_id": self.adjustment_location_id(),
                              "to_location_id": loc["id"], "qty": delta,
                              "line_id": line["id"]})
            else:
                moves.append({"item_id": line["item_id"], "lot_id": lot_id,
                              "from_location_id": loc["id"],
                              "to_location_id": self.adjustment_location_id(),
                              "qty": -delta, "line_id": line["id"]})
            pending[(lot_id, loc["id"])] = pending.get((lot_id, loc["id"]), 0.0) + delta
        return moves, updates

    def _plan_reversal(self, doc):
        if not (doc["reason"] or "").strip():
            raise EngineError("no_reason", "a reversal needs a reason")
        original = self._document_row(doc["reverses_document_id"])
        if original["status"] != "posted":
            raise EngineError("not_reversible",
                              "only a posted document can be reversed",
                              {"document": original["number"], "status": original["status"]})
        if original["doc_type"] == "reversal":
            raise EngineError("not_reversible", "a reversal cannot itself be reversed")
        moves = self.conn.execute(
            "SELECT * FROM stock_move WHERE document_id = ? ORDER BY id", (original["id"],)
        ).fetchall()
        if not moves:
            raise EngineError("not_reversible", "the document moved no stock")
        inverse = []
        pending: dict[tuple[str, str], float] = {}
        for m in moves:
            # The inverse move takes stock out of wherever the original put it.
            # Only an internal location holds real stock; the supplier or the
            # customer side of a move is the outside world and cannot run out.
            src_is_internal = False
            if m["to_location_id"]:
                src_is_internal = bool(self.location(m["to_location_id"])["is_internal"])
            if src_is_internal:
                key = (m["lot_id"], m["to_location_id"])
                avail = self._available(m["lot_id"], m["to_location_id"], pending)
                if avail + 1e-9 < m["qty"]:
                    raise EngineError(
                        "reversal_would_go_negative",
                        "stock from this document has already moved on; reverse the later "
                        "documents first",
                        {"document": original["number"], "lot_id": m["lot_id"],
                         "location_id": m["to_location_id"], "available": avail,
                         "needed": m["qty"]},
                    )
                pending[key] = pending.get(key, 0.0) + m["qty"]
            inverse.append({
                "item_id": m["item_id"], "lot_id": m["lot_id"],
                "from_location_id": m["to_location_id"],
                "to_location_id": m["from_location_id"],
                "qty": m["qty"], "line_id": None,
            })
        return inverse

    def external_location_id(self, kind: str) -> str:
        codes = {"supplier": ("SUPPLIER", "Suppliers (external)"),
                 "customer": ("CUSTOMER", "Customers (external)"),
                 "scrap": ("SCRAP-EXT", "Scrap (external)")}
        code, name = codes[kind]
        row = self.conn.execute("SELECT id FROM location WHERE code = ?", (code,)).fetchone()
        if row:
            return row["id"]
        return self.add_location(code, kind, name=name)

    def _discard_draft(self, document_id) -> None:
        """A document that failed to post leaves nothing behind, number included."""
        doc = self._document_row(document_id)
        if doc["status"] != "draft":
            return
        with transaction(self.conn):
            self.conn.execute("DELETE FROM document_line WHERE document_id = ?", (document_id,))
            self.conn.execute("DELETE FROM document WHERE id = ?", (document_id,))
            year = doc["business_date"][:4]
            seq = int(doc["number"].rsplit("-", 1)[1])
            row = self.conn.execute(
                "SELECT next_no FROM doc_sequence WHERE doc_type = ? AND year = ?",
                (doc["doc_type"], year)).fetchone()
            if row and row["next_no"] == seq + 1:
                self.conn.execute(
                    "UPDATE doc_sequence SET next_no = ? WHERE doc_type = ? AND year = ?",
                    (seq, doc["doc_type"], year))

    def _post_or_cleanup(self, document_id, post: bool) -> sqlite3.Row:
        if not post:
            return self._document_row(document_id)
        try:
            return self.post_document(document_id)
        except Exception:
            self._discard_draft(document_id)
            raise

    def adjustment_location_id(self) -> str:
        row = self.conn.execute("SELECT id FROM location WHERE kind = 'adjustment' LIMIT 1").fetchone()
        if row is None:
            return self.add_location("ADJ", "adjustment", name="Count adjustment")
        return row["id"]

    # ----------------------------------------------------------- convenience
    def receive(self, author, business_date, lines, *, reason=None, idempotency_key=None,
                source_ref=None, post=True) -> sqlite3.Row:
        """A receipt that creates its lots while posting.

        Each line may carry lot_id, or barcode + production_date (+ expiry_date,
        supplier_id). A lot is reused when its identity already exists, unless
        allow_duplicate is set. Nothing exists until the document is posted.
        """
        if idempotency_key:
            hit = self.conn.execute("SELECT id FROM document WHERE idempotency_key = ?",
                                    (idempotency_key,)).fetchone()
            if hit:
                return self.post_document(hit["id"])
        resolved = []
        for line in lines:
            line = dict(line)
            if float(line.get("qty") or 0) <= 0:
                raise EngineError("bad_qty", "receipt quantity must be positive")
            dest = self.location(line.get("to") or line.get("to_location")
                                 or line.get("location") or "")
            if not dest["is_internal"]:
                raise EngineError("bad_location", "a receipt must land in an internal location",
                                  {"location": dest["code"]})
            item = self.item(line.get("item") or line.get("item_id"))
            if not line.get("lot_id"):
                line["barcode"] = line.get("barcode") or item["code"]
                if not line.get("production_date"):
                    raise EngineError("no_lot", "receipt line needs a lot or a production date")
                # the expiry is derived now so the line records the identity it
                # will post; the lot itself is created at posting
                line["expiry_date"] = self.derive_expiry(
                    item, line["production_date"], line.get("expiry_date"),
                    line.get("policy_id")).isoformat()
            resolved.append(line)
        doc_id = self.create_document("receipt", author, business_date, resolved,
                                      reason=reason, idempotency_key=idempotency_key,
                                      source_ref=source_ref)
        return self._post_or_cleanup(doc_id, post)

    def receipt(self, author, business_date, lines, *, reason=None, idempotency_key=None,
                source_ref=None, post=True) -> sqlite3.Row:
        doc_id = self.create_document("receipt", author, business_date, lines,
                                      reason=reason, idempotency_key=idempotency_key,
                                      source_ref=source_ref)
        return self._post_or_cleanup(doc_id, post)

    def transfer(self, author, business_date, lines, *, reason=None, idempotency_key=None,
                 source_ref=None, post=True) -> sqlite3.Row:
        doc_id = self.create_document("transfer", author, business_date, lines,
                                      reason=reason, idempotency_key=idempotency_key,
                                      source_ref=source_ref)
        return self._post_or_cleanup(doc_id, post)

    def issue(self, author, business_date, lines, *, reason, idempotency_key=None,
              source_ref=None, post=True) -> sqlite3.Row:
        doc_id = self.create_document("issue", author, business_date, lines,
                                      reason=reason, idempotency_key=idempotency_key,
                                      source_ref=source_ref)
        return self._post_or_cleanup(doc_id, post)

    def count(self, author, business_date, lines, *, reason=None, idempotency_key=None,
              post=True) -> sqlite3.Row:
        doc_id = self.create_document("count", author, business_date, lines,
                                      reason=reason, idempotency_key=idempotency_key)
        return self._post_or_cleanup(doc_id, post)

    def reverse(self, document_id, author, business_date, *, reason, post=True) -> sqlite3.Row:
        doc_id = self.create_document("reversal", author, business_date, [],
                                      reason=reason, reverses_document_id=document_id)
        return self._post_or_cleanup(doc_id, post)


"""Read side: balances, scan, expiry and supplier-return worklists."""

import json
from datetime import timedelta



def register_fields(lot, balances: dict | None = None, supplier_name=None) -> dict:
    """What the register page shows beside a lot, exactly as people read it.

    The register's own words win when the lot came from the register. A lot
    created by a receipt or a count has no register text, so the engine falls
    back to what it knows: the location holding the most units, the linked
    supplier, and the policy in words.
    """
    balances = balances or {}
    location = lot["register_location"] if "register_location" in lot.keys() else None
    if not location and balances:
        location = max(balances.items(), key=lambda kv: kv[1])[0]
    supplier = (lot["vendor_text"] if "vendor_text" in lot.keys() else None) or supplier_name
    text = lot["policy_text"] if "policy_text" in lot.keys() else None
    if not text:
        snap = {}
        try:
            snap = json.loads(lot["policy_snapshot"] or "{}")
        except (ValueError, TypeError):
            snap = {}
        days = snap.get("return_window_days")
        basis = snap.get("return_basis")
        if days:
            suffix = {"expiry": " EXP", "production": " from production",
                      "received": " from receipt"}.get(basis, "")
            text = f"{days} Days{suffix}"
    return {"location": location, "supplier": supplier, "policy_text": text}


class Queries:
    def __init__(self, conn):
        self.conn = conn

    # -------------------------------------------------------------- balances
    def lot_balance(self, lot_id) -> dict[str, float]:
        rows = self.conn.execute(
            "SELECT l.code, b.qty FROM v_lot_location b JOIN location l ON l.id = b.location_id "
            "WHERE b.lot_id = ? AND l.is_internal = 1 ORDER BY l.code",
            (lot_id,),
        ).fetchall()
        return {r["code"]: r["qty"] for r in rows}

    def lot_total(self, lot_id):
        """The lot's on-hand quantity, or None when nothing is posted against it.

        None is not zero: a lot nobody counted has no quantity at all, and a lot
        whose only document was reversed is back to having none.
        """
        row = self.conn.execute("SELECT qty FROM v_lot_total WHERE lot_id = ?", (lot_id,)).fetchone()
        return float(row["qty"]) if row else None

    def item_total(self, item_ref) -> float:
        item = self.conn.execute("SELECT id, code FROM item WHERE code = ? OR id = ?",
                                 (item_ref, item_ref)).fetchone()
        if item is None:
            raise EngineError("no_item", f"unknown item {item_ref}")
        row = self.conn.execute("SELECT qty FROM v_item_total WHERE item_id = ?",
                                (item["id"],)).fetchone()
        return float(row["qty"]) if row else 0.0

    def balances(self, *, item=None, location=None, include_zero=False) -> list[dict]:
        sql = ("SELECT i.code AS item, i.name AS item_name, l.barcode, l.id AS lot_id, "
               "l.production_date, l.expiry_date, l.return_due_date, loc.code AS location, "
               "b.qty, (l.duplicate_of IS NOT NULL) AS is_duplicate "
               "FROM v_lot_location b JOIN lot l ON l.id = b.lot_id "
               "JOIN item i ON i.id = l.item_id JOIN location loc ON loc.id = b.location_id "
               "WHERE loc.is_internal = 1")
        where, args = [], []
        if item:
            where.append("(i.code = ? OR i.id = ?)")
            args += [item, item]
        if location:
            where.append("(loc.code = ? OR loc.id = ?)")
            args += [location, location]
        if not include_zero:
            where.append("b.qty <> 0")
        if where:
            sql += " AND " + " AND ".join(where)
        sql += " ORDER BY i.code, l.expiry_date, loc.code"
        return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    # ------------------------------------------------------------------ scan
    def scan(self, barcode, as_of: str | None = None) -> dict:
        """What the phone shows after a scan: item, its lots, quantities, dates."""
        barcode = (barcode or "").strip()
        item = self.conn.execute(
            "SELECT i.* FROM item_barcode b JOIN item i ON i.id = b.item_id WHERE b.barcode = ?",
            (barcode,),
        ).fetchone()
        lots = self.conn.execute(
            "SELECT * FROM lot WHERE barcode = ? ORDER BY expiry_date, production_date",
            (barcode,),
        ).fetchall()
        if item is None and not lots:
            return {"barcode": barcode, "found": False, "item": None, "lots": []}
        out = []
        today = parse_date(as_of) if as_of else None
        for lot in lots:
            qty = self.lot_total(lot["id"])
            days_left = (parse_date(lot["expiry_date"]) - today).days if today else None
            places = self.lot_balance(lot["id"])
            extra = register_fields(lot, places)
            out.append({
                "lot_id": lot["id"],
                "barcode": lot["barcode"],
                "production_date": lot["production_date"],
                "expiry_date": lot["expiry_date"],
                "return_due_date": lot["return_due_date"],
                "location": extra["location"],
                "supplier": extra["supplier"],
                "policy_text": extra["policy_text"],
                "qty": qty,
                "days_to_expiry": days_left,
                "expired": (days_left is not None and days_left < 0),
                "duplicate": lot["duplicate_of"] is not None,
                "locations": self.lot_balance(lot["id"]),
            })
        return {
            "barcode": barcode,
            "found": True,
            "item": dict(item) if item else None,
            "lots": out,
            "duplicate_count": sum(1 for x in out if x["duplicate"]),
        }

    def product_view(self, barcode: str) -> dict:
        """A product as the phone shows it: the Odoo total, the register lots.

        Before the first count the total is unallocated: no per-lot quantity is
        invented. After it, each lot shows what the count put on it and the
        rest of the total stays unallocated until it is counted too.
        """
        barcode = (barcode or "").strip()
        item = self.conn.execute("SELECT * FROM item WHERE code = ?", (barcode,)).fetchone()
        if item is not None:
            lots = self.conn.execute(
                "SELECT * FROM lot WHERE item_id = ? ORDER BY expiry_date, production_date",
                (item["id"],)).fetchall()
        else:
            lots = self.conn.execute(
                "SELECT * FROM lot WHERE barcode = ? ORDER BY expiry_date, production_date",
                (barcode,)).fetchall()
        if item is None and not lots:
            return {"found": False, "barcode": barcode}
        item_id = item["id"] if item else (lots[0]["item_id"] if lots else None)
        pool = self.conn.execute("SELECT * FROM item_stock WHERE item_id = ?",
                                 (item_id,)).fetchone()
        unallocated = float(pool["qty"]) if pool else 0.0
        allocations = self.conn.execute(
            "SELECT lot_id, SUM(qty) qty FROM allocation WHERE item_id = ? GROUP BY lot_id",
            (item_id,)).fetchall()
        allocated_by_lot = {r["lot_id"]: float(r["qty"]) for r in allocations}
        lot_rows = []
        allocated_total = 0.0
        for lot in lots:
            qty = self.lot_total(lot["id"])
            allocated_total += qty or 0
            places = self.lot_balance(lot["id"])
            extra = register_fields(lot, places)
            lot_rows.append({
                "lot_id": lot["id"], "barcode": lot["barcode"],
                "production_date": lot["production_date"],
                "expiry_date": lot["expiry_date"],
                "return_due_date": lot["return_due_date"],
                "location": extra["location"], "supplier": extra["supplier"],
                "policy_text": extra["policy_text"],
                "qty": qty,
                "allocated": allocated_by_lot.get(lot["id"], 0.0),
                "duplicate": lot["duplicate_of"] is not None,
                "locations": self.lot_balance(lot["id"]),
            })
        return {
            "found": True,
            "barcode": barcode,
            "item": dict(item) if item else None,
            "lots": lot_rows,
            "unallocated": unallocated,
            "allocated_total": allocated_total,
            "total": unallocated + allocated_total,
            "counted": allocated_total > 0 or unallocated <= 0,
            "source": dict(pool) if pool else None,
        }

    # ------------------------------------------------------------------ FEFO
    def fefo(self, item_ref, location=None) -> list[dict]:
        """Lots with stock, soonest expiry first: what to pick before anything else."""
        item = self.conn.execute("SELECT id, code FROM item WHERE code = ? OR id = ?",
                                 (item_ref, item_ref)).fetchone()
        if item is None:
            raise EngineError("no_item", f"unknown item {item_ref}")
        sql = ("SELECT l.id AS lot_id, l.barcode, l.production_date, l.expiry_date, "
               "l.return_due_date, loc.code AS location, b.qty, "
               "(l.duplicate_of IS NOT NULL) AS is_duplicate "
               "FROM v_lot_location b JOIN lot l ON l.id = b.lot_id "
               "JOIN location loc ON loc.id = b.location_id "
               "WHERE l.item_id = ? AND b.qty > 0")
        args = [item["id"]]
        if location:
            sql += " AND (loc.code = ? OR loc.id = ?)"
            args += [location, location]
        sql += " ORDER BY l.expiry_date, l.production_date, loc.code"
        return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    # ------------------------------------------------------- expiry / returns
    def returns_due(self, start: str, end: str, *, min_qty: float = 0.0) -> list[dict]:
        """Lots whose supplier return window closes between start and end."""
        rows = self.conn.execute(
            "SELECT l.id AS lot_id, i.code AS item, i.name AS item_name, l.barcode, "
            "l.production_date, l.expiry_date, l.return_due_date, t.qty, "
            "(SELECT COUNT(*) FROM stock_move m WHERE m.lot_id = l.id) AS move_count "
            "FROM lot l JOIN item i ON i.id = l.item_id "
            "LEFT JOIN v_lot_total t ON t.lot_id = l.id "
            "WHERE l.return_due_date BETWEEN ? AND ? "
            "AND (t.qty > ? OR (t.qty IS NULL AND move_count = 0)) "
            "ORDER BY l.return_due_date, i.code",
            (start, end, min_qty),
        ).fetchall()
        return [dict(r) for r in rows]

    def must_return_this_week(self, as_of: str, days: int = 7) -> dict:
        day = parse_date(as_of)
        week_end = (day + timedelta(days=days)).isoformat()
        overdue = self.conn.execute(
            "SELECT l.id AS lot_id, i.code AS item, i.name AS item_name, l.barcode, "
            "l.return_due_date, t.qty, "
            "(SELECT COUNT(*) FROM stock_move m WHERE m.lot_id = l.id) AS move_count "
            "FROM lot l JOIN item i ON i.id = l.item_id "
            "LEFT JOIN v_lot_total t ON t.lot_id = l.id "
            "WHERE l.return_due_date < ? AND (t.qty > 0 OR (t.qty IS NULL AND move_count = 0)) "
            "ORDER BY l.return_due_date",
            (as_of,),
        ).fetchall()
        due = self.returns_due(as_of, week_end)
        return {"as_of": as_of, "through": week_end,
                "due_this_week": [dict(r) for r in due],
                "overdue": [dict(r) for r in overdue],
                "units_due": sum(r["qty"] or 0 for r in due),
                "units_overdue": sum(r["qty"] or 0 for r in overdue),
                "counted_due": sum(1 for r in due if r["qty"] is not None),
                "counted_overdue": sum(1 for r in overdue if r["qty"] is not None)}

    def expiring(self, as_of: str, within_days: int = 30) -> list[dict]:
        day = parse_date(as_of)
        end = (day + timedelta(days=within_days)).isoformat()
        rows = self.conn.execute(
            "SELECT l.id AS lot_id, i.code AS item, i.name AS item_name, l.barcode, "
            "l.production_date, l.expiry_date, l.return_due_date, t.qty, "
            "(julianday(l.expiry_date) - julianday(?)) AS days_left, "
            "(SELECT COUNT(*) FROM stock_move m WHERE m.lot_id = l.id) AS move_count "
            "FROM lot l JOIN item i ON i.id = l.item_id "
            "LEFT JOIN v_lot_total t ON t.lot_id = l.id "
            "WHERE l.expiry_date <= ? AND (t.qty > 0 OR (t.qty IS NULL AND move_count = 0)) "
            "ORDER BY l.expiry_date",
            (as_of, end),
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------- documents
    def document(self, document_id_or_number) -> dict:
        doc = self.conn.execute(
            "SELECT * FROM document WHERE id = ? OR number = ?",
            (document_id_or_number, document_id_or_number),
        ).fetchone()
        if doc is None:
            raise EngineError("no_document", f"unknown document {document_id_or_number}")
        lines = self.conn.execute(
            "SELECT * FROM document_line WHERE document_id = ? ORDER BY line_no", (doc["id"],)
        ).fetchall()
        moves = self.conn.execute(
            "SELECT * FROM stock_move WHERE document_id = ? ORDER BY moved_at", (doc["id"],)
        ).fetchall()
        return {"document": dict(doc), "lines": [dict(r) for r in lines],
                "moves": [dict(r) for r in moves]}

    def documents(self, *, doc_type=None, day=None, limit=50) -> list[dict]:
        sql = "SELECT * FROM document"
        where, args = [], []
        if doc_type:
            where.append("doc_type = ?")
            args.append(doc_type)
        if day:
            where.append("business_date = ?")
            args.append(day)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY business_date DESC, number DESC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def lot_movements(self, lot_id) -> list[dict]:
        rows = self.conn.execute(
            "SELECT m.moved_at, d.number, d.doc_type, d.author, d.reason, "
            "f.code AS from_location, t.code AS to_location, m.qty "
            "FROM stock_move m JOIN document d ON d.id = m.document_id "
            "LEFT JOIN location f ON f.id = m.from_location_id "
            "LEFT JOIN location t ON t.id = m.to_location_id "
            "WHERE m.lot_id = ? ORDER BY m.moved_at, m.rowid",
            (lot_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    # ----------------------------------------------------------------- alerts
    def alerts(self, limit: int = 200) -> list[dict]:
        """What an operator should see: posted documents that carried a warning."""
        rows = self.conn.execute(
            "SELECT a.code, a.message, a.created_at, d.number, d.doc_type, d.author, "
            "l.barcode, l.expiry_date, i.code AS item, i.name AS item_name "
            "FROM document_alert a JOIN document d ON d.id = a.document_id "
            "JOIN lot l ON l.id = a.lot_id JOIN item i ON i.id = l.item_id "
            "ORDER BY a.created_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def alert_counts(self) -> dict:
        row = self.conn.execute(
            "SELECT COUNT(*) total, SUM(code = 'lot_expired') expired, "
            "SUM(code = 'short_remaining_life') short_life FROM document_alert").fetchone()
        return {"total": row["total"] or 0, "expired": row["expired"] or 0,
                "short_life": row["short_life"] or 0}

    # --------------------------------------------------------------- integrity
    def ledger_check(self) -> dict:
        """Independent checks over the ledger. Empty lists mean clean."""
        negative = self.conn.execute(
            "SELECT b.lot_id, l.code, b.qty FROM v_lot_location b "
            "JOIN location l ON l.id = b.location_id "
            "WHERE b.qty < 0 AND l.is_internal = 1"
        ).fetchall()
        orphan_moves = self.conn.execute(
            "SELECT m.id FROM stock_move m LEFT JOIN document d ON d.id = m.document_id "
            "WHERE d.id IS NULL"
        ).fetchall()
        draft_moves = self.conn.execute(
            "SELECT m.id FROM stock_move m JOIN document d ON d.id = m.document_id "
            "WHERE d.status = 'draft'"
        ).fetchall()
        bad_status = self.conn.execute(
            "SELECT id, number FROM document WHERE status = 'posted' AND posted_at IS NULL"
        ).fetchall()
        reversed_without_reversal = self.conn.execute(
            "SELECT d.id, d.number FROM document d WHERE d.status = 'reversed' "
            "AND NOT EXISTS (SELECT 1 FROM document r WHERE r.reverses_document_id = d.id "
            "AND r.status = 'posted')"
        ).fetchall()
        zero_move = self.conn.execute("SELECT id FROM stock_move WHERE qty <= 0").fetchall()
        duplicates = self.conn.execute(
            "SELECT identity_key, COUNT(*) n FROM lot GROUP BY identity_key HAVING COUNT(*) > 1"
        ).fetchall()
        return {
            "negative_balances": [dict(r) for r in negative],
            "moves_without_document": [r["id"] for r in orphan_moves],
            "moves_on_draft_documents": [r["id"] for r in draft_moves],
            "posted_without_time": [r["number"] for r in bad_status],
            "reversed_without_reversal_document": [r["number"] for r in reversed_without_reversal],
            "non_positive_moves": [r["id"] for r in zero_move],
            "duplicate_lot_identities": [dict(r) for r in duplicates],
            "ok": not (negative or orphan_moves or draft_moves or bad_status
                       or reversed_without_reversal or zero_move),
        }


"""What is on order and what is incoming, pushed by the publisher.

The deployed site cannot reach Odoo (no working key on that service), so the
publisher reads Odoo read-only and posts the answer here. The engine keeps the
payload whole and serves it back with the same freshness language as the
register and the stock: imported_at, age_minutes, stale_after_minutes, stale.
"""

import json


PURCHASE_KEYS = ("purchaseOrders", "purchase_orders", "onOrder", "on_order",
                 "openPurchaseOrders")
RECEIPT_KEYS = ("receipts", "openReceipts", "incoming")
PRICE_KEYS = ("vendorPrices", "vendor_prices", "supplierPrices", "supplier_prices",
              "priceList")
PRODUCT_KEYS = ("products", "productDetails")
STOCK_KEYS = ("stock", "shelf")


def _first(body: dict, keys, default):
    for key in keys:
        if key in body and body[key] is not None:
            return body[key]
    return default


def on_order_state(db_path: str) -> dict | None:
    """The stored document, straight from the table."""
    conn = connect(db_path)
    try:
        row = conn.execute("SELECT * FROM on_order_state WHERE id = 1").fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def describe_on_order(db_path: str) -> dict | None:
    """The block the site reads: the payload plus how old it is."""
    row = on_order_state(db_path)
    if not row:
        return None
    try:
        payload = json.loads(row.get("payload") or "{}")
    except (TypeError, ValueError):
        payload = {}
    freshness = describe_register({"imported_at": row.get("imported_at")}) or {}
    out = {
        "source": row.get("source"),
        "imported_at": row.get("imported_at"),
        "stale_after_minutes": freshness.get("stale_after_minutes"),
        "age_minutes": freshness.get("age_minutes"),
        "stale": freshness.get("stale", True),
        "counts": payload.get("counts") or {},
    }
    out["purchaseOrders"] = payload.get("purchaseOrders") or []
    out["receipts"] = payload.get("receipts") or []
    out["vendorPrices"] = payload.get("vendorPrices") or {}
    out["products"] = payload.get("products") or {}
    out["stock"] = payload.get("stock") or {}
    return out


def apply_on_order_snapshot(db_path: str, body: dict, source: str | None = None,
                            read_at: str | None = None) -> dict:
    """Store one read of Odoo's purchase side, whole.

    Nothing here touches stock or lots: this document is a read-only view of what
    Odoo says is coming, and the site shows it as such.
    """
    orders = _first(body, PURCHASE_KEYS, None)
    receipts = _first(body, RECEIPT_KEYS, None)
    prices = _first(body, PRICE_KEYS, None)
    products = _first(body, PRODUCT_KEYS, None)
    stock = _first(body, STOCK_KEYS, None)
    if orders is None and receipts is None and prices is None and products is None:
        raise ValueError("the payload carries no purchase orders, receipts or vendor prices")
    if orders is None:
        orders = []
    if receipts is None:
        receipts = []
    if prices is None:
        prices = {}
    if not isinstance(orders, list):
        raise ValueError("purchaseOrders must be a list")
    if not isinstance(receipts, list):
        raise ValueError("receipts must be a list")
    if not isinstance(prices, dict):
        raise ValueError("vendorPrices must be a map keyed by barcode")
    if products is None:
        products = {}
    if stock is None:
        stock = {}
    if not isinstance(products, dict):
        raise ValueError("products must be a map keyed by barcode")
    if not isinstance(stock, dict):
        raise ValueError("stock must be an object")
    imported_at = read_at or body.get("read_at") or now_utc()
    payload = {
        "purchaseOrders": orders,
        "receipts": receipts,
        "vendorPrices": prices,
        "products": products,
        "stock": stock,
        "counts": {
            "purchase_orders": len(orders),
            "purchase_order_lines": sum(len(o.get("lines") or []) for o in orders
                                        if isinstance(o, dict)),
            "receipts": len(receipts),
            "receipt_lines": sum(len(r.get("lines") or []) for r in receipts
                                 if isinstance(r, dict)),
            "vendor_price_products": len(prices),
            "products": len(products),
            "products_with_units": (stock or {}).get("products_with_units") or 0,
        },
    }
    conn = connect(db_path)
    try:
        conn.execute(
            "INSERT INTO on_order_state (id, imported_at, source, payload, note) "
            "VALUES (1,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
            "imported_at = excluded.imported_at, source = excluded.source, "
            "payload = excluded.payload, note = excluded.note",
            (imported_at, source or str(body.get("source") or "Odoo purchase"),
             json.dumps(payload, ensure_ascii=False), body.get("note")))
        conn.commit()
    finally:
        conn.close()
    return {"imported_at": imported_at, **payload["counts"], "stored": True}


"""The engine's HTTP contract for the MADFC site.

JSON in, JSON out, the token in a header, no cookies and no HTML. The site
calls these server-side from its Render service, so nothing here redirects and
nothing here calls back into the site.

    GET  /api/v1/health
    GET  /api/v1/scan?barcode=
    GET  /api/v1/item?barcode=            (or ?q= for a name search)
    GET  /api/v1/alerts?within_days=7
    GET  /api/v1/documents?limit=20&type=issue
    GET  /api/v1/lot/<lot_id>
    POST /api/v1/receive
    POST /api/v1/issue
    POST /api/v1/count
    POST /api/v1/correct

Every write takes an Idempotency-Key header. Replaying a key returns the
document that key already produced, marked replayed, instead of posting twice.
Errors are {"error": code, "message": text} with a 4xx status.
"""

import base64
import hmac
import json
import os
import threading
import urllib.parse


MAX_BODY = 8 << 20   # a full register snapshot is a couple of megabytes

# One snapshot apply at a time. On 2026-12-30 07:52 a second apply started while
# the first was still writing and the two interleaved on the same file, replacing
# every lot. A second apply now waits its turn, and says so if it waits too long.
_APPLY_LOCK = threading.Lock()
APPLY_WAIT_SECONDS = {"register": 120.0, "stock": 60.0, "on_order": 60.0}


def _tokens_from_env() -> dict:
    """MADFC_API_TOKENS holds "name:token" pairs, comma separated.

    One entry per caller, so a preview instance can be cut off by deleting its
    entry and redeploying without touching anyone else's token.
    """
    out = {}
    raw = os.environ.get("MADFC_API_TOKENS", "")
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        name, _, value = part.partition(":")
        name, value = name.strip(), value.strip()
        if name and value:
            out[name] = value
    single = os.environ.get("MADFC_API_TOKEN", "").strip()
    if single and "default" not in out:
        out.setdefault("live", single)
    return out


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, detail=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.detail = detail


def _num(value, field, *, required=True, default=None):
    if value is None or value == "":
        if required:
            raise ApiError(400, "missing_field", f"{field} is required")
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ApiError(400, "bad_value", f"{field} must be a number")


def _text(body, field, *, required=True, default=None):
    value = body.get(field)
    if value is None or str(value).strip() == "":
        if required:
            raise ApiError(400, "missing_field", f"{field} is required")
        return default
    return str(value).strip()


def _decorate(row: dict, today: str) -> dict:
    """Add the two things a reader needs and cannot compute: the lot key and the days left."""
    out = dict(row)
    out["identity_key"] = f"{row.get('barcode')}|{row.get('production_date')}|{row.get('expiry_date')}"
    for field, label in (("return_due_date", "days_to_return"),
                         ("expiry_date", "days_to_expiry")):
        value = row.get(field)
        if value:
            try:
                out[label] = (parse_date(value) - parse_date(today)).days
            except ValueError:
                out[label] = None
    return out


def _item_code(conn, value: str) -> str:
    """Accept either the item code or one of its barcodes."""
    value = (value or "").strip()
    row = conn.execute("SELECT i.code FROM item i WHERE i.code = ?", (value,)).fetchone()
    if row:
        return row["code"]
    row = conn.execute(
        "SELECT i.code FROM item_barcode b JOIN item i ON i.id = b.item_id "
        "WHERE b.barcode = ?", (value,)).fetchone()
    return row["code"] if row else value


class Api:
    """Read and write endpoints over one database file."""

    def __init__(self, db_path: str, token: str | None = None, today=local_today,
                 tokens: dict | None = None):
        self.db_path = db_path
        self.token = token if token is not None else os.environ.get("MADFC_API_TOKEN", "")
        self.tokens = tokens if tokens is not None else _tokens_from_env()
        if token is not None and not tokens:
            self.tokens = {"default": token} if token else {}
        self.today = today

    # ------------------------------------------------------------------ entry
    def handle(self, method: str, path: str, query: dict, headers: dict,
               raw_body: bytes = b"") -> tuple[int, dict]:
        try:
            self._authorize(headers)
            return self._route(method, path, query, headers, raw_body)
        except ApiError as exc:
            payload = {"error": exc.code, "message": exc.message}
            if exc.detail is not None:
                payload["detail"] = exc.detail
            return exc.status, payload
        except EngineError as exc:
            payload = {"error": exc.code, "message": exc.message}
            if getattr(exc, "detail", None) is not None:
                payload["detail"] = exc.detail
            return 400, payload
        except ValueError as exc:
            return 400, {"error": "bad_value", "message": str(exc)}

    def _authorize(self, headers: dict) -> str:
        """Any configured token opens the API; each has a name so one can be revoked alone."""
        if not self.tokens:
            raise ApiError(503, "api_not_configured",
                           "the engine has no API token set (MADFC_API_TOKEN)")
        given = headers.get("x-madfc-token", "")
        auth = headers.get("authorization", "")
        if not given and auth.lower().startswith("bearer "):
            given = auth[7:].strip()
        if given:
            for name, value in self.tokens.items():
                if value and hmac.compare_digest(given, value):
                    return name
        raise ApiError(401, "unauthorized", "a valid API token is required")

    def _route(self, method: str, path: str, query: dict, headers: dict,
               raw_body: bytes) -> tuple[int, dict]:
        path = path.rstrip("/") or "/"
        if method == "GET":
            if path == "/api/v1/health":
                return 200, self._health()
            if path == "/api/v1/scan":
                return 200, self._scan(query)
            if path == "/api/v1/item":
                return 200, self._item(query)
            if path == "/api/v1/alerts":
                return 200, self._alerts(query)
            if path in ("/api/v1/register-snapshot", "/api/v1/stock-snapshot",
                        "/api/v1/on-order-snapshot"):
                raise ApiError(405, "method_not_allowed",
                               "the snapshot is posted, not fetched")
            if path == "/api/v1/odoo-check":
                return 200, diagnose_odoo()
            if path == "/api/v1/lots":
                return 200, self._lots(query)
            if path == "/api/v1/documents":
                return 200, self._documents(query)
            if path == "/api/v1/removals":
                return 200, self._removals(query)
            if path == "/api/v1/on-order":
                return 200, self._on_order()
            if path.startswith("/api/v1/lot/"):
                return 200, self._lot(path.rsplit("/", 1)[-1])
            raise ApiError(404, "not_found", f"no such endpoint: GET {path}")
        if method == "POST":
            body = self._body(raw_body, headers)
            key = headers.get("idempotency-key") or body.get("idempotency_key")
            if path == "/api/v1/receive":
                return self._receive(body, key)
            if path == "/api/v1/issue":
                return self._issue(body, key)
            if path == "/api/v1/count":
                return self._count(body, key)
            if path == "/api/v1/correct":
                return self._correct(body, key)
            if path == "/api/v1/reverse":
                return self._reverse(body, key)
            if path == "/api/v1/stock-snapshot":
                return self._stock_snapshot(body)
            if path == "/api/v1/odoo-read":
                return self._odoo_read()
            if path == "/api/v1/register-snapshot":
                return self._register_snapshot(body)
            if path == "/api/v1/on-order-snapshot":
                return self._on_order_snapshot(body)
            raise ApiError(404, "not_found", f"no such endpoint: POST {path}")
        raise ApiError(405, "method_not_allowed", f"{method} is not allowed here")

    def _body(self, raw: bytes, headers: dict | None = None) -> dict:
        if not raw:
            raise ApiError(400, "empty_body", "a JSON body is required")
        if (headers or {}).get("content-encoding", "").lower() == "gzip":
            try:
                import gzip
                raw = gzip.decompress(raw)
            except OSError as exc:
                raise ApiError(400, "bad_json", f"the gzip body did not decompress: {exc}")
        if len(raw) > MAX_BODY:
            raise ApiError(413, "body_too_large", "the JSON body is too large")
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError(400, "bad_json", f"the body is not valid JSON: {exc}")
        if not isinstance(body, dict):
            raise ApiError(400, "bad_json", "the body must be a JSON object")
        return body

    # ------------------------------------------------------------------- read
    def _health(self) -> dict:
        conn = connect(self.db_path)
        try:
            counts = {}
            for table in ("item", "lot", "document", "stock_move"):
                counts[table] = conn.execute(f"SELECT COUNT(*) n FROM {table}").fetchone()["n"]
            counts["retired_lots"] = conn.execute(
                "SELECT COUNT(*) n FROM lot WHERE retired_at IS NOT NULL").fetchone()["n"]
            state = conn.execute("SELECT * FROM register_state WHERE id = 1").fetchone()
            register = describe_register(dict(state) if state else None)
            stock = stock_state(self.db_path)
            return {"ok": True, "as_of": self.today(), "counts": counts,
                    "register": register,
                    "stock": describe_register(stock) if stock else None,
                    "on_order": (describe_on_order(self.db_path) or {}).get("counts") or {},
                    "durable": describe_durability(), "odoo_reader": describe_odoo_reader(),
                    "engine": "madfc-engine"}
        finally:
            conn.close()

    def _odoo_read(self) -> tuple[int, dict]:
        """Run the Odoo read now, by hand, and say what happened."""
        try:
            stats = refresh_stock(self.db_path)
        except Exception as exc:                     # noqa: BLE001 - reported to the caller
            return 502, {"error": "odoo_read_failed", "message": str(exc)[:400]}
        return 200, stats

    def _take_apply_lock(self, kind: str) -> None:
        """Hold the single apply slot for the body of a snapshot write."""
        if not _APPLY_LOCK.acquire(timeout=APPLY_WAIT_SECONDS[kind]):
            raise ApiError(409, "apply_in_progress",
                           f"another {kind} snapshot is still being applied; retry shortly")

    def _stock_snapshot(self, body: dict) -> tuple[int, dict]:
        """Odoo's quantities, pushed by the reader; the engine guards, then applies."""
        rows = body.get("rows")
        if not isinstance(rows, list) or not rows:
            raise ApiError(400, "missing_field", "rows must be a non-empty list")
        self._take_apply_lock("stock")
        try:
            stats = apply_stock_snapshot(self.db_path, {"rows": rows},
                                         source=str(body.get("source") or "odoo"),
                                         read_at=body.get("read_at") or None)
        except RefreshRefused as exc:
            return 409, {"error": exc.code, "message": exc.message, "detail": exc.detail}
        finally:
            _APPLY_LOCK.release()
        return 200, stats

    def _on_order(self) -> dict:
        """What is on order and incoming, as the publisher last read it from Odoo."""
        block = describe_on_order(self.db_path)
        if not block:
            return {"ok": True, "published": False, "purchaseOrders": [], "receipts": [],
                    "vendorPrices": {}, "counts": {}}
        return {"ok": True, "published": True, **block}

    def _on_order_snapshot(self, body: dict) -> tuple[int, dict]:
        """Store one read of Odoo's purchase side, whole; nothing is applied to stock."""
        self._take_apply_lock("on_order")
        try:
            stats = apply_on_order_snapshot(self.db_path, body)
        except ValueError as exc:
            raise ApiError(400, "bad_payload", str(exc))
        finally:
            _APPLY_LOCK.release()
        return 200, stats

    def _register_snapshot(self, body: dict) -> tuple[int, dict]:
        """The publisher pushes what it read; the engine guards, then applies it.

        A read that looks partial is refused with 409 and nothing changes, so the
        publisher can retry rather than replacing good data with a short read.
        """
        rows = body.get("rows")
        if not isinstance(rows, list) or not rows:
            raise ApiError(400, "missing_field", "rows must be a non-empty list")
        source = str(body.get("source") or "publisher")
        imported_at = body.get("read_at") or None
        self._take_apply_lock("register")
        try:
            stats = apply_snapshot(self.db_path, {"rows": rows}, source=source,
                                   imported_at=imported_at)
        except RefreshRefused as exc:
            return 409, {"error": exc.code, "message": exc.message, "detail": exc.detail}
        finally:
            _APPLY_LOCK.release()
        return 200, stats

    def _scan(self, query: dict) -> dict:
        barcode = (query.get("barcode") or [""])[0].strip()
        if not barcode:
            raise ApiError(400, "missing_field", "barcode is required")
        conn = connect(self.db_path)
        try:
            today = self.today()
            out = Queries(conn).scan(barcode, as_of=today)
            out["lots"] = [_decorate(r, today) for r in out.get("lots", [])]
            out["lot_count"] = len(out["lots"])
            return out
        finally:
            conn.close()

    def _removals(self, query: dict) -> dict:
        """Every lot and item that has left the engine, newest first."""
        try:
            limit = min(max(int((query.get("limit") or ["200"])[0]), 1), 1000)
        except ValueError:
            raise ApiError(400, "bad_limit", "limit must be a number")
        conn = connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT at, kind, barcode, code, name, reason, detail FROM removal_log "
                "ORDER BY at DESC, id DESC LIMIT ?", (limit,)).fetchall()
        finally:
            conn.close()
        return {"count": len(rows), "removals": [dict(r) for r in rows]}

    def _item(self, query: dict) -> dict:
        text = (query.get("q") or [""])[0].strip()
        barcode = (query.get("barcode") or [""])[0].strip()
        conn = connect(self.db_path)
        try:
            q = Queries(conn)
            if barcode:
                view = q.product_view(_item_code(conn, barcode))
                stock = conn.execute(
                    "SELECT s.qty FROM item_stock s JOIN item i ON i.id = s.item_id "
                    "WHERE i.code = ?", (barcode,)).fetchone()
                view["odoo_qty"] = None if stock is None else float(stock["qty"])
                if not view.get("found"):
                    raise ApiError(404, "no_item", f"nothing for barcode {barcode}")
                view["as_of"] = self.today()
                view["lots"] = [_decorate(r, view["as_of"]) for r in view.get("lots", [])]
                view["lot_count"] = len(view["lots"])
                return view
            if not text:
                raise ApiError(400, "missing_field", "pass barcode or q")
            like = f"%{text}%"
            rows = conn.execute(
                "SELECT code, name, category FROM item WHERE code = ? OR name LIKE ? "
                "ORDER BY name LIMIT 25", (text, like)).fetchall()
            return {"query": text, "items": [dict(r) for r in rows]}
        finally:
            conn.close()

    def _alerts(self, query: dict) -> dict:
        within = int((query.get("within_days") or ["7"])[0])
        only = (query.get("only") or [""])[0].strip()
        limit = query.get("limit")
        limit = min(int(limit[0]), 500) if limit else None
        conn = connect(self.db_path)
        try:
            q = Queries(conn)
            today = self.today()
            expired = [_decorate(r, today) for r in q.expiring(today, within_days=0)]
            expiring = [_decorate(r, today) for r in q.expiring(today, within_days=within)]
            returns = q.must_return_this_week(today)
            due = [_decorate(r, today) for r in returns["due_this_week"]]
            overdue = [_decorate(r, today) for r in returns["overdue"]]
            state = conn.execute("SELECT * FROM register_state WHERE id = 1").fetchone()
            payload = {
                "as_of": today,
                "register": describe_register(state),
                "within_days": within,
                "counts": {
                    "expired": len(expired),
                    "expiring": len(expiring),
                    "returns_due": len(due),
                    "returns_overdue": len(overdue),
                    "posted_with_alert": q.alert_counts(),
                },
                "note": "quantities are null until a lot is counted; dates always come "
                        "from the register",
            }
            lists = {"expired": expired, "expiring": expiring,
                     "returns_due": due, "returns_overdue": overdue}
            if only == "counts":
                return payload
            wanted = [only] if only in lists else list(lists)
            for name in wanted:
                rows = lists[name]
                payload[name] = rows[:limit] if limit else rows
                payload[name + "_count"] = len(rows)
            return payload
        finally:
            conn.close()

    def _lots(self, query: dict) -> dict:
        """One page of the register: stable order, cursor, changed-since.

        Ordered by barcode, expiry, id. The cursor is opaque: the caller sends
        back what the previous page returned and gets the next page, without
        counting rows or holding the whole register in memory.
        """
        limit = min(int((query.get("limit") or ["200"])[0]), 500)
        barcode = (query.get("barcode") or [None])[0]
        category = (query.get("category") or [None])[0]
        expiry_from = (query.get("expiry_from") or [None])[0]
        expiry_to = (query.get("expiry_to") or [None])[0]
        changed_since = (query.get("changed_since") or [None])[0]
        cursor = (query.get("cursor") or [None])[0]

        where, args = ["l.retired_at IS NULL"], []   # filters, reused for the total
        page_where, page_args = [], []                # filters plus the cursor
        if barcode:
            where.append("l.barcode = ?")
            args.append(barcode)
        if category:
            where.append("i.category = ?")
            args.append(category)
        if expiry_from:
            where.append("l.expiry_date >= ?")
            args.append(expiry_from)
        if expiry_to:
            where.append("l.expiry_date <= ?")
            args.append(expiry_to)
        if changed_since:
            # inclusive: a change in the same second as the caller's stamp still
            # comes back, so nothing is missed at the boundary. De-duplicate by
            # lot_id when applying a page.
            where.append("COALESCE(mv.last_move, l.created_at) >= ?")
            args.append(changed_since)
        if cursor:
            try:
                key = json.loads(base64.urlsafe_b64decode(cursor.encode()).decode())
                last = (key["barcode"], key["expiry_date"], key["id"])
            except Exception:
                raise ApiError(400, "bad_cursor", "the cursor is not one this API issued")
            page_where.append("(l.barcode, l.expiry_date, l.id) > (?, ?, ?)")
            page_args.extend(last)

        sql = (
            "SELECT l.id AS lot_id, l.barcode, l.production_date, l.expiry_date, "
            "l.return_due_date, l.identity_key, l.duplicate_of, l.created_at, "
            "l.register_location, l.vendor_text, l.policy_text, l.register_count, "
            "s.name AS supplier_name, "
            "i.code AS item, i.name AS item_name, i.category, "
            "COALESCE(mv.move_count, 0) AS move_count, "
            "COALESCE(mv.last_move, l.created_at) AS updated_at, "
            "t.qty AS qty "
            "FROM lot l JOIN item i ON i.id = l.item_id "
            "LEFT JOIN supplier s ON s.id = l.supplier_id "
            "LEFT JOIN v_lot_total t ON t.lot_id = l.id "
            "LEFT JOIN (SELECT lot_id, COUNT(*) AS move_count, MAX(moved_at) AS last_move "
            "           FROM stock_move GROUP BY lot_id) mv ON mv.lot_id = l.id ")
        everything = where + page_where
        if everything:
            sql += "WHERE " + " AND ".join(everything) + " "
        sql += "ORDER BY l.barcode, l.expiry_date, l.id LIMIT ?"
        rows = None
        conn = connect(self.db_path)
        try:
            rows = conn.execute(sql, args + page_args + [limit + 1]).fetchall()
            today = self.today()
            page = rows[:limit]
            lots = []
            for r in page:
                row = dict(r)
                row["duplicate"] = row.pop("duplicate_of") is not None
                row["identity_hash"] = row.pop("identity_key", None)
                # the register's own words first, the linked supplier second
                linked = row.pop("supplier_name", None)
                row["supplier"] = row.pop("vendor_text", None) or linked
                row["location"] = row.pop("register_location", None)
                row["policy_text"] = row.pop("policy_text", None)
                row["identity_key"] = (f"{row['barcode']}|{row['production_date']}|"
                                       f"{row['expiry_date']}")
                row["qty"] = None if not row["move_count"] else row["qty"]
                # the sheet's own count for this row, and whether it says the lot
                # holds anything at all. A zero count is a counted-and-empty lot:
                # it stays in the register, it just is not stock.
                counted = row.pop("register_count", None)
                row["register_count"] = counted
                try:
                    row["has_stock"] = float(str(counted).strip()) > 0
                except (TypeError, ValueError):
                    row["has_stock"] = False
                row["days_to_expiry"] = (parse_date(row["expiry_date"])
                                         - parse_date(today)).days
                row["days_to_return"] = ((parse_date(row["return_due_date"])
                                          - parse_date(today)).days
                                         if row["return_due_date"] else None)
                lots.append(row)
            has_more = len(rows) > limit
            next_cursor = None
            if has_more and page:
                last = page[-1]
                key = {"barcode": last["barcode"], "expiry_date": last["expiry_date"],
                       "id": last["lot_id"]}
                next_cursor = base64.urlsafe_b64encode(
                    json.dumps(key).encode()).decode()
            count_sql = ("SELECT COUNT(*) n FROM lot l JOIN item i ON i.id = l.item_id "
                         "LEFT JOIN (SELECT lot_id, MAX(moved_at) AS last_move "
                         "           FROM stock_move GROUP BY lot_id) mv "
                         "ON mv.lot_id = l.id")
            if where:
                count_sql += " WHERE " + " AND ".join(where)
            total = conn.execute(count_sql, args).fetchone()["n"]
            # the same filter, narrowed to the lots the sheet counts as holding
            # something, so a page can say "6,183 lots, 5,968 with stock"
            stock_sql = count_sql + " AND CAST(TRIM(COALESCE(l.register_count,'')) AS REAL) > 0"
            total_with_stock = conn.execute(stock_sql, args).fetchone()["n"]
            return {"as_of": today, "count": len(lots), "total": total,
                    "total_with_stock": total_with_stock,
                    "has_more": has_more, "next_cursor": next_cursor,
                    "filters": {"barcode": barcode, "category": category,
                                "expiry_from": expiry_from, "expiry_to": expiry_to,
                                "changed_since": changed_since},
                    "lots": lots}
        finally:
            conn.close()

    def _documents(self, query: dict) -> dict:
        limit = min(int((query.get("limit") or ["20"])[0]), 200)
        doc_type = (query.get("type") or [None])[0]
        since = (query.get("since") or [None])[0]
        conn = connect(self.db_path)
        try:
            docs = Queries(conn).documents(doc_type=doc_type, limit=limit)
            if since:
                docs = [d for d in docs if (d.get("posted_at") or "") >= since]
            for d in docs:
                d.pop("id", None)
            return {"count": len(docs), "documents": docs}
        finally:
            conn.close()

    def _lot(self, lot_id: str) -> dict:
        conn = connect(self.db_path)
        try:
            q = Queries(conn)
            lot = conn.execute(
                "SELECT l.*, i.code AS item, i.name AS item_name FROM lot l "
                "JOIN item i ON i.id = l.item_id WHERE l.id = ?", (lot_id,)).fetchone()
            if lot is None:
                raise ApiError(404, "no_lot", f"unknown lot {lot_id}")
            out = dict(lot)
            out["balances"] = q.lot_balance(lot_id)
            out["movements"] = q.lot_movements(lot_id)
            return out
        finally:
            conn.close()

    # ------------------------------------------------------------------ write
    def _receive(self, body: dict, key) -> tuple[int, dict]:
        barcode = _text(body, "barcode")
        conn = connect(self.db_path)
        try:
            item_code = _item_code(conn, _text(body, "item", required=False, default=barcode))
        finally:
            conn.close()
        line = {
            "item": item_code,
            "barcode": barcode,
            "production_date": _text(body, "production_date", required=False,
                                     default=_text(body, "production", required=False)),
            "expiry_date": _text(body, "expiry_date", required=False,
                                 default=_text(body, "expiry", required=False)),
            "qty": _num(body.get("qty"), "qty"),
            "to": _text(body, "location", required=False, default="DC"),
        }
        return self._post("receive", body, key, [line],
                          reason=_text(body, "reason", required=False, default="receipt"))

    def _issue(self, body: dict, key) -> tuple[int, dict]:
        line = {
            "item": _text(body, "item", required=False,
                          default=_text(body, "barcode", required=False, default=None)),
            "lot_id": _text(body, "lot_id", required=False, default=None),
            "from": _text(body, "from", required=False, default="DC"),
            "to": _text(body, "to", required=False, default="CUSTOMER"),
            "qty": _num(body.get("qty"), "qty"),
        }
        if not line["item"]:
            raise ApiError(400, "missing_field", "item or barcode is required")
        conn = connect(self.db_path)
        try:
            line["item"] = _item_code(conn, line["item"])
        finally:
            conn.close()
        return self._post("issue", body, key, [line],
                          reason=_text(body, "reason", required=False, default="sale"))

    def _count(self, body: dict, key) -> tuple[int, dict]:
        raw_lines = body.get("lines")
        if not isinstance(raw_lines, list) or not raw_lines:
            raise ApiError(400, "missing_field", "lines must be a non-empty list")
        location = _text(body, "location", required=False, default="DC")
        lines = []
        for i, raw in enumerate(raw_lines):
            if not isinstance(raw, dict):
                raise ApiError(400, "bad_value", f"line {i} must be an object")
            line = {"item": _text(raw, "item", required=False,
                                  default=_text(raw, "barcode", required=False, default=None)),
                    "location": _text(raw, "location", required=False, default=location),
                    "counted_qty": _num(raw.get("counted_qty"), f"lines[{i}].counted_qty")}
            lot_id = _text(raw, "lot_id", required=False, default=None)
            if lot_id:
                line["lot_id"] = lot_id
            else:
                line["barcode"] = _text(raw, "barcode")
                line["production_date"] = _text(raw, "production_date", required=False,
                                                default=_text(raw, "production", required=False))
                line["expiry_date"] = _text(raw, "expiry_date", required=False,
                                            default=_text(raw, "expiry", required=False))
            if not line["item"]:
                raise ApiError(400, "missing_field", f"lines[{i}] needs item or barcode")
            conn = connect(self.db_path)
            try:
                line["item"] = _item_code(conn, line["item"])
            finally:
                conn.close()
            lines.append(line)
        return self._post("count", body, key, lines,
                          reason=_text(body, "reason", required=False, default="count"))

    def _reverse(self, body: dict, key) -> tuple[int, dict]:
        """Reverse a posted document: nothing is deleted, everything stays visible.

        The original keeps its lines and gains status "reversed"; the reversal is
        its own document with its own number, author, date and reason; the balance
        goes back to what it was before the original posted.
        """
        ref = _text(body, "document", required=False, default=None) or \
            _text(body, "document_id", required=False, default=None) or \
            _text(body, "number", required=False, default=None)
        if not ref:
            raise ApiError(400, "missing_field", "pass document, document_id or number")
        author = _text(body, "author", required=False, default="team")
        day = _text(body, "business_date", required=False,
                    default=_text(body, "date", required=False, default=self.today()))
        reason = _text(body, "reason", required=False, default=None)
        conn = connect(self.db_path)
        try:
            doc = conn.execute("SELECT * FROM document WHERE id = ? OR number = ?",
                               (ref, ref)).fetchone()
            if doc is None:
                raise ApiError(404, "no_document", f"unknown document {ref}")
            if doc["doc_type"] == "reversal":
                raise ApiError(400, "cannot_reverse_a_reversal",
                               "a reversal cannot itself be reversed")
            already = conn.execute(
                "SELECT number FROM document WHERE reverses_document_id = ? AND status = 'posted'",
                (doc["id"],)).fetchone()
            if already or doc["status"] == "reversed":
                name = already["number"] if already else "an earlier reversal"
                raise ApiError(409, "already_reversed",
                               f"{doc['number']} was already reversed by {name}",
                               {"document": doc["number"], "reversal": name})
            if doc["status"] != "posted":
                raise ApiError(409, "not_posted",
                               f"{doc['number']} is {doc['status']}, so there is nothing to reverse",
                               {"document": doc["number"], "status": doc["status"]})
            e = Engine(conn)
            if not reason:
                reason = f"reversal of {doc['number']}"
            reversal = e.reverse(doc["id"], author, day, reason=reason)
            new_id = reversal["id"]
            return 201, self._document_payload(conn, new_id, replayed=False)
        finally:
            conn.close()

    def _correct(self, body: dict, key) -> tuple[int, dict]:
        lot_id = _text(body, "lot_id")
        production = _text(body, "production_date", required=False,
                           default=_text(body, "production", required=False))
        expiry = _text(body, "expiry_date", required=False, default=_text(body, "expiry", required=False))
        author = _text(body, "author", required=False, default="team")
        day = _text(body, "date", required=False, default=self.today())
        conn = connect(self.db_path)
        try:
            e, q = Engine(conn), Queries(conn)
            lot = conn.execute("SELECT * FROM lot WHERE id = ?", (lot_id,)).fetchone()
            if lot is None:
                raise ApiError(404, "no_lot", f"unknown lot {lot_id}")
            if (production, expiry) == (lot["production_date"], lot["expiry_date"]):
                raise ApiError(400, "no_change", "the dates are unchanged")
            if key:
                hit = conn.execute("SELECT id FROM document WHERE idempotency_key = ?",
                                   (key,)).fetchone()
                if hit:
                    return 200, self._document_payload(conn, hit["id"], replayed=True)
            places = q.lot_balance(lot_id)
            item = e.item(lot["item_id"])
            try:
                new_lot = e.create_lot(item["id"], lot["barcode"], production, expiry,
                                       received_on=day, source_ref=f"correction of {lot_id}")
            except EngineError as exc:
                if exc.code in ("duplicate_lot", "duplicate_identity"):
                    raise ApiError(409, "lot_already_exists",
                                   "a lot with those corrected dates already exists; "
                                   "joining two lot records is a separate decision",
                                   {"lot_id": lot_id, "detail": exc.detail})
                raise
            payload = {"lot": {"id": new_lot, "barcode": lot["barcode"],
                               "production_date": production, "expiry_date": expiry,
                               "corrected_from": lot_id},
                       "document": None,
                       "note": "the lot held no stock, so the correction is a new lot "
                               "record with the right dates; the old one stays at zero"}
            if places:
                e.adjustment_location_id()
                lines = [{"item": item["code"], "lot_id": lot_id, "from": loc,
                          "to": "ADJ", "qty": qty, "note": f"to_lot:{new_lot}"}
                         for loc, qty in places.items()]
                doc = e.transfer(author, day, lines, reason="lot data correction",
                                 idempotency_key=key)
                payload["document"] = {k: doc[k] for k in doc.keys() if k != "id"}
                payload["document"]["id"] = doc["id"]
                payload["note"] = ("one transfer document moved the units from the old lot "
                                   "to the corrected lot, quantity unchanged")
                payload["alerts"] = self._alerts_of(conn, doc["id"])
                payload["document"].pop("id", None)
            return 201, payload
        finally:
            conn.close()

    def _post(self, doc_type: str, body: dict, key, lines: list,
              *, reason: str) -> tuple[int, dict]:
        author = _text(body, "author", required=False, default="team")
        day = _text(body, "date", required=False, default=self.today())
        conn = connect(self.db_path)
        try:
            e = Engine(conn)
            if key:
                hit = conn.execute("SELECT id FROM document WHERE idempotency_key = ?",
                                   (key,)).fetchone()
                if hit:
                    return 200, self._document_payload(conn, hit["id"], replayed=True)
            if doc_type == "receive":
                doc = e.receive(author, day, lines, reason=reason, idempotency_key=key,
                                source_ref="site")
            elif doc_type == "issue":
                doc = e.issue(author, day, lines, reason=reason, idempotency_key=key,
                              source_ref="site")
            elif doc_type == "count":
                doc = e.count(author, day, lines, reason=reason, idempotency_key=key)
            else:
                raise ApiError(400, "bad_type", f"unknown document type {doc_type}")
            return 201, self._document_payload(conn, dict(doc)["id"], replayed=False)
        finally:
            conn.close()

    def _alerts_of(self, conn, document_id: str) -> list[dict]:
        rows = conn.execute(
            "SELECT a.code, a.message, l.barcode, l.expiry_date FROM document_alert a "
            "LEFT JOIN lot l ON l.id = a.lot_id WHERE a.document_id = ?", (document_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    def _document_payload(self, conn, document_id: str, *, replayed: bool) -> dict:
        doc = conn.execute("SELECT * FROM document WHERE id = ?", (document_id,)).fetchone()
        if doc is None:
            raise ApiError(404, "no_document", f"unknown document {document_id}")
        lines = conn.execute(
            "SELECT line_no, item_id, lot_id, lot_barcode AS barcode, "
            "lot_production_date AS production_date, lot_expiry_date AS expiry_date, "
            "qty, counted_qty, from_location_id, to_location_id FROM document_line "
            "WHERE document_id = ? ORDER BY line_no", (document_id,)).fetchall()
        out = {k: doc[k] for k in doc.keys() if k != "id"}
        return {"document": out, "lines": [dict(r) for r in lines],
                "alerts": self._alerts_of(conn, document_id), "replayed": replayed}


"""Keep the engine's own database in Supabase storage, so a restart loses nothing.

Render's free tier throws the container filesystem away on every deploy and every
spin-down, which silently resets the engine to the committed seed: documents,
counts and the register snapshot all go. Supabase is durable and free at this
size, and the site service already holds the credentials, so the engine mirrors
its SQLite file there:

  * on boot, the last saved copy is downloaded before the server starts;
  * after a change is committed, the file is uploaded again;
  * an upload is skipped when the file's fingerprint has not changed, so a
    refresh that changed nothing costs nothing.

The credentials are read from the environment and never logged. Without them the
engine behaves exactly as before, local and ephemeral, and says so in /health.
"""

import gzip
import hashlib
import json
import os
import urllib.error
import urllib.request

BUCKET = os.environ.get("SUPABASE_ENGINE_BUCKET", "madfc-engine")
OBJECT = os.environ.get("SUPABASE_ENGINE_OBJECT", "engine.db.gz")
SUPABASE_TIMEOUT = 60


def config() -> dict | None:
    """The Supabase settings, when this deployment has them."""
    url = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or ""
    if not url or not key:
        return None
    return {"url": url, "key": key, "bucket": BUCKET, "object": OBJECT}


def describe_durability() -> dict:
    """What /health and the page can say about durability, without secrets."""
    cfg = config()
    if not cfg:
        return {"durable": False,
                "reason": "SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are not set; "
                          "the database lives only on this container"}
    return {"durable": True, "bucket": cfg["bucket"], "object": cfg["object"]}


def fingerprint(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _request(url: str, key: str, method: str = "GET", data: bytes | None = None,
             content_type: str = "application/gzip", extra: dict | None = None):
    headers = {"Authorization": f"Bearer {key}", "apikey": key}
    if content_type:
        headers["Content-Type"] = content_type
    if extra:
        headers.update(extra)
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    return urllib.request.urlopen(req, timeout=SUPABASE_TIMEOUT)


def ensure_bucket(cfg: dict) -> None:
    """Create the private bucket if this project does not have it yet."""
    body = json.dumps({"name": cfg["bucket"], "public": False,
                       "file_size_limit": None}).encode()
    try:
        with _request(f"{cfg['url']}/storage/v1/bucket", cfg["key"], "POST", body,
                      content_type="application/json") as response:
            response.read()
    except urllib.error.HTTPError as exc:
        # 400/409 means it is already there, which is what we want
        if exc.code not in (400, 409):
            raise


def save_database(path: str, cfg: dict | None = None, force: bool = False) -> dict:
    """Upload the database if it changed since the last upload."""
    cfg = cfg or config()
    if not cfg:
        return {"saved": False, "reason": "no supabase credentials"}
    mark = path + ".saved"
    current = fingerprint(path)
    if not force and os.path.exists(mark):
        with open(mark, "r", encoding="utf-8") as fh:
            if fh.read().strip() == current:
                return {"saved": False, "reason": "unchanged", "fingerprint": current}
    with open(path, "rb") as fh:
        payload = gzip.compress(fh.read(), 6)
    url = f"{cfg['url']}/storage/v1/object/{cfg['bucket']}/{cfg['object']}"
    try:
        with _request(url, cfg["key"], "POST", payload,
                      extra={"x-upsert": "true"}) as response:
            response.read()
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 404):
            ensure_bucket(cfg)
            with _request(url, cfg["key"], "POST", payload,
                          extra={"x-upsert": "true"}) as response:
                response.read()
        else:
            raise
    with open(mark, "w", encoding="utf-8") as fh:
        fh.write(current)
    return {"saved": True, "bytes": len(payload), "fingerprint": current}


def restore_database(path: str, cfg: dict | None = None) -> dict:
    """Download the saved database, if there is one and it is newer than ours."""
    cfg = cfg or config()
    if not cfg:
        return {"restored": False, "reason": "no supabase credentials"}
    url = f"{cfg['url']}/storage/v1/object/{cfg['bucket']}/{cfg['object']}"
    try:
        with _request(url, cfg["key"], "GET", content_type=None) as response:
            blob = response.read()
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 404):
            return {"restored": False, "reason": "nothing saved yet"}
        raise
    if not blob:
        return {"restored": False, "reason": "empty object"}
    data = gzip.decompress(blob)
    tmp = path + ".restore"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)
    for stale in (path + "-wal", path + "-shm"):
        if os.path.exists(stale):
            os.unlink(stale)
    with open(path + ".saved", "w", encoding="utf-8") as fh:
        fh.write(fingerprint(path))
    return {"restored": True, "bytes": len(data)}


"""Refresh the engine from the register, in place, without losing documents.

The register is re-read on a timer. A refresh must be safe in three ways:

  * A short or broken read never replaces good data. The guard compares the new
    read against what the engine already holds and refuses anything that looks
    partial; the caller retries instead of swapping.
  * A lot the register no longer lists is kept when documents were posted
    against it - it is marked retired, never deleted, so history stays whole.
    A lot with no documents can go.
  * Every screen can show when the register was last read, from register_state.

Nothing here touches Odoo or the sheets: it consumes a snapshot the caller
already read.
"""

import gzip
import json
import os
import re
import statistics
import time
from datetime import date, datetime, timedelta, timezone



class RefreshRefused(Exception):
    """The read looked wrong, so nothing was changed."""

    def __init__(self, code: str, message: str, detail: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail or {}


def parse_register_date(text) -> date | None:
    if text in (None, ""):
        return None
    raw = str(text).strip().replace("-", "/")
    match = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{2,4})$", raw)
    if not match:
        return None
    month, day, year = (int(x) for x in match.groups())
    if year < 100:
        year += 2000
    try:
        return date(year, month, day)
    except ValueError:
        return None


# The register writes some production dates as month/day with no year. The year
# is the one the row was written in, which for this sheet is 2026; the tab's
# entry-date column carries the name of whoever typed the row, not a date, so
# there is nothing per-row to read and the sheet's own year stands.
REGISTER_YEAR = 2026
TWO_PART_DATE = re.compile(r"^(\d{1,2})/(\d{1,2})$")


def parse_production_date(text, expiry: date | None = None,
                         year: int | None = None) -> tuple[date | None, str | None]:
    """Read a production date, including the register's two-part form.

    "8/26" is 26 August 2026, not August 2026 and not a year: 345 of the
    register's two-part rows carry a second number above 12, which cannot be a
    month. The year is the one the row was written in, which is the year stamped
    on the row the first time the engine applied it: rows already in the register
    when stamping started carry the register's own year (2026), a row typed later
    carries the day it first appeared. A row whose date would sit on or after its
    own expiry is moved to the year that puts it just before the expiry, and the
    caller reports the row so a person can look at it. Nothing here derives a date
    from the shelf life.
    """
    parsed = parse_register_date(text)
    if parsed:
        return parsed, None
    if expiry is None:
        return None, None
    match = TWO_PART_DATE.match(str(text or "").strip().replace("-", "/"))
    if not match:
        return None, None
    month, day = int(match.group(1)), int(match.group(2))
    try:
        candidate = date(year or REGISTER_YEAR, month, day)
    except ValueError:
        return None, None
    if candidate < expiry:
        return candidate, "register year"
    for candidate_year in (expiry.year, expiry.year - 1, expiry.year - 2):
        try:
            moved = date(candidate_year, month, day)
        except ValueError:
            continue
        if moved < expiry:
            return moved, "moved before expiry"
    return None, None


def parse_days(text) -> int | None:
    if not text:
        return None
    match = re.search(r"(\d+)", str(text))
    return int(match.group(1)) if match else None


def row_key(row: dict) -> str:
    """What a register row says, so the same row can be recognised next read.

    Row numbers shift as the team inserts and deletes rows, so the identity is
    the barcode and the two dates exactly as the sheet writes them.
    """
    return "|".join(str(row.get(k) or "").strip() for k in ("barcode", "production", "expiry"))


NOT_IN_SHEET = "not in main sheet"


def _filled(value) -> str:
    """A register cell as words, or empty when the sheet had nothing to say."""
    text = str(value or "").strip()
    if not text or text.lower().startswith(NOT_IN_SHEET):
        return ""
    return text


def existing_text(conn) -> dict:
    """How much of the register's own text the engine already holds."""
    return {
        "engine_product": conn.execute(
            "SELECT COUNT(*) n FROM item WHERE TRIM(COALESCE(name,'')) <> '' "
            "AND name <> code").fetchone()["n"],
        "engine_vendor": conn.execute(
            "SELECT COUNT(*) n FROM lot WHERE retired_at IS NULL "
            "AND TRIM(COALESCE(vendor_text,'')) <> ''").fetchone()["n"],
        "engine_window": conn.execute(
            "SELECT COUNT(*) n FROM lot WHERE retired_at IS NULL "
            "AND TRIM(COALESCE(policy_text,'')) <> ''").fetchone()["n"],
    }


def check_register_text(rows: list[dict], held: dict, *, floor: int = 100,
                        ratio: float = 0.2) -> dict:
    """Refuse a read whose lookup columns came back empty.

    On 27 December the RETURN tab's product, vendor and window columns went
    blank for every row while barcodes and dates stayed. The read looked
    complete by row count, so the short-read guard waved it through and the
    engine wiped the register's own words from 5,001 lots. A read that has lost
    text the engine already holds is a broken read, not news.
    """
    counts = {"read_product": 0, "read_vendor": 0, "read_window": 0}
    for r in rows:
        counts["read_product"] += 1 if _filled(r.get("product")) else 0
        counts["read_vendor"] += 1 if _filled(r.get("vendor")) else 0
        counts["read_window"] += 1 if _filled(r.get("window")) else 0
    detail = {**counts, **held, "floor": floor, "ratio": ratio}
    for name in ("product", "vendor", "window"):
        have = held.get(f"engine_{name}", 0)
        if have >= floor and counts[f"read_{name}"] < have * ratio:
            raise RefreshRefused(
                "register_text_missing",
                f"the read has {counts[f'read_{name}']} rows with a {name} against "
                f"{have} in the engine, so the register's lookup columns are broken",
                detail)
    return detail


def log_removal(conn, kind: str, *, reason: str, at: str, barcode: str | None = None,
                code: str | None = None, name: str | None = None,
                detail: str | None = None) -> None:
    """Keep a line for every lot and item that leaves the engine.

    The register note only ever describes the newest refresh, so a removal used
    to vanish with the next one. A person asking "where did this go" needs the
    answer to outlive that.
    """
    conn.execute(
        "INSERT INTO removal_log (at, kind, barcode, code, name, reason, detail) "
        "VALUES (?,?,?,?,?,?,?)", (at, kind, barcode, code, name, reason, detail))


def repair_item_name(conn, barcode: str, name: str | None, category: str | None,
                     stats: dict) -> None:
    """Give an item its register name back when it was created without one.

    A refresh taken while the register's name column was blank names the item
    after its barcode. Once the register speaks again the item takes the name,
    but a name somebody chose by hand is never overwritten.
    """
    row = conn.execute("SELECT id, name, category FROM item WHERE code = ?",
                       (barcode,)).fetchone()
    if row is None:
        return
    current = str(row["name"] or "").strip()
    if name and (not current or current == barcode):
        conn.execute("UPDATE item SET name = ? WHERE id = ?", (name, row["id"]))
        stats["renamed_items"] += 1
    if category and not str(row["category"] or "").strip():
        conn.execute("UPDATE item SET category = ? WHERE id = ?", (category, row["id"]))


def check_read(rows: list[dict], current_lots: int, current_barcodes: int,
               *, floor_rows: int = 50, ratio: float = 0.5) -> dict:
    """Refuse a read that is too small to be the real register.

    A publisher that fails halfway serves a short read. Half the register going
    missing in one read is not a thing that happens between two refreshes, so
    anything below the ratio is treated as a broken read, not as news.
    """
    usable = [r for r in rows if str(r.get("barcode") or "").strip()]
    barcodes = {str(r["barcode"]).strip() for r in usable}
    detail = {"rows": len(usable), "barcodes": len(barcodes),
              "engine_lots": current_lots, "engine_barcodes": current_barcodes,
              "floor_rows": floor_rows, "ratio": ratio}
    if len(usable) < floor_rows:
        raise RefreshRefused("read_too_short",
                             f"the read has {len(usable)} rows, below the floor of {floor_rows}",
                             detail)
    if current_lots and len(usable) < current_lots * ratio:
        raise RefreshRefused("read_too_short",
                             f"the read has {len(usable)} rows against {current_lots} lots in "
                             "the engine, which looks like a partial read", detail)
    if current_barcodes and len(barcodes) < current_barcodes * ratio:
        raise RefreshRefused("read_too_short",
                             f"the read covers {len(barcodes)} barcodes against "
                             f"{current_barcodes} in the engine", detail)
    return detail


def apply_snapshot(db_path: str, snapshot: dict, *, source: str = "register",
                   imported_at: str | None = None, guard: bool = True) -> dict:
    """Bring the engine up to the register. Returns what changed."""
    rows = [r for r in snapshot.get("rows", []) if str(r.get("barcode") or "").strip()]
    imported_at = imported_at or now_utc()
    conn = connect(db_path)
    try:
        # The whole apply is one transaction. The connection is autocommit
        # (isolation_level=None), so without this BEGIN every delete and insert
        # landed on its own: an apply that was interrupted, or a second apply
        # that arrived while this one was still running, left the register half
        # replaced. BEGIN IMMEDIATE takes the write lock up front, and the
        # busy_timeout on the connection makes a competing writer wait instead
        # of failing with "database is locked".
        conn.execute("BEGIN IMMEDIATE")
        current_lots = conn.execute(
            "SELECT COUNT(*) n FROM lot WHERE retired_at IS NULL").fetchone()["n"]
        current_barcodes = conn.execute(
            "SELECT COUNT(DISTINCT barcode) n FROM lot WHERE retired_at IS NULL"
        ).fetchone()["n"]
        if guard:
            check_read(rows, current_lots, current_barcodes)
            check_register_text(rows, existing_text(conn))
        marks: dict[str, float] = {}
        _t = time.perf_counter()

        def _mark(name: str) -> None:
            nonlocal _t
            now = time.perf_counter()
            marks[name] = round((now - _t) * 1000, 1)
            _t = now

        e = Engine(conn)
        stats = {"read_rows": len(rows), "new_items": 0, "new_lots": 0, "updated_lots": 0,
                 "duplicates": 0, "skipped_rows": 0, "retired_lots": 0,
                 "deleted_lots": 0, "unchanged_lots": 0, "lots_after": 0,
                 "renamed_items": 0, "dropped_items": 0,
                 "yearless_production": 0, "production_year_guard": [],
                 "rows_first_seen_today": 0}

        # ---- the year each row was written, so a two-part production date is
        # read in the year that row appeared and not in the year the sheet began.
        # The first time this runs the table is empty: every row already in the
        # register is stamped with the register's own year, so nothing that is in
        # the sheet tonight changes. From then on a row takes the day it first
        # showed up in a read.
        seen_before = {r["row_key"]: r["first_seen"]
                       for r in conn.execute("SELECT row_key, first_seen FROM register_row")}
        seeding = not seen_before
        today = imported_at[:10]
        first_seen: dict[str, str] = dict(seen_before)
        for row in rows:
            key = row_key(row)
            if key not in first_seen:
                first_seen[key] = f"{REGISTER_YEAR}-01-01" if seeding else today
                conn.execute(
                    "INSERT OR IGNORE INTO register_row (row_key, first_seen, last_seen) "
                    "VALUES (?,?,?)", (key, first_seen[key], today))
                if not seeding:
                    stats["rows_first_seen_today"] += 1
            else:
                conn.execute("UPDATE register_row SET last_seen = ? WHERE row_key = ?",
                             (today, key))
        try:
            cutoff = (date.fromisoformat(today) - timedelta(days=90)).isoformat()
            conn.execute("DELETE FROM register_row WHERE last_seen < ?", (cutoff,))
        except ValueError:
            pass
        _mark("row_years")

        # ---- items: one per barcode, created only when the barcode is new
        items = {r["code"]: r["id"] for r in conn.execute("SELECT code, id FROM item")}
        by_barcode: dict[str, list[dict]] = {}
        for row in rows:
            by_barcode.setdefault(str(row["barcode"]).strip(), []).append(row)

        for barcode, group in by_barcode.items():
            name = next((_filled(r.get("product")) for r in group if _filled(r.get("product"))),
                        None)
            category = next((_filled(r.get("category")) for r in group
                             if _filled(r.get("category"))), None)
            if barcode in items:
                repair_item_name(conn, barcode, name, category, stats)
                continue
            windows = [parse_days(r.get("window")) for r in group]
            windows = [w for w in windows if w is not None]
            shelf_lives = []
            for r in group:
                exp = parse_register_date(r.get("expiry"))
                written = first_seen.get(row_key(r)) or f"{REGISTER_YEAR}-01-01"
                try:
                    written_year = int(written[:4])
                except ValueError:
                    written_year = REGISTER_YEAR
                prod, _ = parse_production_date(r.get("production"), exp, written_year)
                if prod and exp and exp > prod:
                    shelf_lives.append((exp - prod).days)
            policy = e.add_policy(
                f"register:{barcode}",
                shelf_life_days=int(statistics.median(shelf_lives)) if shelf_lives else None,
                return_window_days=int(statistics.median(windows)) if windows else 0,
                return_basis="expiry")
            items[barcode] = e.add_item(barcode, name or barcode, category=category,
                                        policy_id=policy, barcodes=[barcode])
            stats["new_items"] += 1

        _mark("items")
        # ---- lots: create what is new, refresh the register's own words
        # One lot per register occurrence, matched one to one. The register lists
        # the same identity more than once on purpose, so a key maps to a list of
        # lots, oldest first, and each row consumes one. Matching a key to a
        # single lot would leave the extra occurrences unmatched and let a
        # duplicate lot survive after its row disappeared.
        existing: dict[str, list[dict]] = {}
        for lot in conn.execute("SELECT * FROM lot ORDER BY created_at, rowid"):
            key = f"{lot['barcode']}|{lot['production_date']}|{lot['expiry_date']}"
            existing.setdefault(key, []).append(lot)
        counts: dict[str, int] = {key: len(lots) for key, lots in existing.items()}
        created: dict[str, int] = {}
        seen_keys = set()
        for row in rows:
            barcode = str(row["barcode"]).strip()
            exp = parse_register_date(row.get("expiry"))
            written = first_seen.get(row_key(row)) or f"{REGISTER_YEAR}-01-01"
            try:
                written_year = int(written[:4])
            except ValueError:
                written_year = REGISTER_YEAR
            prod, how = parse_production_date(row.get("production"), exp, written_year)
            if prod and how:
                stats["yearless_production"] += 1
                if how == "moved before expiry":
                    stats["production_year_guard"].append(
                        {"row": row.get("row"), "barcode": barcode,
                         "production": str(row.get("production")),
                         "expiry": str(row.get("expiry")), "used": prod.isoformat()})
            if not prod or not exp or exp <= prod:
                stats["skipped_rows"] += 1
                continue
            key = f"{barcode}|{prod.isoformat()}|{exp.isoformat()}"
            seen_keys.add(key)
            pool = existing.get(key) or []
            lot = pool.pop(0) if pool else None
            if lot is None:
                # the register can list the same identity more than once; keep
                # each occurrence visible as its own lot, as the import does
                e.create_lot(items[barcode], barcode, prod.isoformat(), exp.isoformat(),
                             received_on=imported_at[:10],
                             allow_duplicate=(counts.get(key, 0) > 0
                                              or created.get(key, 0) > 0),
                             source_ref=f"register row {row.get('row')}",
                             register_location=(row.get("location") or None),
                             vendor_text=(row.get("vendor") or None),
                             policy_text=(row.get("window") or None),
                             register_count=(row.get("count") or None))
                created[key] = created.get(key, 0) + 1
                stats["new_lots"] += 1
                continue
            wanted = ((row.get("location") or None), (row.get("vendor") or None),
                      (row.get("window") or None), (str(row.get("count") or "") or None))
            have = (lot["register_location"], lot["vendor_text"], lot["policy_text"],
                    lot["register_count"])
            if wanted != have or lot["retired_at"]:
                conn.execute(
                    "UPDATE lot SET register_location = ?, vendor_text = ?, policy_text = ?, "
                    "register_count = ?, retired_at = NULL, retired_reason = NULL WHERE id = ?",
                    (wanted[0], wanted[1], wanted[2], wanted[3], lot["id"]))
                stats["updated_lots"] += 1
            else:
                stats["unchanged_lots"] += 1

        _mark("lots")
        # ---- lots the register no longer lists: whole keys, and the extra
        # occurrences of a key the register now lists fewer times
        leftover = [(key, lot) for key, lots in existing.items() for lot in lots]
        for key, lot in leftover:
            has_documents = conn.execute(
                "SELECT 1 FROM stock_move WHERE lot_id = ? "
                "UNION SELECT 1 FROM document_line WHERE lot_id = ? LIMIT 1",
                (lot["id"], lot["id"])).fetchone()
            if has_documents:
                if not lot["retired_at"]:
                    conn.execute(
                        "UPDATE lot SET retired_at = ?, retired_reason = ? WHERE id = ?",
                        (imported_at, "no longer in the register", lot["id"]))
                    stats["retired_lots"] += 1
            else:
                log_removal(conn, "lot", barcode=lot["barcode"], at=imported_at,
                            reason="no longer in the register",
                            detail=f"{lot['production_date']} to {lot['expiry_date']}")
                conn.execute("DELETE FROM allocation WHERE lot_id = ?", (lot["id"],))
                conn.execute("DELETE FROM document_line WHERE lot_id = ?", (lot["id"],))
                conn.execute("DELETE FROM document_alert WHERE lot_id = ?", (lot["id"],))
                # a duplicate points at the lot it was copied from. Dropping the
                # original must not take the duplicate with it: the pointer goes,
                # the duplicate stands as its own register occurrence.
                conn.execute("UPDATE lot SET duplicate_of = NULL WHERE duplicate_of = ?",
                             (lot["id"],))
                conn.execute("DELETE FROM lot WHERE id = ?", (lot["id"],))
                stats["deleted_lots"] += 1

        _mark("leftover")
        # ---- items the register no longer lists and nothing else uses
        # A row the sheet dropped leaves its lot behind to be deleted, and the
        # item that came with it has no reason to stay. Anything the register
        # still lists, or that holds stock, moves or document lines, is kept.
        # Only an item the register no longer lists can be an orphan, so the
        # candidates are chosen in Python first. Asking SQL to prove "nothing
        # holds this item" for every item meant four unindexed scans per item,
        # which turned into minutes once the engine held real stock.
        live_barcodes = set(by_barcode)
        candidates = [row for row in conn.execute("SELECT i.id, i.code, i.name FROM item i")
                      if row["code"] not in live_barcodes]
        for orphan in candidates:
            held = conn.execute(
                "SELECT 1 FROM lot l WHERE l.item_id = ? "
                "UNION SELECT 1 FROM stock_move m WHERE m.item_id = ? "
                "UNION SELECT 1 FROM item_stock s WHERE s.item_id = ? "
                "UNION SELECT 1 FROM document_line d WHERE d.item_id = ? LIMIT 1",
                (orphan["id"], orphan["id"], orphan["id"], orphan["id"])).fetchone()
            if held:
                continue
            conn.execute("DELETE FROM item_barcode WHERE item_id = ?", (orphan["id"],))
            log_removal(conn, "item", code=orphan["code"], name=orphan["name"], at=imported_at,
                        reason="no longer in the register and nothing holds it")
            conn.execute("DELETE FROM item WHERE id = ?", (orphan["id"],))
            stats["dropped_items"] += 1

        _mark("orphans")
        conn.execute(
            "INSERT INTO register_state (id, imported_at, rows, barcodes, source, note) "
            "VALUES (1,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET imported_at = excluded.imported_at, "
            "rows = excluded.rows, barcodes = excluded.barcodes, source = excluded.source, "
            "note = excluded.note",
            (imported_at, len(rows), len(by_barcode), source,
             f"{stats['new_lots']} new, {stats['retired_lots']} retired, "
             f"{stats['deleted_lots']} dropped, {stats['skipped_rows']} skipped, "
             f"{stats['yearless_production']} two-part dates, "
             f"{len(stats['production_year_guard'])} moved before expiry, "
             f"{stats['rows_first_seen_today']} rows first seen today"))
        conn.execute("COMMIT")
        stats["lots_after"] = conn.execute(
            "SELECT COUNT(*) n FROM lot WHERE retired_at IS NULL").fetchone()["n"]
        stats["imported_at"] = imported_at
        stats["lots_without_vendor"] = conn.execute(
            "SELECT COUNT(*) n FROM lot WHERE retired_at IS NULL "
            "AND TRIM(COALESCE(vendor_text,'')) = ''").fetchone()["n"]
        stats["lots_without_window"] = conn.execute(
            "SELECT COUNT(*) n FROM lot WHERE retired_at IS NULL "
            "AND TRIM(COALESCE(policy_text,'')) = ''").fetchone()["n"]
        _mark("state")
        try:
            save_snapshot(db_path, rows, source, imported_at)
            stats["snapshot_saved"] = True
        except OSError as exc:
            # a read-only filesystem must not fail an accepted import
            stats["snapshot_saved"] = False
            stats["snapshot_error"] = str(exc)
        _mark("snapshot")
        stats["phases_ms"] = marks
        return stats
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except Exception:                            # noqa: BLE001 - the apply already failed
            pass
        raise
    finally:
        conn.close()


SNAPSHOT_ENV = "MADFC_SNAPSHOT_FILE"


def snapshot_path(db_path: str) -> str:
    """Where the last accepted register snapshot lives, so a restart keeps it."""
    return os.environ.get(SNAPSHOT_ENV) or os.path.join(
        os.path.dirname(os.path.abspath(db_path)), "register-last.json.gz")


def save_snapshot(db_path: str, rows, source: str, imported_at) -> str:
    """Write the snapshot the engine just accepted, atomically, next to the db."""
    path = snapshot_path(db_path)
    payload = json.dumps({"source": source, "read_at": imported_at, "rows": rows},
                         ensure_ascii=False).encode("utf-8")
    tmp = path + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(gzip.compress(payload, 6))
    os.replace(tmp, path)
    return path


def restore_snapshot(db_path: str, guard: bool = False) -> dict | None:
    """Reload the last accepted snapshot on boot.

    A restart must change nothing a reader can see: same lots, same imported_at.
    The stored snapshot is the engine's own last good read, so it is applied
    without the short-read guard unless the caller asks for it.
    """
    path = snapshot_path(db_path)
    if not os.path.exists(path):
        return None
    try:
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            snap = json.load(fh)
    except (OSError, ValueError):
        return None
    rows = snap.get("rows")
    if not isinstance(rows, list) or not rows:
        return None
    current = register_state(db_path)
    if current and current.get("imported_at") and snap.get("read_at"):
        if str(current["imported_at"]) >= str(snap["read_at"]):
            return None          # the database already holds this read or a newer one
    return apply_snapshot(db_path, {"rows": rows},
                          source=snap.get("source") or "stored snapshot",
                          imported_at=snap.get("read_at"), guard=guard)


STALE_AFTER_MINUTES = 60


def register_state(db_path: str) -> dict | None:
    conn = connect(db_path)
    try:
        row = conn.execute("SELECT * FROM register_state WHERE id = 1").fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def describe_register(state, now: datetime | None = None) -> dict | None:
    """The register block every screen reads: what was read, and how old it is.

    The age is computed here so nobody has to do arithmetic against imported_at,
    and `stale` is the engine's own answer: past an hour without a successful
    read, the data is old and the screen should say so.
    """
    if not state:
        return None
    out = dict(state)
    out["stale_after_minutes"] = STALE_AFTER_MINUTES
    age = None
    raw = out.get("imported_at")
    if raw:
        try:
            when = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            reference = now or datetime.now(timezone.utc)
            if reference.tzinfo is None:
                reference = reference.replace(tzinfo=timezone.utc)
            age = int((reference - when).total_seconds() // 60)
        except ValueError:
            age = None
    out["age_minutes"] = age
    # an unreadable or missing import time is not fresh, it is unknown
    out["stale"] = True if age is None else age >= STALE_AFTER_MINUTES
    return out


def fetch_snapshot(url: str, timeout: int = 60) -> dict:
    """Read a snapshot the publisher serves as JSON."""
    import urllib.request
    request = urllib.request.Request(url, headers={"User-Agent": "madfc-engine"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read()
    return json.loads(body.decode("utf-8"))


def refresh_from_url(db_path: str, url: str, *, attempts: int = 3,
                     imported_at: str | None = None) -> dict:
    """Fetch, guard, retry once or twice, then apply. Never applies a bad read."""
    last = None
    for attempt in range(1, attempts + 1):
        try:
            snapshot = fetch_snapshot(url)
            return apply_snapshot(db_path, snapshot, source=url, imported_at=imported_at)
        except RefreshRefused as exc:
            last = exc
            continue
        except Exception as exc:  # network, JSON, anything
            last = exc
            continue
    if isinstance(last, RefreshRefused):
        raise last
    raise RefreshRefused("read_failed", f"could not read the register: {last}",
                         {"attempts": attempts})


"""Quantities from Odoo, applied to the engine as a snapshot.

Two jobs in one place, because they are the same read:

  * an item exists because Odoo holds stock for its barcode, whether or not the
    expiry register has a row for it - otherwise a product with stock cannot be
    searched, counted or scanned;
  * the quantity on that item is Odoo's, refreshed on the same timer as the
    register.

A read that looks partial is refused and nothing is applied, exactly like the
register: a stale quantity is bad, a truncated one is worse.
"""



def stock_state(db_path: str) -> dict | None:
    """When Odoo was last read, for the screens that show freshness."""
    conn = connect(db_path)
    try:
        row = conn.execute("SELECT * FROM stock_state WHERE id = 1").fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def record_stock_error(db_path: str, message: str) -> None:
    """Keep the reason a stock read failed where a screen can show it."""
    conn = connect(db_path)
    try:
        conn.execute(
            "INSERT INTO stock_state (id, imported_at, rows, source, note) VALUES (1,NULL,NULL,?,?) "
            "ON CONFLICT(id) DO UPDATE SET note = excluded.note, source = excluded.source",
            ("Odoo stock.quant", f"last attempt failed: {message[:200]}"))
        conn.commit()
    finally:
        conn.close()


def _current_items(conn) -> int:
    return conn.execute("SELECT COUNT(*) n FROM item").fetchone()["n"]


def _current_stock_rows(conn) -> int:
    return conn.execute("SELECT COUNT(*) n FROM item_stock").fetchone()["n"]


def check_stock_read(db_path: str, rows, guard: bool = True) -> None:
    """Refuse a read that cannot be the whole warehouse."""
    if not guard:
        return
    if len(rows) < 50:
        raise RefreshRefused("read_too_short",
                             f"the stock read has {len(rows)} barcodes, which is too few to be real",
                             {"rows": len(rows)})
    conn = connect(db_path)
    try:
        held = _current_stock_rows(conn)
    finally:
        conn.close()
    if held and len(rows) < held / 2:
        raise RefreshRefused("read_too_short",
                             f"the stock read has {len(rows)} barcodes against {held} on the engine, "
                             "which looks like a partial read",
                             {"rows": len(rows), "engine_stock_rows": held})


def apply_stock_snapshot(db_path: str, snapshot: dict, *, source: str = "odoo",
                         read_at: str | None = None, guard: bool = True) -> dict:
    """Create missing items and set every quantity to what Odoo says."""
    rows = snapshot.get("rows")
    if not isinstance(rows, list) or not rows:
        raise RefreshRefused("read_failed", "the stock snapshot has no rows", {})
    check_stock_read(db_path, rows, guard=guard)
    read_at = read_at or snapshot.get("read_at") or now_utc()
    stats = {"read_rows": len(rows), "new_items": 0, "updated_items": 0,
             "zeroed": 0, "unchanged": 0, "skipped_rows": 0, "read_at": read_at}
    conn = connect(db_path)
    try:
        e = Engine(conn)
        seen = set()
        for row in rows:
            barcode = str(row.get("barcode") or "").strip()
            if not barcode:
                stats["skipped_rows"] += 1
                continue
            seen.add(barcode)
            name = (row.get("product") or "").strip() or f"Odoo item {barcode}"
            qty = row.get("on_hand")
            try:
                qty = float(qty)
            except (TypeError, ValueError):
                stats["skipped_rows"] += 1
                continue
            item = conn.execute("SELECT id FROM item WHERE code = ?", (barcode,)).fetchone()
            if item is None:
                # an item exists because Odoo holds stock for it, register or no register
                item_id = e.add_item(barcode, name, barcodes=[barcode])
                stats["new_items"] += 1
            else:
                item_id = item["id"]
            existing = conn.execute("SELECT qty FROM item_stock WHERE item_id = ?",
                                    (item_id,)).fetchone()
            if existing is None:
                conn.execute("INSERT INTO item_stock (item_id, qty, source, read_at) "
                             "VALUES (?,?,?,?)", (item_id, qty, source, read_at))
                stats["updated_items"] += 1
            elif abs(float(existing["qty"]) - qty) > 1e-9:
                conn.execute("UPDATE item_stock SET qty = ?, source = ?, read_at = ? "
                             "WHERE item_id = ?", (qty, source, read_at, item_id))
                stats["updated_items"] += 1
            else:
                conn.execute("UPDATE item_stock SET read_at = ? WHERE item_id = ?",
                             (read_at, item_id))
                stats["unchanged"] += 1
        # a barcode the read no longer carries holds nothing: the read covers the
        # whole warehouse, so its absence is an answer, not a gap
        for stock in conn.execute("SELECT s.item_id, i.code FROM item_stock s "
                                  "JOIN item i ON i.id = s.item_id").fetchall():
            if stock["code"] in seen:
                continue
            conn.execute("UPDATE item_stock SET qty = 0, source = ?, read_at = ? "
                         "WHERE item_id = ?", (source, read_at, stock["item_id"]))
            stats["zeroed"] += 1
        conn.execute(
            "INSERT INTO stock_state (id, imported_at, rows, source, note) VALUES (1,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET imported_at = excluded.imported_at, "
            "rows = excluded.rows, source = excluded.source, note = excluded.note",
            (read_at, len(rows), source,
             f"{stats['new_items']} new items, {stats['updated_items']} updated, "
             f"{stats['zeroed']} zeroed"))
        conn.commit()
        stats["items_after"] = _current_items(conn)
        return stats
    finally:
        conn.close()


"""Read quantities from Odoo, read-only, from inside the engine.

Odoo is the source of quantities, so the engine reads it on the same timer as the
register. The connection settings come from the environment; without them the
reader is simply off and /health says the stock read has never happened.

Only read methods are used. Nothing here can write to Odoo.
"""

import json
import os
import urllib.request


LOCATIONS = ("FC/Stock/MADFC",)
ODOO_TIMEOUT = 60


def settings() -> dict | None:
    url = (os.environ.get("ODOO_URL") or "").rstrip("/")
    db = os.environ.get("ODOO_DATABASE") or ""
    login = os.environ.get("ODOO_USERNAME") or ""
    key = os.environ.get("ODOO_API_KEY") or ""
    if not (url and db and login and key):
        return None
    return {"url": url if url.endswith("/jsonrpc") else url + "/jsonrpc",
            "db": db, "login": login, "key": key}


def describe_odoo_reader() -> dict:
    """What reads Odoo, and whether this process is one of them.

    Only one path may write quantities. The in-process reader is off unless
    MADFC_ODOO_READER=on, because a second reader whose credential is stale does
    nothing but put a failure line on the health page beside real numbers.
    """
    in_process = os.environ.get("MADFC_ODOO_READER") == "on"
    cfg = settings()
    if not cfg:
        return {"configured": False, "in_process": in_process,
                "reason": "ODOO_URL, ODOO_DATABASE, ODOO_USERNAME and ODOO_API_KEY "
                          "are not all set",
                "quantity_writer": "publisher" if not in_process else "in-process reader"}
    return {"configured": True, "in_process": in_process, "login": cfg["login"],
            "quantity_writer": "in-process reader" if in_process else "publisher"}


def _rpc(cfg: dict, service: str, method: str, args: list):
    payload = json.dumps({"jsonrpc": "2.0", "method": "call",
                          "params": {"service": service, "method": method, "args": args}}).encode()
    request = urllib.request.Request(cfg["url"], data=payload,
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=ODOO_TIMEOUT) as response:
        body = json.loads(response.read().decode("utf-8"))
    if "error" in body:
        message = body["error"].get("data", {}).get("message") or body["error"].get("message")
        raise RuntimeError(f"{method}: {message}")
    return body.get("result")


def execute_kw(cfg: dict, uid: int, model: str, method: str, args: list, kwargs=None):
    return _rpc(cfg, "object", "execute_kw",
                [cfg["db"], uid, cfg["key"], model, method, args, kwargs or {}])


def read_stock(cfg: dict | None = None) -> list[dict]:
    """Every barcode with a quantity on the MADFC shelf, and nowhere else.

    FC/Stock/MADFC only. MADFC-RETURN, MADFC-EXPIRY, MADFC-SCRAP, the old
    locations and the transit locations are not stock on the shelf, and adding
    them in would tell the floor there is more in the warehouse than there is.
    """
    cfg = cfg or settings()
    if not cfg:
        raise RuntimeError("no Odoo settings")
    uid = _rpc(cfg, "common", "authenticate", [cfg["db"], cfg["login"], cfg["key"], {}])
    if not uid:
        raise RuntimeError("Odoo refused the login")
    places = execute_kw(cfg, uid, "stock.location", "search_read",
                        [[("complete_name", "in", list(LOCATIONS))]],
                        {"fields": ["id", "complete_name"]})
    ids = [p["id"] for p in places]
    if not ids:
        raise RuntimeError("neither MADFC location was found")
    quants = execute_kw(cfg, uid, "stock.quant", "search_read",
                        [[("location_id", "in", ids)]],
                        {"fields": ["product_id", "quantity"]})
    totals: dict[int, float] = {}
    for quant in quants:
        product = quant["product_id"]
        pid = product[0] if isinstance(product, list) else product
        totals[pid] = totals.get(pid, 0.0) + float(quant.get("quantity") or 0)
    rows = []
    if totals:
        products = execute_kw(cfg, uid, "product.product", "read",
                              [list(totals)], {"fields": ["barcode", "name", "default_code"]})
        for product in products:
            barcode = (product.get("barcode") or product.get("default_code") or "").strip()
            if not barcode:
                continue
            rows.append({"barcode": barcode, "product": product.get("name") or "",
                         "on_hand": round(totals.get(product["id"], 0.0), 4)})
    return rows


def refresh_stock(db_path: str, *, attempts: int = 3) -> dict:
    """Read Odoo and apply it; a bad read is retried and never applied."""
    last = None
    for _ in range(attempts):
        try:
            rows = read_stock()
            return apply_stock_snapshot(db_path, {"rows": rows}, source="Odoo stock.quant")
        except Exception as exc:                     # noqa: BLE001 - retried below
            last = exc
    record_stock_error(db_path, str(last))
    raise RuntimeError(f"the Odoo read failed {attempts} times: {last}")


def _masked(value: str) -> str:
    if not value:
        return "(empty)"
    return f"{value[:3]}...{value[-2:]} (len {len(value)})" if len(value) > 6 else "(short)"


def _post(url: str, payload: dict, key: str | None = None) -> dict:
    headers = {"Content-Type": "application/json"}
    if key:
        headers["X-Odoo-Api-Key"] = key
    request = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers)
    with urllib.request.urlopen(request, timeout=ODOO_TIMEOUT) as response:
        return json.loads(response.read().decode("utf-8"))


def diagnose_odoo(cfg: dict | None = None) -> dict:
    """Say exactly what this client sends, and which way of sending it works.

    The key is never included, only its shape. Every attempt is a read.
    """
    cfg = cfg or settings()
    if not cfg:
        return {"configured": False, "reason": describe_odoo_reader()["reason"]}
    url = cfg["url"]
    base = url[:-len("/jsonrpc")] if url.endswith("/jsonrpc") else url
    report = {
        "configured": True,
        "url": url,
        "url_without_jsonrpc": base,
        "db": cfg["db"],
        "login": cfg["login"],
        "key": _masked(cfg["key"]),
        "attempts": [],
    }

    def attempt(name, fn):
        try:
            report["attempts"].append({"name": name, "ok": True, "result": fn()})
        except Exception as exc:                     # noqa: BLE001 - reported, not raised
            report["attempts"].append({"name": name, "ok": False, "error": str(exc)[:300]})

    def rpc(service, method, args, target=url):
        body = _post(target, {"jsonrpc": "2.0", "method": "call",
                              "params": {"service": service, "method": method, "args": args}})
        if "error" in body:
            raise RuntimeError(body["error"].get("data", {}).get("message")
                               or body["error"].get("message"))
        return body.get("result")

    attempt("common.authenticate(db, login, key, {})",
            lambda: rpc("common", "authenticate", [cfg["db"], cfg["login"], cfg["key"], {}]))
    attempt("common.authenticate(db, login, key)",
            lambda: rpc("common", "authenticate", [cfg["db"], cfg["login"], cfg["key"]]))
    attempt("common.login(db, login, key)",
            lambda: rpc("common", "login", [cfg["db"], cfg["login"], cfg["key"]]))
    attempt("web/session/authenticate",
            lambda: _post(f"{base}/web/session/authenticate",
                          {"jsonrpc": "2.0", "params": {"db": cfg["db"], "login": cfg["login"],
                                                        "password": cfg["key"]}}).get("result"))
    return report


"""MADFC phone screens: a small server over the imported engine copy.

    python3 -m madfc.web [db-path] [port]

Arabic first, RTL, built for a phone held in one hand at a shelf. Every search
box has a scan button; every list item opens the lot.
"""

import json
import os
import sys
import threading
import time
import urllib.parse
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


DB_PATH = os.environ.get("MADFC_DB", "/tmp/madfc.db")
SEED = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seed.json.gz")
TOKEN = os.environ.get("MADFC_TOKEN", "")
ZONES = ["DC", "Exp", "FC"]

CSS = """
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{margin:0;font-family:-apple-system,"Segoe UI",Tahoma,Arial,sans-serif;background:#0f172a;color:#e8eefc}
a{color:inherit;text-decoration:none}
.wrap{max-width:520px;margin:0 auto;padding:0 14px 96px}
header{position:sticky;top:0;z-index:5;background:#111c33;border-bottom:1px solid #22314f;padding:12px 14px}
header .row{display:flex;align-items:center;gap:10px;max-width:520px;margin:0 auto}
.logo{font-weight:700;font-size:17px}
.logo small{display:block;font-weight:400;font-size:11px;color:#8ea4c8}
.card{background:#16213a;border:1px solid #22314f;border-radius:14px;padding:14px;margin:12px 0}
.card h2{margin:0 0 10px;font-size:15px;color:#a9bde0;font-weight:600}
.search{display:flex;gap:8px}
.search input{flex:1;font-size:17px;padding:14px;border-radius:12px;border:1px solid #2c3d5f;background:#0d1628;color:#fff}
button,.btn{font-size:17px;padding:14px 16px;border-radius:12px;border:0;background:#2563eb;color:#fff;font-weight:600;display:inline-block;text-align:center}
.btn.scan{background:#0e7490;min-width:74px}
.btn.ghost{background:#1d2b47;color:#cfe0ff}
.btn.warn{background:#b45309}
.btn.danger{background:#b91c1c}
.btn.big{display:block;width:100%;margin:10px 0;font-size:18px;padding:18px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
label{display:block;font-size:13px;color:#9fb3d6;margin:10px 0 6px}
input,select{width:100%;font-size:17px;padding:14px;border-radius:12px;border:1px solid #2c3d5f;background:#0d1628;color:#fff}
.muted{color:#8ea4c8;font-size:13px}
.pill{display:inline-block;font-size:12px;padding:4px 9px;border-radius:999px;background:#1d2b47;color:#bcd0f0;margin:0 0 0 6px}
.pill.red{background:#7f1d1d;color:#fecaca}
.pill.amber{background:#78350f;color:#fde68a}
.pill.green{background:#14532d;color:#bbf7d0}
.lot{display:block;border:1px solid #22314f;border-radius:12px;padding:12px;margin:10px 0;background:#101a2e}
.lot .top{display:flex;justify-content:space-between;align-items:baseline}
.qty{font-size:22px;font-weight:700}
.arow{display:flex;flex-direction:column;gap:2px;padding:10px 0;border-bottom:1px solid #1f2d49}
.arow .name{font-size:15px}
.arow .meta{color:#8ea4c8;font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.alert{background:#3b1d1d;border:1px solid #7f1d1d;color:#fecaca;border-radius:12px;padding:12px;margin:12px 0;font-size:14px}
.ok{background:#0f2f22;border:1px solid #14532d;color:#bbf7d0;border-radius:12px;padding:12px;margin:12px 0;font-size:14px}
table{width:100%;border-collapse:collapse;font-size:14px;table-layout:auto}
td,th{padding:9px 4px;border-bottom:1px solid #1f2d49;text-align:right;white-space:nowrap}
th{color:#8ea4c8;font-weight:600;font-size:12px}
nav{position:fixed;bottom:0;left:0;right:0;background:#111c33;border-top:1px solid #22314f;display:flex}
nav a{flex:1;text-align:center;padding:12px 4px;font-size:12px;color:#9fb3d6}
nav a b{display:block;font-size:19px;font-weight:400}
h1{font-size:20px;margin:16px 0 4px}
"""


def qty_txt(value) -> str:
    """A quantity that may not exist yet: lots are counted before they have one."""
    return "unallocated" if value is None else f"{value:g}"


def esc(value) -> str:
    return (str(value) if value is not None else "").replace("&", "&amp;").replace(
        "<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _age_text(minutes: int) -> str:
    if minutes < 60:
        return f"{minutes} min"
    hours, rest = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {rest} min" if rest else f"{hours} h"
    days, hours = divmod(hours, 24)
    return f"{days} d {hours} h" if hours else f"{days} d"


def register_notice(conn) -> str:
    """One line on every screen: how old the register data is, in plain words.

    A stale register is the failure that looks like success - the page works, the
    dates are just wrong - so it gets the alarm styling, not a footnote.
    """
    state = conn.execute("SELECT * FROM register_state WHERE id = 1").fetchone()
    reg = describe_register(dict(state) if state else None)
    if not reg or not reg.get("imported_at"):
        return ('<div class="alert">The register has not been read yet. Dates on this '
                'screen are from the last import and may be old.</div>')
    when = str(reg["imported_at"])
    try:
        stamp = datetime.fromisoformat(when.replace("Z", "+00:00"))
        shown = stamp.strftime("%d %b, %H:%M")
    except ValueError:
        shown = when
    age = reg.get("age_minutes")
    if age is None:
        return (f'<div class="alert">Register last read {esc(shown)}; its age cannot be '
                'worked out. Treat the dates as old.</div>')
    if reg.get("stale"):
        return (f'<div class="alert">Register data is {_age_text(age)} old - last read '
                f'{esc(shown)}. The 15-minute refresh has not run since.</div>')
    return (f'<div class="muted">Register read {_age_text(age)} ago '
            f'({esc(shown)}) · {reg.get("rows", 0):,} rows</div>')


def page(title: str, body: str, back: str = "/") -> str:
    return f"""<!doctype html><html lang="en" dir="ltr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1">
<title>{esc(title)}</title><style>{CSS}</style></head><body>
<header><div class="row"><a href="{esc(back)}" class="btn ghost">Back</a>
<div class="logo">Madfc warehouse<small>inventory</small></div></div></header>
<div class="wrap">{body}</div>
<nav><a href="/"><b>⌂</b>Home</a><a href="/alerts"><b>⚠</b>Alerts</a>
<a href="/?focus=scan"><b>▣</b>Scan</a><a href="/receive"><b>＋</b>Receive</a></nav>
</body></html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "madfc/0.1"

    def log_message(self, *args):
        pass

    def _db(self):
        conn = connect(DB_PATH)
        return conn, Engine(conn), Queries(conn)

    def _send(self, body: str, status: int = 200, ctype: str = "text/html; charset=utf-8"):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _api(self, method, path, query, raw):
        """The site's contract: bearer token, JSON in, JSON out, no cookie gate."""
        headers = {k.lower(): v for k, v in self.headers.items()}
        started = time.perf_counter()
        status, payload = Api(DB_PATH).handle(method, path, query, headers, raw)
        handled = time.perf_counter()
        if method != "GET" and status < 400:
            # a write is only durable once it is in Supabase; say so in the reply
            try:
                saved = save_database(DB_PATH)
                if isinstance(payload, dict):
                    payload["durable"] = {"saved": bool(saved.get("saved")),
                                          "reason": saved.get("reason")}
            except Exception as exc:
                if isinstance(payload, dict):
                    payload["durable"] = {"saved": False, "error": str(exc)}
        finished = time.perf_counter()
        if isinstance(payload, dict):
            # the split between the engine's own work and the upload, so a slow
            # post says which half is slow instead of just being slow
            payload["timings_ms"] = {"handle": round((handled - started) * 1000, 1),
                                     "durable": round((finished - handled) * 1000, 1)}
        self._json(payload, status)

    def _json(self, payload, status=200):
        self._send(json.dumps(payload, ensure_ascii=False), status,
                   "application/json; charset=utf-8")

    def _redirect(self, location):
        self.send_response(303)
        self.send_header("Location", location)
        self.end_headers()

    def _form(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8") if length else ""
        return {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}

    def _allowed(self) -> bool:
        if not TOKEN:
            return True
        cookie = self.headers.get("Cookie") or ""
        return f"madfc={TOKEN}" in cookie

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path, query = parsed.path, urllib.parse.parse_qs(parsed.query)
        if path.startswith("/api/v1/"):
            self._api("GET", path, query, b"")
            return
        if TOKEN and path.startswith("/d/"):
            if path.rstrip("/") == f"/d/{TOKEN}":
                self.send_response(303)
                self.send_header("Set-Cookie", f"madfc={TOKEN}; Path=/; HttpOnly; SameSite=Lax; Max-Age=604800")
                self.send_header("Location", "/")
                self.end_headers()
                return
            self._send(page("Not found", "<p class='card'>Page not found</p>"), 404)
            return
        if not self._allowed():
            self._send(page("Not found", "<p class='card'>Page not found</p>"), 404)
            return
        conn, e, q = self._db()
        try:
            if path == "/":
                self._send(page("Madfc", self.home(q, query)))
            elif path == "/scan":
                barcode = (query.get("barcode") or [""])[0].strip()
                self._send(page("Scan", self.scan(e, q, barcode)))
            elif path == "/lot":
                self._send(page("Lot", self.lot_page(e, q, query)))
            elif path == "/receive":
                self._send(page("Receive", self.receive_form(e, q, query)))
            elif path == "/issue":
                self._send(page("Issue", self.issue_form(e, q, query)))
            elif path == "/count":
                self._send(page("Count", self.count_form(e, q, query)))
            elif path == "/correct":
                self._send(page("Correct lot", self.correct_form(e, q, query)))
            elif path == "/alerts":
                self._send(page("Alerts", self.alerts_page(e, q)))
            elif path == "/api/search":
                self._json(self.search(e, q, (query.get("q") or [""])[0]))
            else:
                self._send(page("Not found", "<p class='card'>Page not found</p>"), 404)
        except EngineError as exc:
            self._send(page("Error", f"<div class='alert'>{esc(exc.code)}: {esc(exc.message)}</div>"),
                       400)
        finally:
            conn.close()

    def do_POST(self):
        if urllib.parse.urlparse(self.path).path.startswith("/api/v1/"):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            self._api("POST", urllib.parse.urlparse(self.path).path,
                      urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query), raw)
            return
        if not self._allowed():
            self._json({"error": "not found"}, 404)
            return
        path = urllib.parse.urlparse(self.path).path
        form = self._form()
        conn, e, q = self._db()
        try:
            if path == "/api/receive":
                barcode = form.get("barcode", "").strip()
                doc = e.receive(form.get("author") or "team", form.get("date") or local_today(), [{
                    "item": form.get("item") or barcode,
                    "barcode": barcode,
                    "production_date": form.get("production", ""),
                    "expiry_date": form.get("expiry", ""),
                    "qty": float(form.get("qty") or 0),
                    "to": form.get("location") or "DC",
                }], reason=form.get("reason") or "receipt", source_ref="phone")
                self._redirect(f"/lot?barcode={urllib.parse.quote(barcode)}&posted={doc['number']}")
            elif path == "/api/issue":
                doc = e.issue(form.get("author") or "team", form.get("date") or local_today(), [{
                    "item": form.get("item"), "lot_id": form.get("lot", ""),
                    "from": form.get("from") or "DC",
                    "to": form.get("to") or "CUSTOMER",
                    "qty": float(form.get("qty") or 0),
                }], reason=form.get("reason") or "sale")
                self._redirect(f"/lot?barcode={urllib.parse.quote(form.get('barcode',''))}"
                               f"&posted={doc['number']}")
            elif path == "/api/count":
                line = {"item": form.get("item"), "location": form.get("location") or "DC",
                        "counted_qty": float(form.get("counted") or 0)}
                if form.get("lot"):
                    line["lot_id"] = form["lot"]
                else:
                    line["barcode"] = form.get("barcode", "")
                    line["production_date"] = form.get("production", "")
                    line["expiry_date"] = form.get("expiry", "")
                doc = e.count(form.get("author") or "team", form.get("date") or local_today(),
                              [line], reason=form.get("reason") or "count")
                self._redirect(f"/lot?barcode={urllib.parse.quote(form.get('barcode',''))}"
                               f"&posted={doc['number']}")
            elif path == "/api/correct":
                result = self.correct(e, form)
                self._redirect(f"/lot?barcode={urllib.parse.quote(form.get('barcode',''))}"
                               f"&posted={urllib.parse.quote(result)}")
            else:
                self._json({"error": "unknown endpoint"}, 404)
        except EngineError as exc:
            self._json({"error": exc.code, "message": exc.message, "detail": exc.detail}, 400)
        except ValueError as exc:
            self._json({"error": "bad_value", "message": str(exc)}, 400)
        finally:
            conn.close()

    # -------------------------------------------------------------------- views
    def home(self, q, query) -> str:
        counts = q.alert_counts()
        expiring = q.expiring(local_today(), within_days=7)
        returns = q.must_return_this_week(local_today())
        docs = q.documents(limit=5)
        focus = "autofocus" if (query.get("focus") or [""])[0] == "scan" else ""
        rows = "".join(
            f"<tr><td>{esc(d['number'])}</td><td>{esc(d['doc_type'])}</td>"
            f"<td>{esc(d['author'])}</td><td>{esc(d['status'])}</td></tr>" for d in docs)
        return f"""
{register_notice(q.conn)}
<div class="card"><h2>Search or scan</h2>
<form class="search" action="/scan" method="get">
<input name="barcode" placeholder="Item name or barcode" {focus} autocomplete="off">
<button class="btn scan" type="submit">▣ Scan</button></form>
<div class="muted">Type two letters to see items</div>
<div id="results"></div></div>
<div class="grid">
<a class="btn big" href="/receive">＋ Receive</a>
<a class="btn big warn" href="/?focus=scan">− Issue</a>
<a class="btn big ghost" href="/count">▤ Count</a>
<a class="btn big ghost" href="/alerts">⚠ Alerts</a>
</div>
<div class="card"><h2>Alerts</h2>
<div class="muted">Issued after expiry: {counts['expired']} · Below minimum shelf life: {counts['short_life']}</div>
<div class="muted">Expiring within 7 days: {len(expiring)} lots · Returns due this week: {len(returns['due_this_week'])} · Overdue: {len(returns['overdue'])}</div>
<div class="muted">Quantities appear after the first count on a lot; until then a lot is listed by its register dates.</div>
</div>
<div class="card"><h2>Recent documents</h2><table>
<tr><th>Number</th><th>Type</th><th>Author</th><th>Status</th></tr>{rows}</table></div>
<script>
const box=document.querySelector('input[name=barcode]'), out=document.getElementById('results');
let t; box.addEventListener('input',()=>{{clearTimeout(t);t=setTimeout(async()=>{{
 const v=box.value.trim(); if(v.length<2){{out.innerHTML='';return;}}
 const r=await fetch('/api/search?q='+encodeURIComponent(v)); const rows=await r.json();
 out.innerHTML=rows.map(x=>`<a class="lot" href="/lot?barcode=${{encodeURIComponent(x.barcode)}}">
 <div class="top"><b>${{x.name}}</b><span class="qty">${{x.qty === null ? 'unallocated' : x.qty}}</span></div>
 <div class="muted">${{x.barcode}} · ${{x.lots}} lots · Odoo ${{x.odoo_qty === null ? '?' : x.odoo_qty}} · counted ${{x.qty === null ? 'not yet' : x.qty}}</div></a>`).join('')||'<div class="muted">No results</div>';
}},200);}});
</script>"""

    def search(self, e, q, text: str) -> list[dict]:
        text = (text or "").strip()
        if len(text) < 2:
            return []
        rows = q.conn.execute(
            # no COALESCE: a lot nobody has counted has no quantity, and 0 would
            # claim it was counted and found empty
            "SELECT i.code AS barcode, i.name, SUM(v.qty) AS qty, s.qty AS odoo_qty, "
            "COUNT(DISTINCT l.id) AS lots FROM item i "
            "LEFT JOIN lot l ON l.item_id = i.id LEFT JOIN v_lot_total v ON v.lot_id = l.id "
            "LEFT JOIN item_stock s ON s.item_id = i.id "
            "WHERE i.code LIKE ? OR i.name LIKE ? GROUP BY i.id ORDER BY odoo_qty DESC, qty DESC LIMIT 20",
            (f"%{text}%", f"%{text}%")).fetchall()
        return [dict(r) for r in rows]

    def scan(self, e, q, barcode: str) -> str:
        view = q.product_view(barcode)
        if not view.get("found"):
            return f"""<div class="card"><h2>New barcode</h2>
<div class="muted">{esc(barcode)} is not registered. Register it with a receipt or a count.</div>
<a class="btn big" href="/receive?barcode={urllib.parse.quote(barcode)}">＋ Receive the lot</a>
<a class="btn big ghost" href="/count?barcode={urllib.parse.quote(barcode)}">▤ Count it on the shelf</a></div>"""
        item = view["item"] or {}
        head = f"""<div class="card"><h2>{esc(item.get('name') or barcode)}</h2>
<div class="muted">{esc(barcode)} · {len(view['lots'])} lots · {esc(item.get('category') or '')}</div>"""
        if not view["counted"]:
            head += f"""<div class="alert" style="background:#0b2a3a;border-color:#0e7490;color:#bae6fd">
Odoo total: <b>{view['total']:g}</b>, unallocated across the lots.
The first count allocates it. Below are lot dates only, no quantities.</div>"""
        elif view["unallocated"] > 0:
            head += f"""<div class="alert">Allocated to lots: {view['allocated_total']:g} ·
still unallocated: <b>{view['unallocated']:g}</b></div>"""
        head += f"""<div class="grid"><a class="btn" href="/receive?barcode={urllib.parse.quote(barcode)}">＋ Receive</a>
<a class="btn ghost" href="/count?barcode={urllib.parse.quote(barcode)}">▤ Count</a></div></div>"""
        lots = "".join(self.lot_card(lot, view["counted"]) for lot in view["lots"])
        return head + lots

    def lot_card(self, lot: dict, counted: bool) -> str:
        pill = ""
        if lot.get("duplicate"):
            pill += "<span class='pill amber'>Duplicate</span>"
        if lot["expiry_date"] < local_today():
            pill += "<span class='pill red'>Expired</span>"
        if counted:
            body = f"<span class='qty'>{lot['qty']:g}</span>"
            places = " · ".join(f"{k}: {v:g}" for k, v in lot["locations"].items()) or "No stock"
        else:
            body = "<span class='pill'>Unallocated</span>"
            places = "Quantity is known after the first count"
        issue_link = ""
        if counted and lot["qty"] > 0:
            issue_link = (f"<a class='btn warn' href='/issue?lot={esc(lot['lot_id'])}"
                          f"&barcode={esc(lot['barcode'])}'>− Issue</a>")
        actions = f"""<div class="grid" style="margin-top:10px">
<a class="btn ghost" href="/count?lot={esc(lot['lot_id'])}&barcode={esc(lot['barcode'])}">▤ Count</a>
<a class="btn ghost" href="/correct?lot={esc(lot['lot_id'])}&barcode={esc(lot['barcode'])}">✎ Correct</a>
{issue_link}</div>"""
        return f"""<div class="lot"><div class="top"><div>
<b>Production {esc(lot['production_date'])}</b><div class="muted">Expiry {esc(lot['expiry_date'])}
· Return {esc(lot['return_due_date'] or '-')} {pill}</div></div>{body}</div>
<div class="muted">{esc(places)}</div>{actions}</div>"""

    def lot_page(self, e, q, query) -> str:
        barcode = (query.get("barcode") or [""])[0].strip()
        posted = (query.get("posted") or [""])[0]
        banner = f"<div class='ok'>Posted document {esc(posted)}</div>" if posted else ""
        return banner + self.scan(e, q, barcode)

    def _zone_options(self, q, selected: str = "") -> str:
        return "".join(
            f"<option value='{z}'{' selected' if z == selected else ''}>{z}</option>" for z in ZONES)

    def receive_form(self, e, q, query) -> str:
        barcode = (query.get("barcode") or [""])[0].strip()
        item = q.conn.execute("SELECT * FROM item WHERE code = ?", (barcode,)).fetchone()
        name = item["name"] if item else ""
        return f"""<div class="card"><h2>Receive a lot</h2>
<form method="post" action="/api/receive">
<label>Barcode</label><div class="search">
<input name="barcode" value="{esc(barcode)}" autofocus autocomplete="off">
<button class="btn scan" type="button" onclick="document.querySelector('[name=barcode]').focus()">▣</button>
</div>
<label>Item</label><input value="{esc(name)}" readonly>
<label>Location</label><select name="location">{self._zone_options(q, 'DC')}</select>
<label>Production date</label><input type="date" name="production" required>
<label>Expiry date</label><input type="date" name="expiry">
<div class="muted">Leave expiry empty and it is derived from the item policy</div>
<label>Quantity</label><input type="number" name="qty" inputmode="decimal" step="any" required>
<label>Reason</label><input name="reason" value="Delivery from supplier">
<input type="hidden" name="item" value="{esc(barcode)}">
<button class="btn big" type="submit">Post receipt</button>
</form></div>"""

    def issue_form(self, e, q, query) -> str:
        lot_id = (query.get("lot") or [""])[0]
        barcode = (query.get("barcode") or [""])[0]
        lot = q.conn.execute("SELECT * FROM lot WHERE id = ?", (lot_id,)).fetchone()
        if lot is None:
            return "<div class='card'>Lot not found</div>"
        item = q.conn.execute("SELECT * FROM item WHERE id = ?", (lot["item_id"],)).fetchone()
        places = q.lot_balance(lot_id)
        warn = ""
        if lot["expiry_date"] < local_today():
            warn = (f"<div class='alert'>This lot expired on {esc(lot['expiry_date'])}. "
                    "The issue will post and be recorded in alerts.</div>")
        elif lot["policy_snapshot"]:
            snap = json.loads(lot["policy_snapshot"])
            min_days = snap.get("min_remaining_days") or 0
            left = (date.fromisoformat(lot["expiry_date"]) - date.fromisoformat(local_today())).days
            if min_days and left < min_days:
                warn = (f"<div class='alert'>{left} days to expiry, policy minimum {min_days}. "
                        "The issue will post with an alert.</div>")
        options = "".join(f"<option value='{esc(k)}'>{esc(k)} ({v:g})</option>"
                          for k, v in places.items())
        return f"""<div class="card"><h2>Issue from lot</h2>
<div class="muted">{esc(item['name'])} · expiry {esc(lot['expiry_date'])}</div>{warn}
<form method="post" action="/api/issue">
<label>From</label><select name="from">{options}</select>
<label>To</label><select name="to">
<option value="CUSTOMER">Customer</option><option value="SUPPLIER">Return to supplier</option>
<option value="SCRAP-EXT">Scrap</option></select>
<label>Reason</label><select name="reason">
<option value="sale">Sale</option><option value="supplier_return">Supplier return</option>
<option value="damage">Damaged</option><option value="expiry">Expired</option>
<option value="sample">Sample</option></select>
<label>Quantity</label><input type="number" name="qty" inputmode="decimal" step="any" required autofocus>
<input type="hidden" name="lot" value="{esc(lot_id)}">
<input type="hidden" name="item" value="{esc(item['code'])}">
<input type="hidden" name="barcode" value="{esc(barcode)}">
<button class="btn big warn" type="submit">Post issue</button></form></div>"""

    def count_form(self, e, q, query) -> str:
        barcode = (query.get("barcode") or [""])[0].strip()
        lot_id = (query.get("lot") or [""])[0]
        lot = q.conn.execute("SELECT * FROM lot WHERE id = ?", (lot_id,)).fetchone() if lot_id else None
        view = q.product_view(barcode) if barcode else None
        pool = ""
        if view and view.get("found") and view["unallocated"] > 0:
            pool = (f"<div class='alert' style='background:#0b2a3a;border-color:#0e7490;"
                    f"color:#bae6fd'>Odoo total for this item is {view['total']:g} and unallocated. "
                    "This count allocates it across the lots.</div>")
        known = ""
        if lot is not None:
            places = q.lot_balance(lot_id)
            known = (f"<div class='muted'>Registered lot: expiry {esc(lot['expiry_date'])} · "
                     f"{esc(', '.join(f'{k}: {v:g}' for k, v in places.items()) or 'no stock')}</div>")
        register = ""
        if lot is None:
            register = """<label>Production date</label><input type="date" name="production" required>
<label>Expiry date</label><input type="date" name="expiry" required>
<div class="muted">This barcode is not registered at this location. The count will register it
and post the stock.</div>"""
        return f"""<div class="card"><h2>Count</h2>
<form method="post" action="/api/count">
<label>Barcode</label><div class="search">
<input name="barcode" value="{esc(barcode)}" autofocus autocomplete="off">
<button class="btn scan" type="button" onclick="document.querySelector('[name=barcode]').focus()">▣</button>
</div>
<label>Location</label><select name="location">{self._zone_options(q, 'DC')}</select>
{pool}{known}{register}
<label>Counted quantity</label><input type="number" name="counted" inputmode="decimal" step="any" required>
<input type="hidden" name="item" value="{esc(barcode)}">
<input type="hidden" name="lot" value="{esc(lot_id)}">
<button class="btn big" type="submit">Post count</button></form></div>"""

    def correct_form(self, e, q, query) -> str:
        lot_id = (query.get("lot") or [""])[0]
        barcode = (query.get("barcode") or [""])[0]
        lot = q.conn.execute("SELECT * FROM lot WHERE id = ?", (lot_id,)).fetchone()
        if lot is None:
            return "<div class='card'>Lot not found</div>"
        places = q.lot_balance(lot_id)
        return f"""<div class="card"><h2>Correct lot data</h2>
<div class="muted">Expiry {esc(lot['expiry_date'])} · production {esc(lot['production_date'])}
· {esc(', '.join(f'{k}: {v:g}' for k, v in places.items()) or 'no stock')}</div>
<form method="post" action="/api/correct">
<label>Correct production date</label><input type="date" name="production" value="{esc(lot['production_date'])}" required>
<label>Correct expiry date</label><input type="date" name="expiry" value="{esc(lot['expiry_date'])}" required>
<div class="muted">If the lot holds stock, it moves to the corrected lot by a transfer document
and the old lot stays in the record at zero.</div>
<input type="hidden" name="lot" value="{esc(lot_id)}">
<input type="hidden" name="barcode" value="{esc(barcode)}">
<button class="btn big" type="submit">Correct the lot</button></form></div>"""

    def correct(self, e, form) -> str:
        lot_id = form.get("lot", "")
        lot = e.conn.execute("SELECT * FROM lot WHERE id = ?", (lot_id,)).fetchone()
        if lot is None:
            raise EngineError("no_lot", "lot not found")
        production, expiry = form.get("production", ""), form.get("expiry", "")
        if (production, expiry) == (lot["production_date"], lot["expiry_date"]):
            raise EngineError("no_change", "dates are unchanged")
        item = e.item(lot["item_id"])
        new_lot = e.create_lot(item["id"], lot["barcode"], production, expiry,
                               received_on=form.get("date") or local_today(),
                               source_ref=f"correction of {lot_id}")
        places = Queries(e.conn).lot_balance(lot_id)
        if not places:
            return "corrected lot created with no stock"
        out = [{"item": item["code"], "lot_id": lot_id, "from": loc, "qty": qty, "to": "ADJ"}
               for loc, qty in places.items()]
        doc = e.transfer(form.get("author") or "team", form.get("date") or local_today(),
                         out, reason="lot data correction")
        back = [{"item": item["code"], "lot_id": new_lot, "from": "ADJ", "qty": qty, "to": loc}
                for loc, qty in places.items()]
        e.transfer(form.get("author") or "team", form.get("date") or local_today(),
                   back, reason="lot data correction")
        return doc["number"]

    def alerts_page(self, e, q) -> str:
        today = local_today()
        counts = q.alert_counts()
        labels = {"lot_expired": "Expired", "short_remaining_life": "Below minimum shelf life"}
        rows = "".join(
            f"<tr><td>{esc(a['number'])}</td><td>{esc(a['item_name'])}</td>"
            f"<td>{esc(labels.get(a['code'], a['code']))} · {esc(a['message'])}</td></tr>"
            for a in q.alerts(limit=15))
        expired = q.expiring(today, within_days=0)
        returns = q.must_return_this_week(today)
        def row(name, meta):
            return (f'<div class="arow"><span class="name">{esc(name)}</span>'
                    f'<span class="meta">{esc(meta)}</span></div>')

        exp_rows = "".join(
            row(r["item_name"], f"{r['barcode']} · exp {r['expiry_date']} · {qty_txt(r['qty'])}")
            for r in expired[:20])
        due_rows = "".join(
            row(r["item_name"], f"{r['barcode']} · return by {r['return_due_date']} · {qty_txt(r['qty'])}")
            for r in returns["due_this_week"][:20])
        over_rows = "".join(
            row(r["item_name"], f"{r['barcode']} · was due {r['return_due_date']} · {qty_txt(r['qty'])}")
            for r in returns["overdue"][:20])
        return f"""{register_notice(q.conn)}<div class="card"><h2>Summary</h2>
<div class="muted">Issued after expiry: {counts['expired']} · Below minimum shelf life: {counts['short_life']}</div>
<div class="muted">Expired: {len(expired)} lots · Returns due this week: {len(returns['due_this_week'])} · Overdue: {len(returns['overdue'])}</div>
<div class="muted">Lots with a counted quantity: {sum(1 for r in expired if r['qty'] is not None)} expired · {returns['counted_due']} due this week · {returns['counted_overdue']} overdue. The rest are listed by their register dates and are unallocated.</div></div>
<div class="card"><h2>Documents posted with an alert</h2><table>
<tr><th>Document</th><th>Item</th><th>Alert</th></tr>{rows or '<tr><td colspan=3>None</td></tr>'}</table></div>
<div class="card"><h2>Expired lots</h2>{exp_rows or '<div class="muted">None</div>'}</div>
<div class="card"><h2>Returns due this week</h2>{due_rows or '<div class="muted">None</div>'}</div>
<div class="card"><h2>Overdue returns</h2>{over_rows or '<div class="muted">None</div>'}</div>"""



def bootstrap(db_path, seed_path):
    """Build the demo database from the seed on first boot."""
    if not os.path.exists(seed_path):
        return
    with gzip.open(seed_path, "rt", encoding="utf-8") as fh:
        seed = json.load(fh)
    conn = connect(db_path)
    e = Engine(conn)
    ids = {}
    policies = {}
    for item in seed["items"]:
        key = (item.get("shelf_life"), item.get("window") or 0)
        pid = policies.get(key)
        if pid is None:
            pid = e.add_policy("seed " + str(key[0]), shelf_life_days=key[0],
                               return_window_days=key[1], return_basis="expiry")
            policies[key] = pid
        ids[item["barcode"]] = e.add_item(item["barcode"], item["name"],
                                          category=item.get("category"), policy_id=pid,
                                          barcodes=[item["barcode"]])
    for loc in seed.get("locations", []):
        if not conn.execute("SELECT 1 FROM location WHERE code = ?", (loc["code"],)).fetchone():
            e.add_location(loc["code"], loc["kind"], name=loc["name"])
    seen = set()
    for lot in seed["lots"]:
        key = (lot["barcode"], lot["production"], lot["expiry"])
        e.create_lot(ids[lot["barcode"]], lot["barcode"], lot["production"], lot["expiry"],
                     received_on="2026-12-24", allow_duplicate=key in seen,
                     source_ref="register seed",
                     register_location=lot.get("location"),
                     vendor_text=lot.get("vendor"),
                     policy_text=lot.get("policy_text"))
        seen.add(key)
    read_at = seed.get("read_at", "")
    for code, qty in seed["totals"].items():
        conn.execute("INSERT OR REPLACE INTO item_stock (item_id, qty, source, read_at) "
                     "VALUES (?,?,?,?)", (ids[code], qty, "odoo:seed", read_at))
    conn.commit()
    conn.close()


def ensure_locations(conn):
    """The three outside-the-warehouse locations every issue needs."""
    e = Engine(conn)
    for kind in ("supplier", "customer", "scrap"):
        e.external_location_id(kind)
    e.adjustment_location_id()


def start_refresher():
    """Re-read the register on a timer, if a publisher URL is configured.

    The engine only ever consumes a snapshot: reading the sheet needs Google
    credentials, which live with the publisher, not here.
    """
    url = (os.environ.get("MADFC_REGISTER_URL") or "").strip()
    minutes = int(os.environ.get("MADFC_REFRESH_MINUTES") or 15)
    if not url:
        print("register refresh: no MADFC_REGISTER_URL set, serving the last import")
        return start_stock_refresher(minutes)

    def loop():
        while True:
            started = time.time()
            try:
                stats = refresh_from_url(DB_PATH, url)
                print(f"register refresh ok: {stats}")
            except Exception as exc:
                print(f"register refresh refused: {exc}", file=sys.stderr)
            time.sleep(max(60, minutes * 60 - (time.time() - started)))

    thread = threading.Thread(target=loop, name="register-refresh", daemon=True)
    thread.start()
    print(f"register refresh: every {minutes} minutes from {url}")
    return start_stock_refresher(minutes)


def start_stock_refresher(minutes: int):
    """Odoo's quantities on the same timer, when the connection is configured."""
    if os.environ.get("MADFC_ODOO_READER") == "on" and describe_odoo_reader().get("configured"):
        def stock_loop():
            while True:
                started = time.time()
                try:
                    stats = refresh_stock(DB_PATH)
                    print(f"odoo stock refresh ok: {stats}")
                except Exception as exc:
                    print(f"odoo stock refresh refused: {exc}", file=sys.stderr)
                time.sleep(max(60, minutes * 60 - (time.time() - started)))

        thread = threading.Thread(target=stock_loop, name="stock-refresh", daemon=True)
        thread.start()
        print(f"odoo stock refresh: every {minutes} minutes")
        return thread
    return None


def main(argv):
    global DB_PATH
    if len(argv) > 1:
        DB_PATH = argv[1]
    port = int(os.environ.get("PORT") or (argv[2] if len(argv) > 2 else 8000))
    if not os.path.exists(DB_PATH):
        try:
            got = restore_database(DB_PATH)
            if got.get("restored"):
                print(f"database restored from Supabase ({got.get('bytes')} bytes)")
        except Exception as exc:
            print(f"durable restore skipped: {exc}", file=sys.stderr)
    if not os.path.exists(DB_PATH):
        here = os.path.dirname(os.path.abspath(__file__))
        for name in ("seed-v3.json.gz", "seed-v2.json.gz", "seed.json.gz"):
            candidate = os.path.join(here, name)
            if os.path.exists(candidate):
                bootstrap(DB_PATH, candidate)
                break
        else:
            prebuilt = os.path.join(here, "seed.db")
            if os.path.exists(prebuilt):
                shutil.copyfile(prebuilt, DB_PATH)
    conn = connect(DB_PATH)
    ensure_locations(conn)
    conn.close()
    # a restart must not change what a reader sees: reload the last accepted read
    try:
        restored = restore_snapshot(DB_PATH)
        if restored:
            print(f"register restored from the stored snapshot: {restored.get('read_rows')} rows, "
                  f"imported_at {restored.get('imported_at')}")
    except Exception as exc:                     # never block the server on a bad snapshot
        print(f"register restore skipped: {exc}", file=sys.stderr)
    start_refresher()
    server = ThreadingHTTPServer((os.environ.get("HOST", "0.0.0.0"), port), Handler)
    print(f"serving {DB_PATH} on http://127.0.0.1:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
