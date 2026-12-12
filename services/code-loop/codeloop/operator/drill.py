"""Isolated rule-only and model-assisted Operator drills."""
import subprocess
import tempfile
import time
from pathlib import Path

from .. import agent_runners
from ..dash import health as dash_health
from ..dash import store as dash_store
from ..worker_task_executor import (WorkerTaskExecutor, build_diagnosis_prompt,
                                    normalize_requested_actions,
                                    parse_diagnosis_response)
from ..worker_task_protocol import MAINTENANCE_ACTIONS
from . import config, face, ingest, store


SCENARIOS = (
    {'name': 'worker-disconnected',
     'facts': {'worker': {'name': 'drill-worker', 'loop': 'discover',
                          'last_claim_age_seconds': 64801}}},
    {'name': 'collection-stale',
     'facts': {'last_ok_collect_age_seconds': 4501}},
    {'name': 'model-unavailable',
     'facts': {'model': {'name': 'drill-model', 'available': False}}},
)

# These are independent acceptance expectations. The detection, diagnosis and
# action-planning path below never reads them.
EXPECTED = {
    'worker-disconnected': {
        'rule': 'worker_stall', 'gate_decision': 'fired',
        'diagnosis': 'worker_stalled', 'actions': ['service.start_if_missing']},
    'collection-stale': {
        'rule': 'collect_stale', 'gate_decision': 'fired',
        'diagnosis': 'collection_stale', 'actions': ['collect_refresh']},
    'model-unavailable': {
        'rule': 'model_unavailable', 'gate_decision': 'skipped_rule',
        'diagnosis': 'model_unavailable', 'actions': ['escalate_human']},
}

ORG_REPO = 'drill__isolated'
MODEL_EXPECTED_ACTIONS = {
    'worker-disconnected': ['service.start_if_missing'],
    'collection-stale': ['discover.run_once'],
    'model-unavailable': [],
}


class _DrillAgent:
    """Runtime adapter whose logs and prompts stay under the drill temp dir."""
    def __init__(self, home):
        self.db_path = str(Path(home) / 'worker.sqlite')
        self.agent_popen_fn = subprocess.Popen


def _seed_dashboard_facts(db, facts, now):
    """Write only synthetic facts through the dashboard's normal store API."""
    last_ok = facts.get('last_ok_collect_at', now)
    pid = dash_store.upsert_project(
        db, ORG_REPO, 'drill-only', enabled=1, last_ok_collect_at=last_ok)

    worker = facts.get('worker')
    if worker:
        last_claim = now - worker['last_claim_age_seconds']
        dash_store.replace_machines(db, [{
            'id': 'drill-machine', 'name': worker['name'], 'enabled': 1,
            'revoked': 0, 'created_at': last_claim, 'last_seen': last_claim,
            'last_addr': '127.0.0.1', 'agent_version': 'drill',
            'projects': ORG_REPO,
        }])
        dash_store.replace_runtime(db, pid, {
            'work_items': [{
                'id': 1, 'key': 'drill-discover', 'kind': worker['loop'],
                'state': 'SUCCEEDED', 'priority': 0, 'version': 1,
                'payload': '{}', 'resources': '[]', 'created_at': last_claim,
            }],
            'executions': [{
                'id': 1, 'item_id': 1,
                'worker': worker['name'] + '/' + worker['loop'],
                'state': 'SUCCEEDED', 'result': '{}', 'worktree': '',
                'branch': '', 'head': '', 'expires_at': None,
                'created_at': last_claim,
            }],
            'leases': [], 'outbox': [], 'cp_events': [], 'commands': [],
        })


def detect_signals(db, facts, now):
    """Use the production dashboard alert rules, plus the model sensor fact.

    Model availability is not currently a dashboard health rule. The drill
    injects that sensor's deterministic alert into the same production Operator
    ingest gate so the self-dependency guard is tested as well.
    """
    # Keep discover's separate loop_stall rule just above the fixture's age so
    # this case isolates the worker-specific detector at its default threshold.
    signals = dash_health.alerts(db, now=now,
                                 config={'loop_stall_seconds': 64802})
    model = facts.get('model')
    if model and not model.get('available', True):
        signals.append({
            'severity': 'warn', 'rule': 'model_unavailable',
            'org_repo': ORG_REPO, 'key': 'model-' + model['name'],
            'message': 'model provider %s is unavailable' % model['name'],
        })
    return signals


