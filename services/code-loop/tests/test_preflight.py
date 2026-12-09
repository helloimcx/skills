import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from codeloop import preflight


class PreflightRetryTests(unittest.TestCase):
    def test_blocked_result_is_observable_and_retry_is_rate_limited(self):
        record = preflight.record_failure(
            None,
            {'state': 'BLOCKED', 'code': 'GITHUB_UNREACHABLE',
             'source': 'github_api', 'next_step': 'Check network and retry.'},
            now=1000,
        )

        self.assertEqual(record['state'], 'BLOCKED')
        self.assertEqual(record['code'], 'GITHUB_UNREACHABLE')
        self.assertEqual(record['checked_at'], 1000)
        self.assertEqual(record['next_probe_at'], 1300)
        self.assertFalse(preflight.probe_due(record, now=1299))
        self.assertTrue(preflight.probe_due(record, now=1300))

    def test_unknown_is_distinct_from_blocked_and_backoff_is_capped(self):
        first = preflight.record_failure(
            None, {'state': 'UNKNOWN', 'code': 'PROBE_ERROR', 'source': 'runner'},
            now=0,
        )
        second = preflight.record_failure(
            first, {'state': 'BLOCKED', 'code': 'TOOL_MISSING', 'source': 'verify'},
            now=first['next_probe_at'],
        )
        for _ in range(12):
            second = preflight.record_failure(
                second, {'state': 'BLOCKED', 'code': 'TOOL_MISSING', 'source': 'verify'},
                now=second['next_probe_at'],
            )
        self.assertEqual(second['state'], 'BLOCKED')
        self.assertLessEqual(second['next_probe_at'] - second['checked_at'],
                             preflight.MAX_RETRY_SECONDS)
        self.assertGreaterEqual(second['attempts'], 2)

    def test_success_clears_block_and_stale_results_are_expired(self):
        blocked = preflight.record_failure(
            None, {'state': 'BLOCKED', 'code': 'AUTH_REQUIRED', 'source': 'github_api'},
            now=1000,
        )
        self.assertEqual(preflight.record_success(blocked), None)
        self.assertEqual(preflight.result_state(blocked, now=1000 + preflight.RESULT_TTL_SECONDS + 1),
                         'EXPIRED')

    def test_expired_result_stays_rate_limited_until_its_next_probe_and_redacts_secrets(self):
        blocked = preflight.record_failure(
            None, {'state': 'BLOCKED', 'code': 'AUTH_FAILED', 'source': 'github_api',
                   'next_step': 'Refresh token=ghp_' + ('x' * 30)},
            now=0, initial=3600,
        )
        self.assertEqual('EXPIRED', preflight.result_state(
            blocked, now=preflight.RESULT_TTL_SECONDS + 1))
        self.assertFalse(preflight.probe_due(
            blocked, now=preflight.RESULT_TTL_SECONDS + 1))
        self.assertEqual('Refresh [redacted]', blocked['next_step'])

    def test_error_classification_keeps_network_auth_rate_limit_and_unknown_distinct(self):
        self.assertEqual('NETWORK_UNREACHABLE', preflight.classify_error(
            'github_api', OSError('NETWORK_DNS_FAILED'))['code'])
        self.assertEqual('AUTH_FAILED', preflight.classify_error(
            'github_api', ValueError('HTTP_STATUS_401'))['code'])
        self.assertEqual('PERMISSION_DENIED', preflight.classify_error(
            'github_api', ValueError('HTTP_STATUS_403'))['code'])
        self.assertEqual('RATE_LIMITED', preflight.classify_error(
            'github_api', ValueError('HTTP_STATUS_429'))['code'])
        self.assertEqual('UNKNOWN', preflight.classify_error(
            'control_plane', RuntimeError('unexpected'))['state'])
        self.assertEqual('UNKNOWN', preflight.classify_error(
            'verification', TimeoutError())['state'])

    def test_local_preflight_checks_agent_and_verification_inputs_without_running_suite(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rules = root / 'rules.md'
            entry = root / 'entry.md'
            rules.write_text('rules', encoding='utf-8')
            entry.write_text('entry', encoding='utf-8')
            cfg = {'repo_cwd': str(root), 'rules_doc': str(rules),
                   'entry_doc': str(entry), 'spawn': {'command': ['agent']}}
            cp_cfg = {'verification': [['python', '-m', 'unittest', 'discover']]}
            result = preflight.check_local_dependencies(
                cfg, cp_cfg, which_fn=lambda name: '/usr/bin/' + name,
                module_probe_fn=lambda *args, **kwargs: type('Done', (), {'returncode': 0})())
            self.assertEqual('READY', result['state'])

            missing = preflight.check_local_dependencies(
                cfg, cp_cfg, which_fn=lambda name: None)
            self.assertEqual('SPAWN_TOOL_MISSING', missing['code'])

            missing_module = preflight.check_local_dependencies(
                cfg, cp_cfg, which_fn=lambda name: '/usr/bin/' + name,
                module_probe_fn=lambda *args, **kwargs: type('Done', (), {'returncode': 1})())
            self.assertEqual('VERIFY_TOOL_MISSING', missing_module['code'])


if __name__ == '__main__':
    unittest.main()
