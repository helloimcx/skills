"""Operator face: claim/act/report semantics over the machine-level store.

The session-side contract (scripts/operator.py is the stable CLI the prompt
names): acts are whitelist-routed here and audited as ``operator.act`` events
bound to the live round's fencing token; the terminal report is structurally
validated (outcome enum, verb whitelist, act-audit reconciliation, signal
identity) before the round may finalize. Unwired verbs fail honestly at act
time — a session falls back to ESCALATED_HUMAN rather than pretending.

PR2 wiring: ``no_op`` and ``sweep_expired`` execute here; the remaining L1
verbs are declared but fail with OPERATOR_VERB_NOT_WIRED until their serve
side lands (PR3 wires collect_refresh/command_resend, gitea writes follow the
project-credential face). Merge/deploy/restart/delete have no verb at all —
they are WAIT_HUMAN territory by construction.
"""
import json
import math
import time

from . import store as op_store

REPORT_SCHEMA_VERSION = 2
MAX_EVIDENCE_AGE_SECONDS = 300
OUTCOMES = ('HEALTHY_CONFIRMED', 'RESOLVED', 'MITIGATED_WATCHING',
            'DIAGNOSIS_INCOMPLETE', 'ESCALATED_HUMAN', 'FALSE_POSITIVE_NOOP')
OPERATOR_VERBS = ('no_op', 'sweep_expired', 'collect_refresh', 'command_resend',
                  'github_create_issue', 'github_comment_issue',
                  'gitea_create_issue', 'gitea_comment_issue', 'escalate_human',
                  'wal_checkpoint')
MITIGATION_VERBS = frozenset(('sweep_expired', 'collect_refresh',
                              'command_resend', 'wal_checkpoint'))
WIRED = {'no_op', 'sweep_expired'}
_EXECUTOR = None


def wire(verbs, executor):
    """Serve-side wiring (cp_server assembly): declare additional verbs
    executable and inject their executor. Unwired verbs keep failing honestly."""
    WIRED.update(verbs)
    global _EXECUTOR
    _EXECUTOR = executor


SELF_PREFIX = 'operator.'


def claim(store, worker, ttl, item_id=None):
    """Claim one READY operator item (long ttl: diagnosis rounds run minutes)."""
    return store.claim('operator', worker=worker, ttl=ttl, item_id=item_id)


def ack_spawned(store, command_id, machine, execution):
    if store.ack_command(command_id, machine, 'SPAWNED', execution=execution) is None:
        raise ValueError('OPERATOR_ACK_LOST: command %s no longer claimed' % command_id)


def ack_failed(store, command_id, machine, reason, claim=None):
    """FAILED ack bound to the round's execution id (review MAJOR-2: the claim
    row carries the execution as ``id``, not a nonexistent ``execution`` key —
    a missing key here made every failure path into a second KeyError that
    masked the original fault in the watcher thread).

    issue #302 defect 1: when the round never claimed (dispatch failure before
    claim — ``claim`` is None), the parent item was left READY and would mute
    the same signal key forever (``active_signal`` sees a READY it will never
    reclaim). Cancel that orphan READY item here, so a re-fired signal for the
    same key can claim a fresh item."""
    execution = claim['id'] if claim else None
    row = store.ack_command(command_id, machine, 'FAILED', fail_reason=reason,
                            execution=execution)
    if claim is None and row is not None and row.get('number') is not None:
        item = op_store.item_for_number(store, row['number'])
        if item is not None and item['state'] == 'READY':
            store.db.execute("UPDATE work_items SET state='CANCELLED' WHERE id=?"
                             " AND state='READY'", (item['id'],))
            store.event('operator.item_recycled', {'execution': None,
                                                   'key': item['key'],
                                                   'reason': reason})


