#!/usr/bin/env python3
"""Select a verified commit before constructing a deployment image."""
import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request


def main():
    env = os.environ
    sha = env['GITHUB_SHA']
    valid_sha = lambda value: bool(re.fullmatch(r'[0-9a-f]{40}', value))
    if env['FORCE_DEPLOY'] == 'true':
        if not valid_sha(sha):
            raise ValueError('invalid GITHUB_SHA')
        result = ('true', sha, 'forced_dispatch')
    else:
        fields = {'HOST': r'[A-Za-z0-9][A-Za-z0-9.-]*',
                  'SSH_USER': r'[a-z_][a-z0-9_-]{0,31}',
                  'DEPLOY_DIR': r'/[A-Za-z0-9_./-]+',
                  'VERIFY_WORKFLOW': r'[A-Za-z0-9_.-]+',
                  'BRANCH': r'[A-Za-z0-9_./-]+'}
        for key, pattern in fields.items():
            if not re.fullmatch(pattern, env[key]):
                raise ValueError('invalid ' + key)
        if '..' in env['DEPLOY_DIR'].split('/'):
            raise ValueError('invalid DEPLOY_DIR')
        repo = env['GITHUB_REPOSITORY']
        if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo):
            raise ValueError('invalid repository')
        query = urllib.parse.urlencode({'branch': env['BRANCH'], 'event': 'push', 'status': 'completed', 'per_page': 20})
        url = f"https://api.github.com/repos/{repo}/actions/workflows/{env['VERIFY_WORKFLOW']}/runs?{query}"
        request = urllib.request.Request(url, headers={'Authorization': 'Bearer ' + env['GITHUB_TOKEN'], 'Accept': 'application/vnd.github+json'})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                runs = json.load(response)['workflow_runs']
            green = next((r['head_sha'] for r in runs if r.get('conclusion') == 'success' and valid_sha(r.get('head_sha', ''))), '')
        except (OSError, ValueError, KeyError, TypeError):
            print('::error::release_train_api_failed', file=sys.stderr)
            return 1
        if not green:
            print('::warning::release_train_no_green_run')
            result = ('false', '', 'no_green_run')
        else:
            if green != sha:
                print('::warning::release_train_head_not_green')
            path = env['DEPLOY_DIR'].rstrip('/') + '/.deploy-state/last_good_tag'
            state = env['DEPLOY_DIR'].rstrip('/') + '/.deploy-state'
            command = f"if [ ! -d '{env['DEPLOY_DIR']}' ] || [ ! -x '{env['DEPLOY_DIR']}' ]; then exit 1; elif [ -e '{state}' ] && {{ [ ! -d '{state}' ] || [ ! -x '{state}' ] || [ ! -r '{state}' ]; }}; then exit 1; elif [ -e '{path}' ]; then cat -- '{path}'; fi"
            try:
                tag = subprocess.run(['ssh', '-i', os.path.expanduser('~/.ssh/id_deploy'), '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=20', env['SSH_USER'] + '@' + env['HOST'], command], check=True, capture_output=True, text=True, timeout=30).stdout.strip()
            except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
                print('::error::release_train_host_check_failed', file=sys.stderr)
                return 1
            result = ('false', '', 'already_deployed') if tag == green[:12] else ('true', green, 'new_green_sha')
    with open(env['GITHUB_OUTPUT'], 'a', encoding='utf-8') as output:
        for key, value in zip(('should_deploy', 'target_sha', 'reason'), result):
            output.write(f'{key}={value}\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())
