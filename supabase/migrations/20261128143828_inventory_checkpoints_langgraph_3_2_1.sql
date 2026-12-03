-- Frozen schema for langgraph-checkpoint-postgres==3.2.1, PostgreSQL saver migrations 0-9.
-- Tables are in a dedicated, non-public schema; configure the saver connection with
-- options=-csearch_path=inventory_checkpoints (and do not point it at public).
CREATE SCHEMA IF NOT EXISTS inventory_checkpoints;
REVOKE ALL ON SCHEMA inventory_checkpoints FROM PUBLIC, anon, authenticated;
GRANT USAGE ON SCHEMA inventory_checkpoints TO service_role;

CREATE TABLE inventory_checkpoints.checkpoint_migrations (v INTEGER PRIMARY KEY);
CREATE TABLE inventory_checkpoints.checkpoints (
  thread_id TEXT NOT NULL,
  checkpoint_ns TEXT NOT NULL DEFAULT '',
  checkpoint_id TEXT NOT NULL,
  parent_checkpoint_id TEXT,
  type TEXT,
  checkpoint JSONB NOT NULL,
  metadata JSONB NOT NULL DEFAULT '{}',
  PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
);
CREATE TABLE inventory_checkpoints.checkpoint_blobs (
  thread_id TEXT NOT NULL,
  checkpoint_ns TEXT NOT NULL DEFAULT '',
  channel TEXT NOT NULL,
  version TEXT NOT NULL,
  type TEXT NOT NULL,
  blob BYTEA,
  PRIMARY KEY (thread_id, checkpoint_ns, channel, version)
);
CREATE TABLE inventory_checkpoints.checkpoint_writes (
  thread_id TEXT NOT NULL,
  checkpoint_ns TEXT NOT NULL DEFAULT '',
  checkpoint_id TEXT NOT NULL,
  task_id TEXT NOT NULL,
  idx INTEGER NOT NULL,
  channel TEXT NOT NULL,
  type TEXT,
  blob BYTEA NOT NULL,
  PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
);
-- Upstream migration 4 (nullable blob), migration 5 (intentional no-op),
-- migrations 6-8 (thread indexes), and migration 9 (task_path).
ALTER TABLE inventory_checkpoints.checkpoint_blobs ALTER COLUMN blob DROP NOT NULL;
CREATE INDEX checkpoints_thread_id_idx ON inventory_checkpoints.checkpoints(thread_id);
CREATE INDEX checkpoint_blobs_thread_id_idx ON inventory_checkpoints.checkpoint_blobs(thread_id);
CREATE INDEX checkpoint_writes_thread_id_idx ON inventory_checkpoints.checkpoint_writes(thread_id);
ALTER TABLE inventory_checkpoints.checkpoint_writes ADD COLUMN task_path TEXT NOT NULL DEFAULT '';
INSERT INTO inventory_checkpoints.checkpoint_migrations(v) SELECT generate_series(0,9);

DO $$ DECLARE t record; BEGIN
 FOR t IN SELECT tablename FROM pg_tables WHERE schemaname='inventory_checkpoints' LOOP
   EXECUTE format('ALTER TABLE inventory_checkpoints.%I ENABLE ROW LEVEL SECURITY',t.tablename);
   EXECUTE format('REVOKE ALL ON inventory_checkpoints.%I FROM PUBLIC, anon, authenticated',t.tablename);
   EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON inventory_checkpoints.%I TO service_role',t.tablename);
 END LOOP;
END $$;

