"""Project-scoped performance metrics from mirrored, attributable facts.

The API keeps execution time, terminal outcome time, and platform event time
separate. It never infers missing lifecycle stages or treats an unlinked PR as
a code-loop delivery. Durations use adjacent observed events and expose their
sample coverage; values crossing a requested window boundary remain censored.
"""
import json
import math
from datetime import date, datetime, time as datetime_time, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


MAX_WINDOW_SECONDS = 366 * 86400
MAX_LIMIT = 200
MAX_OFFSET = 100000
MAX_EXECUTIONS = 20000
MAX_FACT_ROWS = 100000
MAX_LIFECYCLE_EVENTS = 50000
TERMINAL_STATES = {'SUCCEEDED', 'FAILED', 'BLOCKED', 'CANCELLED'}
TERMINAL_EVENTS = {
    'execution.derived', 'execution.swept', 'execution.stale_cancelled',
    'execution.abandoned', 'execution.stolen',
}
STAGES = (
    ('claim_to_bind', 'claim', 'bind'),
    ('bind_to_verify', 'bind', 'verify'),
    ('verify_to_report', 'verify', 'report'),
    ('report_to_publish', 'report', 'publish'),
    ('publish_to_terminal', 'publish', 'terminal'),
)


def _at(value):
    if value is None or value == '':
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value).strip()
    try:
        return float(text)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc).timestamp()


def _query_instant(value, zone):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('from and to must be ISO dates or timestamps')
    raw = value.strip()
    try:
        parsed_date = date.fromisoformat(raw)
    except ValueError:
        parsed_date = None
    if parsed_date is not None:
        parsed = datetime.combine(parsed_date, datetime_time.min, tzinfo=zone)
    else:
        try:
            parsed = datetime.fromisoformat(raw.replace('Z', '+00:00'))
        except ValueError:
            raise ValueError('from and to must be ISO dates or timestamps') from None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=zone)
    return parsed.astimezone(timezone.utc).timestamp()


def _window(query):
    zone_name = query.get('timezone') or 'UTC'
    if not isinstance(zone_name, str):
        raise ValueError('timezone must be an IANA timezone name')
    try:
        zone = ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError('timezone must be an IANA timezone name') from None
    start = _query_instant(query.get('from'), zone)
    end = _query_instant(query.get('to'), zone)
    if end <= start:
        raise ValueError('to must be later than from')
    if end - start > MAX_WINDOW_SECONDS:
        raise ValueError('window cannot exceed 366 days')
    return start, end, zone_name


def _paging(query):
    try:
        limit = int(query.get('limit', 50))
        offset = int(query.get('offset', 0))
    except (TypeError, ValueError):
        raise ValueError('limit and offset must be integers') from None
    if not 1 <= limit <= MAX_LIMIT or not 0 <= offset <= MAX_OFFSET:
        raise ValueError('limit or offset is out of range')
    return limit, offset


def _json(value):
    if isinstance(value, dict):
        return value
    try:
        result = json.loads(value or '{}')
    except (TypeError, ValueError):
        return {}
    return result if isinstance(result, dict) else {}


def _iso(value):
    if value is None:
        return None
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace('+00:00', 'Z')


def _percentile(values, fraction):
    if not values:
        return None
    ordered = sorted(values)
    # Nearest-rank percentile; this remains deterministic for tiny samples.
    index = max(0, min(len(ordered) - 1, math.ceil(fraction * len(ordered)) - 1))
    return round(ordered[index], 3)


def _summary(samples, started, censored):
    return {
        'p50_seconds': _percentile(samples, .50),
        'p90_seconds': _percentile(samples, .90),
        'sample_count': len(samples),
        'started_count': started,
        'censored_count': censored,
        'coverage': round(len(samples) / started, 4) if started else None,
    }


def _event_execution(row):
    if row.get('execution_cp_id'):
        return str(row['execution_cp_id'])
    payload = _json(row.get('payload'))
    value = payload.get('execution_id') or payload.get('execution')
    if value is None and row.get('kind') in TERMINAL_EVENTS | {'execution.claimed'}:
        value = payload.get('id')
    return str(value) if value else None


