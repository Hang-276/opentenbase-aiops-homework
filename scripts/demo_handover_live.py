#!/usr/bin/env python3
"""Test two lock handovers on a disposable OpenTenBase instance."""

import argparse
import json
import os
from pathlib import Path
import queue
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, closing
from datetime import datetime, timezone


LAB_DATABASE = "otb_handover_lab"
REPORT = "原阻塞会话已释放"
CHECK_LAB = """SELECT current_database() || '|' || current_user || '|' ||
 pg_catalog.obj_description(oid, 'pg_namespace')
 FROM pg_catalog.pg_namespace WHERE nspname = 'otb_handover';"""


class LabError(Exception):
    """Public lab error."""


def connection_envs():
    env = dict(os.environ)
    host = env.get("PGHOST", "")
    if not (host in {"localhost", "127.0.0.1", "::1"} or
            (host.startswith("/") and "," not in host)):
        raise LabError("set PGHOST to an explicit local socket or loopback address")
    if env.get("PGHOSTADDR") or env.get("PGSERVICE"):
        raise LabError("use explicit local connection settings for this lab")
    if env.get("PGDATABASE") != LAB_DATABASE:
        raise LabError("set PGDATABASE=otb_handover_lab")
    if env.get("PGUSER") != "otb_ho_observer" or env.get("OTB_LAB_OPERATOR") != "otb_ho_operator":
        raise LabError("set separate PGUSER=otb_ho_observer and OTB_LAB_OPERATOR=otb_ho_operator")
    if not shutil.which("psql"):
        raise LabError("psql is missing from PATH")
    env["PGCONNECT_TIMEOUT"] = "4"
    return env, dict(env, PGUSER=env["OTB_LAB_OPERATOR"])


def psql_args():
    return ["psql", "-X", "-qAtw", "--set=ON_ERROR_STOP=1"]


