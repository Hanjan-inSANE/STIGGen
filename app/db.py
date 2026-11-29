"""ADM-05, GEN-15, ADM-06, ADM-09: Admin progress SQLite DDL (GUIDE §5-A): run, rule_item, candidate, approval_request, session_state.
Dashboard data is stored elsewhere (GLB-04). Only §5-A columns are included, with no API key or SSH credential columns (ADM-01).
Revision 29: run.always_finalize (GLB-08), rule_item.selected (ADM-03), candidate.removed_at (ADM-10 removal, from Admin progress only).
Revision 30: incident (GLB-12 incident records; resolved_at is filled after resume/rule decisions)."""
import sqlite3

from app.infra import KINDS as INFRA_KINDS
from app.state import ENUMS


def _in(values) -> str:
    """ADM-05: Format a list of values for CHECK (col IN (...))."""
    return ", ".join(f"'{v}'" for v in values)


TABLES: tuple[str, ...] = ("run", "rule_item", "candidate", "approval_request", "session_state", "incident", "reboot_checkpoint")

# GUIDE §5-A: Status domains come from app.state.ENUMS (elements.json).
# approval_request.status ∈ {PENDING, APPROVED, DENIED, EDITED} and session_state.component ∈ {generator, verifier} match §5-A exactly.
DDL: str = f"""
CREATE TABLE IF NOT EXISTS run (
    run_id         TEXT PRIMARY KEY,
    created_at     TEXT,
    status         TEXT CHECK (status IN ({_in(ENUMS["run_state"])})),
    product_name   TEXT,
    srg_file       TEXT,
    language       TEXT,
    always_approve INTEGER,
    always_finalize INTEGER,
    budgets_json   TEXT,
    index_id       TEXT,
    dashboard_dir  TEXT,
    archived       INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS rule_item (
    rule_id              TEXT PRIMARY KEY,
    run_id               TEXT REFERENCES run(run_id),
    seq                  INTEGER,
    group_id             TEXT,
    srg_rule_json        TEXT,
    status               TEXT CHECK (status IN ({_in(ENUMS["rule_state"])})),
    pinned_versions_json TEXT,
    opened_at            TEXT,
    closed_at            TEXT,
    selected             INTEGER DEFAULT 1
    ,active_stage        TEXT
    ,active_candidate          TEXT
    ,failure_reason      TEXT
);

CREATE TABLE IF NOT EXISTS candidate (
    candidate_id      TEXT PRIMARY KEY,
    rule_id           TEXT REFERENCES rule_item(rule_id),
    ordinal           INTEGER,
    status            TEXT CHECK (status IN ({_in(ENUMS["candidate_state"])})),
    stig_id           TEXT,
    target_state_json TEXT,
    check_json        TEXT,
    fix_json          TEXT,
    precondition_json TEXT,
    budgets_used_json TEXT,
    updated_at        TEXT,
    removed_at        TEXT
);

CREATE TABLE IF NOT EXISTS approval_request (
    approval_id   TEXT PRIMARY KEY,
    run_id        TEXT REFERENCES run(run_id),
    rule_id       TEXT,
    candidate_id  TEXT,
    kind          TEXT CHECK (kind IN ({_in(ENUMS["approval_kind"])})),
    payload_json  TEXT,
    status        TEXT CHECK (status IN ('PENDING', 'APPROVED', 'DENIED', 'EDITED')),
    response_json TEXT,
    created_at    TEXT,
    resolved_at   TEXT
);

CREATE TABLE IF NOT EXISTS session_state (
    rule_id   TEXT REFERENCES rule_item(rule_id),
    component TEXT CHECK (component IN ('generator', 'verifier')),
    stage     TEXT CHECK (stage IN ({_in(ENUMS["stage"])})),
    card_json TEXT
);

CREATE TABLE IF NOT EXISTS reboot_checkpoint (
    rule_id      TEXT PRIMARY KEY REFERENCES rule_item(rule_id),
    run_id       TEXT REFERENCES run(run_id),
    payload_json TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS incident (
    incident_id  TEXT PRIMARY KEY,
    run_id       TEXT REFERENCES run(run_id),
    ts           TEXT,
    kind         TEXT CHECK (kind IN ({_in(INFRA_KINDS)})),
    component    TEXT,
    rule_id      TEXT,
    candidate_id TEXT,
    message      TEXT,
    detail       TEXT,
    resolved_at  TEXT
);
"""


def connect(path: str) -> sqlite3.Connection:
    """ADM-05: Open Admin SQLite with foreign keys enabled. Allows :memory:."""
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    """ADM-05/ADM-09: Create §5-A tables. Add columns missing from older schemas so existing runs can continue."""
    conn.executescript(DDL)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(rule_item)")}
    if "active_try" in columns and "active_candidate" not in columns:
        conn.execute("ALTER TABLE rule_item RENAME COLUMN active_try TO active_candidate")
    upgrade_columns(conn)
    _upgrade_incident_kinds(conn)
    conn.execute("""CREATE TABLE IF NOT EXISTS run_token_usage (
        run_id TEXT PRIMARY KEY, input_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0,
        cached_input_tokens INTEGER NOT NULL DEFAULT 0,
        cache_creation_input_tokens INTEGER NOT NULL DEFAULT 0,
        reported_calls INTEGER NOT NULL DEFAULT 0,
        unreported_calls INTEGER NOT NULL DEFAULT 0)""")
    conn.commit()


def _upgrade_incident_kinds(conn: sqlite3.Connection) -> None:
    """GLB-12/ADM-09: Upgrade legacy incident CHECK constraints without losing incident history."""
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='incident'").fetchone()[0]
    if all(f"'{kind}'" in sql for kind in INFRA_KINDS):
        return
    fresh = sqlite3.connect(":memory:")
    try:
        fresh.executescript(DDL)
        current = fresh.execute("SELECT sql FROM sqlite_master WHERE name='incident'").fetchone()[0]
    finally:
        fresh.close()
    columns = ", ".join(r[1] for r in conn.execute("PRAGMA table_info(incident)"))
    objects = [r[0] for r in conn.execute("SELECT sql FROM sqlite_master WHERE tbl_name='incident' AND type IN ('index','trigger') AND sql IS NOT NULL")]
    conn.execute("SAVEPOINT incident_upgrade")
    try:
        conn.execute(current.replace("CREATE TABLE incident", "CREATE TABLE incident_upgrade", 1))
        conn.execute(f"INSERT INTO incident_upgrade ({columns}) SELECT {columns} FROM incident")
        conn.execute("DROP TABLE incident")
        conn.execute("ALTER TABLE incident_upgrade RENAME TO incident")
        for statement in objects:
            conn.execute(statement)
        conn.execute("RELEASE incident_upgrade")
    except BaseException:
        conn.execute("ROLLBACK TO incident_upgrade")
        conn.execute("RELEASE incident_upgrade")
        raise


def upgrade_columns(conn: sqlite3.Connection) -> list:
    """ADM-09: Compare with an empty current schema and ALTER TABLE ADD COLUMN for missing columns, preserving types/defaults. Return added (table, column) pairs."""
    fresh = sqlite3.connect(":memory:")
    fresh.executescript(DDL)
    added = []
    for table in TABLES:
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for _cid, name, ctype, _notnull, default, _pk in fresh.execute(f"PRAGMA table_info({table})"):
            if name in have:
                continue
            decl = f"{name} {ctype}" + (f" DEFAULT {default}" if default is not None else "")
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {decl}")
            added.append((table, name))
    fresh.close()
    return added