def _within(value, start, end):
    at = _at(value)
    return at is not None and start <= at < end


def _query_rows(db, sql, params, cap=MAX_FACT_ROWS):
    if ' LIMIT ' in sql.upper():
        rows = db.execute(sql, params).fetchmany(cap + 1)
    else:
        rows = db.execute(sql + ' LIMIT ?', (*params, cap + 1)).fetchall()
    if len(rows) > cap:
        raise ValueError('query exceeds %d rows; narrow the window or project scope' % cap)
    return [dict(row) for row in rows]


def _executions_for_basis(db, pid, basis, start, end):
    if basis == 'start':
        return _query_rows(db, '''SELECT e.*,wi.key AS item_key,wi.kind AS item_kind
            FROM executions e LEFT JOIN work_items wi
              ON wi.project_id=e.project_id AND wi.cp_id=e.item_cp_id
            WHERE e.project_id=? AND CAST(e.created_at AS REAL)>=?
              AND CAST(e.created_at AS REAL)<?
            ORDER BY CAST(e.created_at AS REAL),e.cp_id''', (pid, start, end),
                            cap=MAX_EXECUTIONS)
    if basis == 'outcome':
        return _query_rows(db, '''SELECT DISTINCT e.*,wi.key AS item_key,wi.kind AS item_kind
            FROM executions e JOIN cp_events ev
              ON ev.project_id=e.project_id AND ev.execution_cp_id=e.cp_id
            LEFT JOIN work_items wi
              ON wi.project_id=e.project_id AND wi.cp_id=e.item_cp_id
            WHERE e.project_id=? AND ev.kind IN (%s)
              AND CAST(ev.created_at AS REAL)>=? AND CAST(ev.created_at AS REAL)<?
            ORDER BY CAST(e.created_at AS REAL),e.cp_id''' %
            ','.join('?' for _ in TERMINAL_EVENTS),
            (pid, *sorted(TERMINAL_EVENTS), start, end), cap=MAX_EXECUTIONS)
    if basis == 'platform':
        event_execs = set()
        in_window_platform_keys = set()
        for row in _query_rows(db, '''SELECT * FROM prs WHERE project_id=?''', (pid,)):
            created = _at(row.get('created_at'))
            merged = _at(row.get('merged_at'))
            closed = _at(row.get('closed_at'))
            if any(at is not None and start <= at < end for at in (created, merged, closed)):
                in_window_platform_keys.add(('pr', int(row['number'])))
        for row in _query_rows(db, '''SELECT * FROM issues WHERE project_id=?''', (pid,)):
            if any(_within(row.get(field), start, end)
                   for field in ('created_at', 'closed_at')):
                in_window_platform_keys.add(('issue', int(row['number'])))
        for box in _query_rows(db, '''SELECT * FROM outbox WHERE project_id=?
                                      AND state='SENT' AND receipt IS NOT NULL''', (pid,)):
            receipt = _json(box.get('receipt'))
            number = receipt.get('number')
            if isinstance(number, bool) or not isinstance(number, int):
                continue
            action = box.get('action')
            kind = 'pr' if action in ('create_pr', 'edit_pr') else (
                'issue' if action == 'create_issue' else '')
            if (kind and (kind, number) in in_window_platform_keys
                    and box.get('execution_cp_id') is not None):
                event_execs.add(str(box['execution_cp_id']))
        review_rows = _query_rows(db, '''SELECT e.cp_id,wi.key FROM executions e
            JOIN work_items wi ON wi.project_id=e.project_id AND wi.cp_id=e.item_cp_id
            WHERE e.project_id=? AND wi.kind='reviewer' ''', (pid,),
                                 cap=MAX_EXECUTIONS)
        window_prs = {number for kind, number in in_window_platform_keys if kind == 'pr'}
        for row in review_rows:
            key = row.get('key') or ''
            if key.startswith('review:'):
                try:
                    if int(key.split(':', 1)[1]) in window_prs:
                        event_execs.add(str(row['cp_id']))
                except ValueError:
                    continue
        return _executions_by_ids(db, pid, event_execs)
    raise ValueError('basis must be start, outcome, or platform')


