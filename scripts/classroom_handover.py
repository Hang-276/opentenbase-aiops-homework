#!/usr/bin/env python3
"""Run two live handovers in a browser."""
import argparse
import hashlib
import json
import os
import re
import queue
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer

from render_handover_ticket import render_ticket
from vision_handover import LAB, MAX_IMAGE, ROOT, diagnose, inspect_live, now
from vision_verifier import VisionVerifier, checked_verdict, resolve_model
from otb_agent.handover import classify
from otb_agent.handover_live import _ENGINE_BANNER


STARTUP_TIMEOUT = 600
PROTOCOL = "classroom-handover-v3"


def encoded(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()


def save(path, value):
    with path.open("xb") as output:
        output.write(encoded(value))


def ask_worker(worker, message):
    worker.stdin.write(json.dumps(message) + "\n")
    worker.stdin.flush()


def read_events(stream, events):
    try:
        for line in stream:
            events.put(line)
    except (OSError, UnicodeError):
        pass
    finally:
        events.put(None)


class LabFailure(RuntimeError):
    """A message safe to show on the classroom page."""


def parse_event(line):
    if not line:
        raise LabFailure("实验控制器提前退出，请查看本轮 worker.log。")
    message = json.loads(line)
    if not isinstance(message, dict):
        raise LabFailure("实验控制器返回了无效事件。")
    return message


class InputError(ValueError):
    """Invalid action; keep the transaction open."""


def same_lock_sample(first, second):
    keys = ("request_id", "completion_recorded", "waiting_on_lock", "target_pid", "engine", "engine_version",
            "error", "target_state", "waiting_locks", "matched_runbooks")
    if not all(k in first and k in second and first[k] == second[k] for k in keys):
        return False
    def blockers(sample):
        return [(b["pid"], b["application_name"], b["state"]) for b in sample["blocking_sessions"]]
    return (blockers(first) == blockers(second) and
            (not first["waiting_on_lock"] or
             (first["wait_event_type"], first["wait_event"]) == (second["wait_event_type"], second["wait_event"])))


def case_error(case, upload, confirmation, engine_version):
    waiting = case["case"] == "still_waiting"
    expected = "keep_open" if waiting else "close"
    rid = case["request_id"]
    sample = upload["observation"] or {}
    independent = case["verifier_observation"] or {}
    readout, model = upload["readout"], upload["model_verdict"] or {}
    if not (sample.get("request_id") == readout.get("request_id") == confirmation["request_id"] == rid
            and readout.get("action") == "inspect"
            and readout.get("message", "").strip().rstrip("。.") == case["message"] == "原阻塞会话已释放"):
        return "工单读数、请求编号或交接消息不一致。"
    trace = {item["phase"]: item for item in upload["trace"] if "response" in item and not item.get("error")}
    read, diagnosis = trace.get("read_ticket", {}), trace.get("diagnose", {})
    digest = upload["image_sha256"]
    if not (re.fullmatch(r"[a-f0-9]{64}", digest)
            and read.get("image_sha256") == diagnosis.get("image_sha256") == digest
            and read.get("response") == readout and diagnosis.get("response") == model
            and upload["model_reason"] == model.get("reason")):
        return "图片哈希或两次模型调用记录不一致。"
    guarded = checked_verdict(model, sample)
    if guarded["decision"] != expected:
        return guarded["reason"] if guarded["decision"] == "unknown" else "诊断与实库案例不符。"
    if not (upload["decision"] == confirmation["decision"] == expected
            and guarded["runbook_codes"] == upload["runbook_codes"]
            and guarded["next_steps"] == upload["next_steps"]
            and upload["matched_runbooks"] == sample["matched_runbooks"]):
        return "结论、引用或处置建议与经校验的模型结果不一致。"
    initial, after = case["initial"], case["observed_after_message"]
    snapshots = (initial, after, sample, independent)
    stamps = [datetime.strptime(obs["observed_at"], "%Y-%m-%dT%H:%M:%S.%fZ") for obs in snapshots]
    if not stamps[0] < stamps[1] < stamps[2] < stamps[3]:
        return "初始、交接、上传与独立复查须来自依次取得的 SQL 采样。"
    for obs, decision in zip(snapshots, ("keep_open", expected, expected, expected)):
        if obs.get("engine") != "OpenTenBase" or obs.get("engine_version") != engine_version or classify(obs) != decision:
            return "实库采样的引擎、锁或回执证据不一致。"
    old = {b["pid"] for b in initial["blocking_sessions"] if b["application_name"] == "otb_old_" + rid}
    current = {b["pid"] for b in sample["blocking_sessions"] if b["application_name"] == "otb_next_" + rid}
    if not (initial["request_id"] == after["request_id"] == rid and initial["waiting_locks"] and old
            and initial["waiting_on_lock"] is True and initial["completion_recorded"] is False
            and after["waiting_on_lock"] is waiting and after["completion_recorded"] is (not waiting)
            and (not waiting or current and old.isdisjoint(current) and sample["waiting_locks"])):
        return "原阻塞与交接时的回执或锁转移记录不符。"
    if not (upload["observed_at"] and upload["observed_at"] == sample["observed_at"]
            and same_lock_sample(after, sample) and same_lock_sample(sample, independent)
            and confirmation["independent_observation"] == independent
            and case["decision"] == case["expected_at_handoff"] == expected):
        return "独立复采与交接时的实库观测不一致。"
    if not (case["pass"] is True and case["final_completion"] is True
            and case["final_counter_values"] == ("2,2" if waiting else "2,1")):
        return "收尾计数、提交回执或控制器判定未通过。"
    return None


def verification(record, uploads, confirmations):
    checks = {"pass": False, "error": None, "cases": {}}
    try:
        cases = record["cases"]
        product = _ENGINE_BANNER.match(record["server_version"])
        if (record["source"] != "live_opentenbase" or record["controller"] != "interactive_verifier"
                or not product
                or len(cases) != 2 or len(uploads) != 2 or len(confirmations) != 2
                or len({u["image_sha256"] for u in uploads}) != 2
                or len({c["request_id"] for c in cases}) != 2
                or {c["case"] for c in cases} != {"recovered", "still_waiting"}):
            checks["error"] = "引擎、工单或两例配对不符。"
            return checks
        for case, upload, confirm in zip(cases, uploads, confirmations):
            try:
                reason = case_error(case, upload, confirm, product.group("version"))
            except (KeyError, TypeError, ValueError, AttributeError):
                reason = "工单、模型或实库记录字段不完整。"
            checks["cases"][case["request_id"]] = {"pass": reason is None, "error": reason}
        if record["pass"] is not True:
            checks["error"] = "实库控制器未通过验收。"
    except (KeyError, TypeError, ValueError, AttributeError):
        checks["error"] = "验收记录字段不完整。"
    checks["pass"] = not checks["error"] and all(c["pass"] for c in checks["cases"].values())
    return checks


def verified_pair(record, uploads, confirmations):
    return verification(record, uploads, confirmations).get("pass", False)


class Classroom:
    def __init__(self, model, timeout, base=ROOT / "evidence/classroom-runs"):
        self.base, self.model, self.timeout = base, resolve_model(model), timeout
        self.worker = self.folder = self.ticket = self.result = None
        self.uploads, self.confirmations = [], []
        self.phase = "idle"
        self.deadline = None
        self.token = secrets.token_urlsafe(12)

    def start(self):
        if self.phase not in {"idle", "complete", "failed"}:
            raise InputError("当前已有正在进行的实验，请刷新页面。")
        self.folder = self.ticket = self.result = self.deadline = None
        self.uploads, self.confirmations = [], []
        self.phase = "preparing"
        self.token = secrets.token_urlsafe(12)
        try:
            self.base.mkdir(parents=True, exist_ok=True)
            self.folder = Path(tempfile.mkdtemp(dir=self.base, prefix="run-"))
        except OSError as exc:
            raise LabFailure("无法创建本轮记录，请检查 evidence 目录的写入权限和磁盘空间。") from exc
        print(f"Evidence: {self.folder}", flush=True)
        self.events = queue.Queue()
        self.startup_deadline = time.monotonic() + STARTUP_TIMEOUT
        self.diagnosis_timeout = 4 * self.timeout + 120
        lifetime = 2 * (900 + self.diagnosis_timeout + 900 + 120) + 180
        with (self.folder / "worker.log").open("x") as log:
            self.worker = subprocess.Popen(["bash", str(LAB), "vision-worker"], cwd=ROOT,
                                           env={**os.environ, "OTB_CLASSROOM_WORKER_TTL": str(lifetime)},
                                           stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log,
                                           encoding="utf-8", bufsize=1, start_new_session=True)
        threading.Thread(target=read_events, args=(self.worker.stdout, self.events), daemon=True).start()

    def poll(self):
        if self.phase == "preparing":
            try:
                line = self.events.get_nowait()
            except queue.Empty:
                if time.monotonic() >= self.startup_deadline:
                    raise LabFailure("实库启动等待超过 10 分钟。请检查本轮 worker.log 后重试。")
                return
            self.next_ticket(parse_event(line))
        elif self.worker and self.worker.poll() is not None:
            raise LabFailure("交接已超时或实验控制器退出，请重新开始。")

    def event(self, timeout=45):
        try:
            line = self.events.get(timeout=timeout)
        except queue.Empty as exc:
            raise LabFailure("实验控制器响应超时，请检查本轮 worker.log。") from exc
        return parse_event(line)

    def signal_phase(self, action, expected, **fields):
        rid = self.ticket["request_id"]
        ask_worker(self.worker, {"action": action, "request_id": rid, **fields})
        reply = self.event()
        if reply.get("event") != expected or reply.get("request_id") != rid:
            raise LabFailure("实验控制器与当前工单阶段不一致。")
        return reply

    def next_ticket(self, msg):
        if msg.get("event") != "ticket":
            raise RuntimeError("未收到新的交接工单。")
        name = f"ticket-{len(self.uploads) + 1}.png"
        self.ticket = msg
        render_ticket(self.folder / name, msg["request_id"], msg["message"], msg["timestamp"])
        self.image = self.folder / name
        self.digest = hashlib.sha256(self.image.read_bytes()).hexdigest()
        self.token = secrets.token_urlsafe(12)
        self.deadline = self.signal_phase("ready", "upload_window")["deadline"]
        self.phase = "ticket"

    def check(self, token, phase):
        if token != self.token or self.phase != phase:
            raise InputError("页面状态已更新，请刷新后操作当前工单。")

    def upload(self, token, data):
        self.check(token, "ticket")
        if hashlib.sha256(data).hexdigest() != self.digest:
            raise InputError("图片与当前工单不符，请下载并选择本页的 PNG。")
        self.phase = "diagnosing"
        self.deadline = None
        self.signal_phase("uploaded", "diagnosing", diagnosis_timeout=self.diagnosis_timeout)
        number = len(self.uploads) + 1
        verifier = VisionVerifier(model=self.model, timeout=self.timeout)

        def inspect(rid):
            if rid != self.ticket["request_id"]:
                return {"request_id": rid, "error": "IMAGE_ID_MISMATCH"}
            return inspect_live(rid)

        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "ticket.png"
            image.write_bytes(data)
            response = diagnose(image, verifier, inspect)
        if response["image_sha256"] != self.digest:
            raise RuntimeError("模型输入与本次上传的图片不一致。")
        model_used = verifier.resolved_model or self.model or "cli-default"
        response.update(image=self.image.name, model=model_used, trace=verifier.trace, returned_at=now())
        save(self.folder / f"upload-{number}.json", response)
        self.uploads.append(response)
        self.deadline = self.signal_phase("diagnosed", "confirm_window")["deadline"]
        self.phase = "verdict"

    def advance(self, token):
        self.check(token, "verdict")
        self.phase = "settling"
        self.deadline = None
        upload = self.uploads[-1]
        request_id = self.ticket["request_id"]
        number = len(self.uploads)
        # Resample while the transaction is held, before settling.
        ask_worker(self.worker, {"action": "inspect", "request_id": request_id})
        reply = self.event()
        if reply.get("event") != "observation" or reply["observation"].get("request_id") != request_id:
            raise RuntimeError("独立观察返回的请求不符。")
        confirmation = {"confirmed_at": now(), "request_id": request_id, "decision": upload["decision"],
                        "independent_observation": reply["observation"]}
        save(self.folder / f"advance-{number}.json", confirmation)
        self.confirmations.append(confirmation)
        ask_worker(self.worker, {"action": "verdict", "decision": upload["decision"]})
        msg = self.event(90)
        if number == 1:
            self.next_ticket(msg)
            return
        if msg.get("event") != "complete":
            raise RuntimeError("缺少实验收尾记录。")
        exit_code = self.worker.wait(timeout=45)
        record = msg["record"]
        checks = verification(record, self.uploads, self.confirmations)
        if exit_code != 0:
            checks["error"] = checks["error"] or f"控制器退出码 {exit_code}。"
            checks["pass"] = False
        self.result = {"protocol": PROTOCOL, "transport": "loopback HTTP PNG upload and explicit advance",
                       "ended_at": now(), "requested_model": self.model or "cli-default", "exit_code": exit_code,
                       "database": record, "uploads": self.uploads, "confirmations": self.confirmations,
                       "verification": checks, "pass": checks.get("pass", False)}
        save(self.folder / "result.json", self.result)
        self.close_worker()
        self.phase = "complete"
        self.token = secrets.token_urlsafe(12)

    def close_worker(self):
        worker = self.worker
        if worker is None:
            return None
        self.worker = None
        try:
            worker.stdin.close()
        except OSError:
            pass
        try:
            return worker.wait(timeout=35)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(worker.pid, signal.SIGTERM)
            except ProcessLookupError:
                return worker.wait()
            try:
                return worker.wait(timeout=10)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(worker.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                return worker.wait()
        finally:
            worker.stdout.close()

    def fail(self, reason):
        if self.phase in {"idle", "complete", "failed"}:
            return
        stage = self.phase
        self.phase = "failed"
        rc = self.close_worker()
        self.deadline = None
        self.result = {"protocol": PROTOCOL, "pass": False, "ended_at": now(),
                       "stage": stage, "error": reason, "exit_code": rc,
                       "uploads": [f"upload-{n+1}.json" for n in range(len(self.uploads))]}
        if self.folder:
            try:
                save(self.folder / "attempt.json", self.result)
            except OSError:
                self.result["archive_error"] = "本轮错误记录无法写入磁盘，可下载当前记录。"
        self.token = secrets.token_urlsafe(12)

    def report_failure(self, exc):
        if isinstance(exc, LabFailure):
            reason = str(exc)
        elif isinstance(exc, PermissionError) or (isinstance(exc, OSError) and exc.errno in (28, 30)):
            reason = "无法写入本轮记录，请检查 evidence 目录的权限和磁盘空间。"
        else:
            reason = f"{type(exc).__name__}。请检查本轮实验环境。"
        self.fail(reason)

    def state(self):
        data = {"phase": self.phase, "token": self.token}
        if self.folder:
            data["archive"] = f"evidence/classroom-runs/{self.folder.name}"
        if self.phase in {"ticket", "verdict"}:
            data["deadline"] = self.deadline
            data["number"] = len(self.uploads) + (self.phase == "ticket")
            data["image"] = f"/ticket/{self.token}"
        if self.phase == "verdict":
            data["diagnosis"] = {k: self.uploads[-1].get(k) for k in
                                 ("decision", "reason", "model_reason", "model_verdict", "model_error", "observed_at",
                                  "observation", "readout", "matched_runbooks", "runbook_codes", "next_steps")}
        if self.phase in {"complete", "failed"}:
            data["result"] = self.result
        return data


FORM = Path(__file__).with_suffix(".html")


def handler_for(lab):
    class Handler(BaseHTTPRequestHandler):
        timeout = 3  # Bound idle browser connections on this serial server.

        def reply(self, code, mime, data, filename=None):
            self.send_response(code)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            if filename:
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.end_headers()
            self.wfile.write(data)

        def json_reply(self, code, data):
            self.reply(code, "application/json; charset=utf-8", json.dumps(data, ensure_ascii=False).encode())

        def local(self):
            port = self.server.server_port
            hosts = (f"127.0.0.1:{port}", f"localhost:{port}")
            return self.headers.get("Host") in hosts and self.headers.get("Origin") in (None, *("http://" + h for h in hosts))

        def do_GET(self):
            if not self.local():
                return self.send_error(403)
            if self.path == "/":
                self.reply(200, "text/html; charset=utf-8", FORM.read_bytes())
            elif self.path == "/lock_evidence.js":
                self.reply(200, "application/javascript; charset=utf-8", FORM.with_name("lock_evidence.js").read_bytes())
            elif self.path == "/state":
                self.json_reply(200, lab.state())
            elif self.path == "/ticket/" + lab.token and lab.phase in {"ticket", "verdict"}:
                self.reply(200, "image/png", lab.image.read_bytes(), lab.image.name)
            elif self.path == "/result/" + lab.token and lab.phase in {"complete", "failed"}:
                filename = "result.json" if lab.phase == "complete" else "attempt.json"
                self.reply(200, "application/json", encoded(lab.result), filename)
            else:
                self.send_error(404)

        def do_POST(self):
            if not self.local() or self.headers.get("X-Classroom-Action") != "1":
                return self.send_error(403)
            try:
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    return self.send_error(400)
                token = self.headers.get("X-Classroom-Ticket")
                if self.path == "/upload":
                    if self.headers.get_content_type() != "image/png" or not 0 < length <= MAX_IMAGE:
                        return self.send_error(400)
                    try:
                        data = self.rfile.read(length)
                    except OSError:
                        return self.send_error(408)
                    if len(data) != length:
                        return self.send_error(400)
                    lab.upload(token, data)
                elif length:
                    return self.send_error(400)
                elif self.path == "/start":
                    if token != lab.token:
                        raise InputError("页面状态已更新，请刷新。")
                    lab.start()
                elif self.path == "/advance":
                    lab.advance(token)
                else:
                    return self.send_error(404)
            except InputError as exc:
                return self.json_reply(409, {"error": str(exc)})
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as exc:
                lab.report_failure(exc)
            self.json_reply(200, lab.state())
    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0, help="local port (0 selects a free port)")
    parser.add_argument("--model", help="vision model override (default: OTB_VISION_MODEL or CLI default)")
    parser.add_argument("--timeout", type=int, default=150, help="seconds per model call")
    opts = parser.parse_args()
    if not 1 <= opts.timeout <= (2**31 - 121) // 4:
        parser.error("--timeout is outside the supported timer range")
    lab = Classroom(opts.model, opts.timeout)

    class Server(HTTPServer):
        def service_actions(self):
            try:
                lab.poll()
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as exc:
                lab.report_failure(exc)

    def interrupt(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupt)
    with Server(("127.0.0.1", opts.port), handler_for(lab)) as server:
        print(f"http://127.0.0.1:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            lab.fail("演示服务已停止。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
