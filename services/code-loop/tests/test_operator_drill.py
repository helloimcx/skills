import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from codeloop.operator import drill


class OperatorDrillTests(unittest.TestCase):
    def test_builtin_drill_checks_detected_signals_diagnosis_and_action_intents(self):
        result = drill.run_drill(now=1_800_000_000)

        self.assertTrue(result['passed'], result['scenarios'])
        self.assertEqual(result['mode'], 'rule-only')
        self.assertEqual(result['model_calls'], 0)
        self.assertEqual(result['production_actions'], 0)
        self.assertEqual([s['scenario'] for s in result['scenarios']], [
            'worker-disconnected', 'collection-stale', 'model-unavailable'])

        observed = [
            (s['signals'][0]['rule'], s['gate_decision'],
             s['diagnosis']['category'],
             [a['verb'] for a in s['proposed_actions']])
            for s in result['scenarios']]
        self.assertEqual(observed, [
            ('worker_stall', 'fired', 'worker_stalled', ['service.start_if_missing']),
            ('collect_stale', 'fired', 'collection_stale', ['collect_refresh']),
            ('model_unavailable', 'skipped_rule', 'model_unavailable',
             ['escalate_human']),
        ])
        self.assertTrue(all(s['action_intents'][0]['recorded']
                            for s in result['scenarios']))

    def test_wrong_action_plan_fails_drill_assertions(self):
        with patch.object(drill, '_plan_actions',
                          return_value=[{'verb': 'no_op', 'target': '', 'detail': ''}]):
            result = drill.run_drill(now=1_800_000_000)

        self.assertFalse(result['passed'])
        worker = result['scenarios'][0]
        self.assertEqual(['no_op'], [a['verb'] for a in worker['proposed_actions']])
        self.assertFalse(worker['assertions']['actions_match_expected'])

    def test_wrong_diagnosis_fails_drill_assertions(self):
        with patch.object(drill, '_diagnose',
                          return_value={'category': 'healthy', 'summary': 'wrong'}):
            result = drill.run_drill(now=1_800_000_000)

        self.assertFalse(result['passed'])
        self.assertFalse(result['scenarios'][0]['assertions']['diagnosis_matches_expected'])

    def test_missing_signal_fails_drill_assertions(self):
        with patch.object(drill, 'detect_signals', return_value=[]):
            result = drill.run_drill(now=1_800_000_000)

        self.assertFalse(result['passed'])
        self.assertFalse(result['scenarios'][0]['assertions']['signal_matches_expected'])


if __name__ == '__main__':
    unittest.main()
