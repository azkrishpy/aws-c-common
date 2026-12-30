#!/usr/bin/env python3
"""
Remote Sync Script

This script pulls a branch from a remote repository and pushes it to a new branch
called '<fork owner>/<branch>' in the original repository.

Helper for CRT developers to accept pull requests from forks.

With --pr, it reads the ABI result of the fork PR's finished Checks run and adds its
release label (a fork PR's own run cannot), then pushes the PR's head commit. If
that run has not finished, it stops and asks to be run again later. --clean deletes the
synced branch again, e.g. after the PR is merged. Needs the GitHub CLI, logged in with
write access to the repository.

Usage:
    python remote_sync.py <remote_repo_url>
    python remote_sync.py --pr <pull_request_url>
    python remote_sync.py --pr <pull_request_url> --clean

Example:
    python remote_sync.py https://github.com/WillChilds-Klein/aws-crt-java/tree/main
    python remote_sync.py --pr https://github.com/awslabs/aws-c-common/pull/1234
"""

import sys
import subprocess
import re
import argparse
from urllib.parse import urlparse
import os
import io
import json
import zipfile

RELEASE_LABELS = ('patch', 'minor', 'needs-review')


class RemoteSyncError(Exception):
    """Custom exception for remote sync operations"""
    pass


class HeadMovedError(RemoteSyncError):
    """The fork branch no longer points at the commit that was labeled"""
    pass


