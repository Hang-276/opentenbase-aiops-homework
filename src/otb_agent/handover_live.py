import json
import re
import subprocess
from datetime import datetime
from urllib.parse import urlsplit


_ENGINE_BANNER = re.compile(
    r"^(?:PostgreSQL\s+[0-9][0-9A-Za-z.+-]*\s+@\s+)?"
    r"OpenTenBase[\s_]+v?(?P<version>[0-9]+(?:\.[0-9]+)*)(?=[\s,(]|$)",
    re.IGNORECASE,
)


_OBSERVE_SQL = """
BEGIN TRANSACTION READ ONLY;
SET LOCAL search_path = pg_catalog;
SET LOCAL statement_timeout = '4s';
WITH target AS (
    SELECT pid, state, wait_event_type, wait_event
    FROM pg_stat_activity
    WHERE datname = current_database() AND application_name = 'otb_ho_' || :'request_id'
), summary AS (
    SELECT count(*) AS n, CASE WHEN count(*) = 1 THEN min(pid) END AS pid FROM target
), locks AS (
    SELECT l.locktype, l.mode, l.relation::bigint AS relation, l.transactionid::text AS transactionid
    FROM pg_locks l JOIN summary s ON s.pid = l.pid
    WHERE NOT l.granted
    ORDER BY l.locktype, l.mode, l.relation, l.transactionid::text LIMIT 8
), blockers AS (
    SELECT b.pid, CASE WHEN b.application_name IN
        ('otb_old_' || :'request_id', 'otb_next_' || :'request_id', 'otb_ho_' || :'request_id')
        THEN b.application_name END AS application_name, b.state,
        CASE WHEN b.xact_start IS NOT NULL THEN
            greatest(0, floor(extract(epoch FROM statement_timestamp() - b.xact_start)))::bigint
        END AS xact_age_seconds
    FROM pg_stat_activity b JOIN summary s ON b.pid = ANY(pg_blocking_pids(s.pid))
    WHERE b.datname = current_database()
    ORDER BY b.pid LIMIT 8
), facts AS (
    SELECT s.n, s.pid, t.state, t.wait_event_type, t.wait_event,
        EXISTS (SELECT 1 FROM otb_handover.receipts
                WHERE request_id = :'request_id' AND completed IS TRUE) AS completed,
        CASE WHEN t.state IN ('active', 'idle', 'idle in transaction',
                              'idle in transaction (aborted)', 'fastpath function call')
             THEN EXISTS (SELECT 1 FROM locks) END AS waiting
    FROM summary s LEFT JOIN target t ON t.pid = s.pid
)
SELECT json_build_object(
    'server_banner', version(), 'matches', n, 'target_pid', pid,
    'completion_recorded', completed, 'waiting_on_lock', waiting,
    'observed_at', to_char(statement_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
    'target_state', state, 'wait_event_type', wait_event_type, 'wait_event', wait_event,
    'waiting_locks', coalesce((SELECT json_agg(l) FROM locks l), '[]'::json),
    'blocking_sessions', coalesce((SELECT json_agg(b) FROM blockers b), '[]'::json),
    'matched_runbooks', coalesce((SELECT json_agg(card ORDER BY code) FROM (
        SELECT code, category, title, symptoms, guidance, reference FROM otb_handover.ops_runbook
        WHERE match_tags ?| array_remove(ARRAY[
            CASE WHEN current_setting('is_centralized_mode', true) = 'on'
                      AND current_setting('pgxc_node_name', true) = 'dn0001' THEN 'node_local' END,
            CASE WHEN completed THEN 'receipt' END,
            CASE WHEN waiting THEN 'lock_wait' END,
            CASE WHEN EXISTS (SELECT 1 FROM blockers) THEN 'blocked' END,
            CASE WHEN EXISTS (SELECT 1 FROM blockers WHERE state = 'idle in transaction')
                 THEN 'idle_blocker' END
        ], NULL) ORDER BY code LIMIT 8
    ) card), '[]'::json)
) FROM facts;
ROLLBACK;
"""


def _check(condition):
    if not condition:
        raise ValueError("invalid observation")


def _catalog_label(value):
    return value is None or (isinstance(value, str) and
                             re.fullmatch(r"[a-zA-Z][a-zA-Z0-9 ._()-]{0,63}", value))


