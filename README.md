# OpenTenBase AIOps: lock-wait handover diagnosis

An on-call engineer receives a ticket saying “原阻塞会话已释放” (“the original blocker has released its lock”). The affected request may have committed, or it may be waiting on another session. This course project implements **session anomaly diagnosis**. Upload the ticket screenshot to check the request against a live OpenTenBase instance before closing it.

## Run the web demo

Use Python 3.11+, Bash, Docker, Chrome or Chromium with Chinese fonts, and a signed-in Codex CLI with access to a vision model. macOS uses the dedicated Colima profile `otb-agentops`. Apple Silicon requires Rosetta. Linux requires a Docker Unix socket (override with `OTB_DOCKER_SOCKET`) and support for `linux/amd64` containers, including emulation on ARM.

First-time builds need access to the image registry and the CentOS and Debian package repositories. The launcher uses `curl` 7.71+ to download the OpenTenBase release files and `shasum` to verify them. Set `OTB_ARTIFACT_DIR` to reuse verified copies of `opentenbase-5.21.8-i.x86_64.tar.gz`, `opentenbase_ctl`, and `postgres.conf`. Vision calls require a connection to the model service.

From a writable checkout:

```sh
python3 scripts/classroom_handover.py --port 0
```

1. Open the printed loopback URL and select **开始实库演示** (Start). The first run provisions the lab and builds the client. Startup has a ten-minute deadline.
2. Select **下载工单 PNG** (Download), choose that file, then **上传核查** (Verify). The upload countdown starts when the ticket is ready. The server checks its SHA-256 before reading the image.
3. Review the verdict, SQL sampling time, blocker, knowledge sources and next action. A separate 15-minute confirmation window starts after diagnosis. Select **确认收尾，下一张** on the first ticket or **确认收尾，查看结果** on the second. Each click triggers an independent SQL sample, settles the transactions, and checks the counters and receipt.
4. Repeat for the second ticket, then select **下载验收 JSON** (Download results). Each run uses new request IDs and randomizes the two cases. Its PNGs and JSON files are under `evidence/classroom-runs/`.

### Model selection

An explicit `--model` overrides `OTB_VISION_MODEL`. Otherwise the CLI selects its default without `-m`. Each call records the model reported by the CLI when available, or `cli-default`. To use a particular vision model, replace the example with one your account can access.

```sh
python3 scripts/classroom_handover.py --model gpt-6.2-sol
OTB_VISION_MODEL=gpt-6.2-sol python3 scripts/classroom_handover.py
```

A missing executable gives `codex_unavailable`. For `codex_auth_or_model_error`, check sign-in and access to the model. For `model_timeout`, check connectivity or adjust `--timeout` (seconds per call). Other invocation failures give `codex_call_failed`. An unusable model response leaves the verdict `unknown`.

### Inspect an individual request

Prepare the database and client image once by starting the classroom demo or running `bash deploy/handover/local-lab.sh demo`. To independently reproduce a live classroom verdict, diagnose its PNG in another terminal **before confirming that ticket**. Settlement removes the temporary request rows. Reusing its PNG afterwards normally yields `unknown`.

```sh
python3 scripts/vision_handover.py diagnose ticket.png
python3 scripts/vision_handover.py serve --port 8765
```

For SQL-only inspection, install the package with `python3 -m pip install .` and run `otb-agent handover inspect --request-id ID` with a 16-digit lowercase hexadecimal request ID. The client needs `psql`, a reachable `PGHOST` and `PGPORT`, `PGDATABASE=otb_handover_lab`, `PGUSER=otb_ho_observer` and a mode-0600 `PGPASSFILE`. The launcher configures these inside the isolated client, where the database listens on `127.0.0.1:11000`.

## Design

