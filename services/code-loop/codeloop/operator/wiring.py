"""Serve-side operator assembly (wired in scripts/cp_server.py cmd_serve).

Everything here honors the two hard rules from the spec: the evaluation point
is the fact-production point (event sink on Store.event, alert hook on
push_new_alerts, watchdog cursor on collect) and there is no scan thread —
the consumer drains what is pushed into its queue, and its only periodic
action is offering its OWN pending commands to the dispatcher (the ledger
floor), never re-deriving anyone else's state.
"""
import json
import queue
import re
import shutil
import threading
import time
from pathlib import Path

from ..cp.store import Store
from . import face, ingest as op_ingest, store as op_store

DRAIN_TIMEOUT_SECONDS = 30.0
# The same org__repo shape the coordinator's registry enforces (server.py) —
# re-checked here because the target string is session-controlled and is used
# to build `projects_root/key/state` (review MAJOR-3: no whitespace, no '/',
# no '..', no absolute path → no path traversal into arbitrary directories).
_PROJECT_KEY_RE = re.compile(r'[A-Za-z0-9_.\-]+__[A-Za-z0-9_.\-]+')


def make_event_sink(op_cfg, feed):
    """Store.event on_event callback: enqueue matching kinds only. Runs inside
    the writer's transaction — a wakeup only, never ingesting an uncommitted
    event or performing I/O."""
    kinds = tuple(op_cfg['event_kinds'])

    def sink(kind, payload):
        if kind.startswith(face.SELF_PREFIX):
            return
        if kind in kinds or kind.startswith('exam.'):
            feed.put(('operator.cp.wakeup', {
                'project': (payload or {}).get('project')}, time.time()))

    return sink


def _ingest_event_safely(op_store, op_cfg, event, dispatcher, home=None):
    """Process one event already removed from the feed through the ingest gate."""
    kind, payload, _ = event
    payload = payload or {}
    if kind in ('worker.task.wakeup', 'operator.cp.wakeup'):
        # CP and task results live in durable event logs. Callbacks only wake
        # this consumer; ordered replay owns ingestion and cursor movement.
        return True
    event_id = payload.get('event_id')
    project = payload.get('project', '')
    if kind in ('worker.task.succeeded', 'worker.task.failed'):
        machine_id = payload.get('machine_id')
        try:
            task_event_id = int(event_id) if event_id is not None else None
        except (TypeError, ValueError):
            task_event_id = None
        if (machine_id and task_event_id is not None
                and task_event_id <= _worker_task_event_cursor(op_store, machine_id)):
            return True
    try:
        decision = op_ingest.ingest_event(
            op_store, op_cfg, kind, payload, project=project,
            dispatcher=dispatcher, event_id=event_id, home=home)
        if decision.get('decision') == 'fired' and not decision.get('task'):
            dispatcher.dispatch_operator()
    except Exception as exc:
        print('codeloop: operator ingest failed for %s: %s' % (kind, exc),
              flush=True)
        return False
    if kind in ('worker.task.succeeded', 'worker.task.failed'):
        if payload.get('machine_id') and event_id is not None:
            _advance_worker_task_event_cursor(
                op_store, payload['machine_id'], event_id)
    elif event_id is not None and project:
        _advance_event_cursor(op_store, project, event_id)
    return True


def ingest_event_safely(op_store, op_cfg, feed, dispatcher, home=None):
    """Drain one queued event through the gate; fired → dispatch now. A gate
    failure is logged and dropped loudly — the sink must never break CP."""
    try:
        event = feed.get_nowait()
    except queue.Empty:
        return False
    return _ingest_event_safely(op_store, op_cfg, event, dispatcher, home=home)


def _event_cursor_key(project):
    return 'operator_cp_event_cursor:' + project


