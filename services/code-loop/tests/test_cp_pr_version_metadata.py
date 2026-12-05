"""Raw GitHub repository counters are not a repair/review input."""
import json
import unittest

from _service_test_base import ServiceTestsBase, git
from codeloop.cp.runtime import version
from codeloop.cp.task_version import task_version


class PRVersionMetadataTests(ServiceTestsBase):
    def _seed(self, service, remote, *, repair=True):
        pr = self.pr()
        repo = {'id': 42, 'full_name': 'owner/repo', 'size': 41036,
                'pushed_at': 'old', 'watchers_count': 1, 'archived': False}
        pr['head']['repo'] = dict(repo)
        pr['base']['repo'] = dict(repo)
        if repair:
            pr['reviews'] = [{'id': 77, 'state': 'REQUEST_CHANGES',
                              'user': {'id': 9}, 'body': 'fix it'}]
        remote.data['issues'] = [self.issue()]
        remote.data['prs'] = [pr]
        return pr

    def _noise(self, pr):
        for ref in ('head', 'base'):
            pr[ref]['repo'].update(size=41050, pushed_at='new', watchers_count=2)

    def _sync_fresh(self, service):
        self.expire_observer()
        service.sync()

    def test_repair_can_verify_report_and_publish_across_repo_metadata_updates(self):
        wt, cfg = self._worktree(origin=True)
        s, p = self._fresh(cfg)
        pr = self._seed(s, p)
        old = git(wt, 'rev-parse', 'HEAD')
        pr['head']['sha'] = old
        git(wt, 'push', 'origin', 'HEAD:refs/heads/fix/mocx/bug')
        s.sync()
        e = s.claim('handler', 'worker', item_id='repair:2')
        s.bind(e['id'], e['token'], wt, 'fix/mocx/bug')
        git(wt, 'commit', '--allow-empty', '-m', 'repair')
        self.assertTrue(s.verify(e['id'], e['token'])['passed'])
        self._noise(pr)
        self._sync_fresh(s)
        self.assertEqual(e['item_version'], s.meta('current_versions')['repair:2'])
        report = {'decision': 'APPROVE', 'reviewer': 'worker', 'summary': 'verified',
                  'action': 'edit_pr',
                  'payload': {'number': 2, 'title': 'fix', 'body': 'Closes #1'}}
        s.report(e['id'], e['token'], report)
        pr['head']['repo']['size'] += 1
        self.expire_observer()
        self.assertEqual({'number': 100}, s.publish(e['id'], e['token']))
        self.assertEqual('SUCCEEDED', s.store.db.execute(
            'SELECT state FROM executions WHERE id=?', (e['id'],)).fetchone()[0])
        self.assertEqual('SENT', s.store.db.execute(
            'SELECT state FROM outbox WHERE execution_id=?', (e['id'],)).fetchone()[0])

    def test_reviewer_keeps_same_input_on_nested_repo_noise(self):
        pr = self._seed(self.s, self.platform, repair=False)
        self.s.sync()
        e = self.s.claim('reviewer', 'worker', item_id='review:2')
        self._noise(pr)
        self._sync_fresh(self.s)
        self.assertEqual(e['item_version'], self.s.meta('current_versions')['review:2'])
        self.assertEqual('RUNNING', self.s.execution(e['id'], e['token'])[0]['state'])
        # The observer still carries raw source facts for display/diagnosis.
        self.assertEqual(41050, self.s.snapshot()['prs'][0]['head']['repo']['size'])

    def test_repair_fences_real_changes_even_when_repo_noise_is_present(self):
        changes = {
            'head': lambda pr, remote: pr['head'].update(sha='other-head'),
            'base': lambda pr, remote: remote.data.update(base_sha='new-base'),
            'review': lambda pr, remote: pr['reviews'][0].update(body='new review evidence'),
            'repo_identity': lambda pr, remote: pr['head']['repo'].update(id=43),
            'repo_archive': lambda pr, remote: pr['head']['repo'].update(archived=True),
            'checks': lambda pr, remote: pr['checks'].append({'name': 'ci', 'status': 'failure'}),
        }
        for label, change in changes.items():
            with self.subTest(label=label):
                s, p = self._fresh()
                pr = self._seed(s, p)
                s.sync()
                e = s.claim('handler', 'worker', item_id='repair:2')
                self._noise(pr)
                change(pr, p)
                self._sync_fresh(s)
                with self.assertRaisesRegex(ValueError, 'STALE_INPUT'):
                    s.execution(e['id'], e['token'])

    def test_post_merge_version_ignores_repo_counters_but_keeps_merge_identity(self):
        pr = self.pr()
        pr.update(state='closed', merged=True, merge_commit_sha='first')
        pr['head']['repo'] = {'id': 42, 'size': 100}
        payload = {'task': 'POST_MERGE_VERIFY', 'prs': [pr], 'base_sha': 'base1'}
        original = task_version(payload, {})
        pr['head']['repo']['size'] = 200
        self.assertEqual(original, task_version(payload, {}))
        pr['merge_commit_sha'] = 'other'
        self.assertNotEqual(original, task_version(payload, {}))

    def test_pr_version_ignores_only_repository_metadata_not_other_scope(self):
        pr = self.pr()
        pr['head']['repo'] = {'id': 1, 'owner': {'id': 7, 'login': 'owner'}}
        payload = {'pr': pr, 'issue': {'size': 1}}
        original = task_version(payload, {'policy_version': 'one'})
        pr['head']['repo']['future_platform_counter'] = 1
        self.assertEqual(original, task_version(payload, {'policy_version': 'one'}))
        self.assertNotEqual(original, task_version(payload, {'policy_version': 'two'}))
        payload['issue']['size'] = 2
        self.assertNotEqual(original, task_version(payload, {'policy_version': 'one'}))

    def test_legacy_active_version_survives_upgrade_but_not_real_change(self):
        pr = self._seed(self.s, self.platform)
        self.s.sync()
        e = self.s.claim('handler', 'worker', item_id='repair:2')
        row = self.s.store.db.execute('SELECT payload FROM work_items WHERE id=?',
                                      (e['item_id'],)).fetchone()
        old = version(json.loads(row['payload']), self.s.policy())
        self.s.store.db.execute('UPDATE work_items SET version=? WHERE id=?', (old, e['item_id']))
        self.s.store.db.execute('UPDATE executions SET item_version=? WHERE id=?', (old, e['id']))
        current = self.s.meta('current_versions')
        current['repair:2'] = old
        self.s.set_meta('current_versions', current)
        self._noise(pr)
        self._sync_fresh(self.s)
        self.assertEqual(old, self.s.meta('current_versions')['repair:2'])
        self.assertEqual('RUNNING', self.s.execution(e['id'], e['token'])[0]['state'])
        pr['head']['sha'] = 'new-head'
        self._sync_fresh(self.s)
        with self.assertRaisesRegex(ValueError, 'STALE_INPUT'):
            self.s.execution(e['id'], e['token'])


if __name__ == '__main__':
    unittest.main()