class RemoteSync:
    def __init__(self, remote_url, target_branch=None, verbose=False, expected_sha=None):
        self.remote_url = remote_url
        self.verbose = verbose
        self.expected_sha = expected_sha
        self.temp_remote_name = "temp_remote_sync"

        # Parse the remote URL
        self.repo_url, self.branch_name = self._parse_remote_url(remote_url)
        self.target_branch = target_branch or self._default_target_branch()

    def _default_target_branch(self):
        """<fork owner>/<branch>, so syncs of different forks and branches do not collide"""
        owner = re.search(r'github\.com[:/]([^/]+)/', self.repo_url)
        if not owner:
            raise RemoteSyncError(
                f"Cannot find the owner in {self.repo_url}; pass --target-branch")
        return f"{owner.group(1)}/{self.branch_name}"

    def _parse_remote_url(self, url):
        """
        Parse the remote URL to extract repository URL and branch name.

        Supports formats like:
        - https://github.com/user/repo/tree/branch
        - https://github.com/user/repo (defaults to main)
        - git@github.com:user/repo.git
        """
        # Handle GitHub tree URLs
        tree_match = re.match(
            r'(https://github\.com/[^/]+/[^/]+)/tree/(.+)', url)
        if tree_match:
            repo_url = tree_match.group(1) + '.git'
            branch_name = tree_match.group(2)
            return repo_url, branch_name

        # Handle direct repository URLs
        if url.endswith('.git'):
            return url, 'main'
        else:
            parsed_url = urlparse(url)
            hostname = (parsed_url.hostname or "").lower()
            if hostname == 'github.com':
                return url + '.git', 'main'

        raise RemoteSyncError(f"Unable to parse remote URL: {url}")

    def _run_command(self, cmd, check=True, capture_output=True):
        """Run a shell command and return the result"""
        if self.verbose:
            print(f"Running: {' '.join(cmd)}")

        try:
            result = subprocess.run(
                cmd,
                check=check,
                capture_output=capture_output,
                text=True,
                cwd=os.getcwd()
            )
            return result
        except subprocess.CalledProcessError as e:
            error_msg = f"Command failed: {' '.join(cmd)}"
            if e.stderr:
                error_msg += f"\nError: {e.stderr}"
            raise RemoteSyncError(error_msg)

    def _check_git_repo(self):
        """Check if we're in a git repository"""
        try:
            self._run_command(['git', 'rev-parse', '--git-dir'])
            return True
        except RemoteSyncError:
            return False

    def _remote_exists(self, remote_name):
        """Check if a remote already exists"""
        try:
            result = self._run_command(
                ['git', 'remote', 'get-url', remote_name])
            return True
        except RemoteSyncError:
            return False

    def _branch_exists(self, branch_name):
        """Check if a local branch exists"""
        try:
            self._run_command(['git', 'rev-parse', '--verify', branch_name])
            return True
        except RemoteSyncError:
            return False

    def _get_current_branch(self):
        """Get the current branch name"""
        try:
            result = self._run_command(['git', 'branch', '--show-current'])
            return result.stdout.strip()
        except RemoteSyncError:
            return None

    def add_remote(self):
        """Add the temporary remote repository"""
        print(f"Adding remote repository: {self.repo_url}")

        # Remove existing remote if it exists
        if self._remote_exists(self.temp_remote_name):
            print(f"Removing existing remote: {self.temp_remote_name}")
            self._run_command(
                ['git', 'remote', 'remove', self.temp_remote_name])

        # Add the new remote
        self._run_command(
            ['git', 'remote', 'add', self.temp_remote_name, self.repo_url])
        print(f"✓ Remote '{self.temp_remote_name}' added successfully")

    def fetch_remote_branch(self):
        """Fetch the specified branch from the remote repository"""
        print(
            f"Fetching branch '{self.branch_name}' from remote repository...")

        # Always do a general fetch to avoid ambiguous refname issues
        self._run_command(['git', 'fetch', self.temp_remote_name])

        # Verify the branch exists
        try:
            tip = self._run_command([
                'git', 'rev-parse', '--verify',
                f'{self.temp_remote_name}/{self.branch_name}'
            ]).stdout.strip()
            print(f"✓ Branch '{self.branch_name}' fetched successfully")
        except RemoteSyncError:
            raise RemoteSyncError(
                f"Branch '{self.branch_name}' not found in remote repository"
            )
        if self._run_command(['git', 'merge-base', 'HEAD', tip], check=False).returncode != 0:
            raise RemoteSyncError(
                f"{self.repo_url} shares no history with this checkout; run this from that project's checkout")
        if self.expected_sha and tip != self.expected_sha:
            raise HeadMovedError(
                f"Branch '{self.branch_name}' is at {tip[:8]}, not the labeled {self.expected_sha[:8]}")

    def create_sync_branch(self):
        """Create or update the target branch"""
        print(f"Creating/updating branch '{self.target_branch}'...")

        # Store current branch to return to it later
        current_branch = self._get_current_branch()

        try:
            # If the target branch already exists, delete it
            if self._branch_exists(self.target_branch):
                print(
                    f"Branch '{self.target_branch}' already exists, updating it...")
                # Switch to a different branch if we're on the target branch
                if current_branch == self.target_branch:
                    # Try to switch to main or master
                    for default_branch in ['main', 'master']:
                        if self._branch_exists(default_branch):
                            self._run_command(
                                ['git', 'checkout', default_branch])
                            current_branch = default_branch
                            break

                # Delete the existing branch
                self._run_command(['git', 'branch', '-D', self.target_branch])

            # Create new branch from the fetched remote branch
            # Use the full SHA to avoid ambiguous refname issues
            remote_sha = self._run_command([
                'git', 'rev-parse', f'{self.temp_remote_name}/{self.branch_name}'
            ]).stdout.strip()

            self._run_command([
                'git', 'checkout', '-b', self.target_branch, remote_sha
            ])
            print(f"✓ Branch '{self.target_branch}' created successfully")

            # Return to original branch
            if current_branch and current_branch != self.target_branch:
                self._run_command(['git', 'checkout', current_branch])
                print(f"✓ Returned to original branch: {current_branch}")

        except RemoteSyncError as e:
            # Try to return to original branch if something went wrong
            if current_branch and current_branch != self.target_branch:
                try:
                    self._run_command(['git', 'checkout', current_branch])
                except:
                    pass
            raise e

    def push_sync_branch(self):
        """Push the target branch to origin"""
        print(f"Pushing branch '{self.target_branch}' to origin...")

        try:
            # Push the branch to origin
            self._run_command(['git', 'push', 'origin', self.target_branch])
            print(f"✓ Branch '{self.target_branch}' pushed successfully")
        except RemoteSyncError:
            # If push fails, try force push (in case branch exists on remote)
            print("Regular push failed, trying force push...")
            self._run_command(
                ['git', 'push', '--force', 'origin', self.target_branch])
            print(f"✓ Branch '{self.target_branch}' force-pushed successfully")

    def cleanup(self):
        """Remove the temporary remote"""
        print("Cleaning up temporary remote...")
        try:
            self._run_command(
                ['git', 'remote', 'remove', self.temp_remote_name])
            print(f"✓ Temporary remote '{self.temp_remote_name}' removed")
        except RemoteSyncError:
            print(
                f"⚠ Could not remove temporary remote '{self.temp_remote_name}'")

    def sync(self):
        """Perform the complete sync operation"""
        print(f"Starting remote sync operation...")
        print(f"Remote URL: {self.remote_url}")
        print(f"Repository: {self.repo_url}")
        print(f"Branch: {self.branch_name}")
        print(f"Target branch: {self.target_branch}")
        print("-" * 50)

        # Verify we're in a git repository
        if not self._check_git_repo():
            raise RemoteSyncError("Not in a git repository")

        try:
            # Step 1: Add remote repository
            self.add_remote()

            # Step 2: Fetch the remote branch
            self.fetch_remote_branch()

            # Step 3: Create/update the sync branch
            self.create_sync_branch()

            # Step 4: Push to origin
            self.push_sync_branch()

            print("-" * 50)
            print("✓ Remote sync completed successfully!")
            print(
                f"✓ Branch '{self.target_branch}' now contains the latest code from:")
            print(f"  {self.repo_url} (branch: {self.branch_name})")

        finally:
            # Always cleanup, even if something fails
            self.cleanup()