def fail_round(store, execution, token, reason):
    """Liveness verdict: the session died without reporting. Terminal, and
    distinct from a session-reported outcome (the ledger keeps the difference).

    Only live rounds may be failed (BLOCKER-1): a watcher that outlives a
    session that already self-reported SUCCEEDED must not overwrite the
    terminal result — the UPDATE is a no-op when the execution has moved
    past 'RUNNING'/'VERIFYING'. Issue #302 defect 1: the failed verdict now
    also recycles the parent signal item (CANCELLED + lease release), so a
    re-fired same-key signal is not wedged behind a zombie item."""
    op_store.recycle_after_fail(store, execution, token, reason)


def act(store, execution, token, verb, target='', detail='', now=None):
    """Execute one whitelisted L1 verb, audited to the round. Raises ValueError
    with a domain reason code; the CLI surfaces it verbatim."""
    row = store.guard(execution, token)
    if verb not in OPERATOR_VERBS:
        raise ValueError('OPERATOR_VERB_INVALID: %r is not an operator verb' % verb)
    if verb not in WIRED:
        raise ValueError(
            'OPERATOR_VERB_NOT_WIRED: %s awaits its serve-side face; '
            'report ESCALATED_HUMAN instead' % verb)
    receipt = _execute(store, verb, target, detail)
    target = target or ''
    detail = detail or ''
    audit_id = store.event(SELF_PREFIX + 'act', {
        'execution': execution, 'verb': verb, 'target': target,
        'detail': detail, 'worker': row['worker'], 'receipt': receipt})
    # The CLI returns this same object and a report must copy it verbatim.  The
    # event row remains authoritative; this id is its stable audit reference.
    return {'audit_id': audit_id, 'verb': verb, 'target': target,
            'detail': detail, 'receipt': receipt}


def _execute(store, verb, target, detail=''):
    if verb == 'no_op':
        return {'ok': True}
    if verb == 'sweep_expired':
        swept = store.sweep_expired()
        return {'ok': True, 'swept': len(swept)}
    if _EXECUTOR is not None:
        return _EXECUTOR(verb, target, detail)
    raise ValueError('OPERATOR_VERB_NOT_WIRED: %s' % verb)


def _act_events(store, execution):
    # The event payload embeds the execution id as JSON; filter in SQL over
    # the kind index (review MINOR) instead of scanning every event row and
    # keeping a Python-side match — the ledger floor grows with operator age.
    marker = '%%"execution":"%s"%%' % execution
    rows = store.db.execute(
        "SELECT id,payload,created_at FROM events WHERE kind='operator.act' "
        "AND payload LIKE ? ORDER BY created_at", (marker,)).fetchall()
    out = []
    for row in rows:
        payload = json.loads(row['payload'])
        if payload.get('execution') == execution:
            out.append({**payload, 'audit_id': row['id'],
                        'created_at': row['created_at']})
    return out


def _invalid(message):
    raise ValueError('OPERATOR_REPORT_INVALID: %s' % message)


def _finite_epoch(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError):
        return False


def _fresh_evidence(evidence, started_at, now):
    observed = evidence.get('observed_at')
    updated = evidence.get('source_updated_at')
    if not _finite_epoch(observed) or not _finite_epoch(updated):
        return False
    return (updated >= started_at and observed >= updated
            and observed <= now + 5
            and now - updated <= MAX_EVIDENCE_AGE_SECONDS)


def _receipt_has_failure(value):
    if not isinstance(value, dict):
        return False
    for key, child in value.items():
        if key in ('failed', 'errors', 'error') and child:
            return True
        if isinstance(child, dict) and _receipt_has_failure(child):
            return True
    return False


