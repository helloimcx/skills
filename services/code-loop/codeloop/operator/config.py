"""Operator machine configuration: the `operator` section of the dashboard
config (~/.code-loop/dashboard.json). Absent section = disabled; unknown keys
are rejected (fail-closed, same discipline as the trigger config). The agent
pair is validated against the runner registry so a typo never reaches spawn.
"""
from .. import agent_runners

DEFAULTS = {
    'enabled': False,
    'agent': None,
    'model': None,
    'cooldown_minutes': 30,
    'max_rounds_per_day': 12,
    'task_ttl_seconds': 7 * 86400,
    # Model retries are opt-in: only these explicit, ordered routes may be
    # selected after a provider failure. The attempt count, wall-time and
    # idle budgets are all bounded before a command is enqueued.
    'fallback_models': (),
    'max_attempts': 3,
    'attempt_timeout_seconds': 1200,
    'idle_timeout_seconds': 300,
    'retry_backoff_seconds': 5,
    # Alert rules eligible for operator rounds. needs_human_aging is
    # deliberately absent: human decisions are never agent-consumed.
    'alert_rules': ('loop_stall', 'worker_stall', 'collect_stale',
                    'lease_expired', 'outbox_limbo', 'pr_blocked',
                    'machine_disabled'),
    'event_kinds': ('sync.failed', 'command.abandon_failed',
                    'pr.handler_repair_needed', 'worker.loop_stalled',
                    'worker.loop_resolved', 'worker.task.succeeded',
                    'worker.task.failed'),
    # Actions diagnostic tasks may request from the worker-local deterministic
    # maintenance allowlist. The worker independently intersects this list
    # with its own registered actions before executing anything.
    'maintenance_actions': ('discover.run_once', 'scheduler.start_registered',
                            'scheduler.restart_registered',
                            'service.start_if_missing'),
    # Watchdog revival records are ledger-only unless this is turned on.
    'watchdog_auto_spawn': False,
}
KNOWN = frozenset(DEFAULTS)
MAINTENANCE_ACTIONS = frozenset(DEFAULTS['maintenance_actions'])


def _validate_scalars(cfg):
    if not isinstance(cfg['enabled'], bool):
        raise ValueError('operator.enabled must be a boolean')
    if not isinstance(cfg['cooldown_minutes'], (int, float)) or cfg['cooldown_minutes'] <= 0:
        raise ValueError('operator.cooldown_minutes must be a positive number')
    if not isinstance(cfg['max_rounds_per_day'], int) or cfg['max_rounds_per_day'] <= 0:
        raise ValueError('operator.max_rounds_per_day must be a positive integer')
    if (isinstance(cfg['task_ttl_seconds'], bool)
            or not isinstance(cfg['task_ttl_seconds'], int)
            or cfg['task_ttl_seconds'] <= 0):
        raise ValueError('operator.task_ttl_seconds must be a positive integer')
    if (isinstance(cfg['max_attempts'], bool)
            or not isinstance(cfg['max_attempts'], int)
            or not 1 <= cfg['max_attempts'] <= 5):
        raise ValueError('operator.max_attempts must be an integer from 1 to 5')
    for name in ('attempt_timeout_seconds', 'idle_timeout_seconds'):
        value = cfg[name]
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError('operator.%s must be a positive integer' % name)
    if cfg['attempt_timeout_seconds'] > 1800:
        raise ValueError('operator.attempt_timeout_seconds must not exceed 1800')
    if cfg['idle_timeout_seconds'] >= cfg['attempt_timeout_seconds']:
        raise ValueError('operator.idle_timeout_seconds must be less than '
                         'attempt_timeout_seconds')
    backoff = cfg['retry_backoff_seconds']
    if (isinstance(backoff, bool) or not isinstance(backoff, (int, float))
            or not 0 <= backoff <= 60):
        raise ValueError('operator.retry_backoff_seconds must be from 0 to 60')


def _validate_lists(cfg):
    for name in ('alert_rules', 'event_kinds', 'maintenance_actions'):
        if not cfg[name] or not all(isinstance(x, str) and x for x in cfg[name]):
            raise ValueError('operator.%s must be non-empty strings' % name)
    unknown = sorted(set(cfg['maintenance_actions']) - MAINTENANCE_ACTIONS)
    if unknown:
        raise ValueError('operator.maintenance_actions has unknown actions: %s'
                         % ', '.join(unknown))


def _validate_agent(cfg):
    if cfg['agent'] is not None:
        # Single enqueue-side gate: unknown runner or malformed model dies here.
        cfg['agent'], cfg['model'] = agent_runners.validated(cfg['agent'], cfg['model'])
    elif cfg['model'] is not None:
        raise ValueError('operator.model requires operator.agent')


def _validate_fallbacks(cfg):
    routes = cfg['fallback_models']
    if not isinstance(routes, (list, tuple)) or len(routes) > 4:
        raise ValueError('operator.fallback_models must be a list of at most 4 routes')
    normalized, seen = [], {(cfg['agent'], cfg['model'])}
    for route in routes:
        if not isinstance(route, dict) or set(route) != {'agent', 'model'}:
            raise ValueError('operator.fallback_models entries need agent and model')
        try:
            agent, model = agent_runners.validated(route['agent'], route['model'])
        except (TypeError, ValueError) as exc:
            raise ValueError('operator.fallback_models route invalid: %s' % exc)
        key = (agent, model)
        if key in seen:
            raise ValueError('operator.fallback_models routes must be unique')
        seen.add(key)
        normalized.append({'agent': agent, 'model': model})
    cfg['fallback_models'] = tuple(normalized)


def load_operator_config(dashboard_config):
    """Validate and merge the `operator` section; None when absent/not a map."""
    section = (dashboard_config or {}).get('operator')
    if section is None:
        return None
    if not isinstance(section, dict):
        raise ValueError('operator config must be a mapping')
    unknown = sorted(set(section) - KNOWN)
    if unknown:
        raise ValueError('unknown operator config keys: %s' % ', '.join(unknown))
    cfg = dict(DEFAULTS)
    cfg.update(section)
    cfg['alert_rules'] = tuple(cfg['alert_rules'])
    cfg['event_kinds'] = tuple(cfg['event_kinds'])
    cfg['maintenance_actions'] = tuple(cfg['maintenance_actions'])
    _validate_scalars(cfg)
    _validate_lists(cfg)
    _validate_agent(cfg)
    _validate_fallbacks(cfg)
    return cfg