def _executions_by_ids(db, pid, ids):
    if not ids:
        return []
    results = []
    values = sorted(ids)
    for at in range(0, len(values), 800):
        batch = values[at:at + 800]
        marks = ','.join('?' for _ in batch)
        results.extend(_query_rows(db, '''SELECT e.*,wi.key AS item_key,wi.kind AS item_kind
            FROM executions e LEFT JOIN work_items wi
              ON wi.project_id=e.project_id AND wi.cp_id=e.item_cp_id
            WHERE e.project_id=? AND e.cp_id IN (%s)''' % marks, (pid, *batch),
                                  cap=len(batch)))
        if len(results) > MAX_EXECUTIONS:
            raise ValueError('query exceeds %d executions; narrow the window or project scope'
                             % MAX_EXECUTIONS)
    results.sort(key=lambda row: (_at(row.get('created_at')) or 0, str(row['cp_id'])))
    return results


def _phase_facts(db, pid, start, end, selected_ids):
    events = _query_rows(db, '''SELECT cp_id,kind,payload,created_at,execution_cp_id,operation
        FROM cp_events WHERE project_id=? AND CAST(created_at AS REAL)>=?
          AND CAST(created_at AS REAL)<? ORDER BY CAST(created_at AS REAL),cp_id''',
                        (pid, start, end), cap=MAX_LIFECYCLE_EVENTS)
    phases = {execution: {} for execution in selected_ids}
    flow = {}
    for event in events:
        kind = event['kind'] or ''
        execution = _event_execution(event)
        if execution not in phases:
            execution = None
        at = _at(event.get('created_at'))
        payload = _json(event.get('payload'))
        if execution:
            phase = phases[execution]
            if kind == 'execution.claimed':
                phase.setdefault('claim', at)
            elif kind == 'execution.bound':
                phase.setdefault('bind', at)
            elif kind == 'execution.reported':
                phase.setdefault('report', at)
                phase.setdefault('decision', payload.get('decision'))
            elif kind in TERMINAL_EVENTS:
                phase.setdefault('terminal', at)
                phase.setdefault('terminal_state', payload.get('state'))
            elif kind in ('publication.sent', 'publication.reconciled'):
                phase.setdefault('publish', at)
        if kind in ('item.created', 'item.revived', 'execution.claimed',
                    'execution.derived', 'execution.swept',
                    'execution.stale_cancelled', 'execution.abandoned'):
            flow[kind] = flow.get(kind, 0) + 1
        if kind in ('item.created', 'item.revived'):
            flow.setdefault('_item_events', []).append(
                (int(event['cp_id']), kind, payload, at))
        if kind == 'sync.completed':
            flow.setdefault('_sync_events', []).append((int(event['cp_id']), at))

    evidence = _query_rows(db, '''SELECT execution_cp_id,kind,created_at
        FROM cp_evidence WHERE project_id=? AND CAST(created_at AS REAL)>=?
          AND CAST(created_at AS REAL)<? ORDER BY CAST(created_at AS REAL),cp_id''',
                           (pid, start, end), cap=MAX_LIFECYCLE_EVENTS)
    for row in evidence:
        execution = str(row.get('execution_cp_id') or '')
        if execution in phases and row.get('kind') == 'verification':
            phases[execution].setdefault('verify', _at(row.get('created_at')))
    return phases, events, flow


