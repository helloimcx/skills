import sys
import json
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

    def test_model_assisted_mode_uses_selected_model_and_records_actual_calls(self):
        actions = {
            'worker-disconnected': ['service.start_if_missing'],
            'collection-stale': ['discover.run_once'],
            'model-unavailable': [],
        }
        calls = []

        def model_runner(agent, model, scenario, evidence, allowed_actions, budget):
            calls.append((agent, model, scenario, budget))
            return json.dumps({
                'category': drill.EXPECTED[scenario]['diagnosis'],
                'summary': 'diagnosed ' + scenario,
                'findings': [{'claim': 'scenario observed', 'evidence': scenario}],
                'actions': [{'id': action} for action in actions[scenario]],
            })

        result = drill.run_drill(
            now=1_800_000_000, mode='model-assisted', agent='opencode',
            model='openai/test-model', model_budget=3,
            model_runner=model_runner)

        self.assertTrue(result['passed'], result['scenarios'])
        self.assertEqual('model-assisted', result['mode'])
        self.assertEqual({'agent': 'opencode', 'model': 'openai/test-model',
                          'model_source': 'explicit', 'budget': 3, 'calls': 3},
                         result['model'])
        self.assertEqual(3, len(calls))
        self.assertTrue(all(call[3] == 3 for call in calls))
        self.assertEqual(0, result['production_actions'])
        self.assertTrue(all(row['action_intents'] and
                            all(item['recorded'] for item in row['action_intents'])
                            for row in result['scenarios'][:2]))

    def test_model_assisted_mode_requires_budget_for_all_scenarios_before_calling(self):
        calls = []
        with self.assertRaisesRegex(ValueError, 'MODEL_BUDGET_TOO_LOW'):
            drill.run_drill(mode='model-assisted', agent='opencode',
                            model_budget=2,
                            model_runner=lambda *args: calls.append(args))
        self.assertEqual([], calls)

    def test_model_assisted_mode_fails_when_model_selects_wrong_action(self):
        def model_runner(agent, model, scenario, evidence, allowed_actions, budget):
            return json.dumps({
                'category': drill.EXPECTED[scenario]['diagnosis'],
                'summary': 'diagnosed ' + scenario,
                'findings': [],
                'actions': [{'id': 'unknown.action'}],
            })

        result = drill.run_drill(
            now=1_800_000_000, mode='model-assisted', agent='opencode',
            model_budget=3, model_runner=model_runner)
        self.assertFalse(result['passed'])
        worker = result['scenarios'][0]
        self.assertEqual([], worker['proposed_actions'])
        self.assertEqual(['unknown.action'], worker['model_result']['rejected_actions'])

    def test_rule_only_mode_does_not_invoke_model_runner(self):
        calls = []
        result = drill.run_drill(
            now=1_800_000_000,
            model_runner=lambda *args: calls.append(args))
        self.assertTrue(result['passed'])
        self.assertEqual('rule-only', result['mode'])
        self.assertEqual(0, result['model_calls'])
        self.assertEqual([], calls)


if __name__ == '__main__':
    unittest.main()
