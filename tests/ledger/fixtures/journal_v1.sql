-- A schema version 1 journal, made by the version 1 code (fugal_gateway/ledger/journal.py
-- at stage/2-miners 8747d5d) for the migration test. Regenerate only from that code.
PRAGMA user_version=1;
BEGIN TRANSACTION;
CREATE TABLE anomalies (
  request_id      TEXT NOT NULL,
  kind            TEXT NOT NULL,
  at_ms           INTEGER NOT NULL,
  row_state       TEXT NOT NULL,
  input_tokens    INTEGER NOT NULL,
  output_tokens   INTEGER NOT NULL,
  cached_tokens   INTEGER NOT NULL,
  cost_pico       INTEGER NOT NULL,
  cost_source     TEXT NOT NULL,
  bill_pico       INTEGER NOT NULL,
  miner_earn_pico INTEGER NOT NULL,
  pricing_policy  TEXT NOT NULL,
  estimated       INTEGER NOT NULL,
  PRIMARY KEY (request_id, kind)
) STRICT;
CREATE TABLE requests (
  request_id            TEXT PRIMARY KEY,
  state                 TEXT NOT NULL
                        CHECK (state IN ('open', 'usage_known', 'settled', 'abandoned',
                                         'rejected')),
  opened_at_ms          INTEGER NOT NULL,
  deadline_at_ms        INTEGER NOT NULL,
  usage_known_at_ms     INTEGER,
  settled_at_ms         INTEGER,
  abandoned_at_ms       INTEGER,
  abandon_reason        TEXT,
  rejected_at_ms        INTEGER,
  rejected_reason       TEXT,
  principal_id          TEXT NOT NULL,
  principal_kind        TEXT NOT NULL,
  principal_key_id      TEXT,
  principal_tier        TEXT NOT NULL,
  product_id            TEXT NOT NULL,
  entry_id              TEXT,
  route_id              TEXT NOT NULL,
  supplier_id           TEXT NOT NULL,
  supplier_class        TEXT NOT NULL,
  upstream_model        TEXT NOT NULL,
  route_pinned          INTEGER NOT NULL CHECK (route_pinned IN (0, 1)),
  miner_hotkey          TEXT,
  worker_id             TEXT,
  pay_tier              TEXT NOT NULL,
  retail_row_id         TEXT,
  retail_sha256         TEXT,
  retail_in_pico        INTEGER CHECK (retail_in_pico >= 0),
  retail_out_pico       INTEGER CHECK (retail_out_pico >= 0),
  retail_cached_in_pico INTEGER CHECK (retail_cached_in_pico >= 0),
  input_tokens          INTEGER CHECK (input_tokens >= 0),
  output_tokens         INTEGER CHECK (output_tokens >= 0),
  cached_tokens         INTEGER CHECK (cached_tokens >= 0),
  cost_pico             INTEGER CHECK (cost_pico >= 0),
  cost_source           TEXT,
  bill_pico             INTEGER CHECK (bill_pico >= 0),
  miner_earn_pico       INTEGER CHECK (miner_earn_pico >= 0),
  pricing_policy        TEXT,
  estimated             INTEGER CHECK (estimated IN (0, 1)),
  bill_micro            INTEGER CHECK (bill_micro >= 0),
  cost_micro            INTEGER CHECK (cost_micro >= 0),
  balance_micro         INTEGER,
  replay_attempts       INTEGER NOT NULL DEFAULT 0,
  next_replay_at_ms     INTEGER,
  last_error            TEXT,
  epoch_index           INTEGER CHECK (epoch_index >= 0),
  epoch_assigned_at_ms  INTEGER,
  CHECK (state NOT IN ('usage_known', 'settled', 'rejected') OR (
         usage_known_at_ms IS NOT NULL AND input_tokens IS NOT NULL
         AND output_tokens IS NOT NULL AND cached_tokens IS NOT NULL
         AND cost_pico IS NOT NULL AND cost_source IS NOT NULL
         AND bill_pico IS NOT NULL AND miner_earn_pico IS NOT NULL
         AND pricing_policy IS NOT NULL AND estimated IS NOT NULL)),
  CHECK (state NOT IN ('open', 'abandoned') OR usage_known_at_ms IS NULL),
  CHECK ((state = 'settled') = (settled_at_ms IS NOT NULL)),
  CHECK (state != 'settled' OR (
         balance_micro IS NOT NULL AND bill_micro IS NOT NULL AND cost_micro IS NOT NULL)),
  CHECK ((state = 'abandoned') = (abandoned_at_ms IS NOT NULL)),
  CHECK ((state = 'rejected') = (rejected_at_ms IS NOT NULL)),
  CHECK (state != 'rejected' OR (bill_micro IS NOT NULL AND cost_micro IS NOT NULL)),
  CHECK (epoch_index IS NULL OR (
         miner_hotkey IS NOT NULL AND state IN ('settled', 'rejected', 'abandoned')))
) STRICT;
INSERT INTO "requests" VALUES('01JC0000000000000000000001','settled',1700000001000,1700003601000,1700000002000,1700000003000,NULL,NULL,NULL,NULL,'00000000-0000-4000-8000-000000000001','api_key','key-1','all','vendor/model-a',NULL,'miner:worker-1:model-a','miner:worker-1','miner','vendor/model-a',0,'5GGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGG','worker-1','paid','row-7','abababababababababababababababababababababababababababababababab',3000000,15000000,300000,1200,340,200,1234567891,'priced',1728395048,1234567891,'market',0,1729,1235,5000000,0,NULL,NULL,NULL,NULL);
INSERT INTO "requests" VALUES('01JC0000000000000000000002','rejected',1700000004000,1700003604000,1700000005000,NULL,NULL,NULL,1700000006000,'account deleted','00000000-0000-4000-8000-000000000001','api_key','key-1','all','vendor/model-a',NULL,'miner:worker-1:model-a','miner:worker-1','miner','vendor/model-a',0,'5GGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGG','worker-1','paid','row-7','abababababababababababababababababababababababababababababababab',3000000,15000000,300000,1200,340,200,1234567891,'priced',1728395048,1234567891,'market',0,1729,1235,NULL,0,NULL,NULL,NULL,NULL);
INSERT INTO "requests" VALUES('01JC0000000000000000000003','usage_known',1700000007000,1700003607000,1700000008000,NULL,NULL,NULL,NULL,NULL,'00000000-0000-4000-8000-000000000001','api_key','key-1','all','vendor/model-a',NULL,'miner:worker-1:model-a','miner:worker-1','miner','vendor/model-a',0,'5GGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGG','worker-1','paid','row-7','abababababababababababababababababababababababababababababababab',3000000,15000000,300000,1200,340,200,1234567891,'priced',1728395048,1234567891,'market',0,NULL,NULL,NULL,0,NULL,NULL,NULL,NULL);
INSERT INTO "requests" VALUES('01JC0000000000000000000004','abandoned',1700000009000,1700003609000,NULL,NULL,1700000010000,'x',NULL,NULL,'00000000-0000-4000-8000-000000000001','api_key','key-1','all','vendor/model-a',NULL,'miner:worker-1:model-a','miner:worker-1','miner','vendor/model-a',0,'5GGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGG','worker-1','paid','row-7','abababababababababababababababababababababababababababababababab',3000000,15000000,300000,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,0,NULL,NULL,NULL,NULL);
INSERT INTO "requests" VALUES('01JC0000000000000000000005','settled',1700000011000,1700003611000,1700000012000,1700000013000,NULL,NULL,NULL,NULL,'00000000-0000-4000-8000-000000000001','api_key','key-1','all','vendor/model-a',NULL,'miner:worker-1:model-a','miner:worker-1','miner','vendor/model-a',0,'5GGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGG','worker-1','paid','row-7','abababababababababababababababababababababababababababababababab',3000000,15000000,300000,1200,340,200,1234567891,'priced',1728395048,1234567891,'market',0,1729,1235,-1000,0,NULL,NULL,NULL,NULL);
CREATE INDEX requests_open ON requests (deadline_at_ms) WHERE state = 'open';
CREATE INDEX requests_unsettled ON requests (usage_known_at_ms) WHERE state = 'usage_known';
CREATE INDEX requests_rejected ON requests (rejected_at_ms) WHERE state = 'rejected';
CREATE INDEX requests_epoch ON requests (epoch_index) WHERE epoch_index IS NOT NULL;
CREATE INDEX requests_epoch_unassigned ON requests (state, request_id)
  WHERE epoch_index IS NULL AND miner_hotkey IS NOT NULL;
