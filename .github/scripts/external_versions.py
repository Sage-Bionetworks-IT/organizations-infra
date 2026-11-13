#!/usr/bin/env python3
"""Find and update outdated versioned references to templates published by the SAM projects.

Recognized references are S3 URLs to templates published by the Sage-Bionetworks-IT SAM lambda,
macro and custom resource repos (named lambda-* or cfn-*), e.g.
  https://${AdminCentralCfnBucket}.s3.amazonaws.com/lambda-ebs-cleanup/1.0.4/lambda-ebs-cleanup.yaml

Other references, e.g. to aws-infra templates, are not matched.

The latest version is the highest semver tag of the source repo whose copy of the referenced file
was actually published, so a reference is never moved to a release that dropped or renamed the
file. References are never downgraded.

A reference is reported as an alert when the newest release of its repo didn't publish the
referenced file.

S3 URLs whose repo segment is a template variable (e.g. the Service Catalog product histories
using `{{stack_group_config.service_catalog_library}}`) are deliberately not matched.

Updates are grouped into one PR per deployment unit: each org-formation stage directory
(org-formation/<stage>/) and each sceptre environment (sceptre/<account>/config/<env>/), so that
e.g. develop and prod are updated separately.

All lookups happen in `scan`, which prints everything the update jobs need (the edits to make, PR
title, body and alerts comment), so that `apply` makes exactly the edits the scan decided on
without fetching anything again.

Usage:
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
import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from functools import cache

# Directories to scan, mapped to the number of path components that make up a group
SCAN_DIRS = {"org-formation": 2, "sceptre": 4}
SCAN_SUFFIXES = (".yaml", ".yml", ".j2", ".json")

# Prefix of the branches of the update PRs
BRANCH_PREFIX = "external-versions/"

# GitHub owner of the repos that publish the templates
GITHUB_OWNER = "Sage-Bionetworks-IT"

# Template variables used in place of the bucket name, mapped to the real bucket
# (see org-formation/_parameters.yaml and sceptre/*/config/config.yaml)
BUCKET_VARIABLES = {
    "${AdminCentralCfnBucket}": "bootstrap-awss3cloudformationbucket-19qromfd235z9",
    "{{stack_group_config.admincentral_cf_bucket}}": "bootstrap-awss3cloudformationbucket-19qromfd235z9",
}

# Retries of failed network requests, and the delay before the first one, doubled for each retry
RETRIES = 3
BACKOFF_SECONDS = 2
TIMEOUT_SECONDS = 30

VERSION = r"v?\d+\.\d+\.\d+"
PATH = r"[^\s'\"]+"

# The repo segment is limited to the SAM project naming conventions (lambda-*, cfn-macro-*,
# cfn-cr-*, cfn-*-macro)
S3_RE = re.compile(
    r"https://(?P<bucket>[^/\s'\"]+)\.s3(?P<region>\.[a-z0-9-]+)?\.amazonaws\.com/"
    rf"(?P<repo>(?:lambda|cfn)-[\w-]+)/(?P<version>{VERSION})/(?P<path>{PATH})"
)


class Failure(Exception):
    """An expected failure, reported as an error message rather than a traceback."""


class LookupFailure(Failure):
    """A release lookup failed for a reason other than the repo not existing."""


class TransientError(Exception):
    """A request failed in a way that may succeed when retried."""


def with_retries(func):
    """Return func(), retrying it with exponential backoff while it raises TransientError."""
    for attempt in range(RETRIES + 1):
        try:
            return func()
        except TransientError as error:
            if attempt == RETRIES:
                raise LookupFailure(f"{error} (after {RETRIES} retries)") from error
            delay = BACKOFF_SECONDS * 2**attempt
            print(f"{error}; retrying in {delay}s", file=sys.stderr)
            time.sleep(delay)


def head_status(url):
    """Return the HTTP status of a HEAD request to url, retrying network errors and 429/5xx."""

    def attempt():
        request = urllib.request.Request(url, method="HEAD")
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                return response.status
        except urllib.error.HTTPError as error:
            if error.code == 429 or error.code >= 500:
                raise TransientError(f"HEAD {url} failed: HTTP {error.code}") from error
            return error.code
        except urllib.error.URLError as error:
            raise TransientError(f"HEAD {url} failed: {error.reason}") from error
        except (OSError, http.client.HTTPException) as error:
            raise TransientError(f"HEAD {url} failed: {error!r}") from error

    return with_retries(attempt)


def parse_version(version):
    return tuple(int(part) for part in version.lstrip("v").split("."))


def is_major_bump(old, new):
    """Return whether old -> new may break compatibility under semver: a new major version, or a
    new minor version while the major version is 0."""
    old, new = parse_version(old), parse_version(new)
    return old[0] != new[0] or (old[0] == 0 and old[1] != new[1])


@cache
def repo_tags(repo):
    """Return the release tags (vX.Y.Z or X.Y.Z) of a public GitHub repo, newest first.

    Return an empty list if the repo doesn't exist, and raise LookupFailure if the lookup fails
    otherwise (e.g. a network error), so that a failure isn't mistaken for a repo with no releases.
    Git's error for a missing repo depends on whether credentials are available (without them, it
    fails trying to prompt for a username), so a missing repo is confirmed by a 404 from GitHub
    instead.
    """
    url = f"https://github.com/{GITHUB_OWNER}/{repo}.git"

    def attempt():
        try:
            result = subprocess.run(
                ["git", "ls-remote", "--tags", "--refs", url],
                capture_output=True,
                text=True,
                timeout=TIMEOUT_SECONDS * 2,
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            )
        except subprocess.TimeoutExpired as error:
            raise TransientError(f"Listing tags of {GITHUB_OWNER}/{repo} timed out") from error
        if result.returncode == 0:
            return result.stdout
        if repo_missing(repo):
            return None
        raise TransientError(f"Listing tags of {GITHUB_OWNER}/{repo} failed: {result.stderr.strip()}")

    stdout = with_retries(attempt)
    if stdout is None:
        return []
    tags = [line.rsplit("/", 1)[-1] for line in stdout.splitlines()]
    tags = [tag for tag in tags if re.fullmatch(VERSION, tag)]
    return sorted(tags, key=parse_version, reverse=True)


@cache
def repo_missing(repo):
    """Return whether GitHub has no public repo by that name, raising LookupFailure if unsure."""
    status = head_status(f"https://github.com/{GITHUB_OWNER}/{repo}")
    if status == 404:
        return True
    if 200 <= status < 300:
        return False
    raise LookupFailure(f"Checking whether {GITHUB_OWNER}/{repo} exists failed: HTTP {status}")


@cache
def url_exists(url):
    status = head_status(url)
    if 200 <= status < 300:
        return True
    if status in (403, 404):
        return False
    raise LookupFailure(f"Checking whether {url} exists failed: HTTP {status}")


def latest_version(current, tags, url_for):
    """Return the newest tag above current whose url_for(tag) exists, or None."""
    has_prefix = current.startswith("v")
    for tag in tags:
        if parse_version(tag) <= parse_version(current):
            break
        if tag.startswith("v") != has_prefix:
            continue
        if url_exists(url_for(tag)):
            return tag
    return None


def newest_version(current, tags):
    """Return the newest tag with the same v-prefix style as current."""
    return next((tag for tag in tags if tag.startswith("v") == current.startswith("v")), None)


def check_reference(match, repo, tags, url_for):
    """Return (update, alert) for one reference; either may be None."""
    version = match.group("version")
    newest = newest_version(version, tags)
    if not newest or parse_version(newest) <= parse_version(version):
        return None, None

    new = latest_version(version, tags, url_for)
    info = dict(match=match, repo=repo, old=version, new=new)
    update = info if new else None
    alert = dict(info, newest=newest, path=match.group("path")) if new != newest else None
    return update, alert


def find_references(text):
    """Return (updates, alerts) for the references in text."""
    updates, alerts = [], []
    for match in S3_RE.finditer(text):
        bucket, region, repo, path = match.group("bucket", "region", "repo", "path")
        bucket = BUCKET_VARIABLES.get(bucket, bucket)
        if not re.fullmatch(r"[a-z0-9.-]+", bucket):
            continue  # unresolved template variable
        update, alert = check_reference(
            match,
            repo,
            repo_tags(repo),
            lambda tag: f"https://{bucket}.s3{region or ''}.amazonaws.com/{repo}/{tag}/{path}",
        )
        if update:
            updates.append(update)
        if alert:
            alerts.append(alert)
    return updates, alerts


def edit_of(update):
    """Return the edit replacing the version segment of an updated reference."""
    start, end = update["match"].span("version")
    return {"start": start, "end": end, "old": update["old"], "new": update["new"]}


def apply_edits(path, text, edits):
    """Apply edits to text, checking that each replaces the version the scan found there."""
    for edit in sorted(edits, key=lambda e: e["start"], reverse=True):
        start, end = edit["start"], edit["end"]
        if text[start:end] != edit["old"]:
            raise Failure(f"{path}: expected {edit['old']} at offset {start}, found {text[start:end]!r}; "
                          "the file changed since the scan")
        text = text[:start] + edit["new"] + text[end:]
    return text


def candidate_files():
    for scan_dir in SCAN_DIRS:
        for root, _, files in os.walk(scan_dir):
            for name in sorted(files):
                if name.endswith(SCAN_SUFFIXES):
                    yield os.path.join(root, name)


def group_of(path):
    """Return the group directory of path, or its parent directory if it is shallower than that."""
    parts = path.split("/")
    depth = SCAN_DIRS[parts[0]]
    return "/".join(parts[:min(depth, len(parts) - 1)])


def branch_of(group):
    """Return the PR branch of group.

    The group is flattened to a single path component, because git can't have both a branch and a
    directory of branches of the same name (e.g. external-versions/sceptre/scipool/config for
    sceptre/scipool/config/config.yaml and external-versions/sceptre/scipool/config/prod).
    """
    return BRANCH_PREFIX + re.sub(r"[^A-Za-z0-9._-]+", "-", group)


# Files are read and written with newline="" so that line endings are left exactly as they are, and
# so that offsets found by scan match the text apply sees
def read(path):
    with open(path, encoding="utf-8", newline="") as f:
        return f.read()


def write(path, text):
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)


def summarize(updates):
    """Return the distinct (repo, old, new) bumps in updates, in a stable order."""
    bumps = {(u["repo"], u["old"], u["new"]) for u in updates}
    return sorted(bumps, key=lambda b: (b[0], parse_version(b[1])))


def line_number(text, match):
    return text.count("\n", 0, match.start()) + 1


def location_link(path, lines):
    """Return path and line numbers, linked to the first line on GitHub when run in Actions."""
    shown = ", ".join(map(str, lines[:5])) + (f" and {len(lines) - 5} more" if len(lines) > 5 else "")
    label = f"`{path}` line{'s' if len(lines) > 1 else ''} {shown}"
    if not os.environ.get("GITHUB_REPOSITORY"):
        return label
    server, repo, sha = (os.environ.get(k) for k in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_SHA"))
    return f"[{label}]({server}/{repo}/blob/{sha}/{path}#L{lines[0]})"


def alerts_markdown(alerts):
    """Return markdown describing references whose file is missing from the newest release, or an
    empty string if there are none.

    Identical references in the same file are combined into one row.
    """
    if not alerts:
        return ""
    rows = {}
    for alert in alerts:
        key = (alert["file"], alert["repo"], alert["path"], alert["old"])
        rows.setdefault(key, dict(alert, lines=[]))["lines"].append(alert["line"])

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
        lines.append(
            f"| {location_link(row['file'], row['lines'])} | {GITHUB_OWNER}/{row['repo']} `{row['path']}` "
            f"| {row['old']} | {row['new'] or 'none'} | {row['newest']} |"
        )
    return "\n".join(lines) + "\n"


def check_files(paths):
    """Return (updates, alerts), with updates by file and each alert's file and line filled in."""
    updates, alerts = {}, []
    for path in paths:
        text = read(path)
        file_updates, file_alerts = find_references(text)
        if file_updates:
            updates[path] = file_updates
        for alert in file_alerts:
            alerts.append(dict(alert, file=path, line=line_number(text, alert["match"])))
    return updates, alerts


