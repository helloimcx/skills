"""Durable follow-up checks for mitigations that still need observation.

Action receipts say an operation ran; these records say whether the signal
actually cleared. Checks are local, read-only probes and live in the same
SQLite store as Operator rounds so a process restart does not lose them.
"""
import hashlib
import json
import time

from .config import DEFAULTS

RECOVERABLE_VERBS = frozenset(('collect_refresh', 'command_resend',
                               'wal_checkpoint'))
TERMINAL = frozenset(('RECOVERED', 'ANOMALY_DISAPPEARED', 'UNRESOLVED'))


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def _policy(policy=None):
    values = dict(DEFAULTS)
    values.update(policy or {})
    initial = values['recovery_initial_backoff_seconds']
    maximum = values['recovery_max_backoff_seconds']
    attempts = values['recovery_max_attempts']
    deadline = values['recovery_deadline_seconds']
    if (any(isinstance(v, bool) or not isinstance(v, int) or v <= 0
            for v in (initial, maximum, attempts, deadline))
            or maximum < initial or deadline < initial):
        raise ValueError('OPERATOR_RECOVERY_POLICY_INVALID')
    return {'initial': initial, 'maximum': maximum, 'attempts': attempts,
            'deadline': deadline}


def install_schema(store):
    """Create the recovery ledger on both new and existing Operator stores."""
    store.db.executescript('''
        CREATE TABLE IF NOT EXISTS recovery_checks (
            id TEXT PRIMARY KEY,
            execution_id TEXT NOT NULL REFERENCES executions(id),
            action_index INTEGER NOT NULL,
            incident_key TEXT NOT NULL,
            incident TEXT NOT NULL,
            verb TEXT NOT NULL,
            target TEXT NOT NULL DEFAULT '',
            detail TEXT NOT NULL DEFAULT '',
            receipt TEXT NOT NULL,
            acted_at REAL NOT NULL,
            attempt_count INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL,
            next_check_at REAL NOT NULL,
            deadline_at REAL NOT NULL,
            initial_backoff REAL NOT NULL,
            max_backoff REAL NOT NULL,
            state TEXT NOT NULL DEFAULT 'PENDING',
            last_evidence TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            UNIQUE(execution_id, action_index)
        );
        CREATE INDEX IF NOT EXISTS idx_recovery_due
            ON recovery_checks(state, next_check_at);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_recovery_active_incident_verb
            ON recovery_checks(incident_key, verb) WHERE state='PENDING';
    ''')


def plan_report(store, execution, result, policy=None, now=None):
    """Build checks for a MITIGATED_WATCHING report from its audited actions."""
    if result.get('outcome') != 'MITIGATED_WATCHING':
        return []
    settings = _policy(policy)
    now = time.time() if now is None else float(now)
    row = store.db.execute(
        '''SELECT i.key, i.payload FROM executions e
           JOIN work_items i ON i.id=e.item_id WHERE e.id=?''',
        (execution,)).fetchone()
    if row is None:
        raise ValueError('OPERATOR_RECOVERY_EXECUTION_UNKNOWN')
    incident = json.loads(row['payload'])
    incident_key = row['key']
    events = store.db.execute(
        "SELECT payload,created_at FROM events WHERE kind='operator.act' "
        "AND payload LIKE ? ORDER BY id",
        ('%%"execution":"%s"%%' % execution,)).fetchall()
    audited = []
    for event in events:
        payload = json.loads(event['payload'])
        if payload.get('execution') == execution:
            audited.append((payload, event['created_at']))

    used = set()
    plans = []
    for index, action in enumerate(result.get('actions') or []):
        if not isinstance(action, dict):
            raise ValueError('OPERATOR_RECOVERY_ACTION_INVALID')
        verb = action.get('verb')
        if verb not in RECOVERABLE_VERBS:
            raise ValueError('OPERATOR_RECOVERY_ACTION_UNSUPPORTED: %s' % verb)
        target = action.get('target') or ''
        detail = action.get('detail') or ''
        match = next(((event, acted_at) for position, (event, acted_at)
                      in enumerate(audited)
                      if position not in used and event.get('verb') == verb
                      and event.get('target', '') == target
                      and event.get('detail', '') == detail), None)
        if match is None:
            raise ValueError('OPERATOR_RECOVERY_ACTION_NOT_AUDITED: %s' % verb)
        position = next(position for position, pair in enumerate(audited)
                        if pair == match and position not in used)
        used.add(position)
        action_event, acted_at = match
        check_id = hashlib.sha256(
            ('%s:%s:%s' % (execution, index, incident_key)).encode('utf-8')
        ).hexdigest()[:32]
        plans.append({
            'id': check_id, 'execution_id': execution, 'action_index': index,
            'incident_key': incident_key, 'incident': incident,
            'verb': verb, 'target': target, 'detail': detail,
            'receipt': action_event.get('receipt') or {}, 'acted_at': acted_at,
            'attempt_count': 0, 'max_attempts': settings['attempts'],
            'next_check_at': now + settings['initial'],
            'deadline_at': now + settings['deadline'],
            'initial_backoff': settings['initial'],
            'max_backoff': settings['maximum'], 'state': 'PENDING',
            'last_evidence': {}, 'created_at': now, 'updated_at': now,
        })
    if not plans:
        raise ValueError('OPERATOR_RECOVERY_ACTION_REQUIRED')
    return plans


