import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))


OBS_ERRORS = {
    "UNVERIFIED_ENGINE", "AMBIGUOUS_TARGET", "CONFLICTING_EVIDENCE", "INVALID_OBSERVATION",
    "PSQL_UNAVAILABLE", "OBSERVATION_TIMEOUT", "OBSERVATION_UNAVAILABLE",
}
DECISIONS = {"close", "keep_open", "unknown"}
# Keep the pinned build stamp; other suffixes may contain host paths.
PRODUCT = re.compile(r"^(?:PostgreSQL [0-9.]+ @ )?OpenTenBase[ _]v?[0-9.]+(?: \(commit: [0-9a-f]+\))?(?=\s|$)", re.I)
BUILD = re.compile(r" [0-9-]{10} [0-9:]{8} on [A-Za-z0-9_-]+, compiled by gcc \(GCC\) [0-9.]+ [0-9]{8} \(Red Hat [0-9.-]+\), [0-9]+-bit")
DRIVER_ERRORS = {
    "psql is missing from PATH": "PSQL_UNAVAILABLE",
    "cannot complete a bounded psql call": "SQL_CALL_UNAVAILABLE",
    "psql failed; check authentication, schema and privileges": "SQL_CALL_FAILED",
    "the dedicated lab database, role or schema marker does not match": "LAB_IDENTITY_MISMATCH",
    "observer does not have a read-only role for the lab tables": "OBSERVER_PERMISSION_MISMATCH",
    "observer did not recognize a readable OpenTenBase lab": "UNVERIFIED_LIVE_ENGINE",
    "timed out waiting for a controlled SQL step": "SQL_STEP_TIMEOUT",
    "the final committed ground-truth state did not match the staged transactions": "FINAL_STATE_MISMATCH",
}
for label in ("original wait", "replacement wait", "committed receipt"):
    DRIVER_ERRORS[f"no verified observation at stage {label}; check engine/observer visibility"] = (
        "OBSERVATION_TIMEOUT_" + label.upper().replace(" ", "_")
    )


def require(value):
    if not value:
        raise ValueError("invalid evidence")


def observation(row, rid):
    require(row["request_id"] == rid)
    for key in ("waiting_on_lock", "completion_recorded"):
        require(row[key] is None or type(row[key]) is bool)
    require(row["target_pid"] is None or type(row["target_pid"]) is int)
    require(row["engine"] in {None, "OpenTenBase"})
    require(row["engine_version"] is None or re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", row["engine_version"]))
    require(row["error"] is None or row["error"] in OBS_ERRORS)
    core = {key: row[key] for key in ("request_id", "completion_recorded", "waiting_on_lock",
                                      "target_pid", "engine", "engine_version", "error")}
    if row["error"] is not None:
        return core
    from otb_agent.handover_live import conflicting_lock_evidence, diagnostic_context
    require(not conflicting_lock_evidence(row))
    return {**core, **diagnostic_context(row, rid)}


def capabilities(value):
    require(value["observer"] == "otb_ho_observer" and value["pg_read_all_stats"] is True)
    require(isinstance(value["node_name"], str) and re.fullmatch(r"[A-Za-z0-9_]{1,63}", value["node_name"]))
    require(type(value["centralized"]) is bool and type(value["available_extension_count"]) is int)
    require(value["available_extension_count"] >= 0)
    require(isinstance(value["extensions"], dict) and set(value["extensions"]) <= {"vector", "opentenbase_ai"})
    for versions in value["extensions"].values():
        require(set(versions) == {"default_version", "installed_version"})
        require(all(v is None or re.fullmatch(r"[A-Za-z0-9._-]{1,32}", v) for v in versions.values()))
    if "installed_extensions" in value:
        installed = value["installed_extensions"]
        require(isinstance(installed, dict))
        require(all(re.fullmatch(r"[A-Za-z0-9_-]{1,63}", name)
                    and re.fullmatch(r"[A-Za-z0-9._-]{1,32}", version)
                    for name, version in installed.items()))
    for key, names in (("functions", {"pg_blocking_pids", "to_tsvector", "plainto_tsquery"}),
                       ("activity_fields", {"wait_event", "wait_event_type", "xact_start"})):
        require(isinstance(value[key], list) and len(value[key]) <= len(names) and set(value[key]) <= names)
    keys = ("observer", "pg_read_all_stats", "node_name", "centralized", "available_extension_count",
            "extensions", "functions", "activity_fields", "installed_extensions")
    return {k: value[k] for k in keys if k in value}


def evidence(data):
    require(data["source"] == "live_opentenbase" and data["controller"] == "deterministic")
    require(type(data["pass"]) is bool and len(data["cases"]) == 2)
    version = data["server_version"]
    match = PRODUCT.match(version)
    require(match)
    if not BUILD.fullmatch(version[match.end():]):
        version = match.group()
    cases = []
    for row in data["cases"]:
        rid = row["request_id"]
        require(re.fullmatch(r"[0-9a-f]{16}", rid) and row["case"] in {"recovered", "still_waiting"})
        require(row["message"] == "原阻塞会话已释放")
        require(row["decision"] in DECISIONS and row["expected_at_handoff"] in DECISIONS)
        require(type(row["pass"]) is bool and type(row["final_completion"]) is bool)
        require(re.fullmatch(r"[0-9]+,[0-9]+", row["final_counter_values"]))
        item = {key: row[key] for key in ("case", "request_id", "message", "decision", "expected_at_handoff",
                                          "pass", "final_counter_values", "final_completion")}
        for key in ("initial", "observed_after_message"):
            item[key] = observation(row[key], rid)
        cases.append(item)
    require({c["case"] for c in cases} == {"recovered", "still_waiting"})
    require(len({c["request_id"] for c in cases}) == 2)
    require(data["pass"] == all(c["pass"] for c in cases))
    return {"source": data["source"], "controller": data["controller"], "server_version": version,
            "capabilities": capabilities(data["capabilities"]), "cases": cases, "pass": data["pass"]}


def public_error(path):
    if path.stat().st_size > 65536:
        return "CLIENT_FAILED"
    for line in path.read_bytes().splitlines():
        try:
            obj = json.loads(line)
            if obj["source"] == "live_attempt" and obj["pass"] is False:
                msg = obj["error"]
                if re.fullmatch(r"cleanup incomplete for this lab request: [a-f0-9]{16}", msg):
                    return "LAB_CLEANUP_FAILED"
                return DRIVER_ERRORS.get(msg, "DRIVER_FAILED")
        except (UnicodeError, TypeError, KeyError, ValueError):
            continue
    return "CLIENT_FAILED"


def main(record_path, error_path, folder):
    if record_path.stat().st_size == 0:
        return public_error(error_path)
    try:
        require(record_path.stat().st_size <= 65536)
        data = evidence(json.loads(record_path.read_bytes()))
    except (KeyError, TypeError, ValueError, UnicodeError):
        return "INVALID_DRIVER_RECORD"
    tmp = folder / ".live.tmp"
    with tmp.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    tmp.replace(folder / "live.json")
    return "CASES_PASSED" if data["pass"] else "CASE_CHECK_FAILED"


if __name__ == "__main__":
    print(main(*map(Path, sys.argv[1:])))
