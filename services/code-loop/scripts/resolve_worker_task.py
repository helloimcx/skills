#!/usr/bin/env python3
"""Explicitly resolve a quarantined worker task after host process inspection."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from codeloop.cp.runtime import load_global_worker_config
from codeloop.cp.worker import WorkerService
from codeloop.dash import collect, store as dash_store
from codeloop.worker_task_store import WorkerTaskRunStore


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Release a quarantined PR repair after verifying its process tree stopped.')
    parser.add_argument('--task', required=True, help='worker task id')
    parser.add_argument('--evidence', required=True,
                        help='brief host-side process-tree inspection evidence')
    parser.add_argument('--confirm-process-tree-stopped', action='store_true',
                        help='confirm no runtime descendants can still write the worktree')
    parser.add_argument('--db', default=str(collect.DEFAULT_DB),
                        help='WorkerAgent dashboard SQLite path')
    args = parser.parse_args(argv)
    if not args.confirm_process_tree_stopped:
        parser.error('--confirm-process-tree-stopped is required after host inspection')
    if not args.evidence.strip():
        parser.error('--evidence must not be empty')

    task_store = WorkerTaskRunStore(Path(args.db).expanduser().with_name(
        'worker-tasks.sqlite'))
    try:
        record = task_store.get(args.task)
        if record is None or record.get('state') != 'QUARANTINED':
            raise ValueError('WORKER_TASK_NOT_QUARANTINED')
        if (record.get('task_type') != 'pr.repair' or not record.get('project')
                or not record.get('execution_id') or record.get('claim_token') is None):
            raise ValueError('QUARANTINED_TASK_FENCE_MISSING')
        dashboard = dash_store.connect(args.db)
        try:
            project = dashboard.execute(
                'SELECT repo_cwd FROM projects WHERE org_repo=?',
                (record['project'],)).fetchone()
        finally:
            dashboard.close()
        if project is None or not project['repo_cwd']:
            raise ValueError('PROJECT_REGISTRATION_MISSING')
        cfg = load_global_worker_config(cwd=project['repo_cwd'])
        worker = WorkerService(cfg)
        reason = ('OPERATOR_RESOLVED_AFTER_PROCESS_TREE_CHECK: '
                  + args.evidence.strip()[:1500])
        worker.client.call('POST', '/api/v1/worker-tasks/report', {
            'task': args.task, 'state': 'FAILED',
            'execution_id': record['execution_id'],
            'token': record['claim_token'], 'fail_reason': reason})
        resolved = task_store.resolve_quarantine(
            args.task, args.evidence, now=None)
        if resolved is None:
            raise ValueError('WORKER_TASK_QUARANTINE_CHANGED_DURING_RESOLUTION')
        print(json.dumps({'ok': True, 'task': args.task,
                          'state': resolved['state'],
                          'worktree_kept': record.get('worktree')},
                         ensure_ascii=False, sort_keys=True))
        return 0
    except Exception as exc:
        print(json.dumps({'ok': False, 'code': str(exc).split(':', 1)[0]},
                         ensure_ascii=False, sort_keys=True))
        return 2
    finally:
        task_store.close()


if __name__ == '__main__':
    sys.exit(main())
