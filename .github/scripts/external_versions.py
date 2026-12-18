#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["requests"]
# ///
"""Find and update outdated versioned references to templates published by the SAM projects.

Recognized references are S3 URLs to templates published by the Sage-Bionetworks-IT SAM lambda,
macro and custom resource repos (named lambda-* or cfn-*), e.g.
  https://${AdminCentralCfnBucket}.s3.amazonaws.com/lambda-ebs-cleanup/1.0.4/lambda-ebs-cleanup.yaml

Other references, e.g. to aws-infra templates or with a template variable as the repo (like the
Service Catalog product histories), are not matched.

Each reference is moved to the highest semver tag of its repo whose copy of the referenced file
was actually published, so it is never moved to a release that dropped or renamed the file, and
never downgraded. A reference is reported as an alert when the newest release didn't publish it.

Updates are grouped into one PR per deployment unit: each org-formation stage directory
(org-formation/<stage>/) and each sceptre environment (sceptre/<account>/config/<env>/), so that
e.g. develop and prod are updated separately. All lookups happen in `scan`, so that `apply` makes
exactly the edits the scan decided on without fetching anything again.

Usage (dependencies are declared inline, so run it with `pipx run` or `uv run`):
  external_versions.py scan [--alerts-file F] [--open-branches-file B]
      Print a JSON list of groups to update, one per PR, and write all missing file alerts to F as
      markdown. B lists the branches of open PRs, one per line; those of groups with no updates
      left are included with no edits, so that their PRs are closed.
  external_versions.py apply < EDITS
      Apply the `edits` of one group from `scan`, read from stdin as JSON.
"""

# TODO: alerts in groups without an update PR only reach the scan job's run summary, which is easy
# to miss on a scheduled run. Follow up with a way to surface them, e.g. a tracking issue.

import argparse
import json
import os
import re
import subprocess
import sys
import time
from functools import cache

import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

# Directories to scan, mapped to the number of path components that make up a group
SCAN_DIRS = {"org-formation": 2, "sceptre": 4}
SCAN_SUFFIXES = (".yaml", ".yml", ".j2", ".json")

BRANCH_PREFIX = "external-versions/"
GITHUB_OWNER = "Sage-Bionetworks-IT"

# Template variables used in place of the bucket name, mapped to the real bucket
# (see org-formation/_parameters.yaml and sceptre/*/config/config.yaml)
BUCKET_VARIABLES = {
    "${AdminCentralCfnBucket}": "bootstrap-awss3cloudformationbucket-19qromfd235z9",
    "{{stack_group_config.admincentral_cf_bucket}}": "bootstrap-awss3cloudformationbucket-19qromfd235z9",
}

RETRIES = 3
BACKOFF_SECONDS = 2
TIMEOUT_SECONDS = 30

VERSION = r"v?\d+\.\d+\.\d+"

# The repo segment is limited to the SAM project naming conventions (lambda-*, cfn-macro-*,
# cfn-cr-*, cfn-*-macro)
S3_RE = re.compile(
    r"https://(?P<bucket>[^/\s'\"]+)\.s3(?P<region>\.[a-z0-9-]+)?\.amazonaws\.com/"
    rf"(?P<repo>(?:lambda|cfn)-[\w-]+)/(?P<version>{VERSION})/(?P<path>[^\s'\"]+)"
)

# Requests are retried on network errors and on HTTP 429 and 5xx, with exponential backoff
SESSION = requests.Session()
SESSION.mount("https://", HTTPAdapter(max_retries=Retry(
    total=RETRIES, backoff_factor=BACKOFF_SECONDS, status_forcelist=[429, *range(500, 600)],
)))


class Failure(Exception):
    """An expected failure, reported as an error message rather than a traceback."""


# Files are read and written with newline="" so that line endings are left exactly as they are, and
# so that offsets found by scan match the text apply sees
def read(path):
    with open(path, encoding="utf-8", newline="") as f:
        return f.read()


def write(path, text):
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)


def parse_version(version):
    return tuple(int(part) for part in version.lstrip("v").split("."))


def is_major_bump(old, new):
    # Under semver, a new minor version also counts as major while the major version is 0
    old, new = parse_version(old), parse_version(new)
    return old[0] != new[0] or (old[0] == 0 and old[1] != new[1])


@cache
def exists(url, missing=(404,)):
    """Return whether a HEAD request to url succeeds, or False if it returns a `missing` status;
    raise Failure for anything else, so that a failed lookup isn't mistaken for a missing one."""
    try:
        status = SESSION.head(url, allow_redirects=True, timeout=TIMEOUT_SECONDS).status_code
    except requests.RequestException as error:
        raise Failure(f"HEAD {url} failed: {error}") from error
    if status in missing:
        return False
    if 200 <= status < 300:
        return True
    raise Failure(f"HEAD {url} failed: HTTP {status}")