def validate_report(store, execution, result):
    """Validate evidence and reconcile every declared action with its audit.

    Report v2 distinguishes a fresh healthy check from recovery, observation,
    and insufficient data.  Action ids point to operator.act rows from this
    execution; their targets, details, and receipts must match exactly.
    """
    if not isinstance(result, dict):
        _invalid('report must be a mapping')
    if result.get('schema_version') != REPORT_SCHEMA_VERSION:
        _invalid('schema_version must be %d' % REPORT_SCHEMA_VERSION)
    if not isinstance(result.get('diagnosis'), str) or not result['diagnosis'].strip():
        _invalid('diagnosis must be a non-empty string')
    if result.get('outcome') not in OUTCOMES:
        _invalid('outcome must be one of %s' % ', '.join(OUTCOMES))
    actions = result.get('actions', [])
    if not isinstance(actions, list):
        _invalid('actions must be a list')
    audited = {event['audit_id']: event for event in _act_events(store, execution)}
    declared = set()
    for action in actions:
        if not isinstance(action, dict):
            _invalid('actions must contain mappings')
        if set(action) != {'audit_id', 'verb', 'target', 'detail', 'receipt'}:
            _invalid('action must contain audit_id, verb, target, detail, receipt')
        audit_id = action.get('audit_id')
        if isinstance(audit_id, bool) or not isinstance(audit_id, int):
            _invalid('action audit_id must be an integer')
        if audit_id in declared:
            _invalid('duplicate action audit_id %s' % audit_id)
        event = audited.get(audit_id)
        if event is None:
            _invalid('action audit_id %s has no same-round audit row' % audit_id)
        if action.get('verb') != event.get('verb'):
            _invalid('action verb does not match audit %s' % audit_id)
        if action.get('target') != event.get('target'):
            _invalid('action target does not match audit %s' % audit_id)
        if action.get('detail') != event.get('detail'):
            _invalid('action detail does not match audit %s' % audit_id)
        if action.get('receipt') != event.get('receipt'):
            _invalid('action receipt does not match audit %s' % audit_id)
        declared.add(audit_id)
    if declared != set(audited):
        _invalid('actions must account for every same-round act audit')
    row = store.db.execute(
        '''SELECT i.key,e.created_at FROM executions e
           JOIN work_items i ON i.id=e.item_id
           WHERE e.id=?''', (execution,)).fetchone()
    signal = result.get('signal') or ''
    if row is None or signal != row['key']:
        _invalid('signal %r is not the claimed item (%s)' %
                 (signal, row['key'] if row else None))
    evidence_rows = result.get('evidence')
    if not isinstance(evidence_rows, list) or not evidence_rows:
        _invalid('evidence must be a non-empty list')
    for evidence in evidence_rows:
        if not isinstance(evidence, dict):
            _invalid('evidence must contain mappings')
        if (not all(isinstance(evidence.get(k), str) and evidence.get(k)
                    for k in ('kind', 'status', 'signal', 'source'))
                or evidence.get('signal') != row['key']):
            _invalid('evidence needs kind/status/source and the claimed signal')
        observed_at = evidence.get('observed_at')
        source_updated_at = evidence.get('source_updated_at')
        if not _finite_epoch(observed_at):
            _invalid('evidence observed_at must be Unix seconds')
        if (source_updated_at is None and evidence.get('kind') != 'insufficient'):
            _invalid('source_updated_at may be missing only for insufficient evidence')
        if source_updated_at is not None and not _finite_epoch(source_updated_at):
            _invalid('evidence source_updated_at must be Unix seconds or null')
        if 'action_audit_id' in evidence:
            audit_id = evidence['action_audit_id']
            if (isinstance(audit_id, bool) or not isinstance(audit_id, int)
                    or audit_id not in audited):
                _invalid('evidence action_audit_id has no same-round audit row')
    outcome = result['outcome']
    now = time.time()
    if outcome == 'DIAGNOSIS_INCOMPLETE':
        if not any(e.get('kind') == 'insufficient'
                   and e.get('status') == 'INSUFFICIENT'
                   for e in evidence_rows):
            _invalid('DIAGNOSIS_INCOMPLETE requires insufficient evidence')
    elif outcome == 'ESCALATED_HUMAN':
        if not actions:
            _invalid('escalation must carry its evidence actions')
    else:
        expected = {
            'HEALTHY_CONFIRMED': ('health_check', 'HEALTHY'),
            'RESOLVED': ('recovery', 'RECOVERED'),
            'MITIGATED_WATCHING': ('observation', 'WATCHING'),
            'FALSE_POSITIVE_NOOP': ('false_positive', 'ABSENT'),
        }[outcome]
        evidence = next((e for e in evidence_rows
                         if (e.get('kind'), e.get('status')) == expected), None)
        if evidence is None:
            _invalid('%s requires %s/%s evidence' % (outcome, *expected))
        if not _fresh_evidence(evidence, row['created_at'], now):
            _invalid('health, recovery, observation, and absence evidence must be fresh')
        audit_id = evidence.get('action_audit_id')
        action_event = audited.get(audit_id) if isinstance(audit_id, int) \
            and not isinstance(audit_id, bool) else None
        if outcome == 'HEALTHY_CONFIRMED':
            if evidence.get('kind') != 'health_check' or evidence.get('status') != 'HEALTHY':
                _invalid('HEALTHY_CONFIRMED requires a HEALTHY health_check')
            if action_event is None or action_event.get('verb') != 'collect_refresh':
                _invalid('HEALTHY_CONFIRMED requires collect_refresh evidence')
            receipt = action_event.get('receipt')
            summary = receipt.get('summary') if isinstance(receipt, dict) else None
            if (not isinstance(receipt, dict) or receipt.get('ok') is not True
                    or not isinstance(summary, dict)
                    or _receipt_has_failure(summary)):
                _invalid('collect_refresh receipt does not establish fresh data')
            if evidence['observed_at'] < action_event['created_at'] \
                    or evidence['source_updated_at'] < action_event['created_at']:
                _invalid('health evidence predates collect_refresh')
        elif outcome == 'RESOLVED':
            if evidence.get('kind') != 'recovery' or evidence.get('status') != 'RECOVERED':
                _invalid('RESOLVED requires RECOVERED recovery evidence')
            if (action_event is None
                    or action_event.get('verb') not in MITIGATION_VERBS):
                _invalid('RESOLVED requires recovery evidence tied to an audited action')
            receipt = action_event.get('receipt')
            if not isinstance(receipt, dict) or receipt.get('ok') is not True:
                _invalid('recovery action receipt is not successful')
            if evidence['observed_at'] < action_event['created_at']:
                _invalid('recovery evidence predates its action')
        elif outcome == 'MITIGATED_WATCHING':
            if action_event is None or action_event.get('verb') not in MITIGATION_VERBS:
                _invalid('MITIGATED_WATCHING requires an audited mitigation action')
            receipt = action_event.get('receipt')
            if not isinstance(receipt, dict) or receipt.get('ok') is not True:
                _invalid('mitigation action receipt is not successful')
            if evidence['observed_at'] < action_event['created_at']:
                _invalid('observation evidence predates its action')
        elif outcome == 'FALSE_POSITIVE_NOOP':
            if action_event is None or action_event.get('verb') != 'collect_refresh':
                _invalid('FALSE_POSITIVE_NOOP requires collect_refresh evidence')
            receipt = action_event.get('receipt')
            if (not isinstance(receipt, dict) or receipt.get('ok') is not True
                    or not isinstance(receipt.get('summary'), dict)
                    or _receipt_has_failure(receipt.get('summary'))):
                _invalid('collect_refresh receipt does not establish fresh data')
            if evidence['observed_at'] < action_event['created_at']:
                _invalid('absence evidence predates collect_refresh')


def report(store, execution, token, result):
    """Validate then finalize: result on the execution, D1 derivation (no
    outbox obligations for operator rounds → SUCCEEDED), lease release."""
    row = store.guard(execution, token)
    validate_report(store, execution, result)
    with store.transaction():
        store.db.execute('UPDATE executions SET result=? WHERE id=?',
                         (json.dumps(result, ensure_ascii=False), execution))
        resources = store.finalize_locked(execution)
    if resources:
        store._release_locks(resources, execution, row['token'])
    return result
