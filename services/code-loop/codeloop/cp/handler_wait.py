"""Typed waits for ordinary Handler issues; prose and comments never authorize resume."""
import hashlib
import json
import re
import time

from .github import GitHubError


def validate(result, item, source, execution):
    if 'waiting_on' not in result:
        return
    if (item['kind'] != 'handler' or source.get('task') != 'ISSUE_IMPLEMENTATION'
            or result['decision'] != 'BLOCKED' or {'actions', 'gate'} & result.keys()):
        raise ValueError('WAIT_ONLY_FOR_BLOCKED_ISSUE_WITHOUT_PUBLICATION')
    payload = result.get('payload')
    issue = source.get('issue') or {}
    if (result.get('action') != 'comment_issue' or not isinstance(payload, dict)
            or set(payload) != {'number', 'body'}
            or not isinstance(payload.get('body'), str) or not payload['body'].strip()):
        raise ValueError('WAIT_VISIBILITY_REQUIRED')
    if payload['number'] != issue.get('number'):
        raise ValueError('WRONG_ISSUE_TARGET')
    conditions = result['waiting_on']
    if not isinstance(conditions, list) or not 1 <= len(conditions) <= 5:
        raise ValueError('WAIT_CONDITIONS_INVALID')
    seen = set()
    for c in conditions:
        if not isinstance(c, dict):
            raise ValueError('WAIT_CONDITIONS_INVALID')
        if c.get('kind') == 'prototype_approval' and set(c) == {'kind', 'sha'}:
            if not _hex(c['sha'], 40) or execution['head'] != c['sha']:
                raise ValueError('WAIT_PROTOTYPE_HEAD_MISMATCH')
            identity = ('approval', '')
        elif c.get('kind') == 'base_file' and set(c) == {'kind', 'path', 'sha256'}:
            path = c['path']
            if (not isinstance(path, str) or len(path) > 240
                    or not re.fullmatch(r'[A-Za-z0-9_./@+-]+', path)
                    or any(p in ('', '.', '..') for p in path.split('/'))
                    or not _hex(c['sha256'], 64)):
                raise ValueError('WAIT_BASE_FILE_INVALID')
            identity = ('file', path)
        else:
            raise ValueError('WAIT_CONDITIONS_INVALID')
        if identity in seen:
            raise ValueError('WAIT_CONDITIONS_DUPLICATE')
        seen.add(identity)


def _hex(value, size):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{%d}' % size, value) is not None


def observe(db, platform, snapshot):
    """Read immutable base artifacts outside the write transaction; missing or
    unreachable files keep only their own tasks blocked, not the whole queue."""
    open_keys = {'issue:%s' % i['number'] for i in snapshot['issues'] if i['state'] == 'open'}
    ready = set()
    cache = {}
    for row in db.execute('SELECT * FROM handler_waits').fetchall():
        if row['item_key'] not in open_keys:
            continue
        if row['was_ready'] and row['observed_base'] == snapshot['base_sha']:
            ready.add(row['execution_id'])
            continue
        conditions = json.loads(row['conditions'])
        if any(c['kind'] == 'prototype_approval' for c in conditions) and not row['approved_at']:
            continue
        for c in conditions:
            if c['kind'] != 'base_file':
                continue
            path = c['path']
            if path not in cache:
                try:
                    content = platform.raw_file(path, snapshot['base_sha'])
                    if isinstance(content, str):
                        content = content.encode('utf-8')
                    cache[path] = hashlib.sha256(content).hexdigest() if isinstance(content, bytes) else None
                except (GitHubError, ValueError, OSError):
                    cache[path] = None
            if cache[path] != c['sha256']:
                break
        else:
            ready.add(row['execution_id'])
    return ready


def approve(store, execution_id, prototype_sha):
    """Coordinator-local operator action. Not callable via worker HTTP."""
    with store.transaction():
        row = store.db.execute('SELECT * FROM handler_waits WHERE execution_id=?',
                               (execution_id,)).fetchone()
        if (row is None or not _hex(prototype_sha, 40)
                or {'kind': 'prototype_approval', 'sha': prototype_sha}
                not in json.loads(row['conditions'])):
            raise ValueError('WAIT_APPROVAL_MISMATCH')
        if row['approved_at'] is None:
            store.db.execute('UPDATE handler_waits SET approved_at=? WHERE execution_id=?',
                             (time.time(), execution_id))
            store.event('handler_wait.approved', {'key': row['item_key'],
                                                  'execution': execution_id, 'sha': prototype_sha})
        return {'key': row['item_key'], 'execution': execution_id, 'sha': prototype_sha,
                'approval_recorded': True}