def _meta_set(store, key, value):
    store.db.execute('INSERT INTO meta (key,value) VALUES (?,?) '
                     'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                     (key, str(value)))


def _event_cursor(store, project, default=0):
    row = store.db.execute('SELECT value FROM meta WHERE key=?',
                           (_event_cursor_key(project),)).fetchone()
    if row is None:
        return default
    try:
        return max(0, int(row['value']))
    except (TypeError, ValueError):
        return default


def _advance_event_cursor(store, project, event_id):
    try:
        event_id = int(event_id)
    except (TypeError, ValueError):
        return
    current = _event_cursor(store, project)
    if event_id <= current:
        return
    _meta_set(store, _event_cursor_key(project), event_id)


def _worker_task_cursor_key(machine_id):
    return 'operator_worker_task_cursor:' + machine_id


def _worker_task_event_cursor(store, machine_id, default=0):
    row = store.db.execute('SELECT value FROM meta WHERE key=?',
                           (_worker_task_cursor_key(machine_id),)).fetchone()
    if row is None:
        return default
    try:
        return max(0, int(row['value']))
    except (TypeError, ValueError):
        return default


def _advance_worker_task_event_cursor(store, machine_id, event_id):
    try:
        event_id = int(event_id)
    except (TypeError, ValueError):
        return
    if event_id > _worker_task_event_cursor(store, machine_id):
        _meta_set(store, _worker_task_cursor_key(machine_id), event_id)


def _initialize_event_cursors(store, coordinator):
    """Start at each project's current tail once, then replay from there.

    This avoids backfilling old project events when Operator is first enabled.
    Events committed after the cursor snapshot are delivered through the sink
    queue and remain above the persisted cursor for restart recovery.
    """
    for project in coordinator.exposed_keys():
        if store.db.execute('SELECT 1 FROM meta WHERE key=?',
                            (_event_cursor_key(project),)).fetchone():
            continue
        service = None
        try:
            service = coordinator.service_for(project)
            _meta_set(store, _event_cursor_key(project),
                      service.store.latest_event_id())
        except Exception as exc:
            print('codeloop: operator event cursor init failed for %s: %s'
                  % (project, exc), flush=True)
        finally:
            if service is not None:
                service.store.db.close()


def _initialize_worker_task_cursors(store, coordinator):
    registry = None
    try:
        registry = coordinator.registry()
        for machine in registry.list_machines():
            machine_id = machine['id']
            if store.db.execute('SELECT 1 FROM meta WHERE key=?',
                                (_worker_task_cursor_key(machine_id),)).fetchone():
                continue
            row = registry.db.execute(
                'SELECT coalesce(max(id),0) FROM worker_task_events WHERE machine_id=?',
                (machine_id,)).fetchone()
            _meta_set(store, _worker_task_cursor_key(machine_id), row[0] or 0)
    except Exception as exc:
        print('codeloop: operator worker task cursor init failed: %s' % exc,
              flush=True)
    finally:
        if registry is not None:
            registry.close()


def _replay_worker_task_events(op_store_conn, op_cfg, coordinator,
                               dispatcher, home=None, page_size=500):
    registry = None
    processed = 0
    try:
        registry = coordinator.registry()
        machines = registry.list_machines()
        for machine in machines:
            machine_id = machine['id']
            while True:
                cursor = _worker_task_event_cursor(op_store_conn, machine_id)
                events = registry.worker_tasks.events_after(
                    machine_id, cursor, limit=page_size)
                if not events:
                    break
                for row in events:
                    payload = dict(row['payload'] or {}, event_id=row['id'],
                                   machine_id=machine_id)
                    if not _ingest_event_safely(
                            op_store_conn, op_cfg,
                            (row['kind'], payload, row['created_at']),
                            dispatcher, home=home):
                        return processed
                    processed += 1
    except Exception as exc:
        print('codeloop: operator worker task event replay failed: %s' % exc,
              flush=True)
    finally:
        if registry is not None:
            registry.close()
    return processed


def _replay_cp_events(op_store_conn, op_cfg, coordinator, dispatcher, home=None,
                      page_size=500):
    """Drain project event rows after durable per-project cursors."""
    processed = 0
    for project in coordinator.exposed_keys():
        service = None
        try:
            service = coordinator.service_for(project)
            while True:
                cursor = _event_cursor(op_store_conn, project)
                events = service.store.events_after(cursor, limit=page_size)
                if not events:
                    break
                for row in events:
                    payload = dict(row['payload'] or {}, project=project,
                                   event_id=row['id'])
                    if not _ingest_event_safely(
                            op_store_conn, op_cfg,
                            (row['kind'], payload, row['created_at']),
                            dispatcher, home=home):
                        return processed
                    processed += 1
        except Exception as exc:
            print('codeloop: operator event replay failed for %s: %s'
                  % (project, exc), flush=True)
        finally:
            if service is not None:
                service.store.db.close()
    return processed


def _github(args):
    """One gh CLI invocation (machine-local deploy; the CLI carries its
    own auth). Raises a domain code on any failure."""
    import subprocess
    exe = shutil.which('gh')
    if exe is None:
        raise ValueError('OPERATOR_GITHUB_MISSING: gh CLI not on PATH')
    try:
        done = subprocess.run([exe] + args, capture_output=True, text=True,
                              encoding='utf-8', errors='replace', timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError('OPERATOR_GITHUB_FAILED: %s' % exc) from None
    if done.returncode != 0:
        raise ValueError('OPERATOR_GITHUB_FAILED: %s' % (done.stderr or done.stdout))
    return {'ok': True, 'output': (done.stdout or '')[-400:]}


def _gitea(args):
    """One gitea CLI invocation (machine-local deploy; the CLI carries its
    own auth). Raises a domain code on any failure."""
    import subprocess
    exe = shutil.which('gitea')
    if exe is None:
        raise ValueError('OPERATOR_GITEA_MISSING: gitea CLI not on PATH')
    try:
        done = subprocess.run([exe] + args, capture_output=True, text=True,
                              encoding='utf-8', errors='replace', timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError('OPERATOR_GITEA_FAILED: %s' % exc) from None
    if done.returncode != 0:
        raise ValueError('OPERATOR_GITEA_FAILED: %s' % (done.stderr or done.stdout))
    return {'ok': True, 'output': (done.stdout or '')[-400:]}


def _wal_checkpoint(db_path):
    """PRAGMA wal_checkpoint(TRUNCATE) on the dashboard SQLite in place
    (issue #303). Low-risk maintenance: the serve process may keep its WAL
    connection open — SQLite serializes, reports busy, or truncates; we only
    report the outcome, never kill anything. A db that is not on WAL journal
    mode is a no-op (returned pages stay 0); busy means another writer is
    mid-transaction and the operator should retry later."""
    import sqlite3
    if not db_path or not Path(db_path).exists():
        raise ValueError('OPERATOR_TARGET_INVALID: wal_checkpoint needs a real '
                         'dashboard sqlite path (db=%r)' % db_path)
    conn = sqlite3.connect(str(db_path))
    try:
        busy, log, checkpointed = conn.execute(
            'PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        return {'ok': True, 'busy': busy, 'log': log,
                'checkpointed': checkpointed}
    finally:
        conn.close()


def make_recovery_checker(projects_root, dash_db_path, alert_config=None):
    """Build bounded probes for the three L1 mitigation verbs."""
    projects_root = Path(projects_root)
    dash_db_path = Path(dash_db_path) if dash_db_path else None

    def check(row):
        from ..dash import health as dash_health
        incident = row['incident'] if isinstance(row['incident'], dict) else json.loads(row['incident'])
        receipt = row['receipt'] if isinstance(row['receipt'], dict) else json.loads(row['receipt'])
        acted_at = float(row['acted_at'])
        now = time.time()
        if row['verb'] == 'collect_refresh':
            if dash_db_path is None or not dash_db_path.is_file():
                return {'state': 'PENDING', 'evidence': {'dashboard_db': 'missing'}}
            from ..dash import store as dash_store
            db = dash_store.connect_readonly(dash_db_path)
            try:
                project = db.execute(
                    'SELECT last_ok_collect_at FROM projects WHERE org_repo=?',
                    (incident.get('org_repo', ''),)).fetchone()
                if project is None or project['last_ok_collect_at'] is None:
                    return {'state': 'PENDING', 'evidence': {'fresh_collect': False}}
                fresh = float(project['last_ok_collect_at']) > acted_at
                if not fresh:
                    return {'state': 'PENDING', 'evidence': {
                        'fresh_collect': False,
                        'last_ok_collect_at': project['last_ok_collect_at']}}
                active = dash_health.alerts(db, now=now, config=alert_config)
                rule = incident.get('kind')
                key = incident.get('key')
                org_repo = incident.get('org_repo', '')
                matching = [a for a in active if a.get('rule') == rule
                            and a.get('org_repo', '') == org_repo
                            and (not key or a.get('key') == key)]
                return {'state': 'PENDING' if matching else 'ANOMALY_DISAPPEARED',
                        'evidence': {'fresh_collect': True,
                                     'last_ok_collect_at': project['last_ok_collect_at'],
                                     'matching_alerts': len(matching)}}
            finally:
                db.close()
        if row['verb'] == 'command_resend':
            action, number, key = (row.get('target', '').split(':') + ['', ''])[:3]
            if (action not in ('review_round', 'repair_round') or not number
                    or not _PROJECT_KEY_RE.fullmatch(key)):
                return {'state': 'PENDING', 'evidence': {'target': 'invalid'}}
            command_id = receipt.get('command')
            if isinstance(command_id, bool) or not isinstance(command_id, int):
                return {'state': 'PENDING', 'evidence': {'command_id': command_id}}
            db_path = projects_root / key / 'state' / 'control-plane.sqlite'
            if not db_path.is_file():
                return {'state': 'PENDING', 'evidence': {'command_db': 'missing'}}
            import sqlite3
            db = sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)
            db.row_factory = sqlite3.Row
            try:
                command = db.execute('SELECT state,execution,fail_reason FROM commands '
                                     'WHERE id=?', (command_id,)).fetchone()
                if command is None:
                    return {'state': 'PENDING', 'evidence': {'command': 'missing'}}
                state = command['state']
                return {'state': 'RECOVERED' if state == 'SPAWNED' else 'PENDING',
                        'evidence': {'command_id': command_id, 'state': state,
                                     'execution': command['execution'],
                                     'fail_reason': command['fail_reason']}}
            finally:
                db.close()
        if row['verb'] == 'wal_checkpoint':
            path = Path(row.get('target') or dash_db_path or '')
            if not str(path) or not path.is_file():
                return {'state': 'PENDING', 'evidence': {'database': 'missing'}}
            import sqlite3
            # PASSIVE may advance a checkpoint, but never blocks writers or
            # truncates a live WAL; it is the bounded health probe for the
            # earlier TRUNCATE action.
            db = sqlite3.connect(str(path), timeout=5.0)
            try:
                busy, log, checkpointed = db.execute(
                    'PRAGMA wal_checkpoint(PASSIVE)').fetchone()
                recovered = busy == 0 and log == checkpointed
                return {'state': 'RECOVERED' if recovered else 'PENDING',
                        'evidence': {'busy': busy, 'log': log,
                                     'checkpointed': checkpointed}}
            finally:
                db.close()
        return {'state': 'PENDING', 'evidence': {'verb': 'unsupported'}}
    return check


def make_executor(projects_root, dispatcher, refresh_fn, dash_db=None):
    """Serve-side executors for the wired L1 verbs. collect_refresh reuses the
    same refresh closure the dashboard's 采集 button uses; command_resend
    enqueues on the project's own command ledger (idempotent while live) and
    nudges the dispatcher for that project only; wal_checkpoint TRUNCATEs the
    dashboard SQLite WAL in place (serve keeps running — checkpoint is
    cooperative and safe under concurrency); the gitea verbs write through
    the machine's gitea CLI. Target formats (see references/operator.md):
    create/escalate '<org__repo>:<title>' with detail=body; comment
    '<org__repo>:<issue#>' with detail=body; wal_checkpoint '<db path>' or
    '' to use the wired dash_db (passed from cp_server assembly)."""
    projects_root = Path(projects_root)

    def execute(verb, target, detail=''):
        if verb == 'collect_refresh':
            summary = refresh_fn()
            return {'ok': True, 'summary': summary}
        if verb == 'wal_checkpoint':
            return _wal_checkpoint(target or dash_db)
        if verb == 'command_resend':
            # target: "<review_round|repair_round>:<number>:<org__repo>"
            action, number, key = (target.split(':') + ['', ''])[:3]
            if action not in ('review_round', 'repair_round') or not number:
                raise ValueError('OPERATOR_TARGET_INVALID: %r' % target)
            if not _PROJECT_KEY_RE.fullmatch(key):
                # Review MAJOR-3: key builds `projects_root/key/state` — only
                # the registry's org__repo shape may reach the filesystem.
                raise ValueError('OPERATOR_TARGET_INVALID: %r (bad org__repo)'
                                 % target)
            state = projects_root / key / 'state'
            project = Store(state)
            try:
                row, created = project.enqueue_command(action, int(number))
                dispatched = dispatcher.dispatch(keys=[key]) if created else 0
                return {'ok': True, 'created': created, 'command': row['id'],
                        'dispatched': dispatched}
            finally:
                project.db.close()
        if verb in ('github_create_issue', 'github_comment_issue', 'gitea_create_issue', 'escalate_human', 'gitea_comment_issue'):
            is_github = verb.startswith('github_') or (verb == 'escalate_human' and shutil.which('gh') is not None)
            cli_name = 'gh' if is_github else 'gitea'
            if shutil.which(cli_name) is None:
                raise ValueError('OPERATOR_VERB_NOT_WIRED: %s (%s CLI not on PATH)' % (verb, cli_name))
            repo, _, rest = (target or '').partition(':')
            if not repo or not rest:
                raise ValueError('OPERATOR_TARGET_INVALID: %r (want <org__repo>:<title|#issue>)' % target)
            cli_repo = repo.replace('__', '/')
            if verb in ('github_comment_issue', 'gitea_comment_issue'):
                if is_github:
                    return _github(['issue', 'comment', rest.strip(), '--repo', cli_repo, '--body', detail or ''])
                return _gitea(['comment', rest.strip(), '--repo', cli_repo, '-b', detail or ''])
            title = rest.strip()
            if verb == 'escalate_human' and not title.startswith('[❓needs-human]'):
                title = '[❓needs-human] ' + title
            if is_github:
                return _github(['issue', 'create', '--repo', cli_repo, '--title', title, '--body', detail or title])
            return _gitea(['issue', 'create', '--repo', cli_repo, '-t', title, '-b', detail or title])
        raise ValueError('OPERATOR_VERB_NOT_WIRED: %s' % verb)

    return execute


def make_manual_trigger(op_store_conn, op_cfg, dispatcher, home=None):
    """POST /api/operator/trigger closure: a manual signal bypasses cooldown
    and cap, keeps single-live-round dedup, and dispatches in the same call.

    Signature is the shared trigger contract the serve POST block calls
    (project, number, agent, model) plus the optional manual note —
    must stay in lockstep with dash/serve.py trigger_paths, or every
    click 502s (review MAJOR)."""

    def trigger(project, number, agent, model, note=''):
        payload = {'project': project or '', 'number': number,
                   'agent': agent, 'model': model}
        if note:
            # manual-dialog note rides the signal payload; the ledger
            # serialization (serve /api/operator) renders signal.note.
            payload['note'] = note
        decision = op_ingest.check_and_record(
            op_store_conn, op_cfg, source='manual', kind='manual',
            key='manual|%d' % int(time.time() * 1000),
            payload=payload, org_repo=project or '', severity='mid',
            manual=True, home=home)
        if decision.get('decision') == 'fired' and dispatcher is not None:
            dispatcher.dispatch_operator()
        return {'ok': decision.get('decision') == 'fired',
                'decision': decision.get('decision'),
                'id': ('operator:%s' % decision['item']['id'])
                if decision.get('item') else None}

    return trigger


def make_options(op_cfg, dispatcher):
    """GET /api/operator/options: machine defaults + serve-host spawn options.
    serve-host is the honest scope for operator rounds (they always run here).
    The response carries the shared ``ok`` envelope the front-end's
    openTriggerDialog contract requires (issue #301 defect 1: without it the
    dialog's ``if (!resp.ok || !data.ok)`` always threw and the agent list
    never rendered)."""
    from ..agent_runners import cards

    def options():
        return {'ok': True,
                'enabled': bool(op_cfg and op_cfg['enabled']),
                'default_agent': (op_cfg or {}).get('agent'),
                'default_model': (op_cfg or {}).get('model'),
                'agents': cards(),
                'scope': {'kind': 'serve-host'}}

    return options


def start_consumer(op_store_conn, op_cfg, dispatcher, watchdog_log, dash_db=None,
                   home=None, floor=300.0, recovery_checker=None):
    """The operator consumer: event-driven drain, plus the ledger floor —
    a periodic offer of the operator store's own pending commands and a
    watchdog-cursor ingest. No state is re-derived anywhere."""
    feed = queue.Queue()
    coordinator_sink = make_event_sink(op_cfg, feed)
    coordinator = getattr(dispatcher, 'coordinator', None)
    if coordinator is not None:
        _initialize_event_cursors(op_store_conn, coordinator)
        _initialize_worker_task_cursors(op_store_conn, coordinator)
        # Install before starting the replay loop so every later event is
        # either queued immediately or found past the durable cursor.
        coordinator.event_sink = coordinator_sink
        coordinator.worker_task_sink = lambda _kind, payload: feed.put(
            ('worker.task.wakeup', {
                'machine_id': (payload or {}).get('machine_id')}, time.time()))

    def loop():
        while True:
            if coordinator is not None:
                _replay_cp_events(op_store_conn, op_cfg, coordinator,
                                  dispatcher, home=home)
                _replay_worker_task_events(op_store_conn, op_cfg, coordinator,
                                           dispatcher, home=home)
            served = True
            while served:
                served = ingest_event_safely(op_store_conn, op_cfg, feed,
                                             dispatcher, home=home)
            try:
                # issue #302 defect 3 (review): the operator store is fed by
                # the raw CommandStore (dispatch_operator lists PENDING without
                # a sweep), so a command stuck CLAIMED (worker died mid-
                # dispatch, never acked SPAWNED/FAILED) stays CLAIMED forever
                # and the drain below sees it as "live". Sweep first to requeue
                # stale claims (→PENDING, dispatchable again) or FAILED them
                # (→ drainable), then offer commands.
                op_store_conn.sweep_commands()
            except Exception as exc:
                print('codeloop: operator command sweep failed: %s' % exc, flush=True)
            try:
                # 2026-10-15 复盘: RUNNING items whose executions are all
                # terminal (pre-#302 PROCESS_DIED vintage) wedge the signal
                # key forever — re-fires die on UNIQUE(leases.resource). The
                # floor is the only path that heals the leftover.
                op_store.recycle_wedged_rounds(op_store_conn)
            except Exception as exc:
                print('codeloop: operator wedged-round recycle failed: %s' % exc,
                      flush=True)
            try:
                dispatcher.dispatch_operator()
            except Exception as exc:
                print('codeloop: operator dispatch failed: %s' % exc, flush=True)
            try:
                # issue #302 defect 3: the ledger floor also reoffers READY
                # operator items whose command was never live (dispatch fail /
                # cap truncation) — otherwise a stuck READY mutely blocks the
                # same signal key (active_signal → skipped_active).
                op_store.drain_obsolete_readys(op_store_conn, floor)
            except Exception as exc:
                print('codeloop: operator drain failed: %s' % exc, flush=True)
            try:
                op_ingest.ingest_watchdog(op_store_conn, op_cfg, watchdog_log,
                                          db=dash_db, home=home)
            except Exception as exc:
                print('codeloop: operator watchdog ingest failed: %s' % exc,
                      flush=True)
            if recovery_checker is not None:
                try:
                    from . import recovery
                    recovery.run_due(op_store_conn, recovery_checker)
                except Exception as exc:
                    print('codeloop: operator recovery check failed: %s' % exc,
                          flush=True)
            try:
                # The blocking read removes the event from Queue. Process it
                # here instead of discarding it and leaving nothing for the
                # next non-blocking drain above.
                event = feed.get(timeout=DRAIN_TIMEOUT_SECONDS)
            except queue.Empty:
                pass
            else:
                _ingest_event_safely(op_store_conn, op_cfg, event, dispatcher,
                                     home=home)

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    return coordinator_sink, feed
