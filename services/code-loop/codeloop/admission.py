"""Pure planning for the event-driven Handler/Reviewer admission path.

The planner never claims work, launches a process, or writes state. CP remains
the authority for leases and fencing; callers commit a dispatch attempt only
after consuming this read-only plan.
"""
from __future__ import annotations

import math


def signature(loop, item):
    """Return the stable identity of one task fact/version."""
    if not isinstance(loop, str) or loop not in ('handler', 'reviewer'):
        raise ValueError('INVALID_LOOP')
    key, version = item.get('key'), item.get('version')
    if not isinstance(key, str) or not key or not isinstance(version, str) or not version:
        raise ValueError('INVALID_TASK_IDENTITY')
    return '%s:%s:%s' % (loop, key, version)


def _backoff(attempts, base, cap):
    # attempt 1 waits base; 2 waits 2*base; etc. Clamp the exponent before
    # calculating it so malformed, old state cannot overflow.
    exponent = min(max(0, attempts - 1), 62)
    return min(base * (2 ** exponent), cap)


def plan_admission(items, loop, history, active_count, max_parallel, *, now,
                   retry_base_seconds=30, retry_max_seconds=900,
                   max_attempts=3):
    """Plan ready tasks for one loop in stable priority order.

    ``history`` maps ``loop:key:version`` to ``attempts`` and the timestamp of
    the most recent completed attempt. Capacity/resource refusals are planning
    outcomes only and never increment retry history. A changed task version is
    a different signature and is eligible immediately.
    """
    if loop not in ('handler', 'reviewer'):
        raise ValueError('INVALID_LOOP')
    if (isinstance(active_count, bool) or not isinstance(active_count, int)
            or active_count < 0):
        raise ValueError('INVALID_ACTIVE_COUNT')
    if (isinstance(max_parallel, bool) or not isinstance(max_parallel, int)
            or max_parallel < 1):
        raise ValueError('INVALID_MAX_PARALLEL')
    for name, value in (('retry_base_seconds', retry_base_seconds),
                         ('retry_max_seconds', retry_max_seconds)):
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value <= 0):
            raise ValueError('INVALID_' + name.upper())
    if retry_max_seconds < retry_base_seconds:
        raise ValueError('INVALID_RETRY_RANGE')
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1:
        raise ValueError('INVALID_MAX_ATTEMPTS')
    history = history if isinstance(history, dict) else {}
    selected = [item for item in (items or [])
                if isinstance(item, dict) and item.get('kind') == loop]
    selected.sort(key=lambda item: (-int(item.get('priority') or 0),
                                    float(item.get('created_at') or 0),
                                    str(item.get('key') or ''),
                                    str(item.get('id') or '')))
    slots = max(0, max_parallel - active_count)
    decisions, candidates = [], []
    for item in selected:
        sig = signature(loop, item)
        record = history.get(sig) or {}
        attempts = record.get('attempts', 0)
        decision = {'key': item.get('key'), 'version': item.get('version'),
                    'signature': sig, 'decision': 'defer', 'reason': None,
                    'state': item.get('state'), 'priority': item.get('priority', 0),
                    'active_count': active_count, 'max_parallel': max_parallel,
                    'attempts': attempts}
        if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 0:
            decision['reason'] = 'retry_state_invalid'
        elif item.get('state') != 'READY':
            decision['reason'] = 'not_ready'
        elif record.get('pending_since') is not None:
            decision['reason'] = 'awaiting_claim'
        elif record.get('retry_suppressed'):
            decision['reason'] = record.get('last_failure') or 'claim_unconfirmed'
        elif attempts >= max_attempts:
            decision['reason'] = 'retry_exhausted'
        elif attempts:
            finished = record.get('last_finished_at')
            if (isinstance(finished, bool) or not isinstance(finished, (int, float))
                    or not math.isfinite(finished)):
                decision['reason'] = 'retry_state_invalid'
            else:
                due_at = finished + _backoff(record['attempts'],
                                               retry_base_seconds,
                                               retry_max_seconds)
                if now < due_at:
                    decision['reason'] = 'backoff'
                    decision['retry_at'] = due_at
                elif slots > 0:
                    decision.update(decision='admit', reason='retry_due')
                    decision['retry_at'] = due_at
                    slots -= 1
                    candidates.append(dict(item, admission='retry_due'))
                else:
                    decision['reason'] = 'capacity'
        elif slots > 0:
            decision.update(decision='admit', reason='new_version')
            slots -= 1
            candidates.append(dict(item, admission='new_version'))
        else:
            decision['reason'] = 'capacity'
        decisions.append(decision)
    return {'candidates': candidates, 'decisions': decisions,
            'next_state': dict(history)}
