import hashlib
import json

from _service_test_base import ServiceTestsBase


HEAD = 'a' * 40
FILE = 'docs/task-contract.md'
CONTENT = b'contract v1\n'
DIGEST = hashlib.sha256(CONTENT).hexdigest()


class HandlerWaitTests(ServiceTestsBase):
    def prepare(self, verified=True):
        self.platform.data['issues'] = [self.issue(), dict(self.issue(), number=2)]
        self.s.sync()
        e = self.s.claim('handler', 'handler')
        self.s.store.db.execute('UPDATE executions SET head=? WHERE id=?', (HEAD, e['id']))
        if verified:
            self.s.store.add_evidence(e['id'], e['token'], 'verification', {
                'passed': True, 'head': HEAD, 'input_version': e['item_version']})
        return e

    def report_wait(self, e, conditions):
        out = self.s.report(e['id'], e['token'], {
            'decision': 'BLOCKED', 'reviewer': e['worker'], 'summary': 'external prerequisites',
            'action': 'comment_issue',
            'payload': {'number': 1, 'body': 'Waiting for the listed prerequisites.'},
            'waiting_on': conditions,
        })
        if out['execution_state'] == 'ACTIVE':
            self.s.publish(e['id'], e['token'])
            return dict(out, execution_state='SUCCEEDED', delivery_state='WAITING')
        return out

    def test_wait_requires_visible_issue_comment(self):
        e = self.prepare()
        with self.assertRaisesRegex(ValueError, 'WAIT_VISIBILITY_REQUIRED'):
            self.s.report(e['id'], e['token'], {
                'decision': 'BLOCKED', 'reviewer': e['worker'], 'summary': 'external prerequisites',
                'waiting_on': [{'kind': 'prototype_approval', 'sha': HEAD}],
            })

    def test_wait_comment_must_target_the_claimed_issue(self):
        e = self.prepare()
        with self.assertRaisesRegex(ValueError, 'WRONG_ISSUE_TARGET'):
            self.s.report(e['id'], e['token'], {
                'decision': 'BLOCKED', 'reviewer': e['worker'], 'summary': 'external prerequisites',
                'action': 'comment_issue',
                'payload': {'number': 2, 'body': 'Waiting for the listed prerequisites.'},
                'waiting_on': [{'kind': 'prototype_approval', 'sha': HEAD}],
            })

    def test_wait_is_parked_only_after_issue_comment_is_delivered(self):
        e = self.prepare()
        out = self.s.report(e['id'], e['token'], {
            'decision': 'BLOCKED', 'reviewer': e['worker'], 'summary': 'external prerequisites',
            'action': 'comment_issue',
            'payload': {'number': 1, 'body': 'Waiting for the listed prerequisites.'},
            'waiting_on': [{'kind': 'prototype_approval', 'sha': HEAD}],
        })
        self.assertEqual(out['execution_state'], 'ACTIVE')
        self.assertEqual(self.s.store.db.execute('SELECT count(*) FROM handler_waits').fetchone()[0], 0)
        self.assertEqual(self.s.store.db.execute('SELECT count(*) FROM leases').fetchone()[0], 1)

        self.s.publish(e['id'], e['token'])

        self.assertEqual(self.platform.writes[-1][0], 'comment_issue')
        body = self.platform.writes[-1][1]['body']
        self.assertIn('Decision: Blocked', body)
        self.assertIn('prototype_approval', body)
        self.assertIn('Waiting for the listed prerequisites.', body)
        self.assertEqual(self.s.store.db.execute('SELECT count(*) FROM handler_waits').fetchone()[0], 1)
        self.assertEqual(self.s.store.db.execute('SELECT count(*) FROM leases').fetchone()[0], 0)
        item_state = self.s.store.db.execute('SELECT state FROM work_items WHERE id=?',
                                             (e['item_id'],)).fetchone()['state']
        self.assertEqual(item_state, 'BLOCKED')

    def test_wait_crosses_versions_releases_lease_and_resumes_after_all_proofs(self):
        e = self.prepare()
        key = self.s.store.db.execute('SELECT key FROM work_items WHERE id=?',
                                      (e['item_id'],)).fetchone()['key']
        out = self.report_wait(e, [{'kind': 'prototype_approval', 'sha': HEAD},
                                   {'kind': 'base_file', 'path': FILE, 'sha256': DIGEST}])
        self.assertEqual(out['execution_state'], 'SUCCEEDED')
        self.assertEqual(out['delivery_state'], 'WAITING')
        self.assertEqual(self.s.store.db.execute('SELECT count(*) FROM leases').fetchone()[0], 0)
        self.platform.data['base_sha'] = 'base2'
        self.platform.data['issues'] = [dict(i, body='changed') for i in self.platform.data['issues']]
        old_raw = self.platform.raw_file
        base_files = {'base2': b'not the contract'}
        self.platform.raw_file = lambda path, ref: base_files.get(ref) if path == FILE else old_raw(path, ref)
        self.expire_observer()
        self.s.sync()
        self.assertIsNone(self.s.claim('handler', 'handler', key))
        other = self.s.claim_raw('handler', 'other')
        self.assertNotEqual(other['item']['key'], key)
        self.s.approve_handler_prototype(e['id'], HEAD)
        self.s.sync()
        self.assertIsNone(self.s.claim('handler', 'handler', key))
        self.platform.data['base_sha'] = 'base3'
        base_files['base3'] = CONTENT
        self.expire_observer()
        self.s.sync()
        resumed = self.s.claim_raw('handler', 'handler', key)
        self.assertEqual(resumed['execution']['resumed_wait']['execution'], e['id'])
        self.assertEqual(json.loads(resumed['item']['payload'])['resumed_wait']['execution'], e['id'])
        self.assertIsNone(self.s.claim('handler', 'handler', key))

    def test_rejects_approval_not_bound_to_verified_prototype_head(self):
        e = self.prepare()
        with self.assertRaisesRegex(ValueError, 'WAIT_PROTOTYPE_HEAD_MISMATCH'):
            self.report_wait(e, [{'kind': 'prototype_approval', 'sha': 'b' * 40}])
        self.report_wait(e, [{'kind': 'prototype_approval', 'sha': HEAD}])
        with self.assertRaisesRegex(ValueError, 'WAIT_APPROVAL_MISMATCH'):
            self.s.approve_handler_prototype(e['id'], 'b' * 40)

    def test_refuses_unverified_prototype_and_does_not_parse_old_prose(self):
        e = self.prepare(verified=False)
        with self.assertRaisesRegex(ValueError, 'WAIT_PROTOTYPE_VERIFICATION_REQUIRED'):
            self.report_wait(e, [{'kind': 'prototype_approval', 'sha': HEAD}])
        r = self.s.report(e['id'], e['token'], {
            'decision': 'BLOCKED', 'reviewer': e['worker'], 'summary': 'waiting for approval',
        })
        self.assertEqual(r['execution_state'], 'SUCCEEDED')
        self.assertEqual(self.s.store.db.execute('SELECT count(*) FROM handler_waits').fetchone()[0], 0)

    def test_closed_issue_is_not_revived(self):
        e = self.prepare()
        self.report_wait(e, [{'kind': 'prototype_approval', 'sha': HEAD}])
        number = json.loads(self.s.store.db.execute('SELECT payload FROM work_items WHERE id=?',
                                                   (e['item_id'],)).fetchone()[0])['issue']['number']
        self.s.approve_handler_prototype(e['id'], HEAD)
        self.platform.data['issues'] = [dict(i, state='closed') if i['number'] == number else i
                                        for i in self.platform.data['issues']]
        self.expire_observer()
        self.s.sync()
        self.assertIsNone(self.s.claim('handler', 'handler', 'issue:%s' % number))

    def test_base_artifact_is_checked_again_after_base_changes(self):
        e = self.prepare()
        self.report_wait(e, [{'kind': 'base_file', 'path': FILE, 'sha256': DIGEST}])
        base = self.platform.data['base_sha']
        reads = []
        old_raw = self.platform.raw_file

        def read(path, ref):
            if path != FILE:
                return old_raw(path, ref)
            reads.append(ref)
            return CONTENT if ref == base else None

        self.platform.raw_file = read
        self.s.sync()
        self.s.sync()
        self.assertEqual(reads, [base])
        self.platform.data['base_sha'] = 'new-base-missing-artifact'
        self.expire_observer()
        self.s.sync()
        key = self.s.store.db.execute('SELECT key FROM work_items WHERE id=?',
                                      (e['item_id'],)).fetchone()[0]
        self.assertIsNone(self.s.claim('handler', 'handler', key))
        self.assertEqual(reads, [base, 'new-base-missing-artifact'])

    def test_cli_will_not_approve_through_worker_mode(self):
        from control_plane import _service_command, parser
        from codeloop.cp.worker import WorkerService
        from unittest.mock import Mock

        args = parser().parse_args(['approve-handler-prototype', '--execution', 'run',
                                    '--prototype-sha', HEAD])
        worker = Mock(spec=WorkerService)
        with self.assertRaisesRegex(ValueError, 'WAIT_APPROVAL_OPERATOR_ONLY'):
            _service_command(worker, args)
        self.assertEqual(worker.mock_calls, [])