@cache
def repo_tags(repo):
    """Return the release tags (vX.Y.Z or X.Y.Z) of a public GitHub repo, newest first, or an empty
    list if the repo doesn't exist.

    Git's error for a missing repo depends on whether credentials are available (without them, it
    fails trying to prompt for a username), so a missing repo is confirmed by a 404 from GitHub, and
    other failures are retried.
    """
    name = f"{GITHUB_OWNER}/{repo}"
    for attempt in range(RETRIES + 1):
        try:
            result = subprocess.run(
                ["git", "ls-remote", "--tags", "--refs", f"https://github.com/{name}.git"],
                capture_output=True,
                text=True,
                timeout=TIMEOUT_SECONDS * 2,
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            )
            if result.returncode == 0:
                break
            if not exists(f"https://github.com/{name}"):
                return []
            error = result.stderr.strip()
        except subprocess.TimeoutExpired:
            error = "timed out"
        if attempt == RETRIES:
            raise Failure(f"Listing tags of {name} failed: {error} (after {RETRIES} retries)")
        delay = BACKOFF_SECONDS * 2**attempt
        print(f"Listing tags of {name} failed: {error}; retrying in {delay}s", file=sys.stderr)
        time.sleep(delay)

    tags = [line.rsplit("/", 1)[-1] for line in result.stdout.splitlines()]
    return sorted((tag for tag in tags if re.fullmatch(VERSION, tag)), key=parse_version, reverse=True)


def check_files(paths):
    """Return (updates, alerts) for the references in paths, with updates by file.

    Each update is also the edit replacing the version segment of its reference.
    """
    updates, alerts = {}, []
    for path in paths:
        text = read(path)
        for match in S3_RE.finditer(text):
            bucket, region, repo, old, file = match.group("bucket", "region", "repo", "version", "path")
            bucket = BUCKET_VARIABLES.get(bucket, bucket)
            if not re.fullmatch(r"[a-z0-9.-]+", bucket):
                continue  # unresolved template variable
            # Only tags in the same style (with or without a "v" prefix) as the reference
            newer = [tag for tag in repo_tags(repo)
                     if tag.startswith("v") == old.startswith("v") and parse_version(tag) > parse_version(old)]
            if not newer:
                continue
            base = f"https://{bucket}.s3{region or ''}.amazonaws.com/{repo}"
            new = next((tag for tag in newer if exists(f"{base}/{tag}/{file}", missing=(403, 404))), None)
            if new:
                start, end = match.span("version")
                updates.setdefault(path, []).append(dict(repo=repo, old=old, new=new, start=start, end=end))
            if new != newer[0]:
                line = text.count("\n", 0, match.start()) + 1
                alerts.append(dict(file=path, line=line, repo=repo, path=file, old=old, new=new, newest=newer[0]))
    return updates, alerts


def apply_edits(path, text, edits):
    """Apply edits to text, checking that each replaces the version the scan found there."""
    for edit in sorted(edits, key=lambda e: e["start"], reverse=True):
        start, end = edit["start"], edit["end"]
        if text[start:end] != edit["old"]:
            raise Failure(f"{path}: expected {edit['old']} at offset {start}, found {text[start:end]!r}; "
                          "the file changed since the scan")
        text = text[:start] + edit["new"] + text[end:]
    return text


def group_of(path):
    """Return the group directory of path, or its parent directory if it is shallower than that."""
    parts = path.split("/")
    return "/".join(parts[:min(SCAN_DIRS[parts[0]], len(parts) - 1)])


def branch_of(group):
    # Flattened to a single path component, because git can't have both a branch and a directory of
    # branches of the same name (e.g. for sceptre/scipool/config and sceptre/scipool/config/prod)
    return BRANCH_PREFIX + re.sub(r"[^A-Za-z0-9._-]+", "-", group)


def bumps_of(updates):
    """Return the distinct (repo, old, new) bumps in updates, in a stable order."""
    return sorted({(u["repo"], u["old"], u["new"]) for u in updates}, key=lambda b: (b[0], parse_version(b[1])))