CREATE TRIGGER requests_no_delete BEFORE DELETE ON requests
BEGIN SELECT RAISE(ABORT, 'journal rows are never deleted'); END;
CREATE TRIGGER anomalies_no_delete BEFORE DELETE ON anomalies
BEGIN SELECT RAISE(ABORT, 'journal rows are never deleted'); END;
CREATE TRIGGER requests_forward_only BEFORE UPDATE OF state ON requests
WHEN NOT (OLD.state = 'open' AND NEW.state IN ('usage_known', 'abandoned'))
 AND NOT (OLD.state = 'usage_known' AND NEW.state IN ('settled', 'rejected'))
BEGIN SELECT RAISE(ABORT, 'journal state only moves forward'); END;
CREATE TRIGGER requests_usage_frozen
BEFORE UPDATE OF input_tokens, output_tokens, cached_tokens, cost_pico, cost_source, bill_pico, miner_earn_pico, pricing_policy, estimated ON requests
WHEN OLD.state != 'open'
BEGIN SELECT RAISE(ABORT, 'amounts are fixed once usage is known'); END;
CREATE TRIGGER requests_settlement_frozen
BEFORE UPDATE OF settled_at_ms, bill_micro, cost_micro, balance_micro,
                 rejected_at_ms, rejected_reason ON requests
WHEN OLD.state != 'usage_known'
BEGIN SELECT RAISE(ABORT, 'a settlement or a refusal is written once'); END;
CREATE TRIGGER requests_identity_frozen
BEFORE UPDATE OF request_id, opened_at_ms, deadline_at_ms, principal_id, principal_kind, principal_key_id, principal_tier, product_id, entry_id, route_id, supplier_id, supplier_class, upstream_model, route_pinned, miner_hotkey, worker_id, pay_tier, retail_row_id, retail_sha256, retail_in_pico, retail_out_pico, retail_cached_in_pico ON requests
BEGIN SELECT RAISE(ABORT, 'what was recorded at open never changes'); END;
CREATE TRIGGER requests_epoch_once
BEFORE UPDATE OF epoch_index, epoch_assigned_at_ms ON requests
WHEN OLD.epoch_index IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'a row is assigned to one epoch, once'); END;
COMMIT;