def execute(env, sql):
    try:
        result = subprocess.run(psql_args(), input="SET statement_timeout='5s';\n" + sql,
                                capture_output=True, text=True, timeout=12, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LabError("cannot complete a bounded psql call") from exc
    if result.returncode != 0:
        raise LabError("psql failed; check authentication, schema and privileges")
    return result.stdout.strip()


def verify_database(env):
    expected = f"{LAB_DATABASE}|{env['PGUSER']}|agentops-handover-lab-v1"
    if execute(env, CHECK_LAB) != expected:
        raise LabError("the dedicated lab database, role or schema marker does not match")


def capabilities(env):
    result = execute(env, """BEGIN TRANSACTION READ ONLY;
        SELECT json_build_object(
            'observer', current_user,
            'node_name', current_setting('pgxc_node_name', true),
            'centralized', current_setting('is_centralized_mode', true) = 'on',
            'available_extension_count', (SELECT count(*) FROM pg_catalog.pg_available_extensions),
            'installed_extensions', (SELECT coalesce(json_object_agg(extname, extversion ORDER BY extname), '{}'::json)
                FROM pg_catalog.pg_extension),
            'extensions', (SELECT coalesce(json_object_agg(name, json_build_object(
                'default_version', default_version, 'installed_version', installed_version)), '{}'::json)
                FROM pg_catalog.pg_available_extensions WHERE name IN ('vector', 'opentenbase_ai')),
            'functions', (SELECT json_agg(DISTINCT proname ORDER BY proname)
                FROM pg_catalog.pg_proc WHERE pronamespace = 'pg_catalog'::regnamespace
                AND proname IN ('pg_blocking_pids', 'to_tsvector', 'plainto_tsquery')),
            'activity_fields', (SELECT json_agg(attname ORDER BY attname)
                FROM pg_catalog.pg_attribute WHERE attrelid = 'pg_catalog.pg_stat_activity'::regclass
                AND attname IN ('xact_start', 'wait_event_type', 'wait_event') AND NOT attisdropped),
            'pg_read_all_stats', pg_catalog.pg_has_role(current_user, 'pg_read_all_stats', 'MEMBER')
        ); ROLLBACK;""")
    return json.loads(result)


def verify_observer_permissions(env):
    permitted = execute(env, """WITH policy(identity, rel, allowed) AS (VALUES
        ('otb_ho_observer'::name, 'otb_handover.targets'::regclass, ARRAY[]::text[]),
        ('otb_ho_observer', 'otb_handover.receipts', ARRAY['SELECT']),
        ('otb_ho_observer', 'otb_handover.ops_runbook', ARRAY['SELECT']),
        ('otb_ho_operator', 'otb_handover.targets', ARRAY['SELECT','INSERT','UPDATE','DELETE']),
        ('otb_ho_operator', 'otb_handover.receipts', ARRAY['SELECT','INSERT','DELETE']),
        ('otb_ho_operator', 'otb_handover.ops_runbook', ARRAY[]::text[])
    ) SELECT pg_catalog.pg_has_role(current_user, 'pg_read_all_stats', 'USAGE')
        AND NOT EXISTS (SELECT FROM pg_catalog.pg_auth_members m
            JOIN pg_catalog.pg_roles member_role ON member_role.oid = m.member
            JOIN pg_catalog.pg_roles granted ON granted.oid = m.roleid
            WHERE member_role.rolname IN ('otb_ho_observer','otb_ho_operator')
            AND (member_role.rolname <> 'otb_ho_observer' OR granted.rolname <> 'pg_read_all_stats'
                 OR m.admin_option))
        AND (SELECT count(*) = 2 AND bool_and(NOT rolsuper AND NOT rolcreaterole AND NOT rolcreatedb
             AND NOT rolreplication AND NOT rolbypassrls
             AND has_schema_privilege(rolname, 'otb_handover', 'USAGE')
             AND NOT has_schema_privilege(rolname, 'otb_handover', 'CREATE'))
             FROM pg_catalog.pg_roles WHERE rolname IN ('otb_ho_observer','otb_ho_operator'))
        AND NOT EXISTS (SELECT FROM policy
            CROSS JOIN unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER']) p(priv)
            WHERE has_table_privilege(identity, rel, priv) <> (priv = ANY(allowed))
               OR has_table_privilege(identity, rel, priv || ' WITH GRANT OPTION')
               OR CASE WHEN priv IN ('SELECT','INSERT','UPDATE','REFERENCES') THEN
                    has_any_column_privilege(identity, rel, priv) <> (priv = ANY(allowed))
                    OR has_any_column_privilege(identity, rel, priv || ' WITH GRANT OPTION')
                  ELSE false END);""")
    if permitted != "t":
        raise LabError("observer does not have a read-only role for the lab tables")


class Session:
    """Persistent psql session with step acknowledgements."""

    def __init__(self, env, application):
        self.process = subprocess.Popen(psql_args() + ["--echo-all"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, env=dict(env, PGAPPNAME=application),
                                        text=True, bufsize=1)
        self.output = queue.Queue()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        for line in self.process.stdout:
            self.output.put(line.strip())
        self.output.put(None)

    def submit(self, sql):
        token = "stage_" + secrets.token_hex(8)
        try:
            # Piped psql flushes the acknowledgement on the next input line.
            self.process.stdin.write(sql + "\n\\echo " + token + "\n-- flush acknowledgement\n")
            self.process.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise LabError("persistent psql session ended") from exc
        return token

    def wait(self, token, timeout=12):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                line = self.output.get(timeout=max(0.01, deadline - time.monotonic()))
            except queue.Empty:
                break
            if line is None:
                raise LabError("persistent psql session stopped before acknowledging the SQL step")
            if line == token:
                return
        raise LabError("timed out waiting for a controlled SQL step")

    def run(self, sql):
        self.wait(self.submit(sql))

    def close(self):
        try:
            self.process.stdin.close()
        except BrokenPipeError:
            pass
        try:
            self.process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.reader.join(timeout=1)
        self.process.stdout.close()


def update(request, item):
    # Only generated IDs and fixed item numbers enter this SQL.
    return f"UPDATE otb_handover.targets SET n=n+1 WHERE request_id='{request}' AND item={item};"


def until_observation(observe, request, predicate, stage):
    deadline = time.monotonic() + 12
    while True:
        evidence = observe(request)
        if predicate(evidence):
            return evidence
        if time.monotonic() >= deadline:
            raise LabError(f"no verified observation at stage {stage}; check engine/observer visibility")
        time.sleep(0.1)


def send_event(event, **fields):
    print(json.dumps({"event": event, **fields}, ensure_ascii=False, allow_nan=False), flush=True)


def receive_action(timeout):
    """The timeout also covers partial input lines."""
    def expired(signum, frame):
        raise LabError("vision verifier timed out during handoff")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.alarm(timeout)
    try:
        line = sys.stdin.readline(1025)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    if not line.endswith("\n") or len(line) > 1024:
        raise LabError("missing or oversized vision verifier action")
    try:
        command = json.loads(line)
    except ValueError as exc:
        raise LabError("invalid vision verifier action JSON") from exc
    if not isinstance(command, dict):
        raise LabError("expected a vision verifier action")
    return command


def vision_handoff(request, observe):
    send_event("ticket", request_id=request, message=REPORT,
               timestamp=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    if receive_action(120) != {"action": "ready", "request_id": request}:
        raise LabError("expected the rendered ticket")
    send_event("upload_window", request_id=request, deadline=time.time() + 900)
    command = receive_action(900)
    timeout = command.get("diagnosis_timeout")
    if (type(timeout) is not int or not 0 < timeout <= 2**31 - 1 or
            command != {"action": "uploaded", "request_id": request, "diagnosis_timeout": timeout}):
        raise LabError("expected the verified upload")
    send_event("diagnosing", request_id=request)
    if receive_action(timeout) != {"action": "diagnosed", "request_id": request}:
        raise LabError("expected the diagnosis")
    send_event("confirm_window", request_id=request, deadline=time.time() + 900)
    command = receive_action(900)
    if command != {"action": "inspect", "request_id": request}:
        raise LabError("vision inspect must target the request in this handoff")
    observation = observe(request)
    send_event("observation", observation=observation)
    command = receive_action(30)
    if (set(command) != {"action", "decision"} or command["action"] != "verdict" or
            command["decision"] not in ("close", "keep_open", "unknown")):
        raise LabError("invalid vision verdict")
    return command["decision"], observation


def run_case(operator, second_wait, observe, classify, vision=False):
    request = secrets.token_hex(8)
    label = "still_waiting" if second_wait else "recovered"
    verify_database(operator)
    run_token = secrets.token_hex(16)
    ownership = f"request_id='{request}' AND run_token='{run_token}'"
    # Serialize setup and reconciliation if the commit reply is lost.
    lock = f"SELECT pg_catalog.pg_advisory_xact_lock('{int(request, 16) - 2**63}'::bigint);"
    claimed = False
    try:
        with closing(Session(operator, "otb_setup_" + request)) as setup:
            setup.run(f"""BEGIN; SET LOCAL statement_timeout='5s'; {lock}
                DO $$ BEGIN
                  IF EXISTS (SELECT FROM otb_handover.receipts WHERE request_id='{request}') THEN
                    RAISE EXCEPTION 'request ID already in use';
                  END IF;
                END $$;
                INSERT INTO otb_handover.targets(request_id, item, run_token)
                VALUES ('{request}', 1, '{run_token}'), ('{request}', 2, '{run_token}');""")
            # Only our successful INSERT can arm cleanup, even if both IDs collide.
            claimed = True
            setup.run("COMMIT;")
        with ExitStack() as stack:
            def session(name):
                client = Session(operator, name + request)
                stack.callback(client.close)
                timeout = "0" if vision else "45s"
                client.run(f"SET statement_timeout='{timeout}';")
                return client

            old = session("otb_old_")
            old.run("BEGIN; " + update(request, 1))
            replacement = None
            if second_wait:
                replacement = session("otb_next_")
                replacement.run("BEGIN; " + update(request, 2))
            target = session("otb_ho_")
            first = target.submit("BEGIN; " + update(request, 1))
            def waits_on(evidence, application):
                return (classify(evidence) == "keep_open" and evidence["waiting_locks"] and
                        any(b["application_name"] == application + request
                            for b in evidence["blocking_sessions"]))

            initial = until_observation(observe, request, lambda e: waits_on(e, "otb_old_"), "original wait")
            old.run("COMMIT;")
            target.wait(first)
            second = target.submit(update(request, 2))
            finish = ("INSERT INTO otb_handover.receipts(request_id, completed, run_token) VALUES "
                      f"('{request}',true,'{run_token}'); COMMIT;")
            if second_wait:
                observed = until_observation(observe, request, lambda e: waits_on(e, "otb_next_"), "replacement wait")
                expected = "keep_open"
            else:
                target.wait(second)
                target.run(finish)
                observed = until_observation(observe, request, lambda e: classify(e) == "close" and
                                             not e["blocking_sessions"], "committed receipt")
                expected = "close"
            if vision:
                verdict, sampled = vision_handoff(request, observe)
                passed = verdict == expected and classify(sampled) == expected
                if second_wait and passed:
                    passed = bool(waits_on(sampled, "otb_next_"))
            else:
                verdict = classify(observed)
                passed = verdict == expected
            if second_wait:
                replacement.run("COMMIT;")
                target.wait(second)
                target.run(finish)
            # Keep the independent final check hidden from the agent.
            final = execute(operator, "SELECT string_agg(n::text, ',' ORDER BY item) FROM otb_handover.targets "
                            f"WHERE request_id='{request}';\n"
                            f"SELECT completed FROM otb_handover.receipts WHERE request_id='{request}';")
            expected_rows = "2,2" if second_wait else "2,1"
            final_rows = final.splitlines()
            if final_rows != [expected_rows, "t"]:
                raise LabError("the final committed ground-truth state did not match the staged transactions")
            result = {"case": label, "request_id": request, "initial": initial, "message": REPORT,
                      "observed_after_message": observed, "decision": verdict,
                      "expected_at_handoff": expected, "pass": passed,
                      "final_counter_values": final_rows[0], "final_completion": final_rows[1] == "t"}
            if vision:
                result["verifier_observation"] = sampled
    finally:
        if claimed:
            try:
                execute(operator, f"BEGIN; {lock} DELETE FROM otb_handover.receipts WHERE {ownership};\n"
                        f"DELETE FROM otb_handover.targets WHERE {ownership}; COMMIT;")
            except LabError as exc:
                raise LabError(f"cleanup incomplete for this lab request: {request}") from exc
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="also write the completed JSON record to a new file")
    parser.add_argument("--vision-worker", action="store_true", help="exchange blinded handoffs as JSON lines on stdin/stdout")
    args = parser.parse_args(argv)
    try:
        observer, operator = connection_envs()
        verify_database(observer)
        verify_database(operator)
        verify_observer_permissions(observer)
        server_version = execute(observer, "SELECT pg_catalog.version();")
        catalog = capabilities(observer)
        from otb_agent.handover_live import observe
        from otb_agent.handover import classify
        if observe(secrets.token_hex(8)).get("completion_recorded") is not False:
            raise LabError("observer did not recognize a readable OpenTenBase lab")
        order = [False, True]
        if args.vision_worker:
            secrets.SystemRandom().shuffle(order)
        outcomes = [run_case(operator, second, observe, classify, vision=args.vision_worker) for second in order]
        data = {"source": "live_opentenbase", "controller": "interactive_verifier" if args.vision_worker else "deterministic", "server_version": server_version,
                "capabilities": catalog, "cases": outcomes,
                "pass": all(item["pass"] for item in outcomes)}
        body = json.dumps(data, ensure_ascii=False, indent=2)
        if args.output:
            with args.output.open("x", encoding="utf-8") as output:
                output.write(body + "\n")
        if args.vision_worker:
            send_event("complete", record=data)
        else:
            print(body)
        return 0 if data["pass"] else 1
    except (LabError, OSError, ImportError) as exc:
        print(json.dumps({"source": "live_attempt", "pass": False, "error": str(exc) if isinstance(exc, LabError)
                          else "local client, package import, or output path unavailable"}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