def delete_sync_branch(branch):
    """Delete a synced branch from origin, and the local copy if there is one"""
    def git(*args):
        result = subprocess.run(['git', *args], capture_output=True, text=True)
        if result.returncode != 0:
            raise RemoteSyncError(f"git {' '.join(args)} failed: {result.stderr.strip()}")

    git('push', 'origin', '--delete', branch)
    print(f"✓ Branch '{branch}' deleted from origin")
    if subprocess.run(['git', 'rev-parse', '--verify', '--quiet', f'refs/heads/{branch}'],
                      capture_output=True).returncode == 0:
        git('branch', '-D', branch)
        print(f"✓ Local branch '{branch}' deleted")


def _gh(*args):
    """Run a GitHub CLI command and return its raw stdout"""
    result = subprocess.run(['gh', *args], capture_output=True)
    if result.returncode != 0:
        raise RemoteSyncError(
            f"gh {' '.join(args)} failed: {result.stderr.decode().strip()}")
    return result.stdout


def _api(path):
    return json.loads(_gh('api', path))


def _origin_repo():
    """owner/name of the 'origin' remote"""
    url = subprocess.run(['git', 'remote', 'get-url', 'origin'],
                         capture_output=True, text=True).stdout.strip()
    match = re.search(r'github\.com[:/](.+?)(?:\.git)?$', url)
    if not match:
        raise RemoteSyncError(f"origin is not a GitHub repository: {url!r}")
    return match.group(1)


def _parse_pr_url(url):
    """(owner/name, number) of a PR URL in the repository 'origin' points at"""
    match = re.match(r'https://github\.com/([^/]+/[^/]+)/pull/(\d+)', url)
    if not match:
        raise RemoteSyncError(f"Not a GitHub pull request URL: {url}")
    repo = match.group(1)
    if repo.lower() != _origin_repo().lower():
        raise RemoteSyncError(
            f"{url} is not in origin's repository ({_origin_repo()}); run this from its checkout")
    return repo, int(match.group(2))


def _abi_result(repo, sha, merge_base):
    """ABI label saved for sha vs merge_base; the newest Checks run on sha must have finished
    with its abi job succeeded"""
    runs = _api(
        f'repos/{repo}/actions/runs?head_sha={sha}&event=pull_request&per_page=100')['workflow_runs']
    runs = sorted((r for r in runs if r['name'] == 'Checks'),
                  key=lambda r: r['id'], reverse=True)
    if not runs:
        raise RemoteSyncError(f"No Checks run on {sha[:8]} yet. Run this again once it completes.")
    if runs[0]['conclusion'] == 'action_required':
        raise RemoteSyncError(
            f"{runs[0]['html_url']} needs approval. Approve it, then run this again once it completes.")
    if runs[0]['status'] != 'completed':
        raise RemoteSyncError(
            f"{runs[0]['html_url']} is {runs[0]['status']}. Run this again once Checks / pre-merge / verdict completes.")
    jobs = _api(f'repos/{repo}/actions/runs/{runs[0]["id"]}/jobs?per_page=100')['jobs']
    abi = [j for j in jobs if j['name'] == 'abi' or j['name'].endswith(' / abi')]
    if not abi or abi[0]['conclusion'] != 'success':
        raise RemoteSyncError(
            f"The ABI check did not succeed in {runs[0]['html_url']}. Nothing labeled.")

    # A run that reused an earlier result uploads none, so look back through older runs.
    name = f'abi-{sha}-{merge_base}'
    for run in runs:
        for artifact in _api(f'repos/{repo}/actions/runs/{run["id"]}/artifacts')['artifacts']:
            if artifact['name'] == name and not artifact['expired']:
                data = _gh('api', f'repos/{repo}/actions/artifacts/{artifact["id"]}/zip')
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    label = archive.read('label').decode().strip()
                if label not in RELEASE_LABELS:
                    raise RemoteSyncError(
                        f"Unexpected ABI result {label!r} in {run['html_url']}")
                return label
    raise RemoteSyncError(
        f"No ABI result for {sha[:8]} vs {merge_base[:12]}, see {runs[0]['html_url']}. Nothing labeled.")


