"""Regression: operator_round with a claude-style argv (None = "use this
machine's registered spawn command") must fall back to DEFAULT_COMMAND.
Production catch 2026-10-08: both live rounds FAILED with
"TypeError: 'NoneType' object is not subscriptable" because resolve_command
subscripted the None argv after a successful claim."""
import socket
import sys as _sys
import tempfile
import json
import unittest
from pathlib import Path as _Path
from types import SimpleNamespace
from unittest import mock

for _p in (str(_Path(__file__).resolve().parents[1]),
           str(_Path(__file__).resolve().parents[1] / "scripts")):
    if _p not in _sys.path:
        _sys.path.insert(0, _p)

from codeloop import trigger
from codeloop.operator import round as round_module
from codeloop.operator import store as op_store


class ExecuteOperatorRoundTests(unittest.TestCase):
    def test_model_failure_classification_separates_provider_and_system_errors(self):
        self.assertEqual(round_module.classify_failure('HTTP 429 rate limit'),
                         'rate_limited')
        self.assertEqual(round_module.classify_failure('model unavailable (503)'),
                         'model_unavailable')
        self.assertEqual(round_module.classify_failure('connection refused'),
                         'system_error')
        self.assertEqual(round_module.classify_failure('', timed_out=True),
                         'timeout')

    def test_retry_requires_explicit_fallback_budget_and_no_started_action(self):
        self.assertTrue(round_module.retry_allowed(
            'rate_limited', attempt=1, max_attempts=2,
            fallback_count=1, action_started=False))
        self.assertFalse(round_module.retry_allowed(
            'system_error', attempt=1, max_attempts=2,
            fallback_count=1, action_started=False))
        self.assertFalse(round_module.retry_allowed(
            'rate_limited', attempt=1, max_attempts=2,
            fallback_count=0, action_started=False))
        self.assertFalse(round_module.retry_allowed(
            'rate_limited', attempt=1, max_attempts=2,
            fallback_count=1, action_started=True))
        self.assertFalse(round_module.retry_allowed(
            'rate_limited', attempt=2, max_attempts=2,
            fallback_count=1, action_started=False))

    def test_manual_primary_cannot_repeat_as_a_fallback(self):
        with self.assertRaisesRegex(ValueError, 'duplicate route'):
            round_module._policy({'_operator_execution': {
                'fallback_models': [{'agent': 'opencode',
                                     'model': 'kimi-for-coding/k3'}]}},
                primary={'agent': 'opencode', 'model': 'kimi-for-coding/k3'})

    def test_unavailable_primary_uses_only_the_configured_fallback(self):
        home = tempfile.mkdtemp(prefix='op-fallback-')
        store = op_store.open_store(home)
        payload = {'_operator_execution': {
            'fallback_models': [{'agent': 'opencode',
                                 'model': 'kimi-for-coding/k3'}],
            'max_attempts': 2, 'attempt_timeout_seconds': 60,
            'idle_timeout_seconds': 30, 'retry_backoff_seconds': 0}}
        item, _ = op_store.put_signal(store, source='manual', kind='manual',
                                      key='fallback-1', payload=payload)
        number = store.db.execute('SELECT rowid FROM work_items WHERE id=?',
                                  (item['id'],)).fetchone()[0]
        store.enqueue_command('operator_round', number=number,
                              agent='opencode', model='bad/model')
        command = store.mark_dispatched(store.pending_commands()[0]['id'],
                                        socket.gethostname())
        spawned, threads = [], []

        def spawn_argv(agent_name, model=None):
            if model == 'bad/model':
                raise ValueError('model unavailable (503)')
            return ['/fake/' + agent_name, model]

        def fake_spawn(cfg, state_dir, prompt, dry_run, **kwargs):
            spawned.append(cfg['spawn']['command'])
            return {'pid': None, 'argv': cfg['spawn']['command'],
                    'log': kwargs.get('log_path'), 'proc': None}

        class ThreadStub:
            def __init__(self, target, args, daemon):
                self.target, self.args = target, args
            def start(self):
                threads.append(self.args)

        agent = SimpleNamespace(spawn_argv_fn=spawn_argv)
        try:
            with mock.patch.object(round_module.op_store, 'open_store',
                                   lambda: store), \
                 mock.patch.object(round_module.trigger, 'spawn_worker', fake_spawn), \
                 mock.patch.object(round_module.threading, 'Thread', ThreadStub):
                round_module.execute_operator_round(agent, {
                    'id': command['id'], 'action': 'operator_round',
                    'number': number, 'item': item['id'], 'agent': 'opencode',
                    'model': 'bad/model'})
        finally:
            store.db.close()
        reader = op_store.open_store(home)
        try:
            events = [e for e in reader.events_after()
                      if e['kind'] == 'operator.model_attempt']
            self.assertEqual(spawned, [['/fake/opencode', 'kimi-for-coding/k3']])
            self.assertEqual([(e['payload']['execution'], e['payload']['attempt'],
                               e['payload']['state']) for e in events], [
                (events[0]['payload']['execution'], 1, 'started'),
                (events[0]['payload']['execution'], 1, 'finished'),
                (events[0]['payload']['execution'], 2, 'started')])
            self.assertEqual(events[1]['payload']['failure_class'],
                             'model_unavailable')
            self.assertEqual(events[2]['payload']['agent'], 'opencode')
            cmd = reader.db.execute('SELECT state FROM commands WHERE id=?',
                                    (command['id'],)).fetchone()
            self.assertEqual(cmd['state'], 'SPAWNED')
            self.assertEqual(len(threads), 1)
            self.assertEqual(threads[0][3]['id'], events[0]['payload']['execution'])
        finally:
            reader.db.close()

    def run_round(self, spawn_argv_result):
        """Drive one operator_round command through the live executor with a
        stubbed spawn; returns (command_row, captured_argv)."""
        home = tempfile.mkdtemp(prefix='op-exec-')
        store = op_store.open_store(home)
        item, _ = op_store.put_signal(store, source='manual', kind='manual',
                                      key='k1', payload={}, now=1.0)
        row = store.db.execute('SELECT rowid FROM work_items WHERE id=?',
                               (item['id'],)).fetchone()
        store.enqueue_command('operator_round', number=row['rowid'], agent='claude')
        pending = store.pending_commands()[0]
        machine = socket.gethostname()
        claimed = store.mark_dispatched(pending['id'], machine)
        captured = {}

        def fake_spawn(cfg, state_dir, prompt, dry_run, **kw):
            captured['argv'] = cfg['spawn']['command']
            return {'pid': None, 'argv': captured['argv'], 'log': None,
                    'proc': None}

        agent = SimpleNamespace(spawn_argv_fn=lambda a, m=None: spawn_argv_result)
        try:
            with mock.patch.object(round_module.op_store, 'open_store',
                                   lambda: store), \
                 mock.patch.object(round_module.trigger, 'spawn_worker',
                                   fake_spawn):
                round_module.execute_operator_round(agent, {
                    'id': claimed['id'], 'action': 'operator_round',
                    'number': claimed['number'], 'item': item['id'],
                    'agent': 'claude'})
        finally:
            store.db.close()
        reader = op_store.open_store(home)
        try:
            cmd = reader.db.execute('SELECT * FROM commands WHERE id=?',
                                    (claimed['id'],)).fetchone()
            return dict(cmd), captured['argv']
        finally:
            reader.db.close()

    def run_round(self, spawn_argv_result, cli_patches=None):
        """Drive one operator_round command through the live executor with a
        stubbed spawn; returns (command_row, captured_argv)."""
        home = tempfile.mkdtemp(prefix='op-exec-')
        store = op_store.open_store(home)
        item, _ = op_store.put_signal(store, source='manual', kind='manual',
                                      key='k1', payload={}, now=1.0)
        row = store.db.execute('SELECT rowid FROM work_items WHERE id=?',
                               (item['id'],)).fetchone()
        store.enqueue_command('operator_round', number=row['rowid'], agent='claude')
        pending = store.pending_commands()[0]
        machine = socket.gethostname()
        claimed = store.mark_dispatched(pending['id'], machine)
        captured = {}

        def fake_spawn(cfg, state_dir, prompt, dry_run, **kw):
            captured['argv'] = cfg['spawn']['command']
            return {'pid': None, 'argv': captured['argv'], 'log': None,
                    'proc': None}

        agent = SimpleNamespace(spawn_argv_fn=lambda a, m=None: spawn_argv_result)
        cli_patch = mock.patch.multiple('codeloop.cli', **(cli_patches or {})) \
            if cli_patches else mock.patch.object(round_module.trigger,
                                                  'DEFAULT_COMMAND',
                                                  list(trigger.DEFAULT_COMMAND))
        try:
            with mock.patch.object(round_module.op_store, 'open_store',
                                   lambda: store), \
                 mock.patch.object(round_module.trigger, 'spawn_worker',
                                   fake_spawn), \
                 cli_patch, \
                 mock.patch('codeloop.agent_runners.opencode.native_exe_for',
                            side_effect=lambda path: 'C:/fake/native/claude.exe'
                            if path.endswith('claude.CMD') else None):
                round_module.execute_operator_round(agent, {
                    'id': claimed['id'], 'action': 'operator_round',
                    'number': claimed['number'], 'item': item['id'],
                    'agent': 'claude'})
        finally:
            store.db.close()
        reader = op_store.open_store(home)
        try:
            cmd = reader.db.execute('SELECT * FROM commands WHERE id=?',
                                    (claimed['id'],)).fetchone()
            return dict(cmd), captured['argv']
        finally:
            reader.db.close()

    def test_explicit_argv_is_used(self):
        argv = ['echo', 'preset']
        cmd, used = self.run_round(argv)
        self.assertEqual(cmd['state'], 'SPAWNED', cmd['fail_reason'])
        self.assertEqual(used, argv)

    def test_none_argv_resolves_default_through_native_exe(self):
        """Production catch 2026-10-08: bare `claude` resolves to the npm
        .CMD shim and `cmd.exe /c <shim>` + DETACHED exits 1 with zero
        output — the opencode silent-death lesson. The operator fallback
        must bind the native exe, like every working loop registration."""
        cmd, argv = self.run_round(None, cli_patches={
            'resolve_command': lambda argv: ['cmd.exe', '/c',
                                             'C:/fake/npm/claude.CMD'] + argv[1:],
        })
        self.assertEqual(cmd['state'], 'SPAWNED', cmd['fail_reason'])
        self.assertEqual(argv, ['C:/fake/native/claude.exe',
                                '-p', '--dangerously-skip-permissions'])

    def test_fallback_without_resolvable_native_keeps_resolved_argv(self):
        """A shim whose target cannot be resolved degrades honestly to the
        resolved argv (no invention) — spawn may fail loudly downstream."""
        cmd, argv = self.run_round(None, cli_patches={
            'resolve_command': lambda argv: ['cmd.exe', '/c',
                                             'C:/fake/npm/missing.CMD'] + argv[1:],
        })
        self.assertEqual(cmd['state'], 'SPAWNED', cmd['fail_reason'])
        self.assertEqual(argv, ['cmd.exe', '/c', 'C:/fake/npm/missing.CMD',
                                '-p', '--dangerously-skip-permissions'])


if __name__ == '__main__':
    unittest.main()
