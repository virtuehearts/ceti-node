"""SQLite durable state for the CETI code console (Phase A).

Stdlib only. One database (``jobs.db``) under the autonomy root,
WAL mode, transactional updates. The store is the primary record;
``job.json`` files are compatibility mirrors written by
``hub.autonomy``.

Data layout under the root::

    jobs.db
    workspaces/<job-id>/...
    checkpoints/<job-id>/...
    receipts/<job-id>/...
    <job-id>/job.json, <job-id>/reports/...   (legacy kit layout)

Recovery rules (enforced here, exercised by tests):

- A job left ``running`` with an expired lease (or a stale
  heartbeat) becomes ``interrupted`` and is reconcilable: it can be
  resumed explicitly, never silently continued.
- A tool-journal row that was started but never finished becomes
  ``unknown``. Non-idempotent tools in that state are never
  blindly replayed; the runtime must reconcile (ask / verify /
  fail) instead of re-executing.
"""
import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid

JOB_STATUSES = (
    "queued", "running", "waiting_approval", "waiting_clarification",
    "paused", "cancelling",
    "cancelled", "interrupted", "budget_exhausted", "failed",
    "reported", "verified_complete",
)
TERMINAL_STATUSES = ("cancelled", "budget_exhausted", "failed",
                     "reported", "verified_complete")

SCHEMA_VERSION = 3

# Budget dimension name -> budgets-config key. Dimensions are the
# stable vocabulary for budget_status()/exhaustion reporting; the
# config keys keep their historical ``max_*`` spelling so bridge
# payloads ({max_calls, max_output_tokens, max_cost}) still merge.
BUDGET_DIMENSIONS = {
    "calls": "max_calls",
    "input_tokens": "max_input_tokens",
    "output_tokens": "max_output_tokens",
    "cost": "max_cost",
    "seconds": "max_seconds",
    "tool_executions": "max_tool_executions",
    "retries": "max_retries",
    "concurrent_workers": "max_concurrent_workers",
}
# Dimensions checked before every provider call. Retries are
# enforced at retry decision points and concurrent workers at
# delegation time, so neither blocks a fresh provider call.
BUDGET_CALL_DIMENSIONS = ("calls", "input_tokens", "output_tokens",
                          "cost", "seconds", "tool_executions")

