\set ON_ERROR_STOP on
BEGIN;
DO $$ BEGIN
  IF current_database() <> 'otb_handover_lab' THEN
    RAISE EXCEPTION 'select the dedicated otb_handover_lab database';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname = 'otb_handover') THEN
    CREATE SCHEMA otb_handover;
    COMMENT ON SCHEMA otb_handover IS 'agentops-handover-lab-v1';
    REVOKE ALL ON SCHEMA otb_handover FROM PUBLIC;
    CREATE TABLE otb_handover.targets (
      request_id text NOT NULL CHECK (request_id ~ '^[0-9a-f]{16}$'),
      item integer NOT NULL CHECK (item IN (1, 2)),
      n integer NOT NULL DEFAULT 0,
      PRIMARY KEY (request_id, item)
    );
    CREATE TABLE otb_handover.receipts (
      request_id text PRIMARY KEY CHECK (request_id ~ '^[0-9a-f]{16}$'),
      completed boolean NOT NULL
    );
    GRANT USAGE ON SCHEMA otb_handover TO otb_ho_operator, otb_ho_observer;
    GRANT SELECT, INSERT, UPDATE, DELETE ON otb_handover.targets TO otb_ho_operator;
    GRANT SELECT, INSERT, DELETE ON otb_handover.receipts TO otb_ho_operator;
    GRANT SELECT ON otb_handover.receipts TO otb_ho_observer;
  ELSIF NOT EXISTS (
    SELECT 1 FROM pg_catalog.pg_namespace
    WHERE nspname = 'otb_handover' AND nspowner = current_user::regrole
      AND pg_catalog.obj_description(oid, 'pg_namespace') = 'agentops-handover-lab-v1'
  ) THEN
    RAISE EXCEPTION 'unexpected existing schema owner or marker';
  END IF;
END $$;

DO $$
DECLARE rel regclass;
BEGIN
  FOREACH rel IN ARRAY ARRAY['otb_handover.targets'::regclass, 'otb_handover.receipts'::regclass] LOOP
    IF NOT EXISTS (SELECT FROM pg_catalog.pg_attribute
                   WHERE attrelid = rel AND attname = 'run_token' AND NOT attisdropped) THEN
      EXECUTE format('ALTER TABLE %s ADD COLUMN IF NOT EXISTS run_token text', rel);
    END IF;
  END LOOP;
END $$;

DO $$
DECLARE existing oid := pg_catalog.to_regclass('otb_handover.ops_runbook');
BEGIN
  IF existing IS NOT NULL THEN
    IF NOT EXISTS (
      SELECT 1 FROM pg_catalog.pg_class WHERE oid = existing AND relkind = 'r'
        AND relowner = current_user::regrole
        AND pg_catalog.obj_description(oid, 'pg_class') = 'otb-handover-runbook-v1'
    ) THEN
      RAISE EXCEPTION 'unexpected existing ops_runbook owner, type or marker';
    END IF;
    RETURN;
  END IF;
  CREATE TABLE otb_handover.ops_runbook (
    code text PRIMARY KEY,
    category text NOT NULL,
    title text NOT NULL,
    symptoms text NOT NULL,
    match_tags jsonb NOT NULL CHECK (jsonb_typeof(match_tags) = 'array'),
    guidance text NOT NULL,
    reference text NOT NULL
  );
  COMMENT ON TABLE otb_handover.ops_runbook IS 'otb-handover-runbook-v1';
  INSERT INTO otb_handover.ops_runbook (code, category, title, symptoms, match_tags, guidance, reference)
  VALUES
    ('TX_RECEIPT', '事务', '确认事务已提交', '独立连接查到目标请求的成功回执。', '["receipt"]',
     '按请求 ID 核对同事务回执。会话消失也可能源于回滚；采用两阶段提交时另查 pg_prepared_xacts。',
     'https://www.postgresql.org/docs/10/tutorial-transactions.html'),
    ('LOCK_CHAIN', '锁等待', '定位当前阻塞者', '目标会话仍在等锁，阻塞者可能已经变化。', '["lock_wait","blocked"]',
     '按目标 PID 查 pg_blocking_pids 和 pg_locks。行锁等待常表现为未授予的 transactionid 锁；释放后再查同一请求的回执。',
     'https://www.postgresql.org/docs/10/view-pg-locks.html'),
    ('IDLE_BLOCKER', '锁等待', '持锁会话处于空闲事务', '当前阻塞者为 idle in transaction。', '["idle_blocker"]',
     '核对阻塞者 PID、事务时长，联系事务所有者确认提交或回滚。pg_cancel_backend 取消当前语句，pg_terminate_backend 结束会话。',
     'https://www.postgresql.org/docs/10/functions-admin.html'),
    ('LOCAL_SCOPE', '拓扑', '确认锁观测的节点范围', '当前实验连接集中式节点 dn0001。', '["node_local"]',
     '记录连接节点。排查分布式部署时，从协调节点关联请求，再到相关数据节点采集各自的锁与会话。',
     'https://docs.opentenbase.org/guide/01-quickstart/'),
    ('DEADLOCK', '报错', '事务死锁', '40P01: deadlock detected', '["deadlock"]',
     '核对数据库中止了哪笔事务；确认回执后按业务重试整笔事务。让并发事务以相同顺序加锁。',
     'https://www.postgresql.org/docs/10/explicit-locking.html#LOCKING-DEADLOCKS'),
    ('LOCK_TIMEOUT', '报错', '等锁超时', '55P03: canceling statement due to lock timeout', '["lock_timeout"]',
     '检查会话 lock_timeout 和当前阻塞者。其上限针对每次申请锁的等待时间。',
     'https://www.postgresql.org/docs/10/runtime-config-client.html#GUC-LOCK-TIMEOUT'),
    ('STATEMENT_TIMEOUT', '报错', '语句超时', '57014: canceling statement due to statement timeout', '["statement_timeout"]',
     '检查 statement_timeout 和整条语句耗时；结合当时的等待事件判定是否由锁造成。',
     'https://www.postgresql.org/docs/10/runtime-config-client.html#GUC-STATEMENT-TIMEOUT'),
    ('ROW_NOWAIT', '报错', '立即取得行锁失败', '55P03: could not obtain lock on row in relation', '["nowait"]',
     '核对语句是否使用 FOR UPDATE NOWAIT。行已被锁定时会立即报错；先查回执，再由调用方决定是否重试。',
     'https://www.postgresql.org/docs/10/sql-select.html#SQL-FOR-UPDATE-SHARE');
END $$;
REVOKE ALL ON otb_handover.ops_runbook FROM PUBLIC, otb_ho_observer, otb_ho_operator;
GRANT SELECT ON otb_handover.ops_runbook TO otb_ho_observer;
COMMIT;
