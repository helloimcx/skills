"""Operator round execution: the agent-side operator_round branch.

Deliberately self-contained on the serve host: claim from the machine-level
operator store, build the prompt (rules doc + signal identity + CLI contract,
never the payload — 门铃不是信封), spawn headless detached, ack SPAWNED, and
watch the process (death → FAILED verdict, #229 semantics scoped locally).
No worktree, no bind, no project coordinator.
"""
import json
import re
import socket
import threading
import time
from pathlib import Path

from .. import trigger
from . import face, store as op_store

OPERATOR_TTL = 1800
DEATH_POLL_SECONDS = 30.0
DEATH_CONFIRM_SECONDS = 120.0
WORKER_SUFFIX = '/operator'
RETRYABLE_FAILURES = frozenset(('model_unavailable', 'rate_limited',
                                'timeout', 'no_progress'))


def rules_doc_path():
    """The in-repo operator rules doc (walk-up from this file, junction-safe
    enough at fixed parents). Missing is fail-closed: a round that
    cannot start must not cost a claim."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        for rel in (
            Path('references') / 'operator.md',
            Path('services') / 'code-loop' / 'references' / 'operator.md',
            Path('skills') / 'code-loop' / 'references' / 'operator.md',
        ):
            candidate = parent / rel
            if candidate.is_file():
                return candidate
    raise ValueError('OPERATOR_RULES_MISSING: references/operator.md')


def build_prompt(claim, item, rules_doc):
    """Bootstrap + directed suffix. Only identifiers and where-to-verify paths
    ride along; the signal payload stays in the store (the session reads it)."""
    execution = claim['id']
    token = claim['token']
    cli = cli_path()
    return (
        '你是 code-loop 的 operator 轮（CP 协调监控，L1 白名单自治）。\n'
        '先完整读规则文档：%s\n'
        '\n'
        '本轮信号（只含标识符，事实在机器本机库，自行查证）：\n'
        '- item key: %s\n'
        '- execution: %s  token: %d\n'
        '- state 目录: %s\n'
        '\n'
        '查证与动作只经稳定 CLI（绝对路径；你的 cwd 是 state 目录）：\n'
        '  python "%s" status\n'
        '  python "%s" act --execution %s --token %d --verb <verb> '
        '[--target T --detail D]\n'
        '  python "%s" report --execution %s --token %d --file <report.json>\n'
        '\n'
        'report.json 契约（缺一即拒）：{"signal": "%s", "diagnosis": str, '
        '"actions": [{"verb": ..., "target": ..., "detail": ...}], '
        '"outcome": RESOLVED|MITIGATED_WATCHING|ESCALATED_HUMAN|FALSE_POSITIVE_NOOP, '
        '"evidence": [...]}\n'
        '动作必须是 act 执行过的白名单动词（no_op 除外）；危险动作一律 '
        'outcome=ESCALATED_HUMAN 并留证，绝不自行执行。\n'
        % (rules_doc, item['key'], execution, token, item_state_dir(item),
           cli, cli, execution, token, cli, execution, token, item['key']))


def item_state_dir(item):
    return str(op_store.state_dir())


def _default_spawn_argv():
    """DEFAULT_COMMAND resolved past the shim: bare names land on npm .CMD
    shims, and `cmd.exe /c <shim>` + DETACHED_PROCESS dies rc=1 with zero
    output. Resolve, then swap the shim for its native exe target when one
    can be read (no resolvable target → return the resolution as-is and let
    spawn fail loudly downstream, never invent)."""
    from ..agent_runners.opencode import native_exe_for
    from ..cli import resolve_command
    resolved = resolve_command(list(trigger.DEFAULT_COMMAND))
    if len(resolved) >= 3 and resolved[0].lower() in ('cmd.exe', 'cmd') \
            and resolved[1] == '/c':
        native = native_exe_for(resolved[2])
        if native:
            return [native] + resolved[3:]
    return resolved


def cli_path():
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / 'services' / 'code-loop' / 'scripts' / 'operator.py'
        if candidate.is_file():
            return str(candidate)
    return 'services/code-loop/scripts/operator.py'


def classify_failure(text, timed_out=False, no_progress=False):
    """Classify provider failures separately from host/process failures."""
    value = (text or '').lower()
    if re.search(r'\b429\b|rate.?limit|too many requests|throttl', value):
        return 'rate_limited'
    if (re.search(r'\b(502|503|504)\b', value)
            or re.search(r'model.{0,30}(unavailable|not found|not available|unsupported)', value)
            or re.search(r'(provider|service).{0,30}(unavailable|overloaded)', value)):
        return 'model_unavailable'
    if timed_out or re.search(r'timed? out|deadline exceeded|timeout', value):
        return 'timeout'
    if no_progress:
        return 'no_progress'
    if re.search(r'connection refused|connection reset|spawn failed|executable not found', value):
        return 'system_error'
    return 'process_exit'


def retry_allowed(failure_class, attempt, max_attempts, fallback_count,
                  action_started):
    """Retry only a provider/liveness failure, within budget, before any act."""
    return (failure_class in RETRYABLE_FAILURES
            and not action_started
            and attempt < max_attempts
            and attempt <= fallback_count)


def _policy(payload, primary=None):
    configured = (payload or {}).get('_operator_execution') or {}
    from .. import agent_runners
    fallbacks = configured.get('fallback_models') or []
    if not isinstance(fallbacks, list) or len(fallbacks) > 4:
        raise ValueError('OPERATOR_RETRY_CONFIG_INVALID: fallback_models')
    routes = []
    if primary is None or (primary.get('agent') is None
                           and primary.get('model') is None):
        seen = {(None, None)}
    else:
        try:
            seen = {agent_runners.validated(primary.get('agent'),
                                            primary.get('model'))}
        except (TypeError, ValueError) as exc:
            raise ValueError('OPERATOR_RETRY_CONFIG_INVALID: primary route: %s' % exc)
    for route in fallbacks:
        if not isinstance(route, dict) or set(route) != {'agent', 'model'}:
            raise ValueError('OPERATOR_RETRY_CONFIG_INVALID: fallback route')
        try:
            pair = agent_runners.validated(route['agent'], route['model'])
        except (TypeError, ValueError) as exc:
            raise ValueError('OPERATOR_RETRY_CONFIG_INVALID: %s' % exc)
        if pair in seen:
            raise ValueError('OPERATOR_RETRY_CONFIG_INVALID: duplicate route')
        seen.add(pair)
        routes.append({'agent': pair[0], 'model': pair[1]})
    try:
        policy = {
            'fallback_models': routes,
            'max_attempts': configured.get('max_attempts', 3),
            'attempt_timeout_seconds': configured.get('attempt_timeout_seconds', 1200),
            'idle_timeout_seconds': configured.get('idle_timeout_seconds', 300),
            'retry_backoff_seconds': configured.get('retry_backoff_seconds', 5),
        }
    except (TypeError, ValueError):
        raise ValueError('OPERATOR_RETRY_CONFIG_INVALID')
    if (isinstance(policy['max_attempts'], bool)
            or not isinstance(policy['max_attempts'], int)
            or not 1 <= policy['max_attempts'] <= 5):
        raise ValueError('OPERATOR_RETRY_CONFIG_INVALID: max_attempts')
    for key in ('attempt_timeout_seconds', 'idle_timeout_seconds'):
        value = policy[key]
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError('OPERATOR_RETRY_CONFIG_INVALID: %s' % key)
    if (policy['attempt_timeout_seconds'] > 1800
            or policy['idle_timeout_seconds'] >= policy['attempt_timeout_seconds']):
        raise ValueError('OPERATOR_RETRY_CONFIG_INVALID: timeout bounds')
    backoff = policy['retry_backoff_seconds']
    if (isinstance(backoff, bool) or not isinstance(backoff, (int, float))
            or not 0 <= backoff <= 60):
        raise ValueError('OPERATOR_RETRY_CONFIG_INVALID: retry_backoff_seconds')
    policy['retry_backoff_seconds'] = float(backoff)
    return policy


def _route_argv(agent, route):
    agent_name, model = route.get('agent'), route.get('model')
    return (agent.spawn_argv_fn(agent_name, model) if agent_name else None) \
        or _default_spawn_argv()


def _log_size(path):
    try:
        return Path(path).stat().st_size
    except OSError:
        return 0


def _log_tail(path, offset):
    try:
        with Path(path).open('rb') as stream:
            stream.seek(max(0, int(offset)))
            return stream.read().decode('utf-8', errors='replace')
    except OSError:
        return ''


def _start_attempt(agent, store, claim, route, attempt, retry_reason, prompt,
                   policy):
    started_at = time.time()
    face.record_model_attempt(
        store, claim['id'], attempt, 'started', agent=route.get('agent'),
        model=route.get('model'), retry_reason=retry_reason,
        started_at=started_at)
    log_path = store.state_dir / 'executions' / ('%s.log' % claim['id'])
    log_offset = _log_size(log_path)
    try:
        argv = _route_argv(agent, route)
        cfg = {'spawn': {'command': argv}, 'repo_cwd': str(store.state_dir)}
        info = trigger.spawn_worker(
            cfg, store.state_dir / 'executions', prompt, dry_run=False,
            prompt_key='operator-%s-attempt-%d' % (claim['id'], attempt),
            log_path=str(log_path))
    except Exception as exc:
        failure = classify_failure(str(exc))
        face.record_model_attempt(
            store, claim['id'], attempt, 'finished',
            duration_seconds=max(0.0, time.time() - started_at),
            failure_class=failure, finished_at=time.time(),
            error='%s: %s' % (type(exc).__name__, exc))
        return None, failure, exc
    info.update({'attempt': attempt, 'route': dict(route),
                 'retry_reason': retry_reason, 'started_at': started_at,
                 'started_monotonic': time.monotonic(), 'log_path': str(log_path),
                 'log_offset': log_offset, 'policy': policy})
    return info, None, None


def _terminate(proc):
    try:
        if proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
    except (OSError, ValueError, AttributeError):
        pass


def _wait_attempt(store, claim, info):
    """Wait for a report, provider failure, no-progress window, or time budget."""
    proc = info.get('proc')
    if proc is None:
        return 'process_exit', 0.0
    policy = info['policy']
    started = info['started_monotonic']
    last_progress = started
    last_size = info['log_offset']
    while True:
        execution = store.db.execute('SELECT state FROM executions WHERE id=?',
                                     (claim['id'],)).fetchone()
        if execution is None or execution['state'] not in ('RUNNING', 'VERIFYING'):
            return None, max(0.0, time.monotonic() - started)
        now = time.monotonic()
        elapsed = now - started
        size = _log_size(info['log_path'])
        if size > last_size:
            last_size = size
            last_progress = now
        if elapsed >= policy['attempt_timeout_seconds']:
            _terminate(proc)
            return 'timeout', elapsed
        if now - last_progress >= policy['idle_timeout_seconds']:
            _terminate(proc)
            return 'no_progress', elapsed
        try:
            code = proc.poll()
        except (OSError, ValueError):
            return 'system_error', elapsed
        if code is not None:
            # Preserve the existing death-confirm window: an exit-code sample
            # alone is not enough to declare a live provider session dead.
            process_ended = time.monotonic()
            time.sleep(DEATH_CONFIRM_SECONDS)
            try:
                if proc.poll() is None:
                    last_progress = time.monotonic()
                    continue
            except (OSError, ValueError):
                return 'system_error', max(0.0, time.monotonic() - started)
            detail = _log_tail(info['log_path'], info['log_offset'])
            return classify_failure(detail), max(0.0, process_ended - started)
        time.sleep(min(DEATH_POLL_SECONDS, 5.0))


def _terminal_failure(store, machine, command_id, claim, failure, attempt,
                      max_attempts, fallback_count, action_started=False):
    if failure in RETRYABLE_FAILURES:
        if action_started:
            reason = 'MODEL_RETRY_REFUSED_AFTER_ACTION: %s' % failure
        elif attempt >= max_attempts:
            reason = 'MODEL_RETRY_BUDGET_EXHAUSTED: %s' % failure
        elif not fallback_count:
            reason = 'MODEL_FAILURE_NO_FALLBACK: %s' % failure
        else:
            reason = 'MODEL_FALLBACKS_EXHAUSTED: %s' % failure
    else:
        reason = 'OPERATOR_ROUND_FAILED: %s' % failure
    face.ack_failed(store, command_id, machine, reason, claim=claim)
    face.fail_round(store, claim['id'], claim['token'], reason)


def _watch(store, machine, command_id, claim, info, agent=None, prompt=None,
           fallbacks=None):
    """Retry only classified provider failures, before any action has started."""
    if info.get('proc') is None:
        return
    live = op_store.open_store()
    try:
        current = info
        fallbacks = list(fallbacks or [])
        while current is not None:
            attempt = current['attempt']
            if current.get('start_failure'):
                failure, elapsed = current['start_failure'], 0.0
            else:
                failure, elapsed = _wait_attempt(live, claim, current)
            if failure is None:
                return  # the operator report finalized this execution
            if not current.get('start_failure'):
                face.record_model_attempt(
                    live, claim['id'], attempt, 'finished',
                    duration_seconds=round(elapsed, 3), failure_class=failure,
                    finished_at=time.time())
            policy = current['policy']
            acted = face.action_started(live, claim['id'])
            if not acted and retry_allowed(
                    failure, attempt, policy['max_attempts'], len(fallbacks),
                    action_started=False):
                route = fallbacks[attempt - 1]
                backoff = min(60.0, policy['retry_backoff_seconds'] * (2 ** (attempt - 1)))
                if backoff:
                    time.sleep(backoff)
                next_info, start_failure, _exc = _start_attempt(
                    agent, live, claim, route, attempt + 1, failure, prompt, policy)
                if next_info is not None:
                    current = next_info
                    continue
                failure = start_failure or 'system_error'
                attempt += 1
                current = {'attempt': attempt, 'policy': policy,
                           'start_failure': failure}
                continue
            _terminal_failure(live, machine, command_id, claim, failure, attempt,
                              policy['max_attempts'], len(fallbacks),
                              action_started=acted)
            return
    finally:
        live.db.close()


def execute_operator_round(agent, command):
    """Entry from agent.execute: run one operator_round command to SPAWNED
    (or a precise FAILED ack), then hand the live round to the watcher."""
    store = op_store.open_store()
    machine = socket.gethostname()
    command_id = command.get('id')
    claim = None
    try:
        item_id = command.get('item')
        if not item_id:
            raise ValueError('INVALID_COMMAND: operator_round needs item')
        claim = face.claim(store, worker=machine + WORKER_SUFFIX,
                           ttl=OPERATOR_TTL, item_id=item_id)
        item = store.db.execute('SELECT * FROM work_items WHERE id=?',
                                (claim['item_id'],)).fetchone()
        rules = rules_doc_path()
        prompt = build_prompt(claim, dict(item), rules)
        item_payload = json.loads(item['payload'] or '{}')
        primary = {'agent': command.get('agent'), 'model': command.get('model')}
        policy = _policy(item_payload, primary=primary)
        fallbacks = policy['fallback_models']
        routes = [primary]
        routes.extend(fallbacks)
        # None argv is a real plugin contract ("use this machine's registered
        # spawn command" — claude preset-returns None). Operator rounds have
        # no registration to fall back on, so the default command is the
        # fallback — resolved through the native-exe discipline: a bare name
        # lands on the npm .CMD shim and `cmd.exe /c <shim>` + DETACHED
        # exits 1 with zero output (the opencode silent-death lesson; every
        # working loop registration binds the native exe — production
        # catch 2026-10-08: both enabled-mode rounds died exactly there).
        attempt, retry_reason, info = 1, None, None
        last_failure, last_exc = 'system_error', None
        route_limit = min(len(routes), policy['max_attempts'])
        while attempt <= route_limit:
            info, failure, exc = _start_attempt(
                agent, store, claim, routes[attempt - 1], attempt,
                retry_reason, prompt, policy)
            if info is not None:
                break
            last_failure, last_exc = failure or 'system_error', exc
            if not retry_allowed(last_failure, attempt, policy['max_attempts'],
                                 len(fallbacks), action_started=False):
                raise ValueError('OPERATOR_START_FAILED: %s: %s' %
                                 (last_failure, last_exc))
            retry_reason = last_failure
            backoff = min(60.0, policy['retry_backoff_seconds'] * (2 ** (attempt - 1)))
            if backoff:
                time.sleep(backoff)
            attempt += 1
        if info is None:
            raise ValueError('MODEL_RETRY_BUDGET_EXHAUSTED: %s' % last_failure)
        face.ack_spawned(store, command_id, machine, claim['id'])
        threading.Thread(target=_watch,
                         args=(store, machine, command_id, claim, info,
                               agent, prompt, fallbacks),
                         daemon=True).start()
    except Exception as exc:
        try:
            face.ack_failed(store, command_id, machine,
                            '%s: %s' % (type(exc).__name__, exc), claim=claim)
            if claim is not None:
                face.fail_round(store, claim['id'], claim['token'],
                                '%s: %s' % (type(exc).__name__, exc))
        except Exception:  # noqa: BLE001 - the FAILED ack is best-effort on an
            # already-failing path; a second fault must not mask the original
            # exception escaping execute_operator_round (review MAJOR-2).
            pass
    finally:
        store.db.close()