def pr_title(group, bumps):
    if len(bumps) == 1:
        repo, old, new = bumps[0]
        return f"Bump {repo} from {old} to {new} in {group}"
    return f"Bump lambda template versions in {group}"


def pr_body(bumps, paths):
    lines = [
        "Updates lambda template references:",
        "",
        "| Repo | From | To | Changes |",
        "|---|---|---|---|",
    ]
    for repo, old, new in bumps:
        compare = f"https://github.com/{GITHUB_OWNER}/{repo}/compare/{old}...{new}"
        to = f"{new} (major)" if is_major_bump(old, new) else new
        lines.append(f"| {GITHUB_OWNER}/{repo} | {old} | {to} | [compare]({compare}) |")

    majors = [f"{repo} {old} → {new}" for repo, old, new in bumps if is_major_bump(old, new)]
    if majors:
        lines += [
            "",
            "> [!WARNING]",
            f"> Major version bump{'s' if len(majors) > 1 else ''}: {', '.join(majors)}.",
            "> These may break compatibility, e.g. by removing or renaming template parameters or",
            "> outputs (below 1.0.0, a minor version bump counts as major). Check the release notes",
            "> and compare links before merging.",
        ]

    lines += ["", "Files changed:", ""]
    lines += [f"- `{path}`" for path in paths]
    lines += [
        "",
        "Each reference was moved to the newest release that published the referenced file.",
        "Review the changes for new or renamed template parameters before merging.",
        "",
        "Created automatically by the `external-versions` workflow.",
    ]
    return "\n".join(lines)