def label_pr(repo, pr, allow_workflow_changes):
    """
    Make the ABI result of the PR's current head its only release label.
    Returns the PR as the API showed it, and the label it added (None if already there).
    """
    files = _gh('api', '--paginate', f'repos/{repo}/pulls/{pr}/files?per_page=100',
                '--jq', '.[].filename').decode().splitlines()
    workflow_files = [f for f in files if f.startswith('.github/')]
    if workflow_files and not allow_workflow_changes:
        raise RemoteSyncError(
            f"PR #{pr} changes {', '.join(workflow_files)}, so its ABI result could be forged. "
            "Review those files, then rerun with --allow-workflow-changes.")

    info = _api(f'repos/{repo}/pulls/{pr}')
    if info['state'] != 'open':
        raise RemoteSyncError(f"PR #{pr} is {info['state']}")
    sha = info['head']['sha']
    merge_base = _api(f"repos/{repo}/compare/{info['base']['ref']}...{sha}")['merge_base_commit']['sha']
    label = _abi_result(repo, sha, merge_base)
    info = _api(f'repos/{repo}/pulls/{pr}')
    if info['head']['sha'] != sha:
        raise RemoteSyncError(f"PR #{pr} moved past {sha[:8]}. Run this again once its Checks run completes.")

    current = {l['name'] for l in info['labels']}
    remove = sorted((current & set(RELEASE_LABELS)) - {label})
    edit = []
    if label not in current:
        edit += ['--add-label', label]
    if remove:
        edit += ['--remove-label', ','.join(remove)]
    if edit:
        _gh('pr', 'edit', str(pr), '-R', repo, *edit)
    print(f"✓ PR #{pr} at {sha[:8]}: ABI result '{label}' vs {merge_base[:12]}")
    return info, (label if label not in current else None)


def main():
    parser = argparse.ArgumentParser(
        description="Pull a branch from a remote repository and push it to a '<fork owner>/<branch>' branch",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s https://github.com/WillChilds-Klein/aws-crt-java/tree/main
  %(prog)s https://github.com/user/repo/tree/feature-branch
  %(prog)s https://github.com/user/repo.git --branch main
  %(prog)s https://github.com/user/repo --target-branch my-sync-branch
  %(prog)s --pr https://github.com/awslabs/aws-c-common/pull/1234
  %(prog)s --pr https://github.com/awslabs/aws-c-common/pull/1234 --clean
        """
    )

    parser.add_argument(
        'remote_url',
        nargs='?',
        help='Remote repository URL (supports GitHub tree URLs)'
    )

    parser.add_argument(
        '--pr',
        metavar='PR_URL',
        help="Fork PR URL in origin's repository: label it from its ABI check, then sync its head commit"
    )

    parser.add_argument(
        '--target-branch',
        help="Name of the target branch to create (default: <fork owner>/<branch>)"
    )

    parser.add_argument(
        '--clean',
        action='store_true',
        help='Delete the target branch from origin instead of syncing, e.g. after the PR is merged'
    )

    parser.add_argument(
        '--allow-workflow-changes',
        action='store_true',
        help='Label a PR that changes .github/, after reviewing those changes'
    )

    parser.add_argument(
        '--verbose', '-v',
        action='store_true',
        help='Enable verbose output'
    )

    args = parser.parse_args()
    if (args.pr is None) == (args.remote_url is None):
        parser.error('give either a remote URL or --pr')

    try:
        if args.clean:
            if args.pr is not None:
                # Works after merge, even if the fork was deleted.
                repo, number = _parse_pr_url(args.pr)
                head = _api(f'repos/{repo}/pulls/{number}')['head']
                branch = args.target_branch or f"{head['user']['login']}/{head['ref']}"
            else:
                branch = RemoteSync(args.remote_url, args.target_branch).target_branch
            delete_sync_branch(branch)
            return

        if args.pr is None:
            RemoteSync(args.remote_url, args.target_branch, args.verbose).sync()
            return

        repo, number = _parse_pr_url(args.pr)
        while True:
            info, added = label_pr(repo, number, args.allow_workflow_changes)
            if info['head']['repo'] is None:
                raise RemoteSyncError(f"{args.pr}: head repository was deleted")
            try:
                RemoteSync(
                    remote_url=f"{info['head']['repo']['html_url']}/tree/{info['head']['ref']}",
                    target_branch=args.target_branch,
                    verbose=args.verbose,
                    expected_sha=info['head']['sha']
                ).sync()
                return
            except HeadMovedError as e:
                # The label was for the old head.
                if added:
                    _gh('pr', 'edit', str(number), '-R', repo, '--remove-label', added)
                print(f"{e}; starting again.")

    except RemoteSyncError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nOperation cancelled by user", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"Unexpected error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