def _outbox_facts(db, pid):
    rows = _query_rows(db, 'SELECT * FROM outbox WHERE project_id=?', (pid,))
    executions = {}
    pr_ids, created_pr_ids, issue_ids = set(), set(), set()
    receipt_total = receipt_known = 0
    for row in rows:
        action = row.get('action') or ''
        if action not in ('create_pr', 'edit_pr', 'create_issue'):
            continue
        receipt_total += 1
        receipt = _json(row.get('receipt'))
        number = receipt.get('number')
        if row.get('state') != 'SENT' or isinstance(number, bool) or not isinstance(number, int):
            continue
        receipt_known += 1
        key = str(row.get('execution_cp_id') or '')
        if key:
            executions.setdefault(key, []).append((action, number))
        if action in ('create_pr', 'edit_pr'):
            pr_ids.add(number)
            if action == 'create_pr':
                created_pr_ids.add(number)
        else:
            issue_ids.add(number)
    return rows, executions, pr_ids, created_pr_ids, issue_ids, receipt_total, receipt_known


def _business_outcomes(executions, delivery_map):
    output = {
        'handler': {'attempts': 0, 'effective_deliveries': 0, 'waiting': 0,
                    'blocked': 0, 'effective_rate': None},
        'reviewer': {'verdicts': 0, 'approved_for_manual_merge': 0,
                     'changes_requested': 0, 'blocked': 0,
                     'validation_failed': 0, 'reviewed_prs_merged': 0},
        'discover': {'attempts': 0, 'new_findings': 0, 'no_findings': 0,
                     'needs_more_evidence': 0},
    }
    discovery_issue_ids = set()
    for execution in executions:
        kind = execution.get('item_kind') or ''
        state = str(execution.get('state') or '').upper()
        report = _json(execution.get('result'))
        decision = str(report.get('decision') or '')
        delivery = delivery_map.get(str(execution.get('cp_id')), [])
        if kind == 'handler':
            entry = output['handler']
            entry['attempts'] += 1
            if report.get('waiting_on'):
                entry['waiting'] += 1
            if state == 'BLOCKED' or decision.upper() == 'BLOCKED':
                entry['blocked'] += 1
            delivered_pr = any(action in ('create_pr', 'edit_pr') for action, _ in delivery)
            if (state == 'SUCCEEDED' and decision.upper() == 'APPROVE'
                    and not report.get('waiting_on') and delivered_pr):
                entry['effective_deliveries'] += 1
        elif kind == 'reviewer':
            entry = output['reviewer']
            if state != 'SUCCEEDED':
                continue
            entry['verdicts'] += 1
            if decision == 'Approved for manual merge':
                entry['approved_for_manual_merge'] += 1
            elif decision == 'Changes requested':
                entry['changes_requested'] += 1
            elif decision == 'Blocked':
                entry['blocked'] += 1
            elif decision == 'Validation failed':
                entry['validation_failed'] += 1
        elif kind == 'discover':
            entry = output['discover']
            entry['attempts'] += 1
            if state == 'SUCCEEDED' and any(action == 'create_issue' for action, _ in delivery):
                discovery_issue_ids.update(number for action, number in delivery
                                           if action == 'create_issue')
            elif state == 'SUCCEEDED' and decision == 'REJECTED':
                entry['no_findings'] += 1
            elif state == 'SUCCEEDED' and decision == 'NEEDS_MORE_EVIDENCE':
                entry['needs_more_evidence'] += 1
    handler = output['handler']
    handler['effective_rate'] = (
        round(handler['effective_deliveries'] / handler['attempts'], 4)
        if handler['attempts'] else None)
    output['discover']['new_findings'] = len(discovery_issue_ids)
    output['reviewer']['merge_attribution'] = 'reported separately under platform'
    return output


def _durations(phases):
    result = {}
    for name, start_key, end_key in STAGES:
        samples, started, censored = [], 0, 0
        for phase in phases.values():
            first = phase.get(start_key)
            if first is None:
                continue
            started += 1
            last = phase.get(end_key)
            if last is None or last < first:
                censored += 1
            else:
                samples.append(last - first)
        result[name] = _summary(samples, started, censored)
    return result


