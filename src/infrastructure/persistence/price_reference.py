"""Small, transactional price projection for a scrape's pre-run reference."""

import sqlite3

_VERSION = "migration:price_reference_v1"

# Both paths use the same chronology. Earlier observations imported out of
# order can change first appearance without replacing the most recent price.
_MERGE = """
ON CONFLICT(keyword_slug, item_id) DO UPDATE SET
    (first_time, first_id) = (
        CASE WHEN (excluded.first_time, excluded.first_id) < (first_time, first_id)
             THEN excluded.first_time ELSE first_time END,
        CASE WHEN (excluded.first_time, excluded.first_id) < (first_time, first_id)
             THEN excluded.first_id ELSE first_id END
    ),
    (last_time, last_id, price, run_id) = (
        SELECT excluded.last_time, excluded.last_id, excluded.price, excluded.run_id
        WHERE (excluded.last_time, excluded.last_id) > (last_time, last_id)
        UNION ALL
        SELECT last_time, last_id, price, run_id
        WHERE (excluded.last_time, excluded.last_id) <= (last_time, last_id)
    )
"""


def migrate_price_reference(conn: sqlite3.Connection) -> None:
    """Build once, with the same atomic boundary for backfill and trigger."""
    marker = "SELECT 1 FROM app_metadata WHERE key = ?"
    if conn.execute(marker, (_VERSION,)).fetchone():
        return
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute(marker, (_VERSION,)).fetchone():
            return
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_price_reference_cover
            ON price_snapshots(keyword_slug, snapshot_time, id, item_id, price, run_id)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_price_item_cover
            ON price_snapshots(keyword_slug, item_id, snapshot_time, id, price, run_id)
        """)
        # The two covering indexes also support descending scans. Avoid four
        # secondary index writes per observation on upgraded installations.
        conn.execute("DROP INDEX IF EXISTS idx_snapshots_keyword_time")
        conn.execute("DROP INDEX IF EXISTS idx_snapshots_keyword_item_time")
        conn.execute("""
            CREATE TABLE price_reference_latest (
                keyword_slug TEXT NOT NULL,
                item_id TEXT NOT NULL,
                first_time TEXT NOT NULL,
                first_id INTEGER NOT NULL,
                last_time TEXT NOT NULL,
                last_id INTEGER NOT NULL,
                price REAL NOT NULL,
                run_id TEXT NOT NULL,
                PRIMARY KEY(keyword_slug, item_id)
            ) WITHOUT ROWID
        """)
        conn.execute("""
            INSERT INTO price_reference_latest
            SELECT keyword_slug, item_id, snapshot_time, id, snapshot_time, id, price, run_id
            FROM price_snapshots INDEXED BY idx_price_reference_cover
            WHERE item_id != ''
            ORDER BY keyword_slug, snapshot_time, id
        """ + _MERGE)
        conn.execute("""
            CREATE TRIGGER price_reference_insert AFTER INSERT ON price_snapshots
            WHEN NEW.item_id != ''
            BEGIN
                INSERT INTO price_reference_latest VALUES (
                    NEW.keyword_slug, NEW.item_id, NEW.snapshot_time, NEW.id,
                    NEW.snapshot_time, NEW.id, NEW.price, NEW.run_id
                )
        """ + _MERGE + "; END")
        # Price deletion in this application always purges a whole keyword.
        # Cascade the projection even when an older worker performs that purge.
        conn.execute("""
            CREATE TRIGGER price_reference_delete AFTER DELETE ON price_snapshots
            BEGIN
                DELETE FROM price_reference_latest
                WHERE keyword_slug = OLD.keyword_slug AND item_id = OLD.item_id
                    AND last_id = OLD.id;
            END
        """)
        conn.execute("INSERT INTO app_metadata(key,value) VALUES (?, 'done')", (_VERSION,))