def alerts_markdown(alerts):
    """Return markdown describing references whose file is missing from the newest release, with
    identical references in the same file combined into one row, or "" if there are none."""
    if not alerts:
        return ""
    rows = {}
    for alert in alerts:
        key = (alert["file"], alert["repo"], alert["path"], alert["old"])
        rows.setdefault(key, dict(alert, lines=[]))["lines"].append(alert["line"])

    server, repo, sha = (os.environ.get(k) for k in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_SHA"))
    lines = [
        "### Missing files",
        "",
        "These references can't be updated to the newest release of their source repo because it",
        "didn't publish the referenced file. Update them by hand, e.g. to the file that release",
        "published instead.",
        "",
        "| Location | Referenced file | Pinned | Newest with file | Newest release |",
        "|---|---|---|---|---|",
    ]
    for row in rows.values():
        numbers = row["lines"]
        shown = ", ".join(map(str, numbers[:5])) + (f" and {len(numbers) - 5} more" if len(numbers) > 5 else "")
        location = f"`{row['file']}` line{'s' if len(numbers) > 1 else ''} {shown}"
        if repo:  # link to the first line when run in Actions
            location = f"[{location}]({server}/{repo}/blob/{sha}/{row['file']}#L{numbers[0]})"
        lines.append(f"| {location} | {GITHUB_OWNER}/{row['repo']} `{row['path']}` "
                     f"| {row['old']} | {row['new'] or 'none'} | {row['newest']} |")
    return "\n".join(lines) + "\n"


def group_entry(group, branch, files, alerts):
    """Return the matrix entry for the PR of a group, updating files; with none, its PR is closed."""
    bumps = bumps_of(u for us in files.values() for u in us)
    if len(bumps) == 1:
        title = "Bump {} from {} to {} in {}".format(*bumps[0], group)
    else:
        title = f"Bump lambda template versions in {group}"

    body = []
    if files:
        majors = [f"{repo} {old} → {new}" for repo, old, new in bumps if is_major_bump(old, new)]
        body = ["Updates lambda template references:", "", "| Repo | From | To | Changes |", "|---|---|---|---|"]
        body += [f"| {GITHUB_OWNER}/{repo} | {old} | {new}{' (major)' if is_major_bump(old, new) else ''} "
                 f"| [compare](https://github.com/{GITHUB_OWNER}/{repo}/compare/{old}...{new}) |"
                 for repo, old, new in bumps]
        if majors:
            body += [
                "",
                "> [!WARNING]",
                f"> Major version bump{'s' if len(majors) > 1 else ''}: {', '.join(majors)}.",
                "> These may break compatibility, e.g. by removing or renaming template parameters or",
                "> outputs (below 1.0.0, a minor version bump counts as major). Check the release notes",
                "> and compare links before merging.",
            ]
        body += ["", "Files changed:", ""] + [f"- `{path}`" for path in files]
        body += [
            "",
            "Each reference was moved to the newest release that published the referenced file.",
            "Review the changes for new or renamed template parameters before merging.",
            "",
            "Created automatically by the `external-versions` workflow.",
        ]

    return {
        "group": group,
        "branch": branch,
        "title": title,
        "body": "\n".join(body),
        "alerts": alerts_markdown([a for a in alerts if group_of(a["file"]) == group]),
        "files": list(files),
        "edits": files,
    }


def scan(args):
    paths = sorted(
        os.path.join(root, name)
        for scan_dir in SCAN_DIRS
        for root, _, names in os.walk(scan_dir)
        for name in names
        if name.endswith(SCAN_SUFFIXES)
    )
    updates, alerts = check_files(paths)

    groups = {}
    for path, file_updates in updates.items():
        groups.setdefault(group_of(path), {})[path] = file_updates
        for repo, old, new in bumps_of(file_updates):
            print(f"{path}: {repo} {old} -> {new}", file=sys.stderr)
    for alert in alerts:
        print(f"{alert['file']}:{alert['line']}: {alert['repo']} {alert['old']} {alert['path']} "
              f"is not in {alert['newest']}", file=sys.stderr)
    if args.alerts_file:
        write(args.alerts_file, alerts_markdown(alerts))

    results = {}
    for group, files in sorted(groups.items()):
        branch = branch_of(group)
        if branch in results:
            raise Failure(f"Groups {results[branch]['group']} and {group} both map to branch {branch}")
        results[branch] = group_entry(group, branch, files, alerts)

    # Open PRs whose group has no updates left (e.g. because main was updated some other way) get no
    # edits, so that their branch is regenerated with no diff, which closes the PR
    open_branches = read(args.open_branches_file).split() if args.open_branches_file else []
    known_groups = {branch_of(group_of(path)): group_of(path) for path in paths}
    for branch in sorted(set(open_branches)):
        if branch.startswith(BRANCH_PREFIX) and branch not in results:
            print(f"{branch}: no updates left, its PR will be closed", file=sys.stderr)
            group = known_groups.get(branch, branch.removeprefix(BRANCH_PREFIX))
            results[branch] = group_entry(group, branch, {}, [])

    print(json.dumps(list(results.values())))


def apply(args):
    try:
        edits = json.load(sys.stdin)
    except json.JSONDecodeError as error:
        raise Failure(f"Invalid edits on stdin: {error}") from error
    for path, file_edits in edits.items():
        write(path, apply_edits(path, read(path), file_edits))
        print(f"Updated {path}", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    subparsers = parser.add_subparsers(required=True)
    scan_parser = subparsers.add_parser("scan")
    scan_parser.add_argument("--alerts-file", help="write all missing file alerts here as markdown")
    scan_parser.add_argument("--open-branches-file", help="branches of open PRs, one per line")
    scan_parser.set_defaults(func=scan)
    subparsers.add_parser("apply").set_defaults(func=apply)
    args = parser.parse_args()
    try:
        args.func(args)
    except (Failure, OSError) as error:
        sys.exit(f"error: {error}")


if __name__ == "__main__":
    main()
