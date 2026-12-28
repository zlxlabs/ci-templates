#!/usr/bin/env python3
"""Select a verified commit before constructing a deployment image."""
import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.error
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
            if key == 'VERIFY_WORKFLOW' and env[key] == '':
                continue
            if not re.fullmatch(pattern, env[key]):
                raise ValueError('invalid ' + key)
        if '..' in env['DEPLOY_DIR'].split('/'):
            raise ValueError('invalid DEPLOY_DIR')
        repo = env['GITHUB_REPOSITORY']
        if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo):
            raise ValueError('invalid repository')
        if not valid_sha(sha):
            raise ValueError('invalid GITHUB_SHA')
        headers = {'Authorization': 'Bearer ' + env['GITHUB_TOKEN'], 'Accept': 'application/vnd.github+json'}

        def compare(base, head):
            request = urllib.request.Request(f'https://api.github.com/repos/{repo}/compare/{base}...{head}', headers=headers)
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)['status']

        verified = bool(env['VERIFY_WORKFLOW'])
        if not verified:
            green = sha
        else:
            query = urllib.parse.urlencode({'branch': env['BRANCH'], 'event': 'push', 'status': 'completed', 'per_page': 20})
            url = f"https://api.github.com/repos/{repo}/actions/workflows/{env['VERIFY_WORKFLOW']}/runs?{query}"
            request = urllib.request.Request(url, headers={'Authorization': 'Bearer ' + env['GITHUB_TOKEN'], 'Accept': 'application/vnd.github+json'})
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    runs = json.load(response)['workflow_runs']
                green = ''
                for run in runs:
                    candidate = run.get('head_sha', '')
                    if run.get('conclusion') != 'success' or not valid_sha(candidate):
                        continue
                    try:
                        status = compare(candidate, sha)
                    except urllib.error.HTTPError as exc:
                        if exc.code == 404:
                            continue
                        raise
                    if status in ('ahead', 'identical'):
                        green = candidate
                        break
                    if status not in ('behind', 'diverged'):
                        raise ValueError('unexpected compare status')
            except (OSError, ValueError, KeyError, TypeError):
                print('::error::release_train_api_failed', file=sys.stderr)
                return 1
        if not green:
            print('::warning::release_train_no_green_run')
            result = ('false', '', 'no_green_run')
        else:
            if green != sha:
                print('::warning::release_train_head_not_green')
            deploy_reason = 'new_green_sha' if verified else 'unverified_head'
            path = env['DEPLOY_DIR'].rstrip('/') + '/.deploy-state/last_good_tag'
            state = env['DEPLOY_DIR'].rstrip('/') + '/.deploy-state'
            command = f"if [ ! -d '{env['DEPLOY_DIR']}' ] || [ ! -x '{env['DEPLOY_DIR']}' ]; then exit 1; elif [ -e '{state}' ] && {{ [ ! -d '{state}' ] || [ ! -x '{state}' ] || [ ! -r '{state}' ]; }}; then exit 1; elif [ -e '{path}' ]; then cat -- '{path}'; fi"
            try:
                tag = subprocess.run(['ssh', '-i', os.path.expanduser('~/.ssh/id_deploy'), '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=20', env['SSH_USER'] + '@' + env['HOST'], command], check=True, capture_output=True, text=True, timeout=30).stdout.strip()
            except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
                print('::error::release_train_host_check_failed', file=sys.stderr)
                return 1
            if not tag:
                result = ('true', green, deploy_reason)
            elif not re.fullmatch(r'[0-9a-f]{12,40}', tag):
                print('::error::release_train_compare_failed', file=sys.stderr)
                return 1
            elif tag == green[:12] or tag == green:
                result = ('false', '', 'already_deployed')
            else:
                try:
                    status = compare(tag, green)
                    if status not in ('identical', 'behind', 'ahead'):
                        raise ValueError('unexpected compare status')
                except (OSError, ValueError, KeyError, TypeError):
                    print('::error::release_train_compare_failed', file=sys.stderr)
                    return 1
                if status == 'behind':
                    print('::warning::release_train_deployed_ahead_of_green')
                result = ('true', green, deploy_reason) if status == 'ahead' else ('false', '', 'already_deployed')
    if result[2] == 'unverified_head':
        print('::warning::release_train_unverified_head')
    with open(env['GITHUB_OUTPUT'], 'a', encoding='utf-8') as output:
        for key, value in zip(('should_deploy', 'target_sha', 'reason'), result):
            output.write(f'{key}={value}\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())