# v2 additions: deterministic task kinds (prerequisite steps),
# capability install records, and recurring mission schedules.
_SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS capability_installs (
  id TEXT PRIMARY KEY,
  job_id TEXT NOT NULL DEFAULT '',
  capability TEXT NOT NULL,
  scope TEXT NOT NULL DEFAULT 'workspace',
  status TEXT NOT NULL DEFAULT 'installed',
  version TEXT NOT NULL DEFAULT '',
  source_url TEXT NOT NULL DEFAULT '',
  sha256 TEXT NOT NULL DEFAULT '',
  path TEXT NOT NULL DEFAULT '',
  detail TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_cap_installs_job
  ON capability_installs(job_id, capability);
CREATE TABLE IF NOT EXISTS schedules (
  id TEXT PRIMARY KEY,
  goal TEXT NOT NULL,
  profile TEXT NOT NULL DEFAULT 'local',
  criteria_json TEXT NOT NULL DEFAULT '[]',
  interval_s INTEGER NOT NULL DEFAULT 3600,
  enabled INTEGER NOT NULL DEFAULT 1,
  next_run_at REAL NOT NULL,
  last_run_at REAL,
  last_job_id TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_schedules_due
  ON schedules(enabled, next_run_at);
"""

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  goal TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'queued',
  workspace TEXT NOT NULL DEFAULT '',
  project_path TEXT NOT NULL DEFAULT '',
  parent_job_id TEXT NOT NULL DEFAULT '',
  depth INTEGER NOT NULL DEFAULT 0,
  config_json TEXT NOT NULL DEFAULT '{}',
  messages_json TEXT NOT NULL DEFAULT '[]',
  pending_json TEXT NOT NULL DEFAULT '[]',
  calls INTEGER NOT NULL DEFAULT 0,
  usage_json TEXT NOT NULL DEFAULT '{}',
  report TEXT NOT NULL DEFAULT '',
  error TEXT NOT NULL DEFAULT '',
  criteria_json TEXT NOT NULL DEFAULT '[]',
  extra_json TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  started_at REAL,
  finished_at REAL);
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY,
  job_id TEXT NOT NULL REFERENCES jobs(id),
  title TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending',
  depends_on_json TEXT NOT NULL DEFAULT '[]',
  criteria_json TEXT NOT NULL DEFAULT '[]',
  complexity TEXT NOT NULL DEFAULT 'normal',
  attempts INTEGER NOT NULL DEFAULT 0,
  result TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_tasks_job ON tasks(job_id);
CREATE TABLE IF NOT EXISTS events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT NOT NULL DEFAULT '',
  task_id TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '',
  data_json TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_events_job ON events(job_id, seq);
CREATE TABLE IF NOT EXISTS tool_journal (
  id TEXT PRIMARY KEY,
  job_id TEXT NOT NULL,
  task_id TEXT NOT NULL DEFAULT '',
  tool TEXT NOT NULL,
  args_json TEXT NOT NULL DEFAULT '{}',
  args_hash TEXT NOT NULL DEFAULT '',
  idempotency_key TEXT NOT NULL UNIQUE,
  idempotent INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'started',
  result_json TEXT NOT NULL DEFAULT '',
  result_hash TEXT NOT NULL DEFAULT '',
  exit_status TEXT NOT NULL DEFAULT '',
  started_at REAL NOT NULL,
  finished_at REAL);
CREATE INDEX IF NOT EXISTS idx_journal_job ON tool_journal(job_id);
CREATE TABLE IF NOT EXISTS approvals (
  id TEXT PRIMARY KEY,
  job_id TEXT NOT NULL,
  task_id TEXT NOT NULL DEFAULT '',
  tool TEXT NOT NULL DEFAULT '',
  category TEXT NOT NULL DEFAULT '',
  target TEXT NOT NULL DEFAULT '',
  action_digest TEXT NOT NULL,
  nonce TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL DEFAULT 'pending',
  created_at REAL NOT NULL,
  expires_at REAL NOT NULL,
  decided_at REAL,
  used_at REAL);
CREATE INDEX IF NOT EXISTS idx_approvals_job ON approvals(job_id);
CREATE TABLE IF NOT EXISTS artifacts (
  id TEXT PRIMARY KEY,
  job_id TEXT NOT NULL,
  task_id TEXT NOT NULL DEFAULT '',
  path TEXT NOT NULL,
  sha256 TEXT NOT NULL DEFAULT '',
  size INTEGER NOT NULL DEFAULT 0,
  kind TEXT NOT NULL DEFAULT 'file',
  created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_artifacts_job ON artifacts(job_id);
CREATE TABLE IF NOT EXISTS receipts (
  id TEXT PRIMARY KEY,
  job_id TEXT NOT NULL,
  task_id TEXT NOT NULL DEFAULT '',
  idempotency_key TEXT NOT NULL UNIQUE,
  payload_json TEXT NOT NULL,
  payload_sha256 TEXT NOT NULL,
  ledger_event_hash TEXT NOT NULL DEFAULT '',
  ledger_prev_hash TEXT NOT NULL DEFAULT '',
  ledger_signature TEXT NOT NULL DEFAULT '',
  ledger_index INTEGER,
  node_id TEXT NOT NULL DEFAULT '',
  verified INTEGER,
  created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_receipts_job ON receipts(job_id);
CREATE TABLE IF NOT EXISTS usage (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT NOT NULL,
  task_id TEXT NOT NULL DEFAULT '',
  provider TEXT NOT NULL DEFAULT '',
  model TEXT NOT NULL DEFAULT '',
  prompt_tokens INTEGER,
  completion_tokens INTEGER,
  total_tokens INTEGER,
  latency_s REAL,
  tokens_per_sec REAL,
  context_tokens_est INTEGER,
  context_utilization REAL,
  retrieved_bytes INTEGER NOT NULL DEFAULT 0,
  retrieved_files INTEGER NOT NULL DEFAULT 0,
  compaction_count INTEGER NOT NULL DEFAULT 0,
  cost REAL,
  routing_reason TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_usage_job ON usage(job_id);
CREATE TABLE IF NOT EXISTS leases (
  job_id TEXT PRIMARY KEY,
  owner TEXT NOT NULL,
  heartbeat_at REAL NOT NULL,
  expires_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS steering (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT NOT NULL,
  message TEXT NOT NULL,
  applied INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS checkpoints (
  id TEXT PRIMARY KEY,
  job_id TEXT NOT NULL,
  task_id TEXT NOT NULL DEFAULT '',
  step INTEGER NOT NULL DEFAULT 0,
  state_json TEXT NOT NULL DEFAULT '{}',
  snapshot_json TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_checkpoints_job ON checkpoints(job_id);
CREATE TABLE IF NOT EXISTS task_memory (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT NOT NULL DEFAULT '',
  task_id TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL DEFAULT 'note',
  text TEXT NOT NULL,
  data_json TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_taskmem_job ON task_memory(job_id);
CREATE TABLE IF NOT EXISTS procedures (
  id TEXT PRIMARY KEY,
  job_id TEXT NOT NULL DEFAULT '',
  task_id TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL,
  steps_json TEXT NOT NULL DEFAULT '[]',
  evidence_json TEXT NOT NULL DEFAULT '[]',
  created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS claims (
  id TEXT PRIMARY KEY,
  job_id TEXT NOT NULL,
  task_id TEXT NOT NULL DEFAULT '',
  text TEXT NOT NULL,
  created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS evidence (
  id TEXT PRIMARY KEY,
  job_id TEXT NOT NULL,
  task_id TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '',
  path TEXT NOT NULL DEFAULT '',
  sha256 TEXT NOT NULL DEFAULT '',
  data_json TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_evidence_job ON evidence(job_id);
CREATE TABLE IF NOT EXISTS verifications (
  id TEXT PRIMARY KEY,
  job_id TEXT NOT NULL,
  task_id TEXT NOT NULL DEFAULT '',
  criterion_json TEXT NOT NULL DEFAULT '{}',
  passed INTEGER NOT NULL DEFAULT 0,
  detail TEXT NOT NULL DEFAULT '',
  evidence_id TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS code_index (
  job_id TEXT NOT NULL,
  path TEXT NOT NULL,
  sha256 TEXT NOT NULL DEFAULT '',
  size INTEGER NOT NULL DEFAULT 0,
  symbols_json TEXT NOT NULL DEFAULT '[]',
  updated_at REAL NOT NULL,
  PRIMARY KEY (job_id, path));
CREATE TABLE IF NOT EXISTS embeddings (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  ref_key TEXT NOT NULL,
  job_id TEXT NOT NULL DEFAULT '',
  text_hash TEXT NOT NULL DEFAULT '',
  dims INTEGER NOT NULL DEFAULT 0,
  vector BLOB NOT NULL,
  norm REAL NOT NULL DEFAULT 0,
  meta_json TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL,
  UNIQUE(kind, ref_key, job_id));
CREATE INDEX IF NOT EXISTS idx_embeddings_kind ON embeddings(kind, job_id);
CREATE TABLE IF NOT EXISTS predictions (
  id TEXT PRIMARY KEY,
  job_id TEXT NOT NULL,
  task_id TEXT NOT NULL DEFAULT '',
  model TEXT NOT NULL DEFAULT '',
  provider TEXT NOT NULL DEFAULT '',
  p_success REAL,
  confidence TEXT NOT NULL DEFAULT '',
  neighbors_json TEXT NOT NULL DEFAULT '[]',
  per_model_json TEXT NOT NULL DEFAULT '{}',
  routed_role TEXT NOT NULL DEFAULT '',
  routed_provider TEXT NOT NULL DEFAULT '',
  decision TEXT NOT NULL DEFAULT '',
  threshold REAL NOT NULL DEFAULT 0.4,
  outcome INTEGER,
  outcome_status TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  resolved_at REAL);
CREATE INDEX IF NOT EXISTS idx_predictions_job ON predictions(job_id, task_id);
"""


def _now():
    return time.time()


def _dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      default=str)


def _loads(text, default):
    try:
        value = json.loads(text)
    except Exception:
        return default
    return value if value is not None else default


def canonical_hash(value) -> str:
    return hashlib.sha256(_dumps(value).encode("utf-8")).hexdigest()


class Store:
    """Thread-safe SQLite store rooted at the autonomy directory."""

    def __init__(self, root):
        self.root = os.path.abspath(str(root))
        os.makedirs(self.root, exist_ok=True)
        self.workspaces_dir = os.path.join(self.root, "workspaces")
        self.checkpoints_dir = os.path.join(self.root, "checkpoints")
        self.receipts_dir = os.path.join(self.root, "receipts")
        for d in (self.workspaces_dir, self.checkpoints_dir,
                  self.receipts_dir):
            os.makedirs(d, exist_ok=True)
        self.db_path = os.path.join(self.root, "jobs.db")
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False,
                                     isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=10000")
            self._conn.executescript(_SCHEMA)
            self._conn.execute(
                "INSERT OR IGNORE INTO meta(key,value) VALUES('schema_version',?)",
                (str(SCHEMA_VERSION),))
            self._migrate_v2()
            self._migrate_v3()

    def _migrate_v3(self):
        """Phase A.1: persisted budget counters + routing telemetry.

        Budget counters (elapsed runtime, tool executions,
        retries) live on the jobs row so they survive restarts
        and are never reset by resume. Usage rows gain streaming
        metrics and routing fields (role, switch origin).
        """
        job_cols = {row[1] for row in self._conn.execute(
            "PRAGMA table_info(jobs)").fetchall()}
        for col, ddl in (
                ("elapsed_seconds", "REAL NOT NULL DEFAULT 0"),
                ("tool_executions", "INTEGER NOT NULL DEFAULT 0"),
                ("retries", "INTEGER NOT NULL DEFAULT 0"),
                ("segment_started_at", "REAL"),
                ("exhausted_dimension", "TEXT NOT NULL DEFAULT ''")):
            if col not in job_cols:
                self._conn.execute(
                    "ALTER TABLE jobs ADD COLUMN %s %s" % (col, ddl))
        usage_cols = {row[1] for row in self._conn.execute(
            "PRAGMA table_info(usage)").fetchall()}
        for col, ddl in (
                ("ttft_s", "REAL"),
                ("prompt_ms", "REAL"),
                ("prompt_per_second", "REAL"),
                ("role", "TEXT NOT NULL DEFAULT ''"),
                ("tool_call_source", "TEXT NOT NULL DEFAULT ''"),
                ("switched_from", "TEXT NOT NULL DEFAULT ''")):
            if col not in usage_cols:
                self._conn.execute(
                    "ALTER TABLE usage ADD COLUMN %s %s" % (col, ddl))
        self._conn.execute(
            "UPDATE meta SET value=? WHERE key='schema_version'",
            (str(SCHEMA_VERSION),))

    def _migrate_v2(self):
        """Add v2 columns/tables to a v1 database in place."""
        cols = {row[1] for row in self._conn.execute(
            "PRAGMA table_info(tasks)").fetchall()}
        if "kind" not in cols:
            self._conn.execute(
                "ALTER TABLE tasks ADD COLUMN kind TEXT NOT NULL DEFAULT ''")
        if "capability" not in cols:
            self._conn.execute(
                "ALTER TABLE tasks ADD COLUMN capability TEXT NOT NULL DEFAULT ''")
        self._conn.executescript(_SCHEMA_V2)
        self._conn.execute(
            "UPDATE meta SET value=? WHERE key='schema_version'",
            (str(SCHEMA_VERSION),))

    # ---- plumbing ----------------------------------------------------
    def _tx(self, fn):
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                result = fn(self._conn)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")
            return result

    def close(self):
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    # ---- jobs --------------------------------------------------------
    def create_job(self, goal, job_id=None, workspace="", project_path="",
                   parent_job_id="", depth=0, config=None, messages=None,
                   criteria=None, extra=None):
        job_id = job_id or uuid.uuid4().hex
        now = _now()

        def _do(c):
            c.execute(
                "INSERT INTO jobs(id,goal,status,workspace,project_path,"
                "parent_job_id,depth,config_json,messages_json,criteria_json,"
                "extra_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (job_id, goal, "queued", workspace, project_path,
                 parent_job_id, int(depth), _dumps(config or {}),
                 _dumps(messages or []), _dumps(criteria or []),
                 _dumps(extra or {}), now, now))
        self._tx(_do)
        self.add_event(job_id, "job_created", goal[:500])
        return job_id

    def _job_row(self, row):
        if row is None:
            return None
        job = dict(row)
        job["config"] = _loads(job.pop("config_json"), {})
        job["messages"] = _loads(job.pop("messages_json"), [])
        job["pending"] = _loads(job.pop("pending_json"), [])
        job["usage"] = _loads(job.pop("usage_json"), {})
        job["criteria"] = _loads(job.pop("criteria_json"), [])
        job["extra"] = _loads(job.pop("extra_json"), {})
        return job

    def get_job(self, job_id):
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return self._job_row(row)

    def list_jobs(self, limit=100):
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?",
                (max(1, min(1000, int(limit))),)).fetchall()
        return [self._job_row(r) for r in rows]

    def update_job(self, job_id, **fields):
        mapping = {
            "status": "status", "workspace": "workspace",
            "project_path": "project_path", "calls": "calls",
            "report": "report", "error": "error",
            "started_at": "started_at", "finished_at": "finished_at",
            "elapsed_seconds": "elapsed_seconds",
            "tool_executions": "tool_executions",
            "retries": "retries",
            "segment_started_at": "segment_started_at",
            "exhausted_dimension": "exhausted_dimension",
        }
        json_mapping = {
            "config": "config_json", "messages": "messages_json",
            "pending": "pending_json", "usage": "usage_json",
            "criteria": "criteria_json", "extra": "extra_json",
        }
        sets, params = [], []
        for key, value in fields.items():
            if key in mapping:
                sets.append(mapping[key] + "=?")
                params.append(value)
            elif key in json_mapping:
                sets.append(json_mapping[key] + "=?")
                params.append(_dumps(value))
            else:
                raise ValueError("unknown job field: %s" % key)
        if not sets:
            return self.get_job(job_id)
        sets.append("updated_at=?")
        params.append(_now())
        params.append(job_id)

        def _do(c):
            c.execute("UPDATE jobs SET %s WHERE id=?" % ",".join(sets), params)
        self._tx(_do)
        return self.get_job(job_id)

    def set_status(self, job_id, status, error=None, report=None):
        if status not in JOB_STATUSES:
            raise ValueError("unknown job status: %r" % status)
        fields = {"status": status}
        if status == "running":
            fields["started_at"] = _now()
        if status in TERMINAL_STATUSES:
            fields["finished_at"] = _now()
        if error is not None:
            fields["error"] = str(error)[:2000]
        if report is not None:
            fields["report"] = str(report)
        job = self.update_job(job_id, **fields)
        self.add_event(job_id, "status", status)
        return job

    # ---- tasks -------------------------------------------------------
    def create_task(self, job_id, title, description="", depends_on=None,
                    criteria=None, complexity="normal", task_id=None,
                    kind="", capability=""):
        task_id = task_id or uuid.uuid4().hex
        now = _now()

        def _do(c):
            c.execute(
                "INSERT INTO tasks(id,job_id,title,description,depends_on_json,"
                "criteria_json,complexity,kind,capability,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (task_id, job_id, title, description,
                 _dumps(depends_on or []), _dumps(criteria or []),
                 complexity, kind or "", capability or "", now, now))
        self._tx(_do)
        return task_id

    def _task_row(self, row):
        task = dict(row)
        task["depends_on"] = _loads(task.pop("depends_on_json"), [])
        task["criteria"] = _loads(task.pop("criteria_json"), [])
        return task

    def get_task(self, task_id):
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return self._task_row(row) if row else None

    def list_tasks(self, job_id):
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tasks WHERE job_id=? ORDER BY created_at, id",
                (job_id,)).fetchall()
        return [self._task_row(r) for r in rows]

    def update_task(self, task_id, status=None, result=None, attempts=None):
        sets, params = [], []
        if status is not None:
            sets.append("status=?"); params.append(status)
        if result is not None:
            sets.append("result=?"); params.append(str(result)[:8000])
        if attempts is not None:
            sets.append("attempts=?"); params.append(int(attempts))
        if not sets:
            return self.get_task(task_id)
        sets.append("updated_at=?"); params.append(_now()); params.append(task_id)

        def _do(c):
            c.execute("UPDATE tasks SET %s WHERE id=?" % ",".join(sets), params)
        self._tx(_do)
        return self.get_task(task_id)

    # ---- events ------------------------------------------------------
    def add_event(self, job_id, kind, detail="", task_id="", data=None):
        now = _now()

        def _do(c):
            cur = c.execute(
                "INSERT INTO events(job_id,task_id,kind,detail,data_json,created_at)"
                " VALUES(?,?,?,?,?,?)",
                (job_id or "", task_id or "", kind, str(detail)[:4000],
                 _dumps(data or {}), now))
            return cur.lastrowid
        return self._tx(_do)

    def list_events(self, job_id, limit=500):
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE job_id=? ORDER BY seq LIMIT ?",
                (job_id, max(1, min(5000, int(limit))))).fetchall()
        out = []
        for r in rows:
            ev = dict(r)
            ev["data"] = _loads(ev.pop("data_json"), {})
            out.append(ev)
        return out

    # ---- tool journal -------------------------------------------------
    def journal_start(self, job_id, tool, args, idempotency_key,
                      idempotent=False, task_id=""):
        """Record a tool execution as started. Returns (row, created).

        If the idempotency key already exists the existing row is
        returned with created=False — the caller must not re-execute
        a finished or unknown non-idempotent call.
        """
        now = _now()
        row_id = uuid.uuid4().hex

        def _do(c):
            cur = c.execute(
                "INSERT OR IGNORE INTO tool_journal(id,job_id,task_id,tool,"
                "args_json,args_hash,idempotency_key,idempotent,status,started_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (row_id, job_id, task_id, tool, _dumps(args or {}),
                 canonical_hash(args or {}), idempotency_key,
                 1 if idempotent else 0, "started", now))
            created = cur.rowcount > 0
            row = c.execute(
                "SELECT * FROM tool_journal WHERE idempotency_key=?",
                (idempotency_key,)).fetchone()
            return dict(row), created
        return self._tx(_do)

    def journal_finish(self, idempotency_key, result, exit_status="ok"):
        result_json = _dumps(result)
        result_hash = hashlib.sha256(result_json.encode("utf-8")).hexdigest()

        def _do(c):
            c.execute(
                "UPDATE tool_journal SET status='finished',result_json=?,"
                "result_hash=?,exit_status=?,finished_at=? WHERE idempotency_key=?",
                (result_json[:200000], result_hash, str(exit_status),
                 _now(), idempotency_key))
            row = c.execute(
                "SELECT * FROM tool_journal WHERE idempotency_key=?",
                (idempotency_key,)).fetchone()
            return dict(row) if row else None
        return self._tx(_do)

    def journal_interrupt(self, job_id, result=None):
        """Mark every started journal row for a job interrupted.

        An operator interrupt (or a worker kill) leaves in-flight
        tool executions with unknown side effects. Marking them
        'interrupted' — not 'finished' — keeps resume honest:
        non-idempotent calls are never blindly replayed (the model
        is told the outcome is unknown), idempotent calls may run
        again under the same key. Returns the interrupted rows.
        """
        payload = result or {"ok": False, "interrupted": True,
                             "unknown": True,
                             "error": "interrupted by operator; "
                                      "execution outcome unknown"}
        result_json = _dumps(payload)
        result_hash = hashlib.sha256(
            result_json.encode("utf-8")).hexdigest()

        def _do(c):
            rows = c.execute(
                "SELECT * FROM tool_journal WHERE job_id=?"
                " AND status='started' ORDER BY started_at",
                (job_id,)).fetchall()
            out = []
            for row in rows:
                row = dict(row)
                c.execute(
                    "UPDATE tool_journal SET status='interrupted',"
                    "result_json=?,result_hash=?,exit_status=?,"
                    "finished_at=? WHERE idempotency_key=?",
                    (result_json[:200000], result_hash, "interrupted",
                     _now(), row["idempotency_key"]))
                row["status"] = "interrupted"
                row["result_json"] = result_json
                row["result_hash"] = result_hash
                row["exit_status"] = "interrupted"
                out.append(row)
            return out
        return self._tx(_do)

    def journal_mark_interrupted(self, idempotency_key, result):
        """Mark one journal row interrupted (operator interrupt).

        The row keeps its result payload (partial output is
        evidence) but its status is 'interrupted', so resume
        treats it like a crash-unknown row: non-idempotent calls
        are not replayed, idempotent calls may re-run.
        """
        result_json = _dumps(result)
        result_hash = hashlib.sha256(
            result_json.encode("utf-8")).hexdigest()

        def _do(c):
            c.execute(
                "UPDATE tool_journal SET status='interrupted',"
                "result_json=?,result_hash=?,exit_status=?,"
                "finished_at=? WHERE idempotency_key=?",
                (result_json[:200000], result_hash, "interrupted",
                 _now(), idempotency_key))
            row = c.execute(
                "SELECT * FROM tool_journal WHERE idempotency_key=?",
                (idempotency_key,)).fetchone()
            return dict(row) if row else None
        return self._tx(_do)

    def journal_get(self, idempotency_key):
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tool_journal WHERE idempotency_key=?",
                (idempotency_key,)).fetchone()
        return dict(row) if row else None

    def journal_list(self, job_id):
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tool_journal WHERE job_id=? ORDER BY started_at",
                (job_id,)).fetchall()
        return [dict(r) for r in rows]

    # ---- approvals -----------------------------------------------------
    def create_approval(self, job_id, action_digest, tool="", category="",
                        target="", task_id="", ttl_s=3600):
        approval_id = uuid.uuid4().hex
        nonce = uuid.uuid4().hex
        now = _now()

        def _do(c):
            c.execute(
                "INSERT INTO approvals(id,job_id,task_id,tool,category,target,"
                "action_digest,nonce,status,created_at,expires_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (approval_id, job_id, task_id, tool, category, target,
                 action_digest, nonce, "pending", now, now + float(ttl_s)))
        self._tx(_do)
        self.add_event(job_id, "approval_requested",
                       "%s %s" % (tool, target), task_id=task_id,
                       data={"approval_id": approval_id, "category": category})
        return self.get_approval(approval_id)

    def get_approval(self, approval_id):
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
        return dict(row) if row else None

    def find_approval(self, job_id, action_digest):
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM approvals WHERE job_id=? AND action_digest=?"
                " ORDER BY created_at DESC LIMIT 1",
                (job_id, action_digest)).fetchone()
        return dict(row) if row else None

    def decide_approval(self, approval_id, approved=True):
        status = "approved" if approved else "denied"

        def _do(c):
            c.execute(
                "UPDATE approvals SET status=?,decided_at=? WHERE id=? AND status='pending'",
                (status, _now(), approval_id))
            return c.execute("SELECT * FROM approvals WHERE id=?",
                             (approval_id,)).fetchone()
        row = self._tx(_do)
        approval = dict(row) if row else None
        if approval:
            self.add_event(approval["job_id"], "approval_" + status,
                           approval["tool"], data={"approval_id": approval_id})
        return approval

    def consume_approval(self, approval_id, action_digest, job_id=None,
                         target=None, now=None):
        """One-use consumption. Returns (ok, reason)."""
        now = _now() if now is None else now

        def _do(c):
            row = c.execute("SELECT * FROM approvals WHERE id=?",
                            (approval_id,)).fetchone()
            if row is None:
                return False, "approval not found"
            a = dict(row)
            if a["used_at"] or a["status"] == "used":
                return False, "approval already used"
            if a["status"] != "approved":
                return False, "approval not approved (status=%s)" % a["status"]
            if now > a["expires_at"]:
                c.execute("UPDATE approvals SET status='expired' WHERE id=?",
                          (approval_id,))
                return False, "approval expired"
            if a["action_digest"] != action_digest:
                return False, "approval digest mismatch"
            if job_id is not None and a["job_id"] != job_id:
                return False, "approval job mismatch"
            if target is not None and a["target"] != target:
                return False, "approval target mismatch"
            c.execute("UPDATE approvals SET status='used',used_at=? WHERE id=?",
                      (now, approval_id))
            return True, "ok"
        return self._tx(_do)

    # ---- artifacts / receipts / usage ---------------------------------
    def add_artifact(self, job_id, path, sha256="", size=0, kind="file",
                     task_id=""):
        artifact_id = uuid.uuid4().hex

        def _do(c):
            c.execute(
                "INSERT INTO artifacts(id,job_id,task_id,path,sha256,size,kind,created_at)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (artifact_id, job_id, task_id, path, sha256, int(size),
                 kind, _now()))
        self._tx(_do)
        return artifact_id

    def list_artifacts(self, job_id):
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM artifacts WHERE job_id=? ORDER BY created_at",
                (job_id,)).fetchall()
        return [dict(r) for r in rows]

    def add_receipt(self, job_id, idempotency_key, payload, payload_sha256,
                    ledger_event_hash="", ledger_prev_hash="",
                    ledger_signature="", ledger_index=None, node_id="",
                    task_id=""):
        receipt_id = uuid.uuid4().hex

        def _do(c):
            cur = c.execute(
                "INSERT OR IGNORE INTO receipts(id,job_id,task_id,idempotency_key,"
                "payload_json,payload_sha256,ledger_event_hash,ledger_prev_hash,"
                "ledger_signature,ledger_index,node_id,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (receipt_id, job_id, task_id, idempotency_key,
                 _dumps(payload), payload_sha256, ledger_event_hash,
                 ledger_prev_hash, ledger_signature, ledger_index,
                 node_id, _now()))
            row = c.execute(
                "SELECT * FROM receipts WHERE idempotency_key=?",
                (idempotency_key,)).fetchone()
            return dict(row), cur.rowcount > 0
        return self._tx(_do)

    def get_receipt(self, receipt_id=None, idempotency_key=None):
        with self._lock:
            if receipt_id:
                row = self._conn.execute(
                    "SELECT * FROM receipts WHERE id=?", (receipt_id,)).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM receipts WHERE idempotency_key=?",
                    (idempotency_key,)).fetchone()
        return dict(row) if row else None

    def list_receipts(self, job_id=None):
        with self._lock:
            if job_id:
                rows = self._conn.execute(
                    "SELECT * FROM receipts WHERE job_id=? ORDER BY created_at",
                    (job_id,)).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM receipts ORDER BY created_at").fetchall()
        return [dict(r) for r in rows]

    def set_receipt_verified(self, receipt_id, verified):
        def _do(c):
            c.execute("UPDATE receipts SET verified=? WHERE id=?",
                      (1 if verified else 0, receipt_id))
        self._tx(_do)

    # ---- capability installs -------------------------------------------
    def add_capability_install(self, job_id, capability, scope="workspace",
                               status="installed", version="",
                               source_url="", sha256="", path="",
                               detail=""):
        install_id = uuid.uuid4().hex

        def _do(c):
            c.execute(
                "INSERT INTO capability_installs(id,job_id,capability,scope,"
                "status,version,source_url,sha256,path,detail,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (install_id, job_id or "", capability, scope, status,
                 str(version)[:200], str(source_url)[:1000], sha256,
                 str(path)[:1000], str(detail)[:2000], _now()))
        self._tx(_do)
        return install_id

    def list_capability_installs(self, job_id=None):
        with self._lock:
            if job_id:
                rows = self._conn.execute(
                    "SELECT * FROM capability_installs WHERE job_id=? "
                    "ORDER BY created_at", (job_id,)).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM capability_installs ORDER BY created_at"
                ).fetchall()
        return [dict(r) for r in rows]

    # ---- schedules -------------------------------------------------------
    def create_schedule(self, goal, profile="local", criteria=None,
                        interval_s=3600, next_run_at=None):
        schedule_id = uuid.uuid4().hex
        now = _now()
        interval_s = max(60, int(interval_s))

        def _do(c):
            c.execute(
                "INSERT INTO schedules(id,goal,profile,criteria_json,"
                "interval_s,enabled,next_run_at,created_at,updated_at) "
                "VALUES(?,?,?,?,?,1,?,?,?)",
                (schedule_id, str(goal)[:4000], str(profile)[:100],
                 _dumps(criteria or []), interval_s,
                 float(next_run_at) if next_run_at else now + interval_s,
                 now, now))
        self._tx(_do)
        return schedule_id

    def _schedule_row(self, row):
        schedule = dict(row)
        schedule["criteria"] = _loads(schedule.pop("criteria_json"), [])
        schedule["enabled"] = bool(schedule.get("enabled"))
        return schedule

    def get_schedule(self, schedule_id):
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM schedules WHERE id=?",
                (schedule_id,)).fetchone()
        return self._schedule_row(row) if row else None

    def list_schedules(self):
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM schedules ORDER BY created_at").fetchall()
        return [self._schedule_row(r) for r in rows]

    def due_schedules(self, now=None):
        now = _now() if now is None else float(now)
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM schedules WHERE enabled=1 AND next_run_at<=? "
                "ORDER BY next_run_at", (now,)).fetchall()
        return [self._schedule_row(r) for r in rows]

    def mark_schedule_run(self, schedule_id, job_id, now=None):
        now = _now() if now is None else float(now)
        schedule = self.get_schedule(schedule_id)
        if schedule is None:
            return None
        next_run = now + int(schedule["interval_s"])

        def _do(c):
            c.execute(
                "UPDATE schedules SET last_run_at=?, last_job_id=?, "
                "next_run_at=?, updated_at=? WHERE id=?",
                (now, job_id or "", next_run, now, schedule_id))
        self._tx(_do)
        return self.get_schedule(schedule_id)

    def set_schedule_enabled(self, schedule_id, enabled):
        def _do(c):
            c.execute(
                "UPDATE schedules SET enabled=?, updated_at=? WHERE id=?",
                (1 if enabled else 0, _now(), schedule_id))
        self._tx(_do)
        return self.get_schedule(schedule_id)

    def delete_schedule(self, schedule_id):
        def _do(c):
            cur = c.execute("DELETE FROM schedules WHERE id=?",
                            (schedule_id,))
            return cur.rowcount
        return self._tx(_do) > 0

    def record_usage(self, job_id, provider="", model="", prompt_tokens=None,
                     completion_tokens=None, total_tokens=None, latency_s=None,
                     tokens_per_sec=None, context_tokens_est=None,
                     context_utilization=None, retrieved_bytes=0,
                     retrieved_files=0, compaction_count=0, cost=None,
                     routing_reason="", task_id="", ttft_s=None,
                     prompt_ms=None, prompt_per_second=None, role="",
                     tool_call_source="", switched_from=""):
        def _int_or_none(v):
            return int(v) if isinstance(v, int) and not isinstance(v, bool) else None

        def _do(c):
            cur = c.execute(
                "INSERT INTO usage(job_id,task_id,provider,model,prompt_tokens,"
                "completion_tokens,total_tokens,latency_s,tokens_per_sec,"
                "context_tokens_est,context_utilization,retrieved_bytes,"
                "retrieved_files,compaction_count,cost,routing_reason,created_at,"
                "ttft_s,prompt_ms,prompt_per_second,role,tool_call_source,"
                "switched_from)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (job_id, task_id, provider, model,
                 _int_or_none(prompt_tokens), _int_or_none(completion_tokens),
                 _int_or_none(total_tokens), latency_s, tokens_per_sec,
                 _int_or_none(context_tokens_est), context_utilization,
                 int(retrieved_bytes or 0), int(retrieved_files or 0),
                 int(compaction_count or 0), cost, routing_reason, _now(),
                 ttft_s, prompt_ms, prompt_per_second, str(role or ""),
                 str(tool_call_source or ""), str(switched_from or "")))
            return cur.lastrowid
        return self._tx(_do)

    def usage_totals(self, job_id=None):
        with self._lock:
            if job_id:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS calls, SUM(prompt_tokens) AS prompt_tokens,"
                    " SUM(completion_tokens) AS completion_tokens,"
                    " SUM(total_tokens) AS total_tokens, SUM(cost) AS cost,"
                    " SUM(retrieved_bytes) AS retrieved_bytes,"
                    " SUM(retrieved_files) AS retrieved_files,"
                    " SUM(compaction_count) AS compaction_count"
                    " FROM usage WHERE job_id=?", (job_id,)).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS calls, SUM(prompt_tokens) AS prompt_tokens,"
                    " SUM(completion_tokens) AS completion_tokens,"
                    " SUM(total_tokens) AS total_tokens, SUM(cost) AS cost,"
                    " SUM(retrieved_bytes) AS retrieved_bytes,"
                    " SUM(retrieved_files) AS retrieved_files,"
                    " SUM(compaction_count) AS compaction_count FROM usage").fetchone()
        return dict(row) if row else {}

    def latest_usage(self, job_id):
        """Most recent usage row for a job (routed provider/model,
        context estimate, routing reason), or None."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM usage WHERE job_id=?"
                " ORDER BY created_at DESC, id DESC LIMIT 1",
                (job_id,)).fetchone()
        return dict(row) if row else None

    def usage_for_task(self, job_id, task_id):
        """Usage rows for one task (model/provider per call)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM usage WHERE job_id=? AND task_id=?"
                " ORDER BY created_at, id",
                (job_id, task_id)).fetchall()
        return [dict(r) for r in rows]

    # ---- budgets (Phase A.1) ------------------------------------------
    def _update_config(self, job_id, updates):
        job = self.get_job(job_id)
        if job is None:
            return None
        config = dict(job["config"] or {})
        config.update(updates)
        return self.update_job(job_id, config=config)

    def set_preferred_provider(self, job_id, provider_name):
        """Persist the operator-forced provider ('' clears it)."""
        return self._update_config(
            job_id, {"preferred_provider": str(provider_name or "")})

    def set_current_provider(self, job_id, provider_name):
        """Persist the provider serving the job most recently, so
        a restart knows what a switch would switch *from*."""
        return self._update_config(
            job_id, {"current_provider": str(provider_name or "")})

    def begin_runtime_segment(self, job_id, now=None):
        """Open an active-runtime segment. Elapsed budget time
        accumulates across segments and is never reset."""
        now = _now() if now is None else float(now)
        job = self.get_job(job_id)
        if job is None or job.get("segment_started_at"):
            return job
        return self.update_job(job_id, segment_started_at=now)

    def end_runtime_segment(self, job_id, now=None):
        now = _now() if now is None else float(now)
        job = self.get_job(job_id)
        if job is None:
            return None
        started = job.get("segment_started_at")
        if not started:
            return job
        elapsed = float(job.get("elapsed_seconds") or 0) + \
            max(0.0, now - float(started))
        return self.update_job(job_id, elapsed_seconds=elapsed,
                               segment_started_at=None)

    def elapsed_seconds(self, job_id, now=None):
        """Accumulated active runtime, including an open segment."""
        now = _now() if now is None else float(now)
        job = self.get_job(job_id)
        if job is None:
            return 0.0
        elapsed = float(job.get("elapsed_seconds") or 0)
        started = job.get("segment_started_at")
        if started:
            elapsed += max(0.0, now - float(started))
        return elapsed

    def record_tool_execution(self, job_id, count=1):
        def _do(c):
            c.execute(
                "UPDATE jobs SET tool_executions=tool_executions+?,"
                "updated_at=? WHERE id=?",
                (int(count), _now(), job_id))
        self._tx(_do)
        job = self.get_job(job_id)
        return int(job.get("tool_executions") or 0) if job else 0

    def record_retry(self, job_id, count=1):
        def _do(c):
            c.execute(
                "UPDATE jobs SET retries=retries+?,updated_at=? WHERE id=?",
                (int(count), _now(), job_id))
        self._tx(_do)
        job = self.get_job(job_id)
        return int(job.get("retries") or 0) if job else 0

    def list_child_jobs(self, parent_job_id):
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs WHERE parent_job_id=?"
                " ORDER BY created_at", (parent_job_id,)).fetchall()
        return [self._job_row(r) for r in rows]

    def active_child_count(self, parent_job_id):
        """Delegated children still holding a worker slot."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE parent_job_id=? AND"
                " status IN ('queued','running','waiting_approval','paused')",
                (parent_job_id,)).fetchone()
        return int(row[0]) if row else 0

    def budget_status(self, job_id):
        """Secret-free budget snapshot for enforcement and the UI.

        ``used`` values are None when the provider never reported
        them (unknown usage never falsely exhausts a token/cost
        budget). ``exhausted_dimension`` names the first
        call-blocking dimension at its limit, or the dimension
        recorded when the job entered budget_exhausted.
        """
        job = self.get_job(job_id)
        if job is None:
            return None
        budgets = (job["config"] or {}).get("budgets") or {}
        limits = {dim: budgets.get(key)
                  for dim, key in BUDGET_DIMENSIONS.items()}
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n, SUM(prompt_tokens) AS pin,"
                " COUNT(prompt_tokens) AS pin_known,"
                " SUM(completion_tokens) AS pout,"
                " COUNT(completion_tokens) AS pout_known,"
                " SUM(cost) AS cost, COUNT(cost) AS cost_known"
                " FROM usage WHERE job_id=?", (job_id,)).fetchone()
        agg = dict(row) if row else {}

        def _known_sum(total, known_count):
            if not agg.get("n"):
                return 0
            return total if known_count else None

        elapsed = self.elapsed_seconds(job_id)
        used = {
            "calls": int(job.get("calls") or 0),
            "input_tokens": _known_sum(agg.get("pin"),
                                       agg.get("pin_known")),
            "output_tokens": _known_sum(agg.get("pout"),
                                        agg.get("pout_known")),
            "cost": _known_sum(agg.get("cost"), agg.get("cost_known")),
            "seconds": round(elapsed, 3),
            "tool_executions": int(job.get("tool_executions") or 0),
            "retries": int(job.get("retries") or 0),
            "concurrent_workers": self.active_child_count(job_id),
        }
        remaining = {}
        for dim, limit in limits.items():
            if limit is None or used.get(dim) is None:
                remaining[dim] = None
            else:
                remaining[dim] = max(0, limit - used[dim])
        computed = ""
        for dim in BUDGET_CALL_DIMENSIONS:
            limit = limits.get(dim)
            value = used.get(dim)
            if limit is not None and value is not None \
                    and value >= limit:
                computed = dim
                break
        exhausted = computed
        stored = str(job.get("exhausted_dimension") or "")
        # The recorded dimension stays authoritative while the job
        # sits in budget_exhausted and is still at its limit —
        # including retries, which is enforced at retry points
        # rather than per call. An authorize_more that lifts the
        # limit clears it honestly.
        if job.get("status") == "budget_exhausted" and stored \
                in BUDGET_DIMENSIONS:
            s_limit = limits.get(stored)
            s_used = used.get(stored)
            if s_limit is not None and s_used is not None \
                    and s_used >= s_limit:
                exhausted = stored
        return {"job_id": job_id,
                "preset": (job["config"] or {}).get("budget_preset"),
                "limits": limits, "used": used, "remaining": remaining,
                "exhausted_dimension": exhausted or None,
                "usage_calls": int(agg.get("n") or 0),
                "elapsed_seconds": round(elapsed, 3)}

    def add_budget(self, job_id, extra):
        """Add operator-authorized amounts to persisted limits.

        ``extra`` keys may be dimension names (``calls``) or
        budget keys (``max_calls``). Budgets never auto-reset;
        this only ever raises limits, and records the action.
        A dimension whose limit was None (unpriced/unbounded)
        becomes current usage + the authorized extra.
        """
        job = self.get_job(job_id)
        if job is None:
            return None
        normalized = {}
        for key, value in (extra or {}).items():
            if key in BUDGET_DIMENSIONS:
                budget_key = BUDGET_DIMENSIONS[key]
            elif key in BUDGET_DIMENSIONS.values():
                budget_key = key
            else:
                raise ValueError("unknown budget dimension: %r" % (key,))
            if isinstance(value, bool) or \
                    not isinstance(value, (int, float)) or value < 0:
                raise ValueError(
                    "budget addition for %s must be a number >= 0" % key)
            normalized[budget_key] = value
        if not normalized:
            return self.budget_status(job_id)
        status_before = self.budget_status(job_id)
        config = dict(job["config"] or {})
        budgets = dict(config.get("budgets") or {})
        for budget_key, value in normalized.items():
            current = budgets.get(budget_key)
            if current is None:
                dim = next(d for d, k in BUDGET_DIMENSIONS.items()
                           if k == budget_key)
                used = status_before["used"].get(dim)
                budgets[budget_key] = (used or 0) + value
            else:
                budgets[budget_key] = current + value
        config["budgets"] = budgets
        self.update_job(job_id, config=config)
        self.add_event(job_id, "budget_authorized",
                       "operator authorized additional budget",
                       data={"extra": normalized,
                             "limits": {k: budgets.get(k)
                                        for k in normalized}})
        return self.budget_status(job_id)

    def mark_budget_exhausted(self, job_id, dimension, detail=""):
        """Record which dimension exhausted and pause the job."""
        self.update_job(job_id,
                        exhausted_dimension=str(dimension or ""))
        job = self.set_status(job_id, "budget_exhausted",
                              error=detail or
                              "%s budget exhausted" % dimension)
        self.add_event(job_id, "budget_exhausted", str(dimension or ""),
                       data={"dimension": str(dimension or ""),
                             "detail": str(detail or "")[:500]})
        return job

    # ---- leases / steering / checkpoints --------------------------------
    def acquire_lease(self, job_id, owner, ttl_s=120):
        now = _now()

        def _do(c):
            row = c.execute("SELECT * FROM leases WHERE job_id=?",
                            (job_id,)).fetchone()
            if row and dict(row)["owner"] != owner and dict(row)["expires_at"] > now:
                return False
            c.execute(
                "INSERT INTO leases(job_id,owner,heartbeat_at,expires_at) VALUES(?,?,?,?)"
                " ON CONFLICT(job_id) DO UPDATE SET owner=excluded.owner,"
                " heartbeat_at=excluded.heartbeat_at, expires_at=excluded.expires_at",
                (job_id, owner, now, now + float(ttl_s)))
            return True
        return self._tx(_do)

    def get_lease(self, job_id):
        """Current lease row for a job, or None."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM leases WHERE job_id=?", (job_id,)).fetchone()
        return dict(row) if row else None

    def heartbeat(self, job_id, owner, ttl_s=120):
        now = _now()

        def _do(c):
            cur = c.execute(
                "UPDATE leases SET heartbeat_at=?,expires_at=? WHERE job_id=? AND owner=?",
                (now, now + float(ttl_s), job_id, owner))
            return cur.rowcount > 0
        return self._tx(_do)

    def release_lease(self, job_id, owner=None):
        def _do(c):
            if owner:
                c.execute("DELETE FROM leases WHERE job_id=? AND owner=?",
                          (job_id, owner))
            else:
                c.execute("DELETE FROM leases WHERE job_id=?", (job_id,))
        self._tx(_do)

    def add_steering(self, job_id, message):
        def _do(c):
            cur = c.execute(
                "INSERT INTO steering(job_id,message,created_at) VALUES(?,?,?)",
                (job_id, str(message)[:4000], _now()))
            return cur.lastrowid
        sid = self._tx(_do)
        self.add_event(job_id, "steering_added", str(message)[:500])
        return sid

    def pop_steering(self, job_id):
        def _do(c):
            rows = c.execute(
                "SELECT * FROM steering WHERE job_id=? AND applied=0 ORDER BY id",
                (job_id,)).fetchall()
            ids = [dict(r)["id"] for r in rows]
            for sid in ids:
                c.execute("UPDATE steering SET applied=1 WHERE id=?", (sid,))
            return [dict(r)["message"] for r in rows]
        return self._tx(_do)

    # ---- conversational layer state (job extra) ----------------------
    # Interrupt requests and clarification state live in the job's
    # extra dict so the worker process, the bridge, and the runtime
    # all observe the same durable flags. Merges are atomic.

    def merge_job_extra(self, job_id, updates):
        """Atomically merge keys into the job's extra dict.

        A value of None deletes the key. Returns the merged extra.
        """
        def _do(c):
            row = c.execute(
                "SELECT extra_json FROM jobs WHERE id=?",
                (job_id,)).fetchone()
            if row is None:
                return None
            extra = _loads(dict(row)["extra_json"], {})
            if not isinstance(extra, dict):
                extra = {}
            for key, value in (updates or {}).items():
                if value is None:
                    extra.pop(key, None)
                else:
                    extra[key] = value
            c.execute(
                "UPDATE jobs SET extra_json=?,updated_at=? WHERE id=?",
                (_dumps(extra), _now(), job_id))
            return extra
        return self._tx(_do)

    def request_interrupt(self, job_id, redirect=""):
        """Record an operator interrupt request (durable flag).

        The running worker observes it at step boundaries, after
        provider calls, and through tool cancel checks; the bridge
        additionally terminates the worker process so an in-flight
        provider call is cancelled immediately. Returns the
        interrupt record.
        """
        record = {"requested_at": _now(),
                  "redirect": str(redirect or "")[:4000],
                  "settled_at": None, "phase": ""}
        self.merge_job_extra(job_id, {"interrupt": record})
        self.add_event(job_id, "interrupt_requested",
                       str(redirect or "")[:500])
        return record

    def interrupt_requested(self, job_id):
        job = self.get_job(job_id)
        if not job:
            return False
        record = (job.get("extra") or {}).get("interrupt") or {}
        return bool(record.get("requested_at")
                    and not record.get("settled_at"))

    def interrupt_record(self, job_id):
        job = self.get_job(job_id)
        if not job:
            return {}
        record = (job.get("extra") or {}).get("interrupt") or {}
        return dict(record) if isinstance(record, dict) else {}

    def settle_interrupt(self, job_id, phase=""):
        """Mark the pending interrupt settled; returns the record."""
        record = self.interrupt_record(job_id)
        record["settled_at"] = _now()
        record["phase"] = str(phase or record.get("phase") or "")
        self.merge_job_extra(job_id, {"interrupt": record})
        return record

    def set_clarification(self, job_id, clarification):
        self.merge_job_extra(job_id, {"clarification": clarification})
        return clarification

    def get_clarification(self, job_id):
        job = self.get_job(job_id)
        if not job:
            return {}
        record = (job.get("extra") or {}).get("clarification") or {}
        return dict(record) if isinstance(record, dict) else {}

    def add_checkpoint(self, job_id, step, state=None, snapshot=None,
                       task_id=""):
        checkpoint_id = uuid.uuid4().hex

        def _do(c):
            c.execute(
                "INSERT INTO checkpoints(id,job_id,task_id,step,state_json,snapshot_json,created_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (checkpoint_id, job_id, task_id, int(step),
                 _dumps(state or {}), _dumps(snapshot or {}), _now()))
        self._tx(_do)
        return checkpoint_id

    def latest_checkpoint(self, job_id):
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM checkpoints WHERE job_id=? ORDER BY created_at DESC, step DESC LIMIT 1",
                (job_id,)).fetchone()
        if not row:
            return None
        cp = dict(row)
        cp["state"] = _loads(cp.pop("state_json"), {})
        cp["snapshot"] = _loads(cp.pop("snapshot_json"), {})
        return cp

    def list_checkpoints(self, job_id, limit=50):
        with self._lock:
            rows = self._conn.execute(
                "SELECT id,job_id,task_id,step,created_at FROM checkpoints"
                " WHERE job_id=? ORDER BY created_at DESC, step DESC LIMIT ?",
                (job_id, max(1, min(200, int(limit))))).fetchall()
        return [dict(r) for r in rows]

    # ---- memory: task memory, procedures, claims/evidence ----------------
    def add_task_memory(self, job_id, text, kind="note", task_id="", data=None):
        def _do(c):
            cur = c.execute(
                "INSERT INTO task_memory(job_id,task_id,kind,text,data_json,created_at)"
                " VALUES(?,?,?,?,?,?)",
                (job_id, task_id, kind, str(text)[:8000], _dumps(data or {}), _now()))
            return cur.lastrowid
        return self._tx(_do)

    def search_task_memory(self, job_id, query="", limit=20):
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM task_memory WHERE job_id=? ORDER BY id DESC LIMIT 500",
                (job_id,)).fetchall()
        out = []
        terms = [t.lower() for t in str(query).split() if t]
        for r in rows:
            row = dict(r)
            row["data"] = _loads(row.pop("data_json"), {})
            if not terms or any(t in row["text"].lower() for t in terms):
                out.append(row)
            if len(out) >= limit:
                break
        return out

    def add_procedure(self, title, steps, job_id="", task_id="", evidence=None):
        procedure_id = uuid.uuid4().hex

        def _do(c):
            c.execute(
                "INSERT INTO procedures(id,job_id,task_id,title,steps_json,evidence_json,created_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (procedure_id, job_id, task_id, title, _dumps(steps or []),
                 _dumps(evidence or []), _now()))
        self._tx(_do)
        return procedure_id

    def list_procedures(self, job_id=None):
        with self._lock:
            if job_id:
                rows = self._conn.execute(
                    "SELECT * FROM procedures WHERE job_id=? ORDER BY created_at",
                    (job_id,)).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM procedures ORDER BY created_at").fetchall()
        out = []
        for r in rows:
            row = dict(r)
            row["steps"] = _loads(row.pop("steps_json"), [])
            row["evidence"] = _loads(row.pop("evidence_json"), [])
            out.append(row)
        return out

    def add_claim(self, job_id, text, task_id=""):
        claim_id = uuid.uuid4().hex

        def _do(c):
            c.execute(
                "INSERT INTO claims(id,job_id,task_id,text,created_at) VALUES(?,?,?,?,?)",
                (claim_id, job_id, task_id, str(text)[:8000], _now()))
        self._tx(_do)
        self.add_event(job_id, "claim", str(text)[:500], task_id=task_id)
        return claim_id

    def list_claims(self, job_id):
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM claims WHERE job_id=? ORDER BY created_at",
                (job_id,)).fetchall()
        return [dict(r) for r in rows]

    def add_evidence(self, job_id, kind, detail="", path="", sha256="",
                     task_id="", data=None):
        evidence_id = uuid.uuid4().hex

        def _do(c):
            c.execute(
                "INSERT INTO evidence(id,job_id,task_id,kind,detail,path,sha256,data_json,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (evidence_id, job_id, task_id, kind, str(detail)[:4000],
                 path, sha256, _dumps(data or {}), _now()))
        self._tx(_do)
        return evidence_id

    def list_evidence(self, job_id, task_id=None):
        with self._lock:
            if task_id:
                rows = self._conn.execute(
                    "SELECT * FROM evidence WHERE job_id=? AND task_id=? ORDER BY created_at",
                    (job_id, task_id)).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM evidence WHERE job_id=? ORDER BY created_at",
                    (job_id,)).fetchall()
        out = []
        for r in rows:
            row = dict(r)
            row["data"] = _loads(row.pop("data_json"), {})
            out.append(row)
        return out

    def add_verification(self, job_id, criterion, passed, detail="",
                         evidence_id="", task_id=""):
        verification_id = uuid.uuid4().hex

        def _do(c):
            c.execute(
                "INSERT INTO verifications(id,job_id,task_id,criterion_json,passed,detail,evidence_id,created_at)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (verification_id, job_id, task_id, _dumps(criterion or {}),
                 1 if passed else 0, str(detail)[:4000], evidence_id, _now()))
        self._tx(_do)
        return verification_id

    def list_verifications(self, job_id):
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM verifications WHERE job_id=? ORDER BY created_at",
                (job_id,)).fetchall()
        out = []
        for r in rows:
            row = dict(r)
            row["criterion"] = _loads(row.pop("criterion_json"), {})
            out.append(row)
        return out

    # ---- code index -------------------------------------------------------
    def upsert_code_index(self, job_id, path, sha256, size, symbols):
        def _do(c):
            c.execute(
                "INSERT INTO code_index(job_id,path,sha256,size,symbols_json,updated_at)"
                " VALUES(?,?,?,?,?,?) ON CONFLICT(job_id,path) DO UPDATE SET"
                " sha256=excluded.sha256,size=excluded.size,"
                " symbols_json=excluded.symbols_json,updated_at=excluded.updated_at",
                (job_id, path, sha256, int(size), _dumps(symbols or []), _now()))
        self._tx(_do)

    def list_code_index(self, job_id):
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM code_index WHERE job_id=? ORDER BY path",
                (job_id,)).fetchall()
        out = []
        for r in rows:
            row = dict(r)
            row["symbols"] = _loads(row.pop("symbols_json"), [])
            out.append(row)
        return out

    def clear_code_index(self, job_id):
        def _do(c):
            c.execute("DELETE FROM code_index WHERE job_id=?", (job_id,))
        self._tx(_do)

    # ---- embeddings (embedding-assist layer) ------------------------------
    def upsert_embedding(self, kind, ref_key, text_hash, vector, norm,
                         dims, job_id="", meta=None):
        def _do(c):
            c.execute(
                "INSERT INTO embeddings(kind,ref_key,job_id,text_hash,dims,"
                "vector,norm,meta_json,created_at) VALUES(?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(kind,ref_key,job_id) DO UPDATE SET"
                " text_hash=excluded.text_hash,dims=excluded.dims,"
                " vector=excluded.vector,norm=excluded.norm,"
                " meta_json=excluded.meta_json,created_at=excluded.created_at",
                (kind, str(ref_key), job_id or "", text_hash or "",
                 int(dims), vector, float(norm), _dumps(meta or {}),
                 _now()))
        self._tx(_do)

    def get_embedding(self, kind, ref_key, job_id=""):
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM embeddings WHERE kind=? AND ref_key=?"
                " AND job_id=?", (kind, str(ref_key), job_id or "")
            ).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["meta"] = _loads(out.pop("meta_json"), {})
        return out

    def list_embeddings(self, kind, job_id=None):
        with self._lock:
            if job_id is None:
                rows = self._conn.execute(
                    "SELECT * FROM embeddings WHERE kind=? ORDER BY id",
                    (kind,)).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM embeddings WHERE kind=? AND job_id=?"
                    " ORDER BY id", (kind, job_id)).fetchall()
        out = []
        for r in rows:
            row = dict(r)
            row["meta"] = _loads(row.pop("meta_json"), {})
            out.append(row)
        return out

    def delete_embeddings(self, kind, job_id=None):
        def _do(c):
            if job_id is None:
                c.execute("DELETE FROM embeddings WHERE kind=?", (kind,))
            else:
                c.execute("DELETE FROM embeddings WHERE kind=? AND job_id=?",
                          (kind, job_id))
        self._tx(_do)

    def count_embeddings(self, kind, job_id=None):
        with self._lock:
            if job_id is None:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS n FROM embeddings WHERE kind=?",
                    (kind,)).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS n FROM embeddings WHERE kind=?"
                    " AND job_id=?", (kind, job_id)).fetchone()
        return int(row["n"]) if row else 0

    # ---- predictive-routing predictions --------------------------------
    def _prediction_row(self, row):
        if row is None:
            return None
        out = dict(row)
        out["neighbors"] = _loads(out.pop("neighbors_json"), [])
        out["per_model"] = _loads(out.pop("per_model_json"), {})
        return out

    def add_prediction(self, job_id, task_id, model="", provider="",
                       p_success=None, confidence="", neighbors=None,
                       per_model=None, routed_role="",
                       routed_provider="", decision="",
                       threshold=0.4):
        prediction_id = uuid.uuid4().hex

        def _do(c):
            c.execute(
                "INSERT INTO predictions(id,job_id,task_id,model,"
                "provider,p_success,confidence,neighbors_json,"
                "per_model_json,routed_role,routed_provider,decision,"
                "threshold,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (prediction_id, job_id, task_id or "", model or "",
                 provider or "",
                 float(p_success) if p_success is not None else None,
                 confidence or "", _dumps(neighbors or []),
                 _dumps(per_model or {}), routed_role or "",
                 routed_provider or "", decision or "",
                 float(threshold), _now()))
        self._tx(_do)
        return prediction_id

    def get_open_prediction(self, task_id):
        """Latest unresolved prediction for a task, or None."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM predictions WHERE task_id=?"
                " AND outcome IS NULL ORDER BY created_at DESC, id DESC"
                " LIMIT 1", (task_id,)).fetchone()
        return self._prediction_row(row)

    def update_prediction_route(self, prediction_id, routed_role="",
                                routed_provider="", decision=""):
        def _do(c):
            c.execute(
                "UPDATE predictions SET routed_role=?,"
                "routed_provider=?,decision=? WHERE id=?",
                (routed_role or "", routed_provider or "",
                 decision or "", prediction_id))
        self._tx(_do)

    def resolve_prediction(self, task_id, success, outcome_status=""):
        """Record the verified outcome against the open
        prediction for a task. Returns the prediction id or
        None when no open prediction exists."""
        open_prediction = self.get_open_prediction(task_id)
        if not open_prediction:
            return None
        prediction_id = open_prediction["id"]

        def _do(c):
            c.execute(
                "UPDATE predictions SET outcome=?,outcome_status=?,"
                "resolved_at=? WHERE id=? AND outcome IS NULL",
                (1 if success else 0, outcome_status or "", _now(),
                 prediction_id))
        self._tx(_do)
        return prediction_id

    def list_predictions(self, job_id=None, limit=200):
        with self._lock:
            if job_id:
                rows = self._conn.execute(
                    "SELECT * FROM predictions WHERE job_id=?"
                    " ORDER BY created_at DESC, id DESC LIMIT ?",
                    (job_id, int(limit))).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM predictions"
                    " ORDER BY created_at DESC, id DESC LIMIT ?",
                    (int(limit),)).fetchall()
        return [self._prediction_row(r) for r in rows]

    def calibration_summary(self):
        """Predicted vs actual success by bucket over resolved
        predictions with a numeric estimate. Hit = the estimate
        was on the correct side of 0.5."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT p_success, outcome FROM predictions"
                " WHERE outcome IS NOT NULL AND p_success IS NOT NULL"
            ).fetchall()
        buckets = []
        edges = [(0.0, 0.2), (0.2, 0.4), (0.4, 0.6), (0.6, 0.8),
                 (0.8, 1.01)]
        hits = 0
        for lo, hi in edges:
            in_bucket = [r for r in rows
                         if lo <= float(r["p_success"]) < hi]
            actual = (sum(int(r["outcome"]) for r in in_bucket)
                      / len(in_bucket)) if in_bucket else None
            buckets.append({
                "range": [lo, min(hi, 1.0)], "n": len(in_bucket),
                "predicted_mid": round((lo + min(hi, 1.0)) / 2, 2),
                "actual_rate": (round(actual, 3)
                                if actual is not None else None)})
        for r in rows:
            predicted_success = float(r["p_success"]) >= 0.5
            if predicted_success == bool(int(r["outcome"])):
                hits += 1
        return {
            "resolved": len(rows),
            "hit_rate": (round(hits / len(rows), 3)
                         if rows else None),
            "buckets": buckets,
        }

    # ---- recovery ---------------------------------------------------------
    def recover(self, now=None, stale_after_s=300):
        """Mark crashed work reconcilable. Returns a recovery report.

        - ``running`` jobs whose lease expired (or with no lease and
          a stale update) become ``interrupted``.
        - Tool-journal rows still ``started`` become ``unknown``.
        Nothing is re-executed here.
        """
        now = _now() if now is None else now
        report = {"interrupted_jobs": [], "unknown_tools": []}

        def _do(c):
            rows = c.execute(
                "SELECT j.id FROM jobs j LEFT JOIN leases l ON l.job_id=j.id"
                " WHERE j.status='running' AND (l.job_id IS NULL OR l.expires_at<?)"
                " AND j.updated_at<?",
                (now, now - float(stale_after_s))).fetchall()
            # A job with an expired lease is interrupted even if it
            # was touched recently: the lease is the liveness proof.
            rows2 = c.execute(
                "SELECT j.id FROM jobs j JOIN leases l ON l.job_id=j.id"
                " WHERE j.status='running' AND l.expires_at<?", (now,)).fetchall()
            job_ids = sorted({dict(r)["id"] for r in rows} |
                             {dict(r)["id"] for r in rows2})
            for job_id in job_ids:
                c.execute(
                    "UPDATE jobs SET status='interrupted',updated_at=? WHERE id=?",
                    (now, job_id))
                c.execute("DELETE FROM leases WHERE job_id=?", (job_id,))
                report["interrupted_jobs"].append(job_id)
            jrows = c.execute(
                "SELECT * FROM tool_journal WHERE status='started'").fetchall()
            for r in jrows:
                row = dict(r)
                c.execute(
                    "UPDATE tool_journal SET status='unknown' WHERE id=?",
                    (row["id"],))
                report["unknown_tools"].append({
                    "id": row["id"], "job_id": row["job_id"],
                    "tool": row["tool"], "idempotent": bool(row["idempotent"]),
                    "idempotency_key": row["idempotency_key"]})
            return report
        result = self._tx(_do)
        for job_id in result["interrupted_jobs"]:
            self.add_event(job_id, "recovery_interrupted",
                           "lease expired or stale; reconcilable")
        for tool in result["unknown_tools"]:
            self.add_event(tool["job_id"], "tool_unknown",
                           "%s started without finish; not replayed" % tool["tool"],
                           data=tool)
        return result

    # ---- metrics ------------------------------------------------------------
    def metrics(self, job_id=None):
        """Phase-D measurement surface: efficiency, recovery, receipts,
        and authorization denials. Unknown values stay None."""
        totals = self.usage_totals(job_id)
        with self._lock:
            if job_id:
                verified = self._conn.execute(
                    "SELECT COUNT(*) FROM jobs WHERE id=? AND status='verified_complete'",
                    (job_id,)).fetchone()[0]
                receipts_total = self._conn.execute(
                    "SELECT COUNT(*) FROM receipts WHERE job_id=?",
                    (job_id,)).fetchone()[0]
                receipts_verified = self._conn.execute(
                    "SELECT COUNT(*) FROM receipts WHERE job_id=? AND verified=1",
                    (job_id,)).fetchone()[0]
                denials = self._conn.execute(
                    "SELECT COUNT(*) FROM events WHERE job_id=? AND kind='authorization_denied'",
                    (job_id,)).fetchone()[0]
                recoveries = self._conn.execute(
                    "SELECT COUNT(*) FROM events WHERE job_id=? AND kind='recovery_interrupted'",
                    (job_id,)).fetchone()[0]
            else:
                verified = self._conn.execute(
                    "SELECT COUNT(*) FROM jobs WHERE status='verified_complete'").fetchone()[0]
                receipts_total = self._conn.execute(
                    "SELECT COUNT(*) FROM receipts").fetchone()[0]
                receipts_verified = self._conn.execute(
                    "SELECT COUNT(*) FROM receipts WHERE verified=1").fetchone()[0]
                denials = self._conn.execute(
                    "SELECT COUNT(*) FROM events WHERE kind='authorization_denied'").fetchone()[0]
                recoveries = self._conn.execute(
                    "SELECT COUNT(*) FROM events WHERE kind='recovery_interrupted'").fetchone()[0]
        total_tokens = totals.get("total_tokens")
        cost = totals.get("cost")
        return {
            "verified_completions": verified,
            "provider_calls": totals.get("calls") or 0,
            "prompt_tokens": totals.get("prompt_tokens"),
            "completion_tokens": totals.get("completion_tokens"),
            "total_tokens": total_tokens,
            "cost": cost,
            "tokens_per_verified_completion": (
                (total_tokens / verified) if (verified and total_tokens is not None) else None),
            "cost_per_verified_completion": (
                (cost / verified) if (verified and cost is not None) else None),
            "retrieved_bytes": totals.get("retrieved_bytes") or 0,
            "compaction_count": totals.get("compaction_count") or 0,
            "receipts_total": receipts_total,
            "receipts_verified": receipts_verified,
            "receipt_verification_rate": (
                (receipts_verified / receipts_total) if receipts_total else None),
            "unauthorized_action_denials": denials,
            "recovery_interruptions": recoveries,
        }
