"""Single-host SQLite coordination with derived terminal states.

Terminal states are derived from delivered facts (a complete report with a
clean outbox), never declared by the worker. The fencing guard checks token
and state only — the clock never closes a write channel; a lease's expiry is
merely the reclaim trigger: an expired execution keeps its resources until
another claim steals them (which is itself the fence — the steal terminates
the victim in the same transaction), so an unstealable-but-slow worker can
always finish. Unresolved publications (SENDING/UNKNOWN) are fenced by the
red line instead: they are never auto-terminalized and keep their resources
until an operator reconciles a verified remote receipt.
"""
from contextlib import contextmanager, nullcontext
import json
import math
from pathlib import Path
import sqlite3
import sys
import time
from urllib.parse import quote
import uuid

from .command_store import ACTIVE, CommandStore
from .runtime import version


TERMINAL = ('SUCCEEDED', 'FAILED', 'BLOCKED', 'CANCELLED')


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _resources(values):
    if not isinstance(values, list) or not values:
        raise ValueError('resources must be a non-empty list')
    result = []
    for value in values:
        if not isinstance(value, str) or not value or '\\' in value or '\x00' in value:
            raise ValueError('invalid resource')
        if value.startswith('path:'):
            scope = value[5:].rstrip('/')
            if not scope or scope.startswith('/') or any(x in ('', '.', '..') for x in scope.split('/')):
                raise ValueError('path resource must be a normalized repository-relative scope')
            if '*' in scope and scope != '*':
                raise ValueError('only path:* wildcard is supported')
            value = 'path:' + scope
        elif not value.startswith(('issue-', 'pr-', 'branch-', 'gate-', 'op:')):
            raise ValueError('resource must be issue-, pr-, branch-, gate-, op:, or path:')
        if value not in result:
            result.append(value)
    return sorted(result)


def _conflicts(left, right):
    if set(left).intersection(right):
        return True
    # Path resources only exclude other path work: '*' covers every scope,
    # concrete scopes conflict on path prefix overlap. Object resources
    # (issue-/pr-/branch-) denote platform-object ownership and never
    # conflict with a path scope, or handler rounds would wedge every claim.
    a_paths = [x[5:] for x in left if x.startswith('path:')]
    b_paths = [x[5:] for x in right if x.startswith('path:')]
    return any(a == '*' or b == '*' or a.startswith(b + '/') or b.startswith(a + '/')
               for a in a_paths for b in b_paths)


