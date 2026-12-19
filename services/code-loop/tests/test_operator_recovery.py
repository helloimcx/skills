"""Persistent, bounded recovery checks for Operator mitigations (issue #14)."""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from codeloop.operator import config as op_config
from codeloop.operator import face, recovery, store as op_store, wiring


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.saved_wired = set(face.WIRED)
        self.saved_executor = face._EXECUTOR
        face.WIRED.clear()
        face.WIRED.update({'no_op', 'sweep_expired', 'collect_refresh',
                           'command_resend', 'wal_checkpoint'})
        face._EXECUTOR = lambda verb, target, detail: {'ok': True, 'verb': verb}
        self.home = tempfile.mkdtemp(prefix='op-recovery-')
        self.store = op_store.open_store(self.home)
        item, _ = op_store.put_signal(
            self.store, source='alert', kind='collect_stale', key='project:collect',
            payload={'message': 'collect is stale'}, org_repo='org__repo', now=1000)
        self.claim = face.claim(self.store, worker='HOST/operator', ttl=1800,
                                item_id=item['id'])

    def tearDown(self):
        self.store.db.close()
        face.WIRED.clear()
        face.WIRED.update(self.saved_wired)
        face._EXECUTOR = self.saved_executor

    def _mitigated(self, now=None, policy=None):
        face.act(self.store, self.claim['id'], self.claim['token'],
                 'collect_refresh')
        result = {'signal': 'op:alert:project:collect', 'diagnosis': 'refresh ran',
                  'actions': [{'verb': 'collect_refresh', 'target': '', 'detail': ''}],
                  'outcome': 'MITIGATED_WATCHING', 'evidence': []}
        face.report(self.store, self.claim['id'], self.claim['token'], result,
                    now=now, recovery_policy=policy)

    def test_mitigated_report_persists_recovery_check_across_restart(self):
        now = time.time()
        policy = {'recovery_initial_backoff_seconds': 20,
                  'recovery_max_backoff_seconds': 60,
                  'recovery_max_attempts': 4,
                  'recovery_deadline_seconds': 300}
        self._mitigated(now=now, policy=policy)
        checks = recovery.checks(self.store)
        self.assertEqual(len(checks), 1)
        self.assertEqual(checks[0]['state'], 'PENDING')
        self.assertEqual(checks[0]['verb'], 'collect_refresh')
        self.assertEqual(checks[0]['next_check_at'], now + 20)
        check_id = checks[0]['id']
        duplicate = recovery.plan_report(
            self.store, self.claim['id'],
            {'outcome': 'MITIGATED_WATCHING',
             'actions': [{'verb': 'collect_refresh', 'target': '', 'detail': ''}]},
            policy=policy, now=now + 1)
        with self.store.transaction():
            self.assertEqual(recovery.persist_plans(self.store, duplicate), 0)
        self.assertEqual(len(recovery.checks(self.store)), 1)

        self.store.db.close()
        self.store = op_store.open_store(self.home)
        reopened = recovery.checks(self.store)
        self.assertEqual([row['id'] for row in reopened], [check_id])
        self.assertEqual(reopened[0]['incident_key'], 'op:alert:project:collect')
        recovery.run_due(self.store,
                         lambda row: {'state': 'ANOMALY_DISAPPEARED',
                                      'evidence': {'fresh_collect': True}},
                         now=now + 20)
        self.assertEqual(recovery.checks(self.store)[0]['state'],
                         'ANOMALY_DISAPPEARED')

    def test_mitigated_watching_requires_a_recoverable_audited_action(self):
        result = {'signal': 'op:alert:project:collect', 'diagnosis': 'done',
                  'actions': [], 'outcome': 'MITIGATED_WATCHING', 'evidence': []}
        with self.assertRaisesRegex(ValueError, 'RECOVERY_ACTION_REQUIRED'):
            face.report(self.store, self.claim['id'], self.claim['token'], result)

    def test_mitigated_watching_rejects_actions_without_recovery_probes(self):
        result = {'signal': 'op:alert:project:collect', 'diagnosis': 'no-op',
                  'actions': [{'verb': 'no_op', 'target': '', 'detail': ''}],
                  'outcome': 'MITIGATED_WATCHING', 'evidence': []}
        with self.assertRaisesRegex(ValueError, 'RECOVERY_ACTION_UNSUPPORTED'):
            face.report(self.store, self.claim['id'], self.claim['token'], result)

    def test_checks_back_off_and_escalate_after_bounded_attempts(self):
        now = time.time()
        policy = {'recovery_initial_backoff_seconds': 10,
                  'recovery_max_backoff_seconds': 30,
                  'recovery_max_attempts': 2,
                  'recovery_deadline_seconds': 300}
        self._mitigated(now=now, policy=policy)
        checker = lambda row: {'state': 'PENDING', 'evidence': {'alert': 'still present'}}
        self.assertEqual(recovery.run_due(self.store, checker, now=now + 9), 0)
        self.assertEqual(recovery.run_due(self.store, checker, now=now + 10), 1)
        first = recovery.checks(self.store)[0]
        self.assertEqual(first['state'], 'PENDING')
        self.assertEqual(first['attempt_count'], 1)
        self.assertEqual(first['next_check_at'], now + 20)
        self.assertEqual(recovery.run_due(self.store, checker, now=now + 20), 1)
        final = recovery.checks(self.store)[0]
        self.assertEqual(final['state'], 'UNRESOLVED')
        self.assertEqual(final['attempt_count'], 2)
        self.assertEqual(final['last_evidence'], {'alert': 'still present'})
        escalation = self.store.db.execute(
            "SELECT key,payload FROM work_items WHERE kind='operator' AND key LIKE 'op:recovery:%'")
        self.assertEqual(escalation.fetchone()['key'], 'op:recovery:%s' % final['id'])

    def test_disappeared_alert_is_a_distinct_terminal_outcome(self):
        now = time.time()
        self._mitigated(now=now, policy={'recovery_initial_backoff_seconds': 1,
                                         'recovery_max_backoff_seconds': 5,
                                         'recovery_max_attempts': 3,
                                         'recovery_deadline_seconds': 20})
        recovery.run_due(self.store,
                         lambda row: {'state': 'ANOMALY_DISAPPEARED',
                                      'evidence': {'fresh_collect': True,
                                                   'matching_alerts': 0}},
                         now=now + 1)
        row = recovery.checks(self.store)[0]
        self.assertEqual(row['state'], 'ANOMALY_DISAPPEARED')
        self.assertTrue(row['last_evidence']['fresh_collect'])

    def test_action_specific_probes_cover_collect_command_and_wal(self):
        from codeloop.dash import store as dash_store
        db_path = self.home + '/dashboard.sqlite'
        now = time.time()
        dashboard = dash_store.connect(db_path)
        try:
            dash_store.upsert_project(dashboard, 'org__repo', enabled=1,
                                      last_ok_collect_at=now + 1)
        finally:
            dashboard.close()
        projects = self.home + '/projects'
        checker = wiring.make_recovery_checker(projects, db_path)
        common = {'incident': {'kind': 'collect_stale', 'key': 'collect',
                               'org_repo': 'org__repo'},
                  'receipt': {}, 'acted_at': now, 'target': ''}
        collect = checker(dict(common, verb='collect_refresh'))
        self.assertEqual(collect['state'], 'ANOMALY_DISAPPEARED')
        self.assertEqual(collect['evidence']['matching_alerts'], 0)

        from codeloop.cp.store import Store
        project_dir = Path(projects) / 'org__repo' / 'state'
        project_dir.mkdir(parents=True)
        project = Store(project_dir)
        try:
            command, _created = project.enqueue_command('repair_round', 14)
            project.db.execute("UPDATE commands SET state='SPAWNED' WHERE id=?",
                               (command['id'],))
        finally:
            project.db.close()
        command_check = checker(dict(common, verb='command_resend',
                                     target='repair_round:14:org__repo',
                                     receipt={'command': command['id']}))
        self.assertEqual(command_check['state'], 'RECOVERED')
        self.assertEqual(command_check['evidence']['state'], 'SPAWNED')

        wal_path = self.home + '/wal.sqlite'
        import sqlite3
        wal = sqlite3.connect(wal_path)
        try:
            wal.execute('PRAGMA journal_mode=WAL')
            wal.execute('CREATE TABLE sample (value TEXT)')
            wal.execute('INSERT INTO sample VALUES (?)', ('value',))
            wal.commit()
            wal.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        finally:
            wal.close()
        wal_check = checker(dict(common, verb='wal_checkpoint',
                                 target=wal_path, receipt={}))
        self.assertEqual(wal_check['state'], 'RECOVERED')
        self.assertEqual(wal_check['evidence']['log'],
                         wal_check['evidence']['checkpointed'])

    def test_action_report_and_real_collect_probe_complete_end_to_end(self):
        from codeloop.dash import store as dash_store
        db_path = self.home + '/dashboard-e2e.sqlite'
        now = time.time()
        face.act(self.store, self.claim['id'], self.claim['token'],
                 'collect_refresh')
        acted_at = self.store.db.execute(
            "SELECT created_at FROM events WHERE kind='operator.act' "
            'ORDER BY id DESC LIMIT 1').fetchone()['created_at']
        dashboard = dash_store.connect(db_path)
        try:
            dash_store.upsert_project(dashboard, 'org__repo', enabled=1,
                                      last_ok_collect_at=acted_at + 1)
        finally:
            dashboard.close()
        result = {'signal': 'op:alert:project:collect', 'diagnosis': 'refresh ran',
                  'actions': [{'verb': 'collect_refresh', 'target': '', 'detail': ''}],
                  'outcome': 'MITIGATED_WATCHING', 'evidence': []}
        policy = {'recovery_initial_backoff_seconds': 1,
                  'recovery_max_backoff_seconds': 5,
                  'recovery_max_attempts': 3,
                  'recovery_deadline_seconds': 20}
        face.report(self.store, self.claim['id'], self.claim['token'], result,
                    now=now, recovery_policy=policy)
        checker = wiring.make_recovery_checker(self.home + '/projects', db_path)
        recovery.run_due(self.store, checker, now=now + 2)
        row = recovery.checks(self.store)[0]
        self.assertEqual(row['state'], 'ANOMALY_DISAPPEARED')
        self.assertTrue(row['last_evidence']['fresh_collect'])
        self.assertEqual(row['last_evidence']['matching_alerts'], 0)

    def test_recovery_policy_is_bounded_and_validated(self):
        valid = op_config.load_operator_config({'operator': {'enabled': True}})
        self.assertEqual(valid['recovery_max_attempts'], 5)
        with self.assertRaisesRegex(ValueError, 'max_backoff_seconds'):
            op_config.load_operator_config({'operator': {
                'enabled': True, 'recovery_initial_backoff_seconds': 60,
                'recovery_max_backoff_seconds': 30}})


if __name__ == '__main__':
    unittest.main()