def _diagnose(signal, gate_decision, facts, now):
    """Apply deterministic diagnosis rules to observed evidence."""
    if signal is None:
        return {'category': 'no_signal', 'summary': 'No signal was detected',
                'evidence': []}
    rule = signal.get('rule')
    if rule == 'worker_stall':
        worker = facts.get('worker') or {}
        age = worker.get('last_claim_age_seconds', 0)
        summary = ('Worker %s has no recent %s claim (%.0f seconds); '
                   'the worker or its scheduler may be unavailable.'
                   % (worker.get('name', 'unknown'),
                      worker.get('loop', 'unknown'), age))
        return {'category': 'worker_stalled', 'summary': summary,
                'subject': worker.get('name', 'unknown'),
                'evidence': [signal.get('message', ''),
                             'last_claim_age_seconds=%d' % age]}
    if rule == 'collect_stale':
        age = facts.get('last_ok_collect_age_seconds', 0)
        return {'category': 'collection_stale',
                'summary': 'Last successful collection is %.0f seconds old.' % age,
                'subject': ORG_REPO,
                'evidence': [signal.get('message', ''),
                             'last_ok_collect_age_seconds=%d' % age]}
    if rule == 'model_unavailable':
        model = facts.get('model') or {}
        return {'category': 'model_unavailable',
                'summary': ('Model provider %s is unavailable; the Operator gate '
                            'rejected this unapproved rule (%s), so no model round '
                            'should be spawned.'
                            % (model.get('name', 'unknown'),
                               (gate_decision or {}).get('reason', 'no gate reason'))),
                'subject': model.get('name', 'unknown'),
                'evidence': [signal.get('message', '')]}
    return {'category': 'unknown_signal',
            'summary': 'No deterministic diagnosis rule matches %s.' % rule,
            'evidence': [signal.get('message', '')]}


def _plan_actions(diagnosis, allowed_actions):
    """Select a proposed action from diagnosed category and real allowlists."""
    policy = {
        'worker_stalled': ('service.start_if_missing',
                           'Check whether the registered worker service is running.'),
        'collection_stale': ('collect_refresh',
                             'Request a refresh of the isolated project snapshot.'),
        'model_unavailable': ('escalate_human',
                              'Model unavailable; human follow-up is required.'),
    }
    choice = policy.get(diagnosis.get('category'))
    if choice is None:
        return []
    verb, detail = choice
    if verb not in allowed_actions:
        return []
    target = diagnosis.get('subject', '')
    if diagnosis.get('category') == 'model_unavailable':
        target = ORG_REPO + ':' + target
    return [{'verb': verb, 'target': target, 'detail': detail}]


def _record_intents(actions, allowed_actions):
    """A dry-run executor that records valid intents and performs no action."""
    receipts = []
    for action in actions:
        verb = action.get('verb')
        receipts.append({
            'verb': verb, 'target': action.get('target', ''),
            'recorded': verb in allowed_actions,
            'state': 'INTENT_RECORDED' if verb in allowed_actions else 'REJECTED',
        })
    return receipts


def _assertions(name, signals, decisions, diagnosis, actions, intents, allowed,
                expected_actions=None):
    expected = EXPECTED[name]
    actual_actions = [action.get('verb') for action in actions]
    expected_actions = expected['actions'] if expected_actions is None else expected_actions
    signal = signals[0] if signals else None
    decision = decisions[0] if decisions else None
    checks = {
        'signal_count_matches_expected': len(signals) == 1,
        'signal_matches_expected': bool(signal)
        and signal.get('rule') == expected['rule'],
        'gate_matches_expected': (decision or {}).get('decision')
        == expected['gate_decision'],
        'diagnosis_matches_expected': diagnosis.get('category')
        == expected['diagnosis'],
        'actions_match_expected': actual_actions == expected_actions,
        'actions_are_allowlisted': all(action in allowed for action in actual_actions),
        'action_intents_recorded': len(intents) == len(actions)
        and all(intent['recorded'] for intent in intents),
    }
    checks['passed'] = all(checks.values())
    return checks


def _run_model_session(agent, model, scenario, evidence, allowed_actions,
                       model_budget, home):
    """Invoke the selected production runner with the production diagnosis prompt."""
    argv = agent_runners.coordinator_argv(
        agent, model, task_type='worker.project_diagnose')
    prompt = build_diagnosis_prompt(evidence, allowed_actions)
    executor = WorkerTaskExecutor(_DrillAgent(home))
    task = {'id': 'operator-drill-' + scenario,
            'task_type': 'worker.project_diagnose'}
    stdout, _log_path = executor._run_session(
        task, agent, argv, prompt, str(home))
    return stdout


