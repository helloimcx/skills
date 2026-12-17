"""Small, observable preflight retry state shared by scheduled triggers.

Preflight failures must not consume an agent round. Keep only sanitized
diagnostic fields in the state file and retry with a capped delay so a broken
network or missing local tool cannot turn every scheduler tick into a probe
storm. The cap is deliberately finite: a later scheduled tick always probes
again and can release the block after recovery.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

from .cp.github import GitHub

INITIAL_RETRY_SECONDS = 300.0
MAX_RETRY_SECONDS = 6 * 60 * 60.0
RESULT_TTL_SECONDS = 15 * 60.0
_CODE = re.compile(r'^[A-Z][A-Z0-9_]{1,63}$')
_SOURCE = re.compile(r'^[a-z][a-z0-9_.-]{0,63}$')
_SECRET_TEXT = re.compile(
    r'(?i)(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|'
    r'(?:token|password|secret|authorization)\s*[:=]\s*[^\s,;]+)')


def _safe_token(value, pattern, fallback):
    value = str(value or '')[:64]
    return value if pattern.fullmatch(value) else fallback


def _safe_note(value):
    return _SECRET_TEXT.sub('[redacted]', str(value or ''))[:240]


def record_failure(previous, result, now, initial=INITIAL_RETRY_SECONDS,
                   maximum=MAX_RETRY_SECONDS):
    """Persist a BLOCKED/UNKNOWN observation and its next bounded probe time."""
    if not isinstance(result, dict) or result.get('state') not in ('BLOCKED', 'UNKNOWN'):
        raise ValueError('PREFLIGHT_RESULT_INVALID')
    attempts = 1
    if isinstance(previous, dict):
        same_cause = (previous.get('code') == _safe_token(result.get('code'), _CODE,
                                                            'PREFLIGHT_FAILED')
                      and previous.get('source') == _safe_token(result.get('source'), _SOURCE,
                                                                  'unknown'))
        if same_cause:
            try:
                attempts = min(63, max(0, int(previous.get('attempts', 0)))) + 1
            except (TypeError, ValueError, OverflowError):
                attempts = 1
    delay = min(float(maximum), float(initial) * (2 ** min(attempts - 1, 62)))
    if delay <= 0:
        raise ValueError('PREFLIGHT_RETRY_INTERVAL_INVALID')
    return {
        'state': result['state'],
        'code': _safe_token(result.get('code'), _CODE, 'PREFLIGHT_FAILED'),
        'source': _safe_token(result.get('source'), _SOURCE, 'unknown'),
        'next_step': _safe_note(result.get('next_step') or 'Retry the preflight later.'),
        'checked_at': float(now),
        'expires_at': float(now) + RESULT_TTL_SECONDS,
        'attempts': attempts,
        'next_probe_at': float(now) + delay,
    }


def record_success(previous=None):
    """A fresh green preflight clears a prior block and its retry history."""
    return None


def probe_due(record, now):
    """Return true for missing, malformed, expired, or due observations."""
    if not isinstance(record, dict):
        return True
    try:
        expires = float(record['expires_at'])
        next_probe = float(record['next_probe_at'])
    except (KeyError, TypeError, ValueError, OverflowError):
        return True
    # Expiration is a display/interpretation limit; retry cadence still obeys
    # next_probe_at so an expired result cannot accidentally increase probe rate.
    return float(now) >= next_probe


def result_state(record, now):
    """Current state for display; stale observations are never presented as live."""
    if not isinstance(record, dict):
        return 'READY'
    try:
        if float(now) > float(record['expires_at']):
            return 'EXPIRED'
    except (KeyError, TypeError, ValueError, OverflowError):
        return 'EXPIRED'
    return record.get('state') if record.get('state') in ('BLOCKED', 'UNKNOWN') else 'EXPIRED'


def classify_error(source, exc):
    """Map a probe exception to a stable cause without retaining its details."""
    message = str(exc).lower()
    name = type(exc).__name__.lower()
    if 'http_status_401' in message or 'token missing' in message:
        code, state, step = ('AUTH_FAILED', 'BLOCKED',
                             'Refresh the repository credential and retry.')
    elif 'http_status_403_rate_limited' in message:
        code, state, step = ('RATE_LIMITED', 'BLOCKED',
                             'Wait for the platform rate limit window, then retry.')
    elif 'http_status_403' in message:
        code, state, step = ('PERMISSION_DENIED', 'BLOCKED',
                             'Grant the required repository permission and retry.')
    elif 'http_status_429' in message or 'rate limit' in message:
        code, state, step = ('RATE_LIMITED', 'BLOCKED',
                             'Wait for the platform rate limit window, then retry.')
    elif any(code in message for code in ('network_dns_failed', 'network_timeout',
                                           'network_unavailable')):
        code, state, step = ('NETWORK_UNREACHABLE', 'BLOCKED',
                             'Restore network access and retry.')
    elif ('network_dns_failed' in message or 'network_timeout' in message
          or 'network_unavailable' in message
          or (source in ('github_api', 'control_plane')
              and any(token in message for token in ('could not resolve',
                  'connection refused', 'timed out', 'network is unreachable')))
          or (source in ('github_api', 'control_plane')
              and name in ('timeout', 'timeoutexpired'))):
        code, state, step = ('NETWORK_UNREACHABLE', 'BLOCKED',
                             'Restore network access and retry.')
    elif name in ('timeout', 'timeoutexpired'):
        code, state, step = ('PROBE_TIMEOUT', 'UNKNOWN',
                             'Inspect the timed-out probe and retry later.')
    elif isinstance(exc, FileNotFoundError) or 'missing' in message:
        code, state, step = ('DEPENDENCY_MISSING', 'BLOCKED',
                             'Install or restore the named dependency, then retry.')
    else:
        code, state, step = ('PROBE_UNCONFIRMED', 'UNKNOWN',
                             'Inspect the recorded source and retry after the probe issue is resolved.')
    return {'state': state, 'code': code, 'source': source, 'next_step': step}


def check_worker_round(cp_cfg, registration, loop, status_fn, spawn_command,
                       github_factory=None, which_fn=None,
                       module_probe_fn=None):
    """Read-only dependency checks before a worker claims or spawns a round.

    Dashboard and typed worker-task dispatches bypass ``trigger.run``. Keep
    their pre-claim checks aligned with its CP, GitHub, prompt, runtime, and
    verification checks so an unavailable dependency cannot consume a lease
    or model session.
    """
    try:
        status = status_fn()
    except Exception as exc:  # noqa: BLE001 — return a stable probe result
        return classify_error('control_plane', exc)
    if not isinstance(status, dict) or not isinstance(status.get('enabled'), bool):
        return {'state': 'UNKNOWN', 'code': 'CONTROL_PLANE_STATUS_UNKNOWN',
                'source': 'control_plane',
                'next_step': 'Inspect Control Plane status access and retry.'}
    if not status['enabled']:
        return {'state': 'BLOCKED', 'code': 'CONTROL_PLANE_DISABLED',
                'source': 'control_plane',
                'next_step': 'Enable the registered project in Control Plane, then retry.'}

    try:
        platform = (github_factory or GitHub)(cp_cfg['platform'])
        platform.list_issues(state='open')
    except Exception as exc:  # noqa: BLE001 — persist only a stable cause
        return classify_error('github_api', exc)

    repo = Path(registration.get('repo_cwd') or '').resolve()
    if loop == 'reviewer':
        rules_doc = Path(registration.get('rules_doc') or '')
        entry_doc = Path(registration.get('entry_doc') or '')
    else:
        rules_doc = Path(registration.get('rules_doc') or '').parent / ('%s.md' % loop)
        candidate = repo / '.agents' / 'loops' / loop / 'prompt.md'
        entry_doc = candidate if candidate.is_file() else rules_doc
    if not rules_doc.is_file() or not entry_doc.is_file():
        return {'state': 'BLOCKED', 'code': 'PROMPT_INPUT_MISSING',
                'source': 'prompt_files',
                'next_step': 'Restore the current round prompt documents, then retry.'}

    prompt_cfg = {
        'repo_cwd': str(repo),
        'rules_doc': str(rules_doc),
        'entry_doc': str(entry_doc),
        'spawn': {'command': list(spawn_command or [])},
    }
    try:
        return check_local_dependencies(
            prompt_cfg, cp_cfg, which_fn=which_fn,
            module_probe_fn=module_probe_fn)
    except Exception as exc:  # noqa: BLE001 — unknown probes stay distinguishable
        return classify_error('local_dependencies', exc)


def check_local_dependencies(cfg, cp_cfg, which_fn=None, module_probe_fn=None):
    """Read-only checks for the spawn and configured verification entry points.

    This deliberately checks command availability and file inputs only; it
    does not run the test suite or claim that a downstream write permission
    exists. The caller separately confirms current CP and platform read access.
    """
    which = which_fn or shutil.which
    repo = Path(cfg['repo_cwd']).resolve()
    for field in ('rules_doc', 'entry_doc'):
        path = Path(cfg.get(field, ''))
        if not path.is_file() or not path.stat().st_mode & 0o444:
            return {'state': 'BLOCKED', 'code': 'PROMPT_INPUT_MISSING',
                    'source': 'prompt_files',
                    'next_step': 'Restore the configured readable prompt documents.'}
    command = (cfg.get('spawn') or {}).get('command') or []
    if not command or not which(command[0]):
        return {'state': 'BLOCKED', 'code': 'SPAWN_TOOL_MISSING', 'source': 'spawn',
                'next_step': 'Install the configured agent CLI on PATH, then retry.'}
    verification = cp_cfg.get('verification') or []
    if not verification:
        return {'state': 'BLOCKED', 'code': 'VERIFY_ENTRY_MISSING', 'source': 'verification',
                'next_step': 'Configure at least one repository verification command.'}
    interpreter = cp_cfg.get('interpreter') or sys.executable
    def module_available(executable, module):
        probe = module_probe_fn or subprocess.run
        return probe([executable, '-c',
                      'import importlib.util,sys; sys.exit(0 if '
                      'importlib.util.find_spec(sys.argv[1]) else 1)', module],
                     capture_output=True, timeout=5).returncode == 0

    for template in verification:
        if not isinstance(template, list) or not template or not all(
                isinstance(part, str) for part in template):
            return {'state': 'BLOCKED', 'code': 'VERIFY_ENTRY_INVALID',
                    'source': 'verification',
                    'next_step': 'Repair the repository verification argv configuration.'}
        executable = template[0].replace('{python}', interpreter).replace(
            '{worktree}', str(repo))
        if not (Path(executable).is_file() or which(executable)):
            return {'state': 'BLOCKED', 'code': 'VERIFY_TOOL_MISSING',
                    'source': 'verification',
                    'next_step': 'Install the configured verification executable, then retry.'}
        if len(template) >= 3 and template[1] == '-m':
            module = template[2].split('.', 1)[0]
            try:
                available = module_available(executable, module)
            except (OSError, subprocess.SubprocessError) as exc:
                return classify_error('verification', exc)
            if not available:
                return {'state': 'BLOCKED', 'code': 'VERIFY_TOOL_MISSING',
                        'source': 'verification',
                        'next_step': 'Install the configured verification module, then retry.'}
        for part in template[1:]:
            value = part.replace('{python}', interpreter).replace('{worktree}', str(repo))
            if value.endswith(('.py', '.sh', '.ps1')):
                path = (repo / value).resolve()
                if repo not in path.parents or not path.is_file():
                    return {'state': 'BLOCKED', 'code': 'VERIFY_ENTRY_MISSING',
                            'source': 'verification',
                            'next_step': 'Restore the configured verification script inside the repository.'}
    return {'state': 'READY', 'code': 'PREFLIGHT_READY', 'source': 'local',
            'next_step': 'Continue with the normal task workflow.'}