def persist_plans(store, plans):
    """Insert plans idempotently; caller may include this in report's tx."""
    created = 0
    for plan in plans:
        cursor = store.db.execute(
            '''INSERT OR IGNORE INTO recovery_checks
               (id,execution_id,action_index,incident_key,incident,verb,target,detail,
                receipt,acted_at,attempt_count,max_attempts,next_check_at,deadline_at,
                initial_backoff,max_backoff,state,last_evidence,created_at,updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (plan['id'], plan['execution_id'], plan['action_index'],
             plan['incident_key'], _json(plan['incident']), plan['verb'],
             plan['target'], plan['detail'], _json(plan['receipt']),
             plan['acted_at'], plan['attempt_count'], plan['max_attempts'],
             plan['next_check_at'], plan['deadline_at'],
             plan['initial_backoff'], plan['max_backoff'], plan['state'],
             _json(plan['last_evidence']), plan['created_at'], plan['updated_at']))
        created += cursor.rowcount
        if cursor.rowcount:
            store.event('operator.recovery_scheduled', {
                'id': plan['id'], 'execution': plan['execution_id'],
                'incident_key': plan['incident_key'], 'verb': plan['verb'],
                'next_check_at': plan['next_check_at'],
                'deadline_at': plan['deadline_at']})
    return created


def checks(store, *, state=None, limit=100):
    if state is not None and state not in ('PENDING',) + tuple(TERMINAL):
        raise ValueError('OPERATOR_RECOVERY_STATE_INVALID')
    if state:
        rows = store.db.execute(
            'SELECT * FROM recovery_checks WHERE state=? '
            'ORDER BY next_check_at,id LIMIT ?', (state, limit)).fetchall()
    else:
        rows = store.db.execute(
            "SELECT * FROM recovery_checks ORDER BY "
            "CASE WHEN state='PENDING' THEN 0 ELSE 1 END,updated_at DESC,id LIMIT ?",
            (limit,)).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        for key in ('incident', 'receipt', 'last_evidence'):
            item[key] = json.loads(item[key])
        result.append(item)
    return result


def run_due(store, checker, now=None, limit=50):
    """Run due read-only probes; persist evidence, bounded retries and escalation."""
    now = time.time() if now is None else float(now)
    rows = store.db.execute(
        "SELECT * FROM recovery_checks WHERE state='PENDING' AND next_check_at<=? "
        'ORDER BY next_check_at,id LIMIT ?', (now, limit)).fetchall()
    handled = 0
    for raw in rows:
        row = dict(raw)
        for key in ('incident', 'receipt'):
            if isinstance(row[key], str):
                row[key] = json.loads(row[key])
        try:
            outcome = checker(row)
            if not isinstance(outcome, dict) or outcome.get('state') not in (
                    'PENDING', 'RECOVERED', 'ANOMALY_DISAPPEARED'):
                raise ValueError('OPERATOR_RECOVERY_PROBE_INVALID')
            evidence = outcome.get('evidence') or {}
        except Exception as exc:
            outcome = {'state': 'PENDING'}
            evidence = {'probe_error': '%s: %s' % (type(exc).__name__, exc)}
        attempt = row['attempt_count'] + 1
        state = outcome['state']
        final = state in ('RECOVERED', 'ANOMALY_DISAPPEARED')
        if not final and (attempt >= row['max_attempts'] or now >= row['deadline_at']):
            state = 'UNRESOLVED'
            final = True
        with store.transaction():
            updated = store.db.execute(
                '''UPDATE recovery_checks SET attempt_count=?,state=?,last_evidence=?,
                   next_check_at=?,updated_at=? WHERE id=? AND state='PENDING' ''',
                (attempt, state, _json(evidence),
                 now if final else min(
                     row['deadline_at'], now + min(
                         row['max_backoff'], row['initial_backoff'] * (2 ** (attempt - 1)))),
                 now, row['id']))
            if not updated.rowcount:
                continue
            store.event('operator.recovery_checked', {
                'id': row['id'], 'execution': row['execution_id'],
                'incident_key': row['incident_key'], 'verb': row['verb'],
                'attempt': attempt, 'state': state, 'evidence': evidence})
            if state == 'UNRESOLVED':
                # Stable key/version makes the escalation exactly-once across a
                # crash between the ledger update and a later consumer pass.
                from . import store as op_store
                op_store.put_signal(
                    store, source='recovery', kind='recovery_unresolved',
                    key=row['id'], version=row['id'], severity='high',
                    org_repo=row['incident'].get('org_repo', ''),
                    payload={'recovery_id': row['id'],
                             'source_execution': row['execution_id'],
                             'incident_key': row['incident_key'],
                             'verb': row['verb'], 'target': row['target'],
                             'attempt_count': attempt, 'evidence': evidence},
                    now=now)
        handled += 1
    return handled