def _cohorts(flow, item_keys):
    created = flow.pop('_item_events', [])
    syncs = flow.pop('_sync_events', [])
    pending = []
    cohorts = []
    sync_at = 0
    for cp_id, kind, payload, at in sorted(
            [(x[0], 'item', x[2], x[3]) for x in created]
            + [(x[0], 'sync', {}, x[1]) for x in syncs], key=lambda item: item[0]):
        if kind == 'item':
            pending.append(payload)
            continue
        if pending:
            members = []
            for value in pending:
                item_id = str(value.get('id') or '')
                members.append({'item_id': item_id,
                                'key': value.get('key') or item_keys.get(item_id)})
            cohorts.append({'id': 'sync:%s' % cp_id, 'items': members,
                            'item_count': len(members)})
            pending = []
    if pending:
        members = [{'item_id': str(value.get('id') or ''),
                    'key': value.get('key') or item_keys.get(str(value.get('id') or ''))}
                   for value in pending]
        cohorts.append({'id': None, 'items': members, 'item_count': len(members),
                        'reason': 'no matching sync.completed event in window'})
    return cohorts


def _platform_metrics(db, pid, start, end, automated_pr_ids,
                      created_pr_ids, automated_issue_ids, reviewed_pr_ids):
    prs = _query_rows(db, 'SELECT number,created_at,closed_at,merged_at,merged '
                          'FROM prs WHERE project_id=?', (pid,))
    issues = _query_rows(db, 'SELECT number,created_at,closed_at,state FROM issues '
                             'WHERE project_id=?', (pid,))
    def in_range(value):
        return _within(value, start, end)
    merged = [r for r in prs if in_range(r.get('merged_at'))]
    merged_ids = {int(r['number']) for r in merged}
    linked_merged = merged_ids.intersection(automated_pr_ids)
    reviewed_merged = merged_ids.intersection(reviewed_pr_ids)
    created_prs = {int(r['number']) for r in prs if in_range(r.get('created_at'))}
    closed_unmerged = [r for r in prs if in_range(r.get('closed_at'))
                       and not r.get('merged')]
    created_issues = {int(r['number']) for r in issues if in_range(r.get('created_at'))}
    closed_issues = {int(r['number']) for r in issues if in_range(r.get('closed_at'))}
    return {
        'prs_created': len(created_prs),
        'prs_merged': len(merged_ids),
        'automated_prs_created': len(created_prs.intersection(created_pr_ids)),
        'automated_prs_merged': len(linked_merged),
        'reviewed_prs_merged': len(reviewed_merged),
        'unattributed_prs_merged': len(merged_ids - automated_pr_ids),
        'prs_closed_unmerged': len(closed_unmerged),
        'issues_created': len(created_issues),
        'automated_issues_created': len(created_issues.intersection(automated_issue_ids)),
        'issues_closed': len(closed_issues),
        'backlog_delta': None,
        'backlog_delta_reason': 'reopen and open-unmerged lifecycle events are not mirrored',
    }