class Store(CommandStore):
    def __init__(self, state_dir, check_same_thread=True, project_id='unknown'):
        if not isinstance(project_id, str) or not project_id:
            raise ValueError('LIFECYCLE_PROJECT_INVALID')
        self.project_id = project_id
        self.state_dir = Path(state_dir).expanduser().resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.locks_dir = self.state_dir / 'locks'
        self.locks_dir.mkdir(exist_ok=True)
        self.db = sqlite3.connect(str(self.state_dir / 'control-plane.sqlite'),
                                  timeout=30, isolation_level=None,
                                  check_same_thread=check_same_thread)
        self.db.row_factory = sqlite3.Row
        # Optional event sink (operator subscription, 2026-09-30): invoked
        # after every event() insert. Must never touch this store (callers
        # hold the write transaction) and never break the write path.
        self.on_event = None
        try:
            self._init_schema()
        except Exception:
            # A corrupt store must not keep its file handle (the dashboard's
            # trigger opens stores per click and reports the failure loudly).
            self.db.close()
            raise

    def _init_schema(self):
        self.db.execute('PRAGMA foreign_keys=ON')
        self.db.execute('PRAGMA busy_timeout=30000')
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS work_items (
                id TEXT PRIMARY KEY, key TEXT NOT NULL, kind TEXT NOT NULL,
                version TEXT NOT NULL, payload TEXT NOT NULL, resources TEXT NOT NULL,
                state TEXT NOT NULL, priority INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL, UNIQUE(key, version)
            );
            CREATE TABLE IF NOT EXISTS executions (
                id TEXT PRIMARY KEY, item_id TEXT NOT NULL REFERENCES work_items(id),
                worker TEXT NOT NULL, token INTEGER NOT NULL UNIQUE,
                expires_at REAL NOT NULL, state TEXT NOT NULL,
                worktree TEXT, branch TEXT, head TEXT, result TEXT,
                item_version TEXT NOT NULL, created_at REAL NOT NULL,
                last_seen_at REAL
            );
            CREATE TABLE IF NOT EXISTS handler_waits (
                item_key TEXT PRIMARY KEY,
                execution_id TEXT NOT NULL UNIQUE REFERENCES executions(id),
                conditions TEXT NOT NULL,
                approved_at REAL,
                was_ready INTEGER NOT NULL DEFAULT 0,
                observed_base TEXT
            );
            CREATE TABLE IF NOT EXISTS claim_requests (
                machine_id TEXT NOT NULL, request_id TEXT NOT NULL,
                fingerprint TEXT NOT NULL, policy TEXT NOT NULL,
                execution_id TEXT NOT NULL REFERENCES executions(id) ON DELETE CASCADE,
                PRIMARY KEY (machine_id, request_id)
            );
            CREATE TABLE IF NOT EXISTS leases (
                resource TEXT PRIMARY KEY, execution_id TEXT NOT NULL REFERENCES executions(id),
                token INTEGER NOT NULL, expires_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS evidence (
                id TEXT PRIMARY KEY, execution_id TEXT NOT NULL REFERENCES executions(id),
                kind TEXT NOT NULL, payload TEXT NOT NULL, created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL,
                payload TEXT NOT NULL, created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS lifecycle_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id TEXT NOT NULL,
                event_key TEXT NOT NULL,
                event_type TEXT NOT NULL,
                item_id TEXT,
                item_key TEXT,
                execution_id TEXT,
                parent_execution_id TEXT,
                session_id TEXT,
                parent_session_id TEXT,
                source TEXT NOT NULL,
                occurred_at REAL NOT NULL,
                recorded_at REAL NOT NULL,
                payload TEXT NOT NULL,
                UNIQUE(project_id,event_key)
            );
            CREATE INDEX IF NOT EXISTS idx_lifecycle_execution
                ON lifecycle_events(project_id,execution_id,id);
            CREATE INDEX IF NOT EXISTS idx_lifecycle_item
                ON lifecycle_events(project_id,item_key,id);
            CREATE INDEX IF NOT EXISTS idx_lifecycle_type_time
                ON lifecycle_events(project_id,event_type,occurred_at);
            CREATE TABLE IF NOT EXISTS event_sources (
                source_id TEXT PRIMARY KEY,
                event_id INTEGER REFERENCES events(id)
            );
            CREATE TABLE IF NOT EXISTS outbox (
                id TEXT PRIMARY KEY, execution_id TEXT NOT NULL REFERENCES executions(id),
                action TEXT NOT NULL, payload TEXT NOT NULL, state TEXT NOT NULL,
                receipt TEXT
            );
            CREATE TABLE IF NOT EXISTS commands (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                action TEXT NOT NULL, number INTEGER NOT NULL,
                state TEXT NOT NULL, target_machine TEXT,
                claimed_by TEXT, claimed_at REAL, spawned_at REAL,
                attempts INTEGER NOT NULL DEFAULT 0, fail_reason TEXT,
                execution TEXT, agent TEXT, model TEXT,
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_commands_state_created
                ON commands(state, created_at);
            CREATE INDEX IF NOT EXISTS idx_executions_state_expires
                ON executions(state, expires_at);
            CREATE INDEX IF NOT EXISTS idx_outbox_execution_id
                ON outbox(execution_id, state);
            CREATE INDEX IF NOT EXISTS idx_executions_item_created
                ON executions(item_id, created_at);
            CREATE INDEX IF NOT EXISTS idx_events_kind_created
                ON events(kind, created_at);
            CREATE TABLE IF NOT EXISTS progress_events (
                execution TEXT NOT NULL, seq INTEGER NOT NULL,
                payload TEXT NOT NULL, created_at REAL NOT NULL,
                PRIMARY KEY (execution, seq)
            );
        ''')
        # Lightweight migration for stores created before the execution column
        # (this branch's own intermediate shape; production stores never had it).
        columns = {row[1] for row in self.db.execute('PRAGMA table_info(commands)')}
        if columns and 'execution' not in columns:
            self.db.execute('ALTER TABLE commands ADD COLUMN execution TEXT')
        # Same migration shape for the spawn-option columns (agent/model): a
        # nullable pair, NULL unless the click chose a non-default agent.
        if columns and 'agent' not in columns:
            self.db.execute('ALTER TABLE commands ADD COLUMN agent TEXT')
        if columns and 'model' not in columns:
            self.db.execute('ALTER TABLE commands ADD COLUMN model TEXT')
        # Last protocol-activity timestamp of a round: the orphan-collapse
        # liveness signal (guard refreshes it). Legacy rows carry NULL and
        # fall back to created_at — except rounds that already bound a
        # worktree/branch: those are demonstrably alive (a corpse never
        # reaches bind), so the migration timestamps them now to keep the
        # first threshold computation from collapsing healthy long rounds
        # (review MAJOR-3: COALESCE fallback would read their claim-time
        # created_at as 2h+ silence).
        exec_columns = {row[1] for row in self.db.execute('PRAGMA table_info(executions)')}
        if exec_columns and 'last_seen_at' not in exec_columns:
            self.db.execute('ALTER TABLE executions ADD COLUMN last_seen_at REAL')
            self.db.execute(
                "UPDATE executions SET last_seen_at=? "
                "WHERE last_seen_at IS NULL AND (worktree IS NOT NULL OR branch IS NOT NULL)",
                (time.time(),))

    # ------------------------------ session progress (agent-reported stream)
    # The events themselves are opaque to the control plane: the agent parses
    # its machine-local session output and reports flat plugin events verbatim.
    # The store only owns the contract that makes the stream trustworthy —
    # idempotent by (execution, seq) so retries never duplicate — and the
    # retention that clears it with the command ledger's own repair pass.

    def append_progress(self, execution, events, now=None):
        """Store one batch of reported events; returns how many rows were
        actually added (re-reported seqs are ignored, not an error). Seqs are
        1-based, so the reader's initial cursor 0 misses nothing."""
        now = time.time() if now is None else now
        if not isinstance(execution, str) or not execution:
            raise ValueError('PROGRESS_EXECUTION: execution must be a non-empty string')
        clean = []
        raw_events = list(events or [])
        event_by_seq = {}
        for event in raw_events:
            seq = (event or {}).get('seq')
            if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
                raise ValueError('PROGRESS_SEQ: seq must be a positive integer')
            clean.append((execution, seq, _json(event), now))
            event_by_seq[seq] = event
        with self.transaction():
            added = 0
            identity = self.db.execute(
                '''SELECT e.item_id,w.key AS item_key FROM executions e
                     LEFT JOIN work_items w ON w.id=e.item_id WHERE e.id=?''',
                (execution,)).fetchone()
            for row in clean:
                cur = self.db.execute(
                    'INSERT OR IGNORE INTO progress_events(execution, seq, payload, '
                    'created_at) VALUES (?,?,?,?)', row)
                added += cur.rowcount
                if cur.rowcount:
                    event = event_by_seq.get(row[1])
                    session_id = ((event or {}).get('child_session_id')
                                  or (event or {}).get('session_id'))
                    parent_session_id = (event or {}).get('parent_session_id')
                    if session_id:
                        self.record_lifecycle_event(
                            'progress:%s:%s:session' % (execution, row[1]),
                            'agent.session_linked',
                            item_id=identity['item_id'] if identity else None,
                            item_key=identity['item_key'] if identity else None,
                            execution_id=execution, session_id=session_id,
                            parent_session_id=parent_session_id,
                            source='agent.progress', occurred_at=now,
                            payload={'seq': row[1], 'raw_event': event})
            return added

    def progress_rows(self, execution, after_seq=0):
        """The stored stream for one execution, seq ascending, strictly past
        ``after_seq`` — the reader's incremental cursor."""
        return [dict(seq=row['seq'], payload=json.loads(row['payload']),
                     created_at=row['created_at'])
                for row in self.db.execute(
                    'SELECT seq, payload, created_at FROM progress_events '
                    'WHERE execution=? AND seq>? ORDER BY seq',
                    (execution, after_seq))]

    @contextmanager
    def transaction(self):
        if self.db.in_transaction:
            raise ValueError('nested transactions are not supported')
        self.db.execute('BEGIN IMMEDIATE')
        try:
            yield self.db
        except BaseException:
            self.db.rollback()
            raise
        else:
            self.db.commit()

    def event(self, kind, payload):
        cur = self.db.execute(
            'INSERT INTO events(kind,payload,created_at) VALUES (?,?,?)',
            (kind, _json(payload), time.time()))
        if self.on_event is not None:
            try:
                self.on_event(kind, dict(payload or {}, event_id=cur.lastrowid))
            except Exception as exc:  # loud, never fatal to the writer
                print('codeloop: event sink failed for %s: %s' % (kind, exc),
                      file=sys.stderr)
        return cur.lastrowid

    def record_lifecycle_event(self, event_key, event_type, *, item_id=None,
                               item_key=None, execution_id=None,
                               parent_execution_id=None, session_id=None,
                               parent_session_id=None, source='control_plane',
                               occurred_at=None, payload=None):
        """Append one immutable, project-scoped lifecycle fact.

        ``event_key`` is the source's replay identity. Replaying the same
        payload returns the original row; reusing an identity for a different
        fact is rejected. ``occurred_at`` is source time and ``recorded_at``
        is coordinator receipt time, so callers can distinguish measured
        work from late ingestion.
        """
        if not isinstance(event_key, str) or not event_key:
            raise ValueError('LIFECYCLE_EVENT_KEY_INVALID')
        if not isinstance(event_type, str) or not event_type:
            raise ValueError('LIFECYCLE_EVENT_TYPE_INVALID')
        if not isinstance(source, str) or not source:
            raise ValueError('LIFECYCLE_EVENT_SOURCE_INVALID')
        for name, value in (('item_id', item_id), ('item_key', item_key),
                            ('execution_id', execution_id),
                            ('parent_execution_id', parent_execution_id),
                            ('session_id', session_id),
                            ('parent_session_id', parent_session_id)):
            if value is not None and (not isinstance(value, str) or not value):
                raise ValueError('LIFECYCLE_EVENT_ID_INVALID: ' + name)
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            raise ValueError('LIFECYCLE_EVENT_PAYLOAD_INVALID')
        occurred_at = time.time() if occurred_at is None else occurred_at
        if (isinstance(occurred_at, bool) or not isinstance(occurred_at, (int, float))
                or not math.isfinite(occurred_at)):
            raise ValueError('LIFECYCLE_EVENT_TIME_INVALID')
        recorded_at = time.time()
        encoded = _json(payload)
        fields = (self.project_id, event_key, event_type, item_id, item_key,
                  execution_id, parent_execution_id, session_id,
                  parent_session_id, source, float(occurred_at), encoded)
        with (nullcontext() if self.db.in_transaction else self.transaction()):
            self.db.execute(
                '''INSERT OR IGNORE INTO lifecycle_events
                   (project_id,event_key,event_type,item_id,item_key,execution_id,
                    parent_execution_id,session_id,parent_session_id,source,
                    occurred_at,recorded_at,payload)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (*fields[:10], fields[10], recorded_at, fields[11]))
            row = self.db.execute(
                '''SELECT id,event_type,item_id,item_key,execution_id,
                          parent_execution_id,session_id,parent_session_id,
                          source,payload FROM lifecycle_events
                   WHERE project_id=? AND event_key=?''',
                (self.project_id, event_key)).fetchone()
            comparable = (row['event_type'], row['item_id'], row['item_key'],
                          row['execution_id'], row['parent_execution_id'],
                          row['session_id'], row['parent_session_id'],
                          row['source'], row['payload'])
            if comparable != (event_type, item_id, item_key, execution_id,
                              parent_execution_id, session_id,
                              parent_session_id, source, encoded):
                raise ValueError('LIFECYCLE_EVENT_CONFLICT: ' + event_key)
            return row['id']

    def lifecycle_events_after(self, after=0, limit=500, *, project_id=None,
                               execution_id=None, item_key=None):
        if isinstance(after, bool) or not isinstance(after, int) or after < 0:
            raise ValueError('LIFECYCLE_CURSOR_INVALID')
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 5000:
            raise ValueError('LIFECYCLE_LIMIT_INVALID')
        project_id = self.project_id if project_id is None else project_id
        if not isinstance(project_id, str) or not project_id:
            raise ValueError('LIFECYCLE_PROJECT_INVALID')
        clauses, args = ['project_id=?', 'id>?'], [project_id, after]
        if execution_id is not None:
            clauses.append('execution_id=?')
            args.append(execution_id)
        if item_key is not None:
            clauses.append('item_key=?')
            args.append(item_key)
        args.append(limit)
        rows = self.db.execute(
            'SELECT * FROM lifecycle_events WHERE ' + ' AND '.join(clauses)
            + ' ORDER BY id LIMIT ?', args).fetchall()
        return [{**{key: row[key] for key in row.keys() if key != 'payload'},
                 'payload': json.loads(row['payload'])} for row in rows]

    def record_schedule_trigger(self, request_id, loop, worker, selector=None,
                                 occurred_at=None, machine_id=None):
        if not isinstance(request_id, str) or not request_id:
            raise ValueError('SCHEDULE_REQUEST_INVALID')
        source_key = '%s:%s' % (machine_id, request_id) if machine_id else request_id
        attempt_key = '%s:claim:%s' % (self.project_id, source_key)
        self.record_lifecycle_event(
            attempt_key + ':triggered', 'schedule.triggered',
            item_key=selector if isinstance(selector, str) else None,
            source='control_plane.claim', occurred_at=occurred_at,
            payload={'loop': loop, 'worker': worker, 'selector': selector,
                     'request_id': request_id, 'machine_id': machine_id})
        return attempt_key

    def record_schedule_failure(self, attempt_key, selector, exc):
        self.record_lifecycle_event(
            attempt_key + ':failed', 'schedule.failed',
            item_key=selector if isinstance(selector, str) else None,
            source='control_plane.claim', payload={
                'error_type': type(exc).__name__,
                'reason_code': str(exc).split(':', 1)[0][:80]})

    def lifecycle_metrics(self):
        """Return duration facts with explicit coverage for legacy/missing data."""
        events, cursor = [], 0
        while True:
            page = self.lifecycle_events_after(after=cursor, limit=5000)
            if not page:
                break
            events.extend(page)
            cursor = page[-1]['id']
        by_execution, by_item = {}, {}
        for event in events:
            if event['execution_id']:
                by_execution.setdefault(event['execution_id'], []).append(event)
            if event['item_id']:
                by_item.setdefault(event['item_id'], []).append(event)
        executions = self.db.execute(
            '''SELECT e.id,e.item_id,e.state,e.created_at,w.key AS item_key
                 FROM executions e JOIN work_items w ON w.id=e.item_id
                ORDER BY e.created_at,e.id''').fetchall()
        rows = []
        queue_known = duration_known = 0
        for execution in executions:
            facts = by_execution.get(execution['id'], [])
            starts = [e for e in facts if e['event_type'] == 'execution.started']
            finishes = [e for e in facts if e['event_type'] in
                        ('execution.finished', 'execution.cancelled')]
            claims = [e for e in facts if e['event_type'] == 'schedule.claimed']
            queue_events = [e for e in by_item.get(execution['item_id'], [])
                            if e['event_type'] in ('work_item.queued', 'work_item.requeued')]
            duration = (max(finishes, key=lambda e: e['occurred_at'])['occurred_at']
                        - min(starts, key=lambda e: e['occurred_at'])['occurred_at']
                        if starts and finishes and max(finishes, key=lambda e: e['occurred_at'])['occurred_at']
                        >= min(starts, key=lambda e: e['occurred_at'])['occurred_at']
                        else None)
            claim_time = min((e['occurred_at'] for e in claims), default=None)
            eligible_queue_events = [e for e in queue_events
                                     if claim_time is not None
                                     and e['occurred_at'] <= claim_time]
            queue_start = (max(eligible_queue_events, key=lambda e: e['occurred_at'])
                           if eligible_queue_events else None)
            wait = (claim_time - queue_start['occurred_at']
                    if claim_time is not None and queue_start else None)
            duration_known += duration is not None
            queue_known += wait is not None
            rows.append({'execution_id': execution['id'], 'item_id': execution['item_id'],
                         'item_key': execution['item_key'], 'state': execution['state'],
                         'queue_wait_seconds': wait, 'execution_seconds': duration,
                         'missing': [name for name, value in
                                     (('queue_start', [queue_start] if queue_start else []),
                                      ('claim', claims),
                                      ('execution_start', starts), ('execution_end', finishes))
                                     if not value]})
        total = len(rows)
        attempts = {event['event_key'].rsplit(':', 1)[0] for event in events
                    if event['event_type'] == 'schedule.triggered'}
        outcomes = {}
        for event in events:
            if event['event_type'] not in ('schedule.claimed', 'schedule.no_work',
                                           'schedule.blocked', 'schedule.failed'):
                continue
            attempt = event['event_key'].rsplit(':', 1)[0]
            outcomes[attempt] = event['event_type']
        schedule_counts = {name: sum(value == 'schedule.' + name
                                     for value in outcomes.values())
                           for name in ('claimed', 'no_work', 'blocked', 'failed')}
        return {'project_id': self.project_id, 'executions': rows,
                'scheduling_attempts': {
                    'triggered': len(attempts), **schedule_counts,
                    'outcome_coverage': (len(attempts.intersection(outcomes)) / len(attempts)
                                         if attempts else None)},
                'queue_wait': {'known': queue_known, 'total': total,
                               'coverage': queue_known / total if total else None},
                'execution_duration': {'known': duration_known, 'total': total,
                                       'coverage': duration_known / total if total else None}}

    def events_after(self, event_id=0, limit=500):
        if not isinstance(event_id, int) or isinstance(event_id, bool) or event_id < 0:
            raise ValueError('EVENT_CURSOR_INVALID')
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > 5000:
            raise ValueError('EVENT_LIMIT_INVALID')
        rows = self.db.execute(
            'SELECT id,kind,payload,created_at FROM events WHERE id>? '
            'ORDER BY id LIMIT ?', (event_id, limit)).fetchall()
        return [{'id': row['id'], 'kind': row['kind'],
                 'payload': json.loads(row['payload']),
                 'created_at': row['created_at']} for row in rows]

    def latest_event_id(self):
        row = self.db.execute('SELECT coalesce(max(id),0) AS id FROM events').fetchone()
        return int(row['id'])

    def event_source_seen(self, source_id):
        return self.db.execute('SELECT 1 FROM event_sources WHERE source_id=?',
                               (source_id,)).fetchone() is not None

    def remember_event_source(self, source_id, event_id=None):
        if not isinstance(source_id, str) or not source_id:
            raise ValueError('EVENT_SOURCE_INVALID')
        self.db.execute(
            'INSERT OR IGNORE INTO event_sources(source_id,event_id) VALUES (?,?)',
            (source_id, event_id))

    def event_with_sources(self, kind, payload, source_ids):
        """Persist one event for unseen source facts inside the caller's tx."""
        fresh = sorted({source for source in source_ids
                        if isinstance(source, str) and source
                        and not self.event_source_seen(source)})
        if not fresh:
            return None
        body = dict(payload, source_ids=fresh)
        event_id = self.event(kind, body)
        for source_id in fresh:
            self.remember_event_source(source_id, event_id)
        return event_id

    def put_item(self, key, kind, version, payload, resources, priority=0, state='READY'):
        if not all(isinstance(x, str) and x for x in (key, kind, version)):
            raise ValueError('key, kind and version must be non-empty strings')
        if state not in ('READY',) + TERMINAL:
            raise ValueError('items cannot be inserted as active executions')
        resource_json = _json(_resources(resources))
        payload_json = _json(payload)
        with (nullcontext() if self.db.in_transaction else self.transaction()):
            old = self.db.execute('SELECT * FROM work_items WHERE key=? AND version=?', (key, version)).fetchone()
            if old is not None:
                if old['state'] == 'CANCELLED':
                    # The world re-derived this exact version: the dead round
                    # never delivered an effect, so the key is claimable again
                    # (a SUCCEEDED verdict is a fact and stays).
                    self.db.execute("UPDATE work_items SET state='READY' WHERE id=?", (old['id'],))
                    self.event('item.revived', {'id': old['id'], 'key': key, 'version': version})
                    prior_requeues = self.db.execute(
                        "SELECT COUNT(*) FROM lifecycle_events WHERE project_id=? "
                        "AND item_id=? AND event_type='work_item.requeued'",
                        (self.project_id, old['id'])).fetchone()[0]
                    self.record_lifecycle_event(
                        'work-item:%s:requeued:%d' % (old['id'], prior_requeues + 1),
                        'work_item.requeued', item_id=old['id'], item_key=key,
                        source='control_plane.sync', payload={
                            'version': version, 'reason': 'same_version_revived'})
                    return dict(old, state='READY')
                return dict(old)
            self.db.execute("UPDATE work_items SET state='CANCELLED' WHERE key=? AND state='READY'", (key,))
            item_id = uuid.uuid4().hex
            created_at = time.time()
            self.db.execute('''INSERT INTO work_items (id,key,kind,version,payload,resources,state,priority,created_at)
                VALUES (?,?,?,?,?,?,?,?,?)''',
                (item_id, key, kind, version, payload_json, resource_json, state, priority, created_at))
            self.event('item.created', {'id': item_id, 'key': key, 'version': version})
            self.record_lifecycle_event(
                'work-item:%s:%s:queued' % (item_id, version), 'work_item.queued',
                item_id=item_id, item_key=key, source='control_plane.sync',
                occurred_at=created_at,
                payload={'kind': kind, 'version': version, 'priority': priority})
            return dict(self.db.execute('SELECT * FROM work_items WHERE id=?', (item_id,)).fetchone())

    def items(self, kind=None):
        if kind is None:
            rows = self.db.execute('SELECT * FROM work_items ORDER BY created_at,id')
        else:
            rows = self.db.execute('SELECT * FROM work_items WHERE kind=? ORDER BY created_at,id', (kind,))
        return [dict(row) for row in rows]

    def blocked_snapshot(self, kind='handler', limit=3, window=None):
        """同因 BLOCKED 连续判定的有界快照（issue #280 评审 MAJOR-2）。

        只在 handler 角色项、SUCCEEDED 且有 result 的终结执行中数连续段，
        时间窗（默认 30 天）内每 **key**（跨所有 item 版本）最多取最近
        ``limit`` 行——连续计数只需尾部即可判定。窗口函数替代全表扫 + 全量
        JSON 解析：查询成本与活跃工作项成正比、与历史总量无关，数据量 100×
        时 sync 仍不退化；执行按 (item_id, created_at) 复合索引扫描。

        返回 {key: [execution-row, ...]}（时间升序）；行含 state/result 与
        排序键 created_at，供 blocked.consecutive 直接消费。
        """
        if window is None:
            window = 30 * 86400
        cutoff = time.time() - window
        rows = self.db.execute('''
            SELECT key, state, result, created_at FROM (
              SELECT w.key AS key, e.state AS state, e.result AS result,
                     e.created_at AS created_at, e.id AS id,
                     ROW_NUMBER() OVER (PARTITION BY w.key
                       ORDER BY e.created_at DESC, e.id DESC) AS rn
                FROM executions e JOIN work_items w ON w.id = e.item_id
               WHERE w.kind = ? AND e.state = 'SUCCEEDED'
                 AND e.result IS NOT NULL AND e.created_at >= ?
            ) WHERE rn <= ? ORDER BY created_at, id
        ''', (kind, cutoff, limit)).fetchall()
        out = {}
        for row in rows:
            out.setdefault(row['key'], []).append({'state': row['state'],
                                                   'result': row['result'],
                                                   'created_at': row['created_at']})
        return out

    @staticmethod
    def _ttl(ttl):
        if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or not math.isfinite(ttl) or ttl <= 0:
            raise ValueError('ttl must be a finite positive number')
        return ttl

    def lock_path(self, resource):
        # issue/pr names remain readable to legacy loops. Slash in branches must
        # be encoded, never treated as a path or removed by replacing characters.
        return self.locks_dir / quote(resource, safe='-_.')

    def _lock_owner_is_dead(self, path):
        """A leftover lock is reclaimable only when its recorded owner is a
        terminal execution of this store (terminal state commits before the
        file is released, so this is a crash leftover). Unknown, unreadable,
        or still-active owners are preserved: never delete what we cannot
        prove we own."""
        try:
            owner = json.loads((path / 'agent.json').read_text(encoding='utf-8'))
        except (OSError, ValueError, TypeError):
            return False
        row = self.db.execute('SELECT state FROM executions WHERE id=?',
                              (owner.get('execution_id'),)).fetchone()
        return row is not None and row['state'] in TERMINAL

    def _acquire_lock_file(self, resource, owner):
        """Create the lock file, taking over a provably dead leftover."""
        path = self.lock_path(resource)
        try:
            path.mkdir()
        except FileExistsError:
            if not self._lock_owner_is_dead(path):
                return None
            # Takeover rewrites the owner in place; unexpected extra files
            # still indicate interference and are preserved untouched.
            if set(x.name for x in path.iterdir()) - {'agent.json'}:
                return None
        (path / 'agent.json').write_text(_json(owner), encoding='utf-8')
        return path

    def _release_locks(self, resources, execution_id, token):
        for resource in reversed(resources):
            if resource.startswith('path:'):
                continue
            path = self.lock_path(resource)
            try:
                owner_file = path / 'agent.json'
                owner = json.loads(owner_file.read_text(encoding='utf-8'))
                if owner.get('execution_id') != execution_id or owner.get('token') != token:
                    continue
                # Unexpected files indicate interference; preserve rather than
                # recursively deleting any content belonging to another worker.
                if set(x.name for x in path.iterdir()) != {'agent.json'}:
                    continue
                owner_file.unlink()
                path.rmdir()
            except (OSError, ValueError, TypeError):
                # Missing/changed/unreadable locks are conservative leftovers.
                continue

    def claim_delivery(self, execution):
        if execution is None:
            return None
        item = self.db.execute('SELECT payload FROM work_items WHERE id=?',
                               (execution['item_id'],)).fetchone()
        resume = json.loads(item['payload']).get('resumed_wait')
        return dict(execution, resumed_wait=resume) if resume else execution

    def claim_replay(self, request):
        machine_id, request_id, fingerprint = request
        row = self.db.execute(
            """SELECT e.*, r.fingerprint AS receipt_fingerprint, r.policy AS receipt_policy,
                      EXISTS(SELECT 1 FROM outbox o WHERE o.execution_id=e.id) AS has_outbox
               FROM claim_requests r JOIN executions e ON e.id=r.execution_id
               WHERE r.machine_id=? AND r.request_id=?""", (machine_id, request_id)).fetchone()
        if row is None:
            return None
        if row['receipt_fingerprint'] != fingerprint:
            raise ValueError('CLAIM_REQUEST_MISMATCH: request ID already used with different inputs')
        if (row['state'] != 'RUNNING' or row['expires_at'] <= time.time()
                or row['worktree'] is not None or row['result'] is not None or row['has_outbox']):
            raise ValueError('CLAIM_REQUEST_CLOSED: execution is no longer awaiting handoff')
        execution = dict(row)
        policy = json.loads(execution.pop('receipt_policy'))
        for field in ('receipt_fingerprint', 'has_outbox', 'result'):
            execution.pop(field)
        return execution, policy

    def claim(self, kind, worker, ttl=1800, limit=3, item_id=None, *,
              before_claim=None, request=None, attempt_id=None):
        self._ttl(ttl)
        if (not isinstance(worker, str) or not worker
                or (limit is not None and (isinstance(limit, bool)
                    or not isinstance(limit, int) or limit < 1))):
            raise ValueError('worker and positive integer limit are required')
        if request is not None:
            previous = self.claim_replay(request)
            if previous is not None:
                return previous if before_claim is not None else previous[0]
        now = time.time()
        request_id = (request[1] if isinstance(request, (list, tuple))
                      and len(request) >= 2 else (attempt_id or uuid.uuid4().hex))
        attempt_key = self.record_schedule_trigger(request_id, kind, worker,
                                                  item_id, occurred_at=now,
                                                  machine_id=(request[0]
                                                              if isinstance(request, (list, tuple))
                                                              and request else None))
        created_locks = []
        stolen = []
        stolen_ids = set()
        execution_id, token = None, None
        result = None
        saw_candidate = False
        # Directed claims (item_id given) that lose to a resource conflict
        # report who holds the blocking resources (issue #254) — the generic
        # "unavailable" wording hid the real blocker and its unlock time.
        self.last_blocked = None
        try:
            with self.transaction():
                if request is not None:
                    previous = self.claim_replay(request)
                    if previous is not None:
                        # A concurrent retry won between the preflight and
                        # this write transaction. Never allocate a second row.
                        return previous
                policy = before_claim() if before_claim is not None else None
                now = time.time()
                active = self.db.execute('''SELECT e.*, w.resources, w.kind, w.key AS item_key
                    FROM executions e JOIN work_items w ON w.id=e.item_id
                    WHERE e.state IN ('RUNNING','VERIFYING')''').fetchall()
                # Parallel slots count live leases only: expired executions are
                # reclaim targets, not capacity. A claim lost to full slots
                # names the capacity holders (who, until when) — a bare None
                # read as "coordinator broken" masked a zombie-saturated pool
                # (ai_vector, 2026-09-30).
                blocked = self._capacity_blocked(active, kind, limit, now)
                if blocked is not None:
                    self.last_blocked = blocked
                    self.record_lifecycle_event(
                        attempt_key + ':blocked', 'schedule.blocked',
                        item_key=item_id if isinstance(item_id, str) else None,
                        source='control_plane.claim', occurred_at=now,
                        payload={'reason': 'parallel_capacity', 'holders': blocked})
                    return None
                query = "SELECT * FROM work_items WHERE kind=? AND state='READY'"
                args = [kind]
                if item_id is not None:
                    query += ' AND (id=? OR key=?)'
                    args += [item_id, item_id]
                query += ' ORDER BY priority DESC,created_at,id'
                meta = self.db.execute("SELECT value FROM meta WHERE key='current_versions'").fetchone()
                current = json.loads(meta['value']) if meta else None
                for item in self.db.execute(query, args).fetchall():
                    if meta and (not isinstance(current, dict) or current.get(item['key']) != item['version']):
                        self.db.execute("UPDATE work_items SET state='CANCELLED' WHERE id=?", (item['id'],))
                        continue
                    saw_candidate = True
                    self.record_lifecycle_event(
                        attempt_key + ':planned:' + item['id'], 'schedule.planned',
                        item_id=item['id'], item_key=item['key'],
                        source='control_plane.claim', occurred_at=now,
                        payload={'loop': kind, 'priority': item['priority'],
                                 'version': item['version']})
                    resources = json.loads(item['resources'])
                    blockers = [row for row in active
                                if row['id'] not in stolen_ids
                                and _conflicts(resources, json.loads(row['resources']))]
                    # Expired blockers with a clean outbox are stolen (the steal
                    # is the fence: the victim is terminalized in this same
                    # transaction). Live or limbo (unresolved publication)
                    # blockers keep their resources; the candidate skips.
                    victims = [row for row in blockers
                               if row['expires_at'] <= now
                               and not self.db.execute(
                                   "SELECT 1 FROM outbox WHERE execution_id=? AND state!='SENT'",
                                   (row['id'],)).fetchone()]
                    if any(row not in victims for row in blockers):
                        # A directed claim reports its blockers (issue #254):
                        # the caller turns this into an honest "held by X until
                        # Y" refusal instead of a generic unavailability. Only
                        # the first skipped candidate is captured — the queue
                        # is ordered by priority, so that is the one the user
                        # asked about.
                        self._record_blocked(item_id, blockers, victims)
                        continue
                    seq = self.db.execute("SELECT value FROM meta WHERE key='fencing_token'").fetchone()
                    token = int(seq['value']) + 1 if seq else 1
                    execution_id = uuid.uuid4().hex
                    expires_at = now + ttl
                    for victim in victims:
                        stolen_ids.add(victim['id'])
                        stolen.append((victim['id'], victim['token'],
                                       self._cancel_victim_locked(victim, execution_id, worker)))
                    owner = {'execution_id': execution_id, 'token': token, 'agent_id': worker,
                             'worker': worker, 'acquired_at': now, 'expires_at': expires_at}
                    acquired = True
                    for resource in resources:
                        if resource.startswith('path:'):
                            continue
                        if self._acquire_lock_file(resource, owner) is None:
                            acquired = False
                            break
                        created_locks.append(resource)
                    if not acquired:
                        self._release_locks(created_locks, execution_id, token)
                        created_locks = []
                        continue
                    self.db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('fencing_token',?)", (str(token),))
                    self.db.execute('''INSERT INTO executions
                        (id,item_id,worker,token,expires_at,state,item_version,created_at,last_seen_at)
                        VALUES (?,?,?,?,?,'RUNNING',?,?,?)''',
                        (execution_id, item['id'], worker, token, expires_at,
                         item['version'], now, now))
                    for resource in resources:
                        self.db.execute('INSERT INTO leases VALUES (?,?,?,?)',
                                        (resource, execution_id, token, expires_at))
                    self.db.execute("UPDATE work_items SET state='RUNNING' WHERE id=?", (item['id'],))
                    if request is not None:
                        self.db.execute(
                            'INSERT INTO claim_requests VALUES (?,?,?,?,?)',
                            (*request, _json(policy), execution_id))
                    self.event('execution.claimed', {'id': execution_id, 'item_id': item['id'], 'token': token})
                    self.record_lifecycle_event(
                        '%s:claimed' % (attempt_key,), 'schedule.claimed',
                        item_id=item['id'], item_key=item['key'],
                        execution_id=execution_id, source='control_plane.claim',
                        occurred_at=now,
                        payload={'worker': worker, 'loop': kind, 'token': token})
                    self.record_lifecycle_event(
                        'execution:%s:claimed' % execution_id, 'execution.claimed',
                        item_id=item['id'], item_key=item['key'],
                        execution_id=execution_id, source='control_plane.claim',
                        occurred_at=now,
                        payload={'worker': worker, 'loop': kind, 'token': token})
                    result = dict(self.db.execute('SELECT * FROM executions WHERE id=?', (execution_id,)).fetchone())
                    # The report payload column is definitionally null at claim
                    # time and must not leak into the response: sessions read
                    # 「result: null」 off the object as the empty-round marker
                    # (ai_quality_analysis dropped 14 claimed reviews that way,
                    # 2026-10-08/09). Every carrier sits on this row.
                    result.pop('result', None)
                    break
                if result is None and not self.db.in_transaction:
                    # The empty or blocked result is written before commit;
                    # this fallback is defensive for custom store wrappers.
                    self.record_lifecycle_event(
                        attempt_key + ':no_work', 'schedule.no_work',
                        item_key=item_id if isinstance(item_id, str) else None,
                        source='control_plane.claim', occurred_at=now,
                        payload={'loop': kind, 'reason': 'no_ready_item'})
                elif result is None:
                    event_type = 'schedule.blocked' if saw_candidate else 'schedule.no_work'
                    reason = 'resource_conflict' if saw_candidate else 'no_ready_item'
                    self.record_lifecycle_event(
                        attempt_key + ':result', event_type,
                        item_key=item_id if isinstance(item_id, str) else None,
                        source='control_plane.claim', occurred_at=now,
                        payload={'loop': kind, 'reason': reason})
            # Terminal states commit before any lock file moves: a crash here
            # leaves blocking locks, never a live execution without its files.
            # Both the claimed and the empty outcome pass through here, so
            # stolen victims are released even when no candidate wins.
            for victim_id, victim_token, victim_resources in stolen:
                self._release_locks(victim_resources, victim_id, victim_token)
            return (result, policy) if before_claim is not None else result
        except BaseException as exc:
            # Only remove complete ownership records from this attempted claim.
            # A crash during mkdir/owner write intentionally leaves an orphan;
            # stolen victims stay untouched because their terminalization
            # rolls back with the transaction.
            if execution_id is not None:
                self._release_locks(created_locks, execution_id, token)
            self.record_schedule_failure(attempt_key, item_id, exc)
            raise

    @staticmethod
    def _capacity_blocked(active, kind, limit, now):
        """Holder snapshot when the kind's parallel slots are full, else None.
        Expired leases are not capacity and never appear; live leases are not
        stealable, so the snapshot only tells the caller who until when."""
        if limit is None:
            return None
        holders = [row for row in active
                   if row['kind'] == kind and row['expires_at'] > now]
        if len(holders) < limit:
            return None
        return [{'item_key': row['item_key'], 'kind': row['kind'],
                 'worker': row['worker'], 'state': row['state'],
                 'resources': json.loads(row['resources']),
                 'expires_at': row['expires_at'], 'stealable': False}
                for row in holders]

    def _record_blocked(self, item_id, blockers, victims):
        """Snapshot the resource-conflict holders for a directed claim that
        lost (issue #254): item key, worker, state, conflicting resources,
        expiry, and whether the holder is stealable. The caller turns this
        into an honest refusal instead of a generic unavailability. Only the
        first skipped candidate is captured — the queue is ordered by
        priority, so that is the one the user asked about."""
        if item_id is None or self.last_blocked is not None:
            return
        self.last_blocked = [
            {'item_key': b['item_key'], 'kind': b['kind'],
             'worker': b['worker'], 'state': b['state'],
             'resources': json.loads(b['resources']),
             'expires_at': b['expires_at'],
             'stealable': b in victims}
            for b in blockers]

    def _cancel_victim_locked(self, victim, stolen_by, worker):
        """Transaction-scoped steal of an expired, outbox-clean execution."""
        self.db.execute("UPDATE executions SET state='CANCELLED' WHERE id=?", (victim['id'],))
        self._requeue_or_cancel_item(victim['item_id'], execution_id=victim['id'],
                                     reason='lease_stolen')
        self.db.execute('DELETE FROM leases WHERE execution_id=?', (victim['id'],))
        self.event('execution.stolen', {'id': victim['id'], 'stolen_by': stolen_by, 'worker': worker})
        item = self.db.execute('SELECT key FROM work_items WHERE id=?',
                               (victim['item_id'],)).fetchone()
        self.record_lifecycle_event(
            'execution:%s:cancelled' % victim['id'], 'execution.cancelled',
            item_id=victim['item_id'], item_key=item['key'],
            execution_id=victim['id'], source='control_plane.claim',
            payload={'reason': 'lease_stolen', 'stolen_by': stolen_by})
        return json.loads(self.db.execute('SELECT resources FROM work_items WHERE id=?',
                                          (victim['item_id'],)).fetchone()['resources'])

    def _requeue_or_cancel_item(self, item_id, execution_id=None, reason='execution_cancelled'):
        """Requeue a dead round only while its input remains current.

        Standalone stores without a sync map retain the legacy successor check.
        The caller holds the write transaction, as does a sync updating the map.
        """
        item = self.db.execute('SELECT key,version FROM work_items WHERE id=?', (item_id,)).fetchone()
        meta = self.db.execute("SELECT value FROM meta WHERE key='current_versions'").fetchone()
        current = json.loads(meta['value']) if meta else None
        if meta and (not isinstance(current, dict) or current.get(item['key']) != item['version']):
            self.db.execute("UPDATE work_items SET state='CANCELLED' WHERE id=?", (item_id,))
            return
        successor = self.db.execute(
            "SELECT 1 FROM work_items WHERE key=? AND state='READY' AND id!=?",
            (item['key'], item_id)).fetchone()
        state = 'CANCELLED' if successor else 'READY'
        self.db.execute('UPDATE work_items SET state=? WHERE id=?', (state, item_id))
        if state == 'READY' and execution_id:
            self.record_lifecycle_event(
                'work-item:%s:requeued-by:%s' % (item_id, execution_id),
                'work_item.requeued', item_id=item_id, item_key=item['key'],
                execution_id=execution_id, source='control_plane.requeue',
                payload={'reason': reason})

    def guard(self, execution, token):
        if isinstance(token, bool) or not isinstance(token, int):
            raise ValueError('fencing token must be an integer')
        row = self.db.execute('SELECT * FROM executions WHERE id=?', (execution,)).fetchone()
        if row is None or row['token'] != token or row['state'] not in ACTIVE:
            raise ValueError('execution is missing, fenced, or terminal')
        # Every protocol call passes here: the refresh is the round's liveness
        # signal for orphan collapse, not a lease assertion (renew owns that).
        self.db.execute('UPDATE executions SET last_seen_at=? WHERE id=?',
                        (time.time(), execution))
        return dict(row)

    def renew(self, execution, token, ttl=1800):
        """Occupancy renewal (formerly heartbeat): an assertion against steal,
        not a survival requirement — guard no longer checks the clock."""
        self._ttl(ttl)
        with self.transaction():
            self.guard(execution, token)
            self._renew_locked(execution, ttl)
            return self.guard(execution, token)

    def _renew_locked(self, execution, ttl):
        expires_at = time.time() + ttl
        self.db.execute('UPDATE executions SET expires_at=? WHERE id=?', (expires_at, execution))
        self.db.execute('UPDATE leases SET expires_at=? WHERE execution_id=?', (expires_at, execution))

    def finalize_locked(self, execution):
        """Transaction-scoped terminal derivation (D1-D3). Terminal states are
        derived from facts, never declared: a delivered report whose outbox is
        fully SENT (or which requested no publication) proves the round
        delivered its obligations. Returns the resources whose lock files the
        caller must release after commit, or None when the facts do not yet
        prove completion. The report's decision carries the business outcome;
        SUCCEEDED means the protocol obligations were met."""
        if not self.db.in_transaction:
            raise ValueError('finalize_locked requires an open transaction')
        row = self.db.execute('SELECT * FROM executions WHERE id=?', (execution,)).fetchone()
        if row is None or row['state'] not in ACTIVE or not row['result']:
            return None
        if self.db.execute("SELECT 1 FROM outbox WHERE execution_id=? AND state!='SENT'",
                           (execution,)).fetchone():
            return None
        try:
            result = json.loads(row['result'])
            if not isinstance(result, dict):
                raise ValueError('not a mapping')
            if result.get('actions') is not None:
                actions = result['actions']
                if not isinstance(actions, list):
                    return None
                # An empty list is the normal no-publication report shape
                # used by operator rounds. Non-empty actions are the Discover
                # batch protocol and require every child outbox to be SENT.
                for index, action in enumerate(actions):
                    if (not isinstance(action, dict)
                            or action.get('action') != 'create_issue'):
                        return None
                    operation = version([execution, 'report-action', index], {})
                    if not self.db.execute(
                            "SELECT 1 FROM outbox WHERE id=? AND state='SENT'",
                            (operation,)).fetchone():
                        return None
            elif result.get('action') and not self.db.execute(
                    "SELECT 1 FROM outbox WHERE id=? AND state='SENT'",
                    (version([execution, result], {}),)).fetchone():
                return None
        except (ValueError, TypeError):
            # A corrupt result cannot be proven complete; the sweep's
            # conservative cancel path handles it instead.
            return None
        resources = json.loads(self.db.execute('SELECT resources FROM work_items WHERE id=?',
                                               (row['item_id'],)).fetchone()['resources'])
        self.db.execute("UPDATE executions SET state='SUCCEEDED' WHERE id=?", (execution,))
        wait = result.get('waiting_on')
        item_state = 'BLOCKED' if wait else 'SUCCEEDED'
        self.db.execute("UPDATE work_items SET state=? WHERE id=?", (item_state, row['item_id']))
        if wait:
            key = self.db.execute('SELECT key FROM work_items WHERE id=?', (row['item_id'],)).fetchone()['key']
            self.db.execute('''INSERT INTO handler_waits(item_key,execution_id,conditions)
                VALUES (?,?,?) ON CONFLICT(item_key) DO UPDATE SET execution_id=excluded.execution_id,
                conditions=excluded.conditions,approved_at=NULL,was_ready=0,observed_base=NULL''', (key, execution, _json(wait)))
            self.db.execute("UPDATE work_items SET state='CANCELLED' WHERE key=? AND state='READY'", (key,))
            self.event('handler_wait.parked', {'key': key, 'execution': execution, 'conditions': wait})
        self.db.execute('DELETE FROM leases WHERE execution_id=?', (execution,))
        self.event('execution.derived', {'id': execution, 'state': 'SUCCEEDED'})
        item_key = self.db.execute('SELECT key FROM work_items WHERE id=?',
                                   (row['item_id'],)).fetchone()['key']
        self.record_lifecycle_event(
            'execution:%s:finished' % execution, 'execution.finished',
            item_id=row['item_id'], item_key=item_key, execution_id=execution,
            source='control_plane.finalize',
            payload={'execution_state': 'SUCCEEDED',
                     'business_outcome': result.get('decision'),
                     'waiting': bool(wait),
                     'delivery_state': 'WAITING' if wait else 'DELIVERED'})
        return resources

    def clean_source(self, value):
        """Strip our own operation markers from platform facts.

        Only ignore our own known operation markers, not arbitrary external
        text. Reviewer comments are protocol receipts and must not become new
        review input. Issue comments remain source evidence: discover may
        deliberately append a risk finding to an existing Issue.
        """
        markers = ['<!-- code-loop:' + r['id'] + ' -->' for r in self.db.execute(
            "SELECT id FROM outbox WHERE state='SENT' AND action IN ('review_comment','comment_pr')")]

        def own_comment(v):
            # Issue/PR entities also contain body and can legitimately carry
            # our create marker. Only filter comment-shaped objects; deleting
            # an entity would erase its relation and freeze an old input version.
            return (isinstance(v, dict) and 'body' in v and 'number' not in v
                    and 'title' not in v and 'head' not in v
                    and any(m in (v.get('body') or '') for m in markers))

        def clean(v):
            if isinstance(v, list):
                return [clean(x) for x in v if not own_comment(x)]
            if isinstance(v, dict):
                return {k: clean(x) for k, x in v.items()
                        if k not in ('updated_at', 'comments_count', 'review_comments', 'comments_url')}
            return v

        return clean(value)

    def cancel_stale(self, e, item):
        """D6: a round built on superseded input is cancelled by the
        coordinator, not by an agent ritual. Only safe with a clean outbox —
        an unresolved publication keeps the execution and its resources until
        an operator reconciles it."""
        with self.transaction():
            self.guard(e['id'], e['token'])
            if self.db.execute(
                    "SELECT 1 FROM outbox WHERE execution_id=? AND state!='SENT'",
                    (e['id'],)).fetchone():
                raise ValueError('STALE_INPUT: unresolved publication; reconcile first')
            self.db.execute("UPDATE executions SET state='CANCELLED' WHERE id=?", (e['id'],))
            self.db.execute("UPDATE work_items SET state='CANCELLED' WHERE id=?", (item['id'],))
            self.db.execute('DELETE FROM leases WHERE execution_id=?', (e['id'],))
            self.event('execution.stale_cancelled', {'id': e['id'], 'key': item['key']})
            self.record_lifecycle_event(
                'execution:%s:cancelled' % e['id'], 'execution.cancelled',
                item_id=item['id'], item_key=item['key'], execution_id=e['id'],
                source='control_plane.sync', payload={'reason': 'stale_input'})
            resources = json.loads(item['resources'])
        self._release_locks(resources, e['id'], e['token'])

    def derive_terminal(self, execution):
        """Standalone derivation for the sweep, the reconcile tail, and tests."""
        with self.transaction():
            resources = self.finalize_locked(execution)
            row = self.db.execute('SELECT * FROM executions WHERE id=?', (execution,)).fetchone()
        if resources is not None:
            self._release_locks(resources, row['id'], row['token'])
        return dict(row) if resources is not None else None

    def abandon(self, execution, token):
        """Holder-side abandonment: the round never started (or stops before any
        effect), so its lease ends now and the standard sweep derivation closes
        it — CANCELLED + item back to READY + locks released — instead of after
        the full lease. Refused once a publication was attempted: a possibly
        successful external write is never auto-declared failed (operator
        reconcile territory)."""
        with self.transaction():
            self.guard(execution, token)
            if self.db.execute("SELECT 1 FROM outbox WHERE execution_id=? AND state!='SENT'",
                               (execution,)).fetchone():
                raise ValueError('UNFINISHED_PUBLICATION: reconcile before abandoning')
            self.db.execute('UPDATE executions SET expires_at=? WHERE id=?',
                            (time.time() - 1, execution))
            self.event('execution.abandoned', {'id': execution})
        self._sweep_one(execution)
        return execution

    def sweep_expired(self):
        """Reclaim expired executions (claim-time bookkeeping). Clean outbox +
        delivered report -> derived SUCCEEDED (D4); clean outbox without a
        usable report -> CANCELLED with the item re-READY (D5): no publication
        was attempted, so a re-run needs no operator. Unresolved publications
        stay ACTIVE for the operator — a possibly-successful external write is
        never auto-declared failed. Returns the swept execution ids."""
        swept = []
        rows = self.db.execute('''SELECT id FROM executions
            WHERE state IN ('RUNNING','VERIFYING') AND expires_at<=?''',
            (time.time(),)).fetchall()
        for row in rows:
            if self._sweep_one(row['id']):
                swept.append(row['id'])
        return swept

    def collapse_idle(self, idle_seconds):
        """Reclaim silent, publication-clean rounds before their lease lapses
        (claim-time bookkeeping, runs beside sweep_expired). A round that died
        right after claim otherwise holds its slot for the whole lease; the
        liveness signal is last_seen_at (every protocol call refreshes it via
        guard), falling back to created_at for legacy rows. Limbo is spared:
        an execution with an unresolved publication is operator territory no
        matter how silent. idle_seconds <= 0 disables. Returns the collapsed
        execution ids.

        Accepted race: a guard landing in the milliseconds between the shrink
        commit and _sweep_one does not rescue the round — a 2h-silent round
        whose next protocol call finally lands loses it to a fence (terminal
        state) and the item is re-READY for a fresh attempt; by contract the
        silence itself already made the round reclaimable."""
        now = time.time()
        if not idle_seconds or idle_seconds <= 0:
            return []
        threshold = now - idle_seconds
        # Index-friendly window (idx_executions_state_expires +
        # idx_outbox_execution_id): state/expiry bound the scan, and the
        # LIMIT caps any single claim's cleanup work — 100x rows change the
        # cost, not the shape (review MAJOR-2).
        with self.transaction():
            rows = self.db.execute('''SELECT id FROM executions
                WHERE state IN ('RUNNING','VERIFYING') AND expires_at>?
                  AND COALESCE(last_seen_at, created_at)<=?
                  AND NOT EXISTS (SELECT 1 FROM outbox
                                  WHERE execution_id=executions.id AND state!='SENT')
                LIMIT 1000''',
                (now, threshold)).fetchall()
            for row in rows:
                self.db.execute('UPDATE executions SET expires_at=? WHERE id=?',
                                (now, row['id']))
        swept = []
        for row in rows:
            if self._sweep_one(row['id']):
                swept.append(row['id'])
        return swept

    def _sweep_one(self, execution):
        with self.transaction():
            row = self.db.execute('SELECT * FROM executions WHERE id=?', (execution,)).fetchone()
            if row is None or row['state'] not in ACTIVE or row['expires_at'] > time.time():
                return None
            if self.db.execute("SELECT 1 FROM outbox WHERE execution_id=? AND state!='SENT'",
                               (execution,)).fetchone():
                return None  # limbo: operator reconcile territory (red line)
            # D4 vs D5 share finalize_locked as the single completeness oracle:
            # derivable -> SUCCEEDED; otherwise a usable report is absent (or
            # its requested publication never happened) -> CANCELLED + re-run.
            resources = self.finalize_locked(execution)
            if resources is None:
                self.db.execute("UPDATE executions SET state='CANCELLED' WHERE id=?", (execution,))
                self._requeue_or_cancel_item(row['item_id'], execution_id=execution,
                                             reason='expired_without_delivered_report')
                self.db.execute('DELETE FROM leases WHERE execution_id=?', (execution,))
                self.event('execution.swept', {'id': execution, 'state': 'CANCELLED'})
                item_key = self.db.execute('SELECT key FROM work_items WHERE id=?',
                                           (row['item_id'],)).fetchone()['key']
                self.record_lifecycle_event(
                    'execution:%s:cancelled' % execution, 'execution.cancelled',
                    item_id=row['item_id'], item_key=item_key, execution_id=execution,
                    source='control_plane.sweep',
                    payload={'reason': 'expired_without_delivered_report'})
                resources = json.loads(self.db.execute('SELECT resources FROM work_items WHERE id=?',
                                                       (row['item_id'],)).fetchone()['resources'])
        self._release_locks(resources, execution, row['token'])
        return execution

    def reconcile(self, operation, receipt):
        """Record an operator-confirmed remote receipt without retrying a write."""
        if not isinstance(receipt, dict) or not receipt:
            raise ValueError('REMOTE_RECEIPT_REQUIRED')
        with self.transaction():
            row = self.db.execute('SELECT * FROM outbox WHERE id=?', (operation,)).fetchone()
            if row is None or row['state'] == 'SENT':
                raise ValueError('OUTBOX_NOT_RECONCILABLE')
            self.db.execute("UPDATE outbox SET state='SENT',receipt=? WHERE id=?",
                            (_json(receipt), operation))
            self.event('publication.reconciled', {'operation': operation})
            resources = self.finalize_locked(row['execution_id'])
        if resources is not None:
            execution = self.db.execute('SELECT * FROM executions WHERE id=?',
                                        (row['execution_id'],)).fetchone()
            self._release_locks(resources, execution['id'], execution['token'])
        return dict(self.db.execute('SELECT * FROM outbox WHERE id=?', (operation,)).fetchone())

    def add_evidence(self, execution, token, kind, payload):
        with self.transaction():
            self.guard(execution, token)
            evidence_id = uuid.uuid4().hex
            self.db.execute('INSERT INTO evidence VALUES (?,?,?,?,?)',
                            (evidence_id, execution, kind, _json(payload), time.time()))
            self.event('evidence.added', {'id': evidence_id, 'execution_id': execution, 'kind': kind})
            return dict(self.db.execute('SELECT * FROM evidence WHERE id=?', (evidence_id,)).fetchone())

    def evidence(self, execution, kind=None):
        query = 'SELECT * FROM evidence WHERE execution_id=?'
        args = [execution]
        if kind is not None:
            query += ' AND kind=?'
            args.append(kind)
        return [dict(row) for row in self.db.execute(query + ' ORDER BY created_at,id', args)]

    def status(self):
        return {
            'items': {row['state']: row['n'] for row in self.db.execute(
                'SELECT state,COUNT(*) AS n FROM work_items GROUP BY state')},
            'executions': {row['state']: row['n'] for row in self.db.execute(
                'SELECT state,COUNT(*) AS n FROM executions GROUP BY state')},
            'expired_executions': self.db.execute(
                "SELECT COUNT(*) FROM executions WHERE state IN ('RUNNING','VERIFYING') AND expires_at<=?",
                (time.time(),)).fetchone()[0],
            'outbox': {row['state']: row['n'] for row in self.db.execute(
                'SELECT state,COUNT(*) AS n FROM outbox GROUP BY state')},
        }
