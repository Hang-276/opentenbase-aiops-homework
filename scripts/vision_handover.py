#!/usr/bin/env python3
"""Diagnose a ticket PNG or serve the upload page."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from vision_verifier import VisionVerifier

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from otb_agent.handover import classify

LAB = ROOT / "deploy/handover/local-lab.sh"
MAX_IMAGE = 8 * 1024 * 1024


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def validate_png(data):
    if (len(data) < 33 or len(data) > MAX_IMAGE or
            not data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")):
        raise ValueError("请提交有效的 PNG 截图（最大 8 MiB）。")
    w, h = (int.from_bytes(data[i:i+4], "big") for i in (16, 20))
    if w < 1 or h < 1 or w * h > 20_000_000:
        raise ValueError("截图尺寸超限。")


def inspect_live(request_id):
    if not re.fullmatch(r"[0-9a-f]{16}", request_id):
        raise ValueError("无效请求编号。")
    p = subprocess.run(["bash", str(LAB), "vision-inspect", request_id], cwd=ROOT,
                       capture_output=True, text=True, timeout=45)
    try:
        result = json.loads(p.stdout)
        sample = result["observation"]
        if not isinstance(sample, dict) or sample.get("request_id") != request_id:
            raise ValueError
        if (p.returncode == 1 and result.get("evidence_origin") == "unavailable"
                and sample.get("error") in ("CONFLICTING_EVIDENCE", "AMBIGUOUS_TARGET", "UNVERIFIED_ENGINE")):
            return {"request_id": request_id, "error": sample["error"]}
        if p.returncode not in (0, 2) or result.get("evidence_origin") != "live_opentenbase":
            raise ValueError
        return sample
    except (AttributeError, ValueError, KeyError, TypeError):
        return {"request_id": request_id, "error": "LIVE_OBSERVATION_UNAVAILABLE"}


def evidence_summary(observation):
    completed = observation.get("completion_recorded")
    waiting = observation.get("waiting_on_lock")
    receipt = "提交回执状态未知"
    lock = "目标会话的锁等待状态未知"
    if completed is True:
        receipt = "已读到提交回执"
    elif completed is False:
        receipt = "尚未读到提交回执"
    if waiting is True:
        lock = "目标会话正在等待锁"
    elif waiting is False:
        lock = "未观察到目标会话等待锁"
    return f"{receipt}，{lock}。"


def diagnose(image, verifier, inspect):
    if image.stat().st_size > MAX_IMAGE:
        raise ValueError("截图超过 8 MiB。")
    data = image.read_bytes()
    validate_png(data)
    # Hide case labels in filenames.
    with tempfile.TemporaryDirectory(prefix="handover-vision-") as temp:
        neutral = Path(temp) / "ticket.png"
        neutral.write_bytes(data)
        readout = verifier.read_ticket(neutral)
        result = {"image_sha256": hashlib.sha256(data).hexdigest(), "readout": readout,
                  "observation": None, "observed_at": None,
                  "model_verdict": None, "model_reason": None, "matched_runbooks": [],
                  "runbook_codes": [], "next_steps": [],
                  "decision": "unknown", "reason": "未能从截图读取唯一请求编号。"}
        rid = readout.get("request_id")
        if readout.get("action") != "inspect" or not isinstance(rid, str) or not re.fullmatch("[0-9a-f]{16}", rid):
            if verifier.trace and verifier.trace[-1].get("error"):
                result.update(reason="视觉模型未能完成工单读取。", model_error=verifier.trace[-1]["error"])
            return result
        try:
            observation = inspect(rid)
        except (OSError, subprocess.TimeoutExpired):
            observation = {"request_id": rid, "error": "LIVE_OBSERVATION_UNAVAILABLE"}
        result.update(observation=observation, observed_at=observation.get("observed_at"))
        if (observation.get("request_id") != rid or observation.get("engine") != "OpenTenBase"
                or observation.get("error") or not result["observed_at"]):
            result["reason"] = "未取得与该请求匹配的实库观测。"
            return result
        result["matched_runbooks"] = observation.get("matched_runbooks", [])
        response = verifier.diagnose(neutral, readout, observation)
        last = verifier.trace[-1] if verifier.trace else {}
        original = last.get("response") if last.get("phase") == "diagnose" else None
        result["model_verdict"] = original
        result["model_reason"] = original.get("reason") if original else None
        if last.get("error"):
            result["model_error"] = last["error"]
        if original and response["decision"] != "unknown" and response["decision"] == classify(observation):
            result.update(decision=response["decision"], reason=evidence_summary(observation),
                          runbook_codes=response["runbook_codes"], next_steps=response["next_steps"])
        else:
            result["reason"] = evidence_summary(observation) + response["reason"]
        return result


def serve(opts):
    form = Path(__file__).with_name("vision_upload.html").read_bytes()
    script = Path(__file__).with_name("lock_evidence.js").read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, mime, data):
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/lock_evidence.js":
                return self.reply(200, "application/javascript; charset=utf-8", script)
            if self.path != "/":
                return self.send_error(404)
            self.reply(200, "text/html; charset=utf-8", form)

        def do_POST(self):
            if self.path != "/diagnose":
                return self.send_error(404)
            port = self.server.server_port
            if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
                return self.send_error(403)
            if self.headers.get("Origin") not in (None, f"http://127.0.0.1:{port}", f"http://localhost:{port}"):
                return self.send_error(403)
            if self.headers.get_content_type() != "image/png":
                return self.send_error(415)
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= MAX_IMAGE:
                    raise ValueError("截图大小无效。")
                with tempfile.TemporaryDirectory() as temp:
                    path = Path(temp) / "ticket.png"
                    self.connection.settimeout(30)
                    path.write_bytes(self.rfile.read(size))
                    verifier = VisionVerifier(model=opts.model, timeout=opts.timeout)
                    result = diagnose(path, verifier, inspect_live)
                    result["model"] = verifier.resolved_model or verifier.model or "cli-default"
                    result["interactions"] = [
                        {key: entry[key] for key in ("phase", "error") if key in entry}
                        for entry in verifier.trace
                    ]
                    result["model_calls"] = len(verifier.trace)
                    result["valid_model_responses"] = sum("response" in entry for entry in verifier.trace)
                status = 200
            except ValueError as exc:
                status, result = 400, {"error": str(exc)}
            except (OSError, RuntimeError, subprocess.SubprocessError):
                status, result = 503, {"error": "诊断服务暂不可用。"}
            self.reply(status, "application/json; charset=utf-8", json.dumps(result, ensure_ascii=False).encode())

    with ThreadingHTTPServer(("127.0.0.1", opts.port), Handler) as httpd:
        print(f"http://127.0.0.1:{httpd.server_port}/", flush=True)
        httpd.serve_forever()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", help="Codex visual model (overrides OTB_VISION_MODEL)")
    parser.add_argument("--timeout", type=int, default=150, help="seconds per model call")
    modes = parser.add_subparsers(dest="mode", required=True)
    modes.add_parser("diagnose").add_argument("image", type=Path)
    modes.add_parser("serve").add_argument("--port", type=int, default=8765)
    opts = parser.parse_args()
    if opts.timeout <= 0:
        parser.error("--timeout must be positive")
    if opts.mode == "serve":
        serve(opts)
        return 0
    verifier = VisionVerifier(model=opts.model, timeout=opts.timeout)
    result = diagnose(opts.image, verifier, inspect_live)
    result["model"] = verifier.resolved_model or verifier.model or "cli-default"
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 2 if result["decision"] == "unknown" else 0


if __name__ == "__main__":
    sys.exit(main())