def performance(db, query, now=None):
    """GET /api/performance. Requires an exact project and a bounded window.

    `from` is inclusive and `to` exclusive. Naive date/times use `timezone`
    (IANA, default UTC); offset-aware instants keep their own offset. `basis`
    controls execution selection: start, terminal outcome, or linked platform
    event. Platform totals are always attributed by their platform timestamps.
    """
    query = query or {}
    project = query.get('project')
    if not isinstance(project, str) or not project.strip():
        raise ValueError('project is required')
    project = project.strip()
    start, end, zone_name = _window(query)
    limit, offset = _paging(query)
    basis = query.get('basis') or 'start'
    if basis not in ('start', 'outcome', 'platform'):
        raise ValueError('basis must be start, outcome, or platform')
    project_row = db.execute('SELECT * FROM projects WHERE org_repo=?',
                             (project,)).fetchone()
    if project_row is None:
        raise KeyError('unknown project')
    pid = int(project_row['id'])

    executions = _executions_for_basis(db, pid, basis, start, end)
    selected_ids = {str(row['cp_id']) for row in executions}
    phases, event_rows, flow = _phase_facts(db, pid, start, end, selected_ids)
    (boxes, delivery_map, automated_pr_ids, created_pr_ids, automated_issue_ids,
     receipt_total, receipt_known) = _outbox_facts(db, pid)
    outcomes = _business_outcomes(executions, delivery_map)
    reviewed_pr_ids = set()
    for execution in executions:
        key = execution.get('item_key') or ''
        if execution.get('item_kind') == 'reviewer' and key.startswith('review:'):
            try:
                reviewed_pr_ids.add(int(key.split(':', 1)[1]))
            except ValueError:
                pass
    platform = _platform_metrics(db, pid, start, end, automated_pr_ids,
                                 created_pr_ids, automated_issue_ids, reviewed_pr_ids)
    outcomes['reviewer']['reviewed_prs_merged'] = platform['reviewed_prs_merged']

    item_rows = _query_rows(db, 'SELECT cp_id,key,state FROM work_items WHERE project_id=?', (pid,))
    stock = {}
    item_keys = {}
    for row in item_rows:
        state = str(row.get('state') or 'UNKNOWN').upper()
        stock[state] = stock.get(state, 0) + 1
        item_keys[str(row.get('cp_id'))] = row.get('key')
    cohorts = _cohorts(flow, item_keys)
    for internal in ('_item_events', '_sync_events'):
        flow.pop(internal, None)

    page = executions[offset:offset + limit]
    execution_rows = []
    terminal_covered = 0
    for execution in page:
        cp_id = str(execution.get('cp_id'))
        phase = phases.get(cp_id, {})
        result = _json(execution.get('result'))
        terminal_at = phase.get('terminal')
        if terminal_at is not None:
            terminal_covered += 1
        execution_rows.append({
            'execution_id': cp_id,
            'item_key': execution.get('item_key'),
            'loop': execution.get('item_kind'),
            'state': execution.get('state'),
            'decision': result.get('decision'),
            'started_at': _iso(_at(execution.get('created_at'))),
            'terminal_at': _iso(terminal_at),
            'duration_seconds': (round(terminal_at - _at(execution.get('created_at')), 3)
                                 if terminal_at is not None and _at(execution.get('created_at')) is not None
                                 else None),
            'waiting': bool(result.get('waiting_on')),
        })

    last_ok = _at(project_row['last_ok_collect_at'])
    moment = _at(now) if now is not None else None
    if moment is None:
        moment = datetime.now(timezone.utc).timestamp()
    queue_known = last_ok is not None
    return {
        'project': project,
        'window': {'from': _iso(start), 'to': _iso(end), 'timezone': zone_name,
                   'from_inclusive': True, 'to_exclusive': True, 'basis': basis},
        'data_freshness': {'last_ok_collect_at': _iso(last_ok),
                           'age_seconds': round(max(0.0, moment - last_ok), 3)
                           if last_ok is not None else None,
                           'last_error': project_row['last_error']},
        'executions': {'total': len(executions), 'offset': offset, 'limit': limit,
                       'rows': execution_rows,
                       'terminal_timestamp_coverage': terminal_covered,
                       'terminal_timestamp_total': sum(
                           str(e.get('state') or '').upper() in TERMINAL_STATES
                           for e in page)},
        'business_outcomes': outcomes,
        'durations': _durations(phases),
        'work': {'queue_stock': stock if queue_known else None,
                 'queue_flow': flow,
                 'cohorts': cohorts,
                 'queue_stock_known': queue_known},
        'platform': platform,
        'coverage': {
            'cp_events_in_window': len(event_rows),
            'outbox_receipt_total': receipt_total,
            'outbox_receipt_known': receipt_known,
            'outbox_receipt_coverage': round(receipt_known / receipt_total, 4)
            if receipt_total else None,
            'platform_attribution': 'project + outbox receipt number',
        },
        'limits': {'max_window_days': 366, 'max_executions': MAX_EXECUTIONS,
                   'max_lifecycle_events': MAX_LIFECYCLE_EVENTS,
                   'max_page_size': MAX_LIMIT, 'max_offset': MAX_OFFSET},
        'costs': {'tokens': None, 'spend': None,
                  'reason': 'token and billing facts are not mirrored'},
    }
