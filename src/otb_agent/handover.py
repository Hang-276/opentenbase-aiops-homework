import argparse
import json

from .handover_live import conflicting_lock_evidence, observe


def classify(observation: dict) -> str:
    """Requires an observation for this request."""
    if not isinstance(observation, dict) or not {"completion_recorded", "waiting_on_lock"} <= observation.keys():
        return "unknown"
    if observation.get("error"):
        return "unknown"
    completed = observation.get("completion_recorded")
    waiting = observation.get("waiting_on_lock")
    if completed is not None and type(completed) is not bool:
        return "unknown"
    if waiting is not None and type(waiting) is not bool:
        return "unknown"
    if conflicting_lock_evidence(observation):
        return "unknown"
    if completed is True and waiting is not True:
        return "close"
    if completed is False and waiting is True:
        return "keep_open"
    return "unknown"


def main(argv=None):
    parser = argparse.ArgumentParser(prog="otb-agent")
    commands = parser.add_subparsers(dest="command", required=True)
    handover = commands.add_parser("handover", help="verify a request after a lock handoff")
    actions = handover.add_subparsers(dest="action", required=True)
    inspect = actions.add_parser("inspect", help="query OpenTenBase via psql")
    inspect.add_argument("--request-id", required=True, help="16 lowercase hex digits")
    args = parser.parse_args(argv)
    try:
        evidence = observe(args.request_id)
    except ValueError as exc:
        inspect.error(str(exc))

    decision = classify(evidence)
    payload = {
        "evidence_origin": "unavailable" if evidence["error"] else "live_opentenbase",
        "observed_at": evidence.get("observed_at"),
        "observation": evidence,
        "decision": decision,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False))
    if evidence["error"]:
        return 1
    return 2 if decision == "unknown" else 0
