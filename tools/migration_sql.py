#!/usr/bin/env python3
"""Checksummed, transactionally tracked migrations. Uses psql inside Compose."""

import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def migration_sql(name, content):
    checksum = hashlib.sha256(content.encode()).hexdigest()
    # Names are repository-controlled, content is sent as stdin, never shell code.
    # Keep our migration ledger separate from legacy ledgers that may have a
    # different schema in an existing auth_db or chat_db.
    return f"""\\set ON_ERROR_STOP on
BEGIN;
SELECT pg_advisory_xact_lock(410004);
CREATE TABLE IF NOT EXISTS messenger_step4_migrations (
    version text PRIMARY KEY, checksum text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now()
);
SELECT EXISTS(SELECT 1 FROM messenger_step4_migrations WHERE version='{name}') AS applied,
       EXISTS(SELECT 1 FROM messenger_step4_migrations WHERE version='{name}' AND checksum<>'{checksum}') AS mismatch \\gset
\\if :mismatch
DO $$ BEGIN RAISE EXCEPTION 'Migration checksum mismatch: {name}'; END $$;
\\endif
\\if :applied
\\echo Already applied: {name}
\\else
{content}
INSERT INTO messenger_step4_migrations(version,checksum) VALUES('{name}','{checksum}');
\\endif
COMMIT;
"""


