"""Attributable project outcomes from the dashboard's mirrored facts."""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
for _path in (str(_ROOT), str(_ROOT / 'scripts')):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from codeloop.dash import metricsapi, serve, store


def epoch(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()


class MetricsApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = store.connect(Path(self.tmp.name) / 'dash.sqlite')
        self.now = epoch('2026-01-02T12:00:00Z')

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def seed_project(self, name, work_items, executions, outbox=(), events=(),
                     evidence=(), prs=(), issues=(), last_ok=None):
        pid = store.upsert_project(self.db, name, '', last_ok_collect_at=last_ok)
        store.replace_runtime(self.db, pid, {
            'work_items': work_items,
            'executions': executions,
            'outbox': list(outbox),
            'cp_events': list(events),
            'cp_evidence': list(evidence),
        })
        for item in prs:
            number, merged_at, created_at, body = item[:4]
            closed_at = item[4] if len(item) > 4 else None
            self.db.execute(
                'INSERT INTO prs(project_id,number,state,title,body,merged,created_at,closed_at,merged_at) '
                'VALUES (?,?,?,?,?,?,?,?,?)',
                (pid, number, 'closed' if merged_at or closed_at else 'open',
                 'PR %d' % number, body, 1 if merged_at else 0,
                 created_at, closed_at, merged_at))
        for number, state, created_at, closed_at in issues:
            self.db.execute(
                'INSERT INTO issues(project_id,number,state,title,created_at,closed_at) '
                'VALUES (?,?,?,?,?,?)',
                (pid, number, state, 'Issue %d' % number, created_at, closed_at))
        self.db.commit()
        return pid

    @staticmethod
    def wi(cp_id, key, kind, state='SUCCEEDED', created='2026-01-01T00:00:00Z', payload=None):
        return {'id': cp_id, 'key': key, 'kind': kind, 'state': state,
                'priority': 1, 'version': 1, 'payload': json.dumps(payload or {}),
                'resources': '[]', 'created_at': epoch(created)}

    @staticmethod
    def ex(cp_id, item_id, state, created, result):
        return {'id': cp_id, 'item_id': item_id, 'worker': 'worker/handler',
                'state': state, 'result': json.dumps(result), 'worktree': None,
                'branch': None, 'head': None, 'expires_at': None,
                'created_at': epoch(created)}

    @staticmethod
    def event(cp_id, kind, at, execution=None, operation=None, payload=None):
        body = dict(payload or {})
        if execution is not None:
            body.setdefault('execution_id', execution)
        if operation is not None:
            body.setdefault('operation', operation)
        return {'id': cp_id, 'kind': kind, 'payload': json.dumps(body),
                'created_at': epoch(at), 'execution_cp_id': execution,
                'operation': operation}

    def query(self, project='acme/one', **extra):
        return metricsapi.performance(self.db, {
            'project': project,
            'from': '2026-01-01T08:00:00',
            'to': '2026-01-02T08:00:00',
            'timezone': 'Asia/Shanghai',
            **extra,
        }, now=self.now)

    def test_project_scoped_attribution_and_exact_time_window(self):
        # Handler #43 is attributable only through this project's sent receipt.
        work = [self.wi(1, 'issue:42', 'handler'),
                self.wi(2, 'issue:43', 'handler', created='2026-01-02T00:00:00Z')]
        run = [self.ex('exec-a', 1, 'SUCCEEDED', '2026-01-01T00:00:00Z',
                       {'decision': 'APPROVE', 'action': 'create_pr',
                        'summary': 'created PR'}),
               self.ex('end-boundary', 2, 'SUCCEEDED', '2026-01-02T00:00:00Z',
                       {'decision': 'APPROVE', 'action': 'create_pr'})]
        box = [{'id': 'op-a', 'execution_id': 'exec-a', 'action': 'create_pr',
                'state': 'SENT', 'receipt': json.dumps({'number': 43}),
                'created_at': epoch('2026-01-01T00:00:00Z')}]
        events = [
            self.event(1, 'execution.claimed', '2026-01-01T00:00:00Z', 'exec-a'),
            self.event(2, 'execution.bound', '2026-01-01T00:01:00Z', 'exec-a'),
            self.event(3, 'execution.reported', '2026-01-01T00:04:00Z', 'exec-a',
                       payload={'decision': 'APPROVE'}),
            self.event(4, 'publication.sent', '2026-01-01T00:05:00Z', 'exec-a', 'op-a'),
            self.event(5, 'execution.derived', '2026-01-01T00:06:00Z', 'exec-a',
                       payload={'state': 'SUCCEEDED'}),
        ]
        other = [self.wi(1, 'issue:42', 'handler')]
        other_run = [self.ex('other-exec', 1, 'SUCCEEDED', '2026-01-01T00:00:00Z',
                             {'decision': 'APPROVE', 'action': 'create_pr'})]
        other_box = [{'id': 'other-op', 'execution_id': 'other-exec',
                      'action': 'create_pr', 'state': 'SENT',
                      'receipt': json.dumps({'number': 43}),
                      'created_at': epoch('2026-01-01T00:00:00Z')}]
        self.seed_project('acme/one', work, run, box, events,
                          prs=[(43, '2026-01-01T00:06:00Z', '2026-01-01T00:05:00Z', '')])
        self.seed_project('acme/two', other, other_run, other_box,
                          prs=[(43, '2026-01-01T00:06:00Z', '2026-01-01T00:05:00Z', '')])

        result = self.query()
        self.assertEqual(result['project'], 'acme/one')
        self.assertEqual(result['executions']['total'], 1)
        self.assertEqual(result['business_outcomes']['handler']['effective_deliveries'], 1)
        self.assertEqual(result['platform']['automated_prs_created'], 1)
        self.assertEqual(result['platform']['automated_prs_merged'], 1)
        self.assertEqual(result['durations']['claim_to_bind']['p50_seconds'], 60)
        self.assertEqual(result['durations']['claim_to_bind']['sample_count'], 1)
        self.assertIsNone(result['costs']['tokens'])
        self.assertIsNone(result['costs']['spend'])
        outcome_view = self.query(basis='outcome')
        self.assertEqual(outcome_view['executions']['total'], 1)

    def test_blocked_handler_is_not_effective_and_reviewer_verdict_is_not_merge(self):
        work = [self.wi(1, 'issue:1', 'handler'),
                self.wi(2, 'review:9', 'reviewer')]
        runs = [
            self.ex('blocked', 1, 'SUCCEEDED', '2026-01-01T00:00:00Z',
                    {'decision': 'APPROVE', 'waiting_on': {'kind': 'prototype_approval'},
                     'action': 'comment_issue'}),
            self.ex('review', 2, 'SUCCEEDED', '2026-01-01T00:00:00Z',
                    {'decision': 'Approved for manual merge'}),
        ]
        box = [{'id': 'op-blocked', 'execution_id': 'blocked', 'action': 'comment_issue',
                'state': 'SENT', 'receipt': json.dumps({'number': 1}), 'created_at': None}]
        events = [self.event(1, 'execution.derived', '2026-01-01T00:10:00Z', 'blocked',
                             payload={'state': 'SUCCEEDED'}),
                  self.event(2, 'execution.derived', '2026-01-01T00:12:00Z', 'review',
                             payload={'state': 'SUCCEEDED'})]
        self.seed_project('acme/one', work, runs, box, events,
                          prs=[(9, '2026-01-01T00:20:00Z',
                                '2025-12-30T00:00:00Z', 'Closes #1')])
        result = self.query()
        self.assertEqual(result['business_outcomes']['handler']['effective_deliveries'], 0)
        self.assertEqual(result['business_outcomes']['handler']['waiting'], 1)
        self.assertEqual(result['business_outcomes']['reviewer']['approved_for_manual_merge'], 1)
        self.assertEqual(result['business_outcomes']['reviewer']['reviewed_prs_merged'], 1)
        self.assertEqual(result['platform']['automated_prs_merged'], 0)
        self.assertEqual(result['business_outcomes']['reviewer']['merge_attribution'],
                         'reported separately under platform')

    def test_empty_denominator_and_pagination_are_explicit(self):
        self.seed_project('acme/one', [], [])
        result = self.query(limit='1', offset='0')
        self.assertEqual(result['executions']['total'], 0)
        self.assertIsNone(result['business_outcomes']['handler']['effective_rate'])
        self.assertEqual(result['executions']['rows'], [])

    def test_bad_window_and_unknown_project_are_rejected(self):
        self.seed_project('acme/one', [], [])
        with self.assertRaises(ValueError):
            metricsapi.performance(self.db, {'project': 'acme/one'}, now=self.now)
        with self.assertRaises(KeyError):
            metricsapi.performance(self.db, {
                'project': 'missing/repo', 'from': '2026-01-01',
                'to': '2026-01-02', 'timezone': 'UTC'}, now=self.now)

    def test_http_route_exposes_read_only_metrics_and_bounds_bad_requests(self):
        self.seed_project('acme/one', [], [])
        ctype, status, payload = serve.route(
            self.db, '/api/performance', {
                'project': 'acme/one', 'from': '2026-01-01', 'to': '2026-01-02',
                'timezone': 'UTC'})
        self.assertEqual((ctype, status), ('application/json', 200))
        self.assertEqual(payload['costs']['tokens'], None)
        ctype, status, payload = serve.route(self.db, '/api/performance', {})
        self.assertEqual(status, 400)
        ctype, status, payload = serve.route(
            self.db, '/api/performance', {
                'project': 'missing/repo', 'from': '2026-01-01',
                'to': '2026-01-02', 'timezone': 'UTC'})
        self.assertEqual(status, 404)

    def test_queue_stock_flow_and_cohorts_are_separate_and_long_stage_is_censored(self):
        work = [self.wi(1, 'issue:1', 'handler', state='RUNNING'),
                self.wi(2, 'issue:2', 'handler', state='READY')]
        run = [self.ex('long-run', 1, 'RUNNING', '2026-01-01T02:00:00Z', {})]
        events = [
            self.event(1, 'item.created', '2026-01-01T00:01:00Z',
                       payload={'id': 'item-1', 'key': 'issue:1'}),
            self.event(2, 'item.created', '2026-01-01T00:02:00Z',
                       payload={'id': 'item-2', 'key': 'issue:2'}),
            self.event(3, 'sync.completed', '2026-01-01T00:03:00Z',
                       payload={'items': 2}),
            self.event(4, 'execution.claimed', '2026-01-01T02:00:00Z', 'long-run'),
        ]
        self.seed_project('acme/one', work, run, events=events, last_ok=self.now)
        result = self.query()
        self.assertEqual(result['work']['queue_stock'], {'RUNNING': 1, 'READY': 1})
        self.assertEqual(result['work']['queue_flow']['item.created'], 2)
        self.assertEqual(result['work']['cohorts'][0]['item_count'], 2)
        phase = result['durations']['claim_to_bind']
        self.assertEqual(phase['sample_count'], 0)
        self.assertEqual(phase['started_count'], 1)
        self.assertEqual(phase['censored_count'], 1)
        self.assertIsNone(result['executions']['rows'][0]['terminal_at'])

    def test_editing_an_existing_pr_does_not_claim_creation_and_replays_deduplicate(self):
        work = [self.wi(1, 'repair:7', 'handler')]
        run = [self.ex('repair', 1, 'SUCCEEDED', '2026-01-01T00:00:00Z', {})]
        boxes = [
            {'id': 'edit-op', 'execution_id': 'repair', 'action': 'edit_pr',
             'state': 'SENT', 'receipt': json.dumps({'number': 10}), 'created_at': None},
            {'id': 'edit-replay', 'execution_id': 'repair', 'action': 'edit_pr',
             'state': 'SENT', 'receipt': json.dumps({'number': 10}), 'created_at': None},
        ]
        self.seed_project('acme/one', work, run, boxes,
                          prs=[(10, '2026-01-01T01:00:00Z', '2026-01-01T00:30:00Z', ''),
                               (11, '2026-01-01T02:00:00Z', '2026-01-01T00:40:00Z', ''),
                               (12, None, '2025-12-20T00:00:00Z', '',
                                '2026-01-01T03:00:00Z')])
        result = self.query()
        self.assertEqual(result['platform']['automated_prs_created'], 0)
        self.assertEqual(result['platform']['automated_prs_merged'], 1)
        self.assertEqual(result['platform']['unattributed_prs_merged'], 1)
        self.assertEqual(result['platform']['prs_closed_unmerged'], 1)

    def test_duplicate_issue_receipts_count_one_discovery_finding(self):
        work = [self.wi(1, 'discover:1', 'discover'),
                self.wi(2, 'discover:2', 'discover')]
        runs = [self.ex('d1', 1, 'SUCCEEDED', '2026-01-01T00:00:00Z',
                        {'decision': 'CONFIRMED'}),
                self.ex('d2', 2, 'SUCCEEDED', '2026-01-01T00:01:00Z',
                        {'decision': 'CONFIRMED'})]
        boxes = [
            {'id': 'issue-op-1', 'execution_id': 'd1', 'action': 'create_issue',
             'state': 'SENT', 'receipt': json.dumps({'number': 99}), 'created_at': None},
            {'id': 'issue-op-2', 'execution_id': 'd2', 'action': 'create_issue',
             'state': 'SENT', 'receipt': json.dumps({'number': 99}), 'created_at': None},
        ]
        self.seed_project('acme/one', work, runs, boxes)
        result = self.query()
        self.assertEqual(result['business_outcomes']['discover']['new_findings'], 1)


if __name__ == '__main__':
    unittest.main()