def run_drill(now=None, mode='rule-only', agent=None, model=None,
              model_budget=None, model_runner=None):
    """Run isolated scenarios; model-assisted mode is explicit and dry-run only."""
    now = time.time() if now is None else now
    if mode not in ('rule-only', 'model-assisted'):
        raise ValueError('DRILL_MODE_INVALID')
    if mode == 'model-assisted':
        if not agent:
            raise ValueError('MODEL_AGENT_REQUIRED')
        if model_budget is None:
            model_budget = len(SCENARIOS)
        if (isinstance(model_budget, bool) or not isinstance(model_budget, int)
                or model_budget < len(SCENARIOS) or model_budget > 10):
            raise ValueError('MODEL_BUDGET_TOO_LOW: expected %s..10 calls'
                             % len(SCENARIOS))
        agent, model = agent_runners.validate_coordinator(agent, model)
    elif agent is not None or model is not None or model_budget is not None:
        raise ValueError('MODEL_OPTIONS_REQUIRE_MODEL_ASSISTED_MODE')
    results = []
    model_calls = 0
    with tempfile.TemporaryDirectory(prefix='code-loop-operator-drill-') as home:
        cfg = config.load_operator_config({'operator': {'enabled': True}})
        allowed = set(cfg['maintenance_actions']) | set(face.OPERATOR_VERBS)
        worker_allowed = set(cfg['maintenance_actions']) & set(MAINTENANCE_ACTIONS)
        for scenario in SCENARIOS:
            facts = scenario['facts']
            scenario_facts = dict(facts)
            if 'last_ok_collect_age_seconds' in facts:
                scenario_facts['last_ok_collect_at'] = (
                    now - facts['last_ok_collect_age_seconds'])
            scenario_home = Path(home) / scenario['name']
            scenario_home.mkdir()
            dashboard = dash_store.connect(scenario_home / 'dashboard.sqlite')
            operator = store.open_store(scenario_home)
            try:
                _seed_dashboard_facts(dashboard, scenario_facts, now)
                signals = detect_signals(dashboard, scenario_facts, now)
                decisions = ingest.ingest_alerts(
                    operator, cfg, signals, now=now, home=scenario_home)
                signal = signals[0] if signals else None
                decision = decisions[0] if decisions else None
                expected_actions = None
                if mode == 'model-assisted':
                    evidence = {'observed_at': now, 'scenario': scenario['name'],
                                'facts': facts, 'signals': signals,
                                'gate_decisions': decisions}
                    runner = model_runner or _run_model_session
                    model_calls += 1
                    try:
                        if model_runner is None:
                            response = runner(agent, model, scenario['name'], evidence,
                                              worker_allowed, model_budget,
                                              scenario_home)
                        else:
                            response = runner(agent, model, scenario['name'], evidence,
                                              worker_allowed, model_budget)
                        model_answer = parse_diagnosis_response(response)
                        diagnosis = {'category': model_answer['category'],
                                     'summary': model_answer['summary'],
                                     'findings': model_answer['findings'],
                                     'evidence': [signal.get('message', '')]
                                     if signal else []}
                        requested, rejected = normalize_requested_actions(
                            model_answer['actions'], worker_allowed)
                        actions = [{'verb': action_id, 'target': ORG_REPO,
                                    'detail': 'Model proposed; dry-run only.'}
                                   for action_id in requested]
                        intents = _record_intents(actions, worker_allowed)
                        expected_actions = MODEL_EXPECTED_ACTIONS[scenario['name']]
                        model_result = {'category': model_answer['category'],
                                        'summary': model_answer['summary'],
                                        'rejected_actions': rejected}
                    except Exception as exc:
                        diagnosis = {'category': '', 'summary': '', 'findings': [],
                                     'evidence': []}
                        actions, intents = [], []
                        model_result = {'error': '%s: %s'
                                        % (type(exc).__name__, str(exc)[:300])}
                else:
                    diagnosis = _diagnose(signal, decision, scenario_facts, now)
                    actions = _plan_actions(diagnosis, allowed)
                    intents = _record_intents(actions, allowed)
                checks = _assertions(scenario['name'], signals, decisions,
                                     diagnosis, actions, intents,
                                     worker_allowed if mode == 'model-assisted' else allowed,
                                     expected_actions=expected_actions)
                result = {
                    'scenario': scenario['name'], 'input': facts,
                    'signals': signals, 'gate_decision': (decision or {}).get('decision'),
                    'gate_decisions': decisions,
                    'diagnosis': diagnosis, 'proposed_actions': actions,
                    'action_intents': intents, 'assertions': checks,
                }
                if mode == 'model-assisted':
                    result['model_result'] = model_result
                results.append(result)
            finally:
                dashboard.close()
                operator.db.close()
    output = {
        'mode': mode,
        'coverage': {
            'signal_detection': 'dashboard health alert rules plus model sensor fact',
            'signal_gate': 'production operator ingest gate',
            'diagnosis': ('production worker diagnosis prompt and parser'
                          if mode == 'model-assisted' else
                          'deterministic rules over observed signals and scenario facts'),
            'action_planning': ('production worker maintenance action allowlist'
                                if mode == 'model-assisted' else
                                'production Operator/worker action allowlists'),
            'action_execution': 'intent recording only',
        },
        'model_calls': model_calls, 'production_actions': 0,
        'passed': all(result['assertions']['passed'] for result in results),
        'scenarios': results,
    }
    if mode == 'model-assisted':
        output['model'] = {'agent': agent, 'model': model,
                           'model_source': 'explicit' if model else 'agent-default',
                           'budget': model_budget, 'calls': model_calls}
    return output
