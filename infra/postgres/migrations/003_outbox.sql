CREATE INDEX IF NOT EXISTS outbox_pending_order ON outbox_events(id) WHERE published_at IS NULL;