| Component | Responsibility |
|---|---|
| `deploy/runtime/`, `deploy/handover/` | Build and initialize the isolated database, roles and knowledge table, launch the client and archive SQL runs. |
| `scripts/demo_handover_live.py` | Reproduce the two waits with concurrent transactions, hold the handover until confirmation, verify settlement and remove owned rows. |
| `src/otb_agent/` | Query the live request in a read-only transaction, detect inconsistent evidence, classify the result and expose the CLI. |
| `scripts/vision_verifier.py`, `vision_handover.py` | Read the ticket, request live evidence, validate the model's proposed action and serve independent diagnosis. |
| `scripts/classroom_handover.py`, `render_handover_ticket.py`, HTML and JS | Render the blinded PNG, coordinate uploads and confirmations, display evidence and export the result. |

**Database evidence.** The target updates both business rows and inserts its success receipt in the same transaction. A new observer connection queries the receipt, `pg_stat_activity`, ungranted `pg_locks`, and `pg_blocking_pids()` in one SELECT inside `BEGIN TRANSACTION READ ONLY`. Contradictory lock evidence yields `unknown`. A committed receipt permits closure after a session disconnects. A missing receipt plus a confirmed wait calls for continued investigation. The database container uses `--network none`. The observer runs as a separate database role with `pg_read_all_stats` and SELECT on receipts and knowledge. The operator owns the experiment's writes. Startup verifies the roles' access to the lab tables. [Transaction visibility](https://www.postgresql.org/docs/10/tutorial-transactions.html) · [Lock monitoring](https://www.postgresql.org/docs/10/view-pg-locks.html)

**Image, knowledge and action.** The external model extracts the request ID and message from the PNG. OpenTenBase matches observed facts to `ops_runbook.match_tags` with JSONB `?|`. Eight cards cover completion receipts, current blockers, idle transactions, node scope, deadlocks, lock timeouts, statement timeouts and NOWAIT errors. The sampler only selects cards supported by current evidence. A second model call receives the observation without experiment labels or blocker application names. Its original verdict contains a reason, cited card codes and a structured action. Both diagnosis and grading verify the same request, decision, sources and action. A blocker action must name the exact observed PID and state. The page renders the validated action as next steps and preserves the original model response for inspection.

**Scope.** The experiment uses centralized node `dn0001`. A production application must assign unique request IDs, mark the connection with `application_name=otb_ho_<ID>` and commit its receipt with the business update. A distributed deployment would also need to correlate the request at the coordinator and collect evidence from the participating data nodes. [OpenTenBase architecture](https://docs.opentenbase.org/guide/01-quickstart/)

## Live results

The browser run finished at `2026-11-29T04:21:39+00:00` on `PostgreSQL 10.0 @ OpenTenBase_v5.0 (commit: ac54d240f)`, in order A → B. Both cases passed.

| Case / request ID | Initial wait | At handover and confirmation | Decision / cited cards | Final counters / receipt |
|---|---|---|---|---|
| A · `91434e9d463f5868` | Target 19835 waited on PID 19834 (transaction 1566). | Committed receipt visible. No waiting lock or blocker remained. | `close` · `TX_RECEIPT` | `2,1`, committed |
| B · `34213f194607d425` | Target 19853 waited on PID 19851 (transaction 1570). | No receipt. New blocker PID 19852 was `idle in transaction`. Its transaction was 28 s old at confirmation. Target waited on `transactionid / ShareLock` (transaction 1571). | `keep_open` · `LOCK_CHAIN`, `IDLE_BLOCKER` | `2,2`, committed |

The server listed 51 available extensions, including `opentenbase_ai 1.0` and `vector 0.8.0`. Neither was installed. The complete `pg_extension` inventory for this database contained `plpgsql 1.0`. The JSON also records the available catalog functions and activity fields.

Both tickets said “原阻塞会话已释放”. In A, the old blocker incremented item 1 and the target incremented both items, giving `2,1`. In B, a replacement blocker also incremented item 2. After confirmation and lock release, the target finished and the final counters became `2,2`.

`database.cases[].initial` records the original wait. `observed_after_message` records the handover. `uploads[]` contains the image hash, model readout, SQL observation and original model verdict. `confirmations[].independent_observation` records the pre-settlement resample. `verification.cases` gives each end-to-end verdict and any failure reason. The published JSON can be rechecked with the included verifier. Rerunning the demo produces fresh PNGs and hashes that can be independently compared. [Archived classroom run](results/handover.json)
