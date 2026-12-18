"""Publish from a fresh default-branch worktree under the Actions production lock.

The caller's checkout is never reset. Only a validated fast-forward is pushed.
Builds and rollback restoration happen in temporary, disposable worktrees.
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.artifacts import replace_directory
from scripts.contracts import require
from scripts.import_manual import git
from scripts.registry import ROOT
from scripts.release import (GENERATED, RECORD, SHA, artifact_hashes, generated, is_ancestor,
                             summary, validate_public_tree)


def run(repo, *command, env=None):
    subprocess.run(command, cwd=repo, env=env, check=True)


def remote_head(repo, branch):
    git(repo, 'fetch', '--no-tags', 'origin', f'+refs/heads/{branch}:refs/remotes/origin/{branch}')
    return git(repo, 'rev-parse', f'refs/remotes/origin/{branch}').strip()


def verify_candidate(repo):
    """Run the offline checks and leave the tested production site in dist/."""
    env = {key: value for key, value in os.environ.items()
           if key not in {'FRED_API_KEY', 'GITHUB_TOKEN', 'GH_TOKEN'}}
    run(repo, sys.executable, 'scripts/check.py', '--snapshot', str(repo / 'data/snapshot'), env=env)


def stage_output(repo, source):
    with tempfile.TemporaryDirectory(prefix='.publish-output-', dir=repo) as staging:
        stage = Path(staging) / 'dist'
        shutil.copytree(source, stage)
        replace_directory(stage, repo / 'dist')


def redeploy(repo, branch, target):
    require(isinstance(target, str) and SHA.fullmatch(target), 'Rollback requires a full 40-character commit SHA')
    base = remote_head(repo, branch)
    require(is_ancestor(repo, target, base) and git(repo, 'cat-file', '-t', target).strip() == 'commit',
            'Rollback commit must be in default-branch history')
    record = json.loads(git(repo, 'show', f'{target}:{RECORD}'))
    publication_base = record.get('baseCommit', '')
    require(record.get('schemaVersion') == 1 and record.get('mode') in {'publish', 'refresh', 'rollback'}
            and SHA.fullmatch(publication_base) and is_ancestor(repo, publication_base, target),
            'Invalid historic publication record')
    changes = git(repo, 'diff', '--name-only', publication_base, target).splitlines()
    require(RECORD in changes and all(generated(path) for path in changes),
            'Target includes changes outside its recorded publication')

    with tempfile.TemporaryDirectory(prefix='liquidity-rollback-') as temporary:
        work = Path(temporary) / 'checkout'
        git(repo, 'worktree', 'add', '--detach', str(work), target)
        try:
            hashes = record['artifactHashes']
            require(hashes == artifact_hashes(work), 'Rollback inputs differ from the historic publication record')
            manifest = json.loads((work / 'data/snapshot/manifest.json').read_bytes())
            snapshot_id = record['snapshotId']
            require(manifest['snapshotId'] == snapshot_id and not manifest['modifiedSourceFiles'],
                    'Rollback snapshot identity or source state differs')

            if record['mode'] != 'rollback':
                require(manifest['sourceInputCommit'] == publication_base, 'Snapshot source differs from publication base')

            # The archived builder validates its own calculations. On Actions it gets
            # only its checkout, without the runner environment or Git credentials.
            command = ['scripts/build.py', '--mode', 'production']
            if os.environ.get('GITHUB_ACTIONS') == 'true':
                run(work, 'docker', 'run', '--rm', '--network=none', '--user', f'{os.getuid()}:{os.getgid()}',
                    '--volume', f'{work}:/build', '--workdir', '/build', 'python:3.12-slim', 'python', *command)
            else:
                run(work, sys.executable, *command, env={'PATH': os.defpath, 'HOME': temporary})

            output = work / 'dist'
            require(output.is_dir() and not output.is_symlink(), 'Invalid rollback build directory')
            validate_public_tree(output, stamped=False)
            for name in ('catalog', 'observations', 'manifest'):
                data = (output / f'data/{name}.json').read_bytes()
                require(hashlib.sha256(data).hexdigest() == hashes[f'data/snapshot/{name}.json'],
                        'Rollback build differs from committed snapshot')
                require(json.loads(data)['snapshotId'] == snapshot_id, 'Rollback snapshot identity differs')
            release = {'artifactCommit': target, 'sourceInputCommit': manifest['sourceInputCommit'],
                       'snapshotId': snapshot_id, 'restoredFrom': target}
            (output / 'data/release.json').write_text(json.dumps(release, indent=2) + '\n')
            validate_public_tree(output)
            ready = remote_head(repo, branch) == base
            outcome = 'Ready for Pages' if ready else 'Superseded; deployment skipped'
            rollback_record = {**record, 'mode': 'rollback', 'restoredFrom': target}
            report = summary(work, rollback_record, target, outcome, manifest=manifest)
            if ready:
                stage_output(repo, output)
            return {'deploy': ready, 'artifact': target, 'summary': report}
        finally:
            git(repo, 'worktree', 'remove', '--force', str(work))


def publish(repo=ROOT, *, branch='main', mode='publish', rollback=None, verify=verify_candidate):
    repo = Path(repo)
    git(repo, 'check-ref-format', '--branch', branch)
    if mode == 'rollback':
        return redeploy(repo, branch, rollback)
    require(not rollback, 'rollback_commit is only valid with rollback mode')
    base = remote_head(repo, branch)
    with tempfile.TemporaryDirectory(prefix='liquidity-publish-') as temporary:
        work = Path(temporary) / 'checkout'
        git(repo, 'worktree', 'add', '--detach', str(work), base)
        try:
            run(work, sys.executable, 'scripts/release.py', 'prepare', '--mode', mode, '--sync-wind')
            record = json.loads((work / RECORD).read_text())
            verify(work)
            changed = git(work, 'diff', '--name-only').splitlines()
            untracked = git(work, 'ls-files', '--others', '--exclude-standard').splitlines()
            require(all(generated(path) for path in changed + untracked),
                    'Publication changed files outside automatic inputs and snapshots')
            git(work, 'add', '--', *GENERATED)
            if git(work, 'diff', '--cached', '--name-only').strip():
                git(work, '-c', 'user.name=github-actions[bot]', '-c',
                    'user.email=41898282+github-actions[bot]@users.noreply.github.com',
                    'commit', '-m', f'data: {record["mode"]} production snapshot')
            artifact = git(work, 'rev-parse', 'HEAD').strip()
            run(work, sys.executable, 'scripts/release.py', 'stamp')

            # A newer push gets its own run. Never rebuild or force-push over it.
            tip = remote_head(repo, branch)
            if tip == base and artifact != base:
                push = subprocess.run(['git', '-C', str(work), 'push', 'origin', f'{artifact}:refs/heads/{branch}'])
                require(push.returncode == 0, f'Push to {branch} failed. See the Git error above.')
                tip = remote_head(repo, branch)

            ready = tip == artifact
            outcome = 'Validated artifact ready for Pages' if ready else 'Superseded; deployment skipped'
            if ready:
                stage_output(repo, work / 'dist')
            return {'deploy': ready, 'artifact': artifact,
                    'summary': summary(work, record, artifact, outcome, reused=artifact == base)}
        finally:
            git(repo, 'worktree', 'remove', '--force', str(work))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--push', action='store_true', help='Explicitly authorize remote writes')
    parser.add_argument('--branch', default='main')
    parser.add_argument('--mode', choices=('publish', 'refresh', 'rollback'), default='publish')
    parser.add_argument('--rollback')
    args = parser.parse_args()
    try:
        require(args.push, 'This command writes to Git; pass --push only in an authorized publication run')
        result = publish(branch=args.branch, mode=args.mode, rollback=args.rollback)
        if os.environ.get('GITHUB_OUTPUT'):
            with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
                output.write(f'deploy={str(result["deploy"]).lower()}\nartifact={result["artifact"]}\n')
        if os.environ.get('GITHUB_STEP_SUMMARY'):
            with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as output:
                output.write(result['summary'])
        print(result['summary'])
    except (ValueError, OSError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        message = 'A publication subprocess failed; see the preceding step output.' if isinstance(
            error, subprocess.CalledProcessError) else str(error)
        parser.exit(1, f'Publication failed: {message}\n')