def diagnostic_context(row, request_id):
    """Validate the same public fields for the live reader and disk archive."""
    stamp = row["observed_at"]
    _check(isinstance(stamp, str) and re.fullmatch(r"[0-9T:.\-]{26}Z", stamp))
    datetime.fromisoformat(stamp[:-1])
    context = {"observed_at": stamp}
    for key in ("target_state", "wait_event_type", "wait_event"):
        _check(_catalog_label(row[key]))
        context[key] = row[key]
    for key in ("waiting_locks", "blocking_sessions", "matched_runbooks"):
        _check(isinstance(row[key], list) and len(row[key]) <= 8)
        context[key] = []

    for lock in row["waiting_locks"]:
        _check(isinstance(lock, dict))
        _check(all(lock[k] and _catalog_label(lock[k]) for k in ("locktype", "mode")))
        oid, xid = lock["relation"], lock["transactionid"]
        _check(oid is None or (type(oid) is int and 0 < oid <= 0xffffffff))
        _check(xid is None or (isinstance(xid, str) and re.fullmatch(r"[0-9]{1,10}", xid)))
        context["waiting_locks"].append({k: lock[k] for k in ("locktype", "mode", "relation", "transactionid")})
    for blocker in row["blocking_sessions"]:
        _check(isinstance(blocker, dict))
        pid, age = blocker["pid"], blocker["xact_age_seconds"]
        _check(type(pid) is int and pid > 0 and (age is None or (type(age) is int and age >= 0)))
        _check(_catalog_label(blocker["state"]))
        _check(blocker["application_name"] in (None, "otb_old_" + request_id,
                                                "otb_next_" + request_id, "otb_ho_" + request_id))
        context["blocking_sessions"].append({k: blocker[k] for k in
                                             ("pid", "state", "application_name", "xact_age_seconds")})
    codes = set()
    for card in row["matched_runbooks"]:
        _check(isinstance(card, dict))
        code = card["code"]
        _check(isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,48}", code) and code not in codes)
        codes.add(code)
        for key, limit in (("category", 64), ("title", 128), ("symptoms", 512),
                           ("guidance", 512), ("reference", 512)):
            value = card[key]
            _check(isinstance(value, str) and 0 < len(value) <= limit and value.isprintable())
        url = urlsplit(card["reference"])
        _check(url.scheme == "https" and url.netloc in ("docs.opentenbase.org", "www.postgresql.org"))
        context["matched_runbooks"].append({k: card[k] for k in
                                            ("code", "category", "title", "symptoms", "guidance", "reference")})
    return context


def conflicting_lock_evidence(row):
    waiting = row["waiting_on_lock"]
    event = row.get("wait_event_type")
    seen = event == "Lock" or bool(row.get("waiting_locks")) or bool(row.get("blocking_sessions"))
    if row["completion_recorded"] is True and (waiting is True or seen):
        return True
    if waiting is False:
        return seen
    return waiting is True and (event not in (None, "Lock") or
                                ("waiting_locks" in row and not row["waiting_locks"]))


def observe(request_id: str) -> dict:
    """Request IDs are single-use. Receipts survive disconnects; locks are node-local."""
    if not isinstance(request_id, str) or not re.fullmatch("[0-9a-f]{16}", request_id):
        raise ValueError("request_id must be 16 lowercase hexadecimal characters")
    result = dict.fromkeys(("completion_recorded", "waiting_on_lock", "target_pid", "engine",
                            "engine_version", "error", "target_state", "wait_event_type", "wait_event",
                            "observed_at"))
    result.update(request_id=request_id, waiting_locks=[], blocking_sessions=[], matched_runbooks=[])
    command = [
        "psql", "-X", "-w", "-qAt",
        "-v", "ON_ERROR_STOP=1", "-v", f"request_id={request_id}",
    ]
    try:
        process = subprocess.run(
            command, input=_OBSERVE_SQL, encoding="utf-8", capture_output=True,
            timeout=10, check=False,
        )
    except FileNotFoundError:
        return {**result, "error": "PSQL_UNAVAILABLE"}
    except subprocess.TimeoutExpired:
        return {**result, "error": "OBSERVATION_TIMEOUT"}
    except (OSError, UnicodeError):
        return {**result, "error": "OBSERVATION_UNAVAILABLE"}
    if process.returncode:
        return {**result, "error": "OBSERVATION_UNAVAILABLE"}
    try:
        row = json.loads(process.stdout)
        _check(isinstance(row, dict) and isinstance(row["server_banner"], str))
        product = _ENGINE_BANNER.match(row["server_banner"])
        if product is None:
            return {**result, "error": "UNVERIFIED_ENGINE"}
        result["engine"] = "OpenTenBase"
        result["engine_version"] = product.group("version")
        matches = row["matches"]
        _check(type(matches) is int and matches >= 0)
        if matches > 1:
            return {**result, "error": "AMBIGUOUS_TARGET"}
        completed, waiting, pid = row["completion_recorded"], row["waiting_on_lock"], row["target_pid"]
        _check(type(completed) is bool and (waiting is None or type(waiting) is bool))
        if conflicting_lock_evidence(row):
            return {**result, "error": "CONFLICTING_EVIDENCE"}
        context = diagnostic_context(row, request_id)
        if matches == 0:
            _check(pid is None and waiting is None and all(context[k] is None for k in
                   ("target_state", "wait_event_type", "wait_event")))
            _check(not context["waiting_locks"] and not context["blocking_sessions"])
        else:
            _check(type(pid) is int and pid > 0)
    except (KeyError, TypeError, ValueError):
        return {**result, "error": "INVALID_OBSERVATION"}
    return {**result, **context, "completion_recorded": completed, "waiting_on_lock": waiting, "target_pid": pid}