def read_open_branches(path):
    """Return the update PR branches listed in path, one per line."""
    if not path:
        return []
    with open(path, encoding="utf-8") as f:
        return sorted({line.strip() for line in f if line.strip().startswith(BRANCH_PREFIX)})


def scan(args):
    paths = sorted(candidate_files())
    updates, alerts = check_files(paths)

    for path, file_updates in updates.items():
        for repo, old, new in summarize(file_updates):
            print(f"{path}: {repo} {old} -> {new}", file=sys.stderr)
    for alert in alerts:
        print(f"{alert['file']}:{alert['line']}: {alert['repo']} {alert['old']} {alert['path']} "
              f"is not in {alert['newest']}", file=sys.stderr)
    if args.alerts_file:
        write(args.alerts_file, alerts_markdown(alerts))

    groups = {}
    for path, file_updates in updates.items():
        groups.setdefault(group_of(path), {})[path] = file_updates

    results = {}
    for name, files in sorted(groups.items()):
        branch = branch_of(name)
        if branch in results:
            raise Failure(f"Groups {results[branch]['group']} and {name} both map to branch {branch}")
        bumps = summarize(u for us in files.values() for u in us)
        results[branch] = {
            "group": name,
            "branch": branch,
            "title": pr_title(name, bumps),
            "body": pr_body(bumps, sorted(files)),
            "alerts": alerts_markdown([a for a in alerts if group_of(a["file"]) == name]),
            "files": sorted(files),
            "edits": {path: [edit_of(u) for u in us] for path, us in sorted(files.items())},
        }

    # Groups of open PRs with no updates left (e.g. because main was updated some other way) get no
    # edits, so that the PR's branch is regenerated with no diff, which closes the PR
    known_groups = {branch_of(group_of(path)): group_of(path) for path in paths}
    for branch in read_open_branches(args.open_branches_file):
        if branch not in results:
            print(f"{branch}: no updates left, its PR will be closed", file=sys.stderr)
            name = known_groups.get(branch, branch.removeprefix(BRANCH_PREFIX))
            results[branch] = {
                "group": name,
                "branch": branch,
                "title": f"Bump lambda template versions in {name}",
                "body": "",
                "alerts": "",
                "files": [],
                "edits": {},
            }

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
    apply_parser = subparsers.add_parser("apply")
    apply_parser.set_defaults(func=apply)
    args = parser.parse_args()
    try:
        args.func(args)
    except (Failure, OSError) as error:
        sys.exit(f"error: {error}")


if __name__ == "__main__":
    main()
