"""Version work-item inputs without hashing GitHub's repository summaries."""
from .runtime import version

# These nested summaries describe the repositories owning each Git ref.
# Keep identity and access/lifecycle fields, not counters, timestamps, URLs,
# or arbitrary newly-added platform metadata. PR/ref SHAs, reviews, checks,
# issue evidence and policy are outside this projection and stay fenced.
_REPO_FIELDS = frozenset({
    'id', 'node_id', 'full_name', 'name', 'fork', 'private', 'visibility',
    'archived', 'disabled',
})
_OWNER_FIELDS = ('id', 'node_id', 'login', 'type')


def _repository(repo):
    stable = {key: repo[key] for key in _REPO_FIELDS if key in repo}
    if 'owner' in repo:
        owner = repo['owner']
        stable['owner'] = ({key: owner[key] for key in _OWNER_FIELDS if key in owner}
                           if isinstance(owner, dict) else owner)
    return stable


def _pull_request(pr):
    if not isinstance(pr, dict):
        return pr
    result = dict(pr)
    for name in ('head', 'base'):
        ref = pr.get(name)
        if isinstance(ref, dict) and isinstance(ref.get('repo'), dict):
            result[name] = dict(ref, repo=_repository(ref['repo']))
    return result


def has_pull_request_source(payload):
    return 'pr' in payload or isinstance(payload.get('prs'), list)


def task_version(payload, policy):
    if not has_pull_request_source(payload):
        return version(payload, policy)
    projected = dict(payload)
    if 'pr' in payload:
        projected['pr'] = _pull_request(payload['pr'])
    if isinstance(payload.get('prs'), list):
        projected['prs'] = [_pull_request(pr) for pr in payload['prs']]
    return version(projected, policy)
