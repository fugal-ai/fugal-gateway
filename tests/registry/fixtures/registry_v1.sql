-- A schema version 1 registry, made by the version 1 code (fugal_gateway/registry/store.py
-- at stage/2-miners 8747d5d): Alice's worker on relay-1 is operator-suspended.
-- The node secret is a test value, not a secret.
PRAGMA user_version=1;
BEGIN TRANSACTION;
CREATE TABLE miners (
  hotkey TEXT PRIMARY KEY,
  invited INTEGER NOT NULL DEFAULT 0,
  invited_at INTEGER,
  accepted_terms_version TEXT,
  accepted_terms_at INTEGER,
  uid INTEGER,
  chain_block INTEGER,
  chain_checked_at INTEGER
) STRICT;
INSERT INTO "miners" VALUES('5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY',1,1000,'v1',1002,NULL,NULL,NULL);
INSERT INTO "miners" VALUES('5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty',1,1000,'v1',1003,NULL,NULL,NULL);
CREATE TABLE node_secrets (
  ref TEXT PRIMARY KEY,
  secret TEXT NOT NULL,
  created_at INTEGER NOT NULL
) STRICT;
INSERT INTO "node_secrets" VALUES('ac7ad75c6fb65b1ef7e668c31e888885','5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e',1001);
INSERT INTO "node_secrets" VALUES('925a1ffa0d9fc48b138cb103fe349099','5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e',1002);
INSERT INTO "node_secrets" VALUES('10c9f007ae977cb6bc096b98d757dbf8','5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e',1003);
CREATE TABLE offers (
  hotkey TEXT NOT NULL REFERENCES miners(hotkey),
  provider TEXT NOT NULL,
  model TEXT NOT NULL,
  discount_bp INTEGER NOT NULL,
  active_from INTEGER NOT NULL,
  pending_discount_bp INTEGER,
  pending_active_at INTEGER,
  withdrawn_at INTEGER,
  signed_ts INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  PRIMARY KEY (hotkey, provider, model)
) STRICT;
CREATE TABLE signed_writes (
  digest TEXT PRIMARY KEY,
  hotkey TEXT NOT NULL,
  kind TEXT NOT NULL,
  signed_ts INTEGER NOT NULL,
  seen_at INTEGER NOT NULL
) STRICT;
INSERT INTO "signed_writes" VALUES('d1','5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY','worker',1001,1001);
INSERT INTO "signed_writes" VALUES('d2','5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY','worker',1002,1002);
INSERT INTO "signed_writes" VALUES('d3','5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty','worker',1003,1003);
CREATE TABLE worker_providers (
  worker_id TEXT NOT NULL REFERENCES workers(worker_id),
  provider TEXT NOT NULL,
  slots TEXT NOT NULL,
  cap_state TEXT NOT NULL DEFAULT 'probation',
  cap_reason TEXT NOT NULL DEFAULT '',
  ok_streak INTEGER NOT NULL DEFAULT 0,
  fail_streak INTEGER NOT NULL DEFAULT 0,
  checked_at INTEGER,
  next_slot INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (worker_id, provider)
) STRICT;
INSERT INTO "worker_providers" VALUES('wk_20f745b1e72434bcf86193b5','openai','["aaaaaaaaaaaa"]','probation','',0,0,NULL,0);
INSERT INTO "worker_providers" VALUES('wk_8ae459453cff8d684c306554','openai','["aaaaaaaaaaaa"]','probation','',0,0,NULL,0);
INSERT INTO "worker_providers" VALUES('wk_af15c9ce6e9eeda035fd2a21','openai','["aaaaaaaaaaaa"]','probation','',0,0,NULL,0);
CREATE TABLE workers (
  worker_id TEXT PRIMARY KEY,
  hotkey TEXT NOT NULL REFERENCES miners(hotkey),
  endpoint TEXT NOT NULL,
  td_pubkey TEXT NOT NULL,
  tls_spki_sha256 TEXT NOT NULL,
  node_secret_ref TEXT NOT NULL REFERENCES node_secrets(ref),
  registered_ts INTEGER NOT NULL,
  registered_at INTEGER NOT NULL,
  attest_state TEXT NOT NULL DEFAULT 'pending',
  attest_reason TEXT NOT NULL DEFAULT '',
  attested_at INTEGER,
  attest_checked_at INTEGER,
  measurement TEXT NOT NULL DEFAULT '',
  compose_hash TEXT NOT NULL DEFAULT '',
  relay_version TEXT NOT NULL DEFAULT '',
  health_state TEXT NOT NULL DEFAULT 'probation',
  health_reason TEXT NOT NULL DEFAULT '',
  ok_streak INTEGER NOT NULL DEFAULT 0,
  fail_streak INTEGER NOT NULL DEFAULT 0,
  health_checked_at INTEGER,
  admin_suspended INTEGER NOT NULL DEFAULT 0,
  admin_note TEXT NOT NULL DEFAULT '',
  rel_ok INTEGER NOT NULL DEFAULT 0,
  rel_fail INTEGER NOT NULL DEFAULT 0,
  rel_since INTEGER NOT NULL,
  UNIQUE (hotkey, endpoint)
) STRICT;
INSERT INTO "workers" VALUES('wk_20f745b1e72434bcf86193b5','5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY','https://relay-1.test','a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1','b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2','ac7ad75c6fb65b1ef7e668c31e888885',1001,1001,'pending','',NULL,NULL,'','','','probation','',0,0,NULL,1,'under review',0,0,1001);
INSERT INTO "workers" VALUES('wk_8ae459453cff8d684c306554','5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY','https://relay-2.test','a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1','b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2','925a1ffa0d9fc48b138cb103fe349099',1002,1002,'pending','',NULL,NULL,'','','','probation','',0,0,NULL,0,'',0,0,1002);
INSERT INTO "workers" VALUES('wk_af15c9ce6e9eeda035fd2a21','5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty','https://relay-3.test','a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1','b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2','10c9f007ae977cb6bc096b98d757dbf8',1003,1003,'pending','',NULL,NULL,'','','','probation','',0,0,NULL,0,'',0,0,1003);
CREATE INDEX signed_writes_seen ON signed_writes(seen_at);
CREATE INDEX workers_hotkey ON workers(hotkey);
COMMIT;
