#!/usr/bin/env python3
"""Check that the seven V3 SDKs keep level with each other and with the spec. Standard library only.

Each SDK's own CI checks its spec-coverage.json against the spec at its own
spec_tag. Nothing there notices an SDK whose file is correct but old, or one
SDK marking an operation unsupported while the other six support it. This
check reads all seven files from each SDK's default branch and fails when:

- an SDK's spec_tag has been behind the newest api-reference release tag for
  longer than the grace period
- an operation is supported in some SDKs but unsupported or missing in others
- a response header is exposed in some SDKs but not in others

Operations and headers are compared only between SDKs whose spec, at their
own spec_tag, has them. An SDK that hasn't synced a new operation yet is
caught by the spec_tag check once the grace period ends, not straight away.

Usage:
  sdk_drift.py [--grace-days 7] [--summary FILE]

Reads the SDK files with the token in READ_TOKEN, and api-reference, which is
public, with the token in API_TOKEN. Writes the report to stdout and, with
--summary, appends it to FILE. Exits 1 if it finds drift or can't read
something it needs.

The report names only operation IDs and header names from the public spec,
SDK names, spec tags and yes or no. It never quotes method names or reasons
from the files, because two SDKs are private and this repository's run
summaries are public.
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
from pathlib import Path

import spec_coverage
import spec_sync
from spec_sync import SDK_REPOS, TAG_RE, short, tag_key

API_REFERENCE = "smileidentity/api-reference"
# Spec sync opens its PRs at 06:00 UTC the day after a release and marks them
# ready within the hour once checks pass. The SDKs then merge as one batch, once
# all seven are approved, and a new commit dismisses approvals. v3.1242.0 took
# 4 days 16 hours to reach every SDK over a weekend, so 7 days covers a slow
# week without letting an SDK fall a whole release cycle behind.
GRACE_DAYS = 7

YES, NO, NEVER, MISSING = "yes", "no", "never", "missing"


def state(manifest, operation, header=None):
    """yes if the SDK exposes it, never if marked "backfill": false, no if unsupported, missing if not listed."""
    if spec_coverage.supported_as(manifest, operation, header):
        return YES
    entry = spec_coverage.entry_for(manifest, operation, header)
    if entry is None:
        return MISSING
    return NEVER if spec_coverage._excluded(entry) else NO


def parse_date(text):
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00"))


def tag_lag(manifests, api_tags, tag_dates, now, grace_days=GRACE_DAYS):
    """Each SDK's spec_tag against the newest api-reference release tag.

    An SDK counts as behind since the first release tag after its own, not the
    newest one. Otherwise a new release every few days would restart the clock
    and an SDK could stay behind for ever.

    Returns (problems, notes): problems fail the check, notes are SDKs still
    within the grace period.
    """
    problems, notes = [], []
    releases = sorted({t for t in api_tags if TAG_RE.match(t)}, key=tag_key)
    newest = releases[-1] if releases else None
    if newest is None:
        return ["Could not find any api-reference release tags."], notes
    for repo in SDK_REPOS:
        tag = (manifests.get(repo) or {}).get("spec_tag")
        if not isinstance(tag, str) or not TAG_RE.match(tag):
            continue  # check_files reports it.
        if tag_key(tag) >= tag_key(newest):
            continue
        first_after = next(t for t in releases if tag_key(t) > tag_key(tag))
        since = tag_dates.get(first_after)
        if since is None:
            problems.append(f"{short(repo)} is on `{tag}`, behind `{newest}`, and the date of `{first_after}` "
                            "couldn't be read, so how long it has been behind is unknown.")
            continue
        days = (now - since).total_seconds() / 86400
        text = (f"{short(repo)} is on `{tag}`, behind `{newest}`. It has been behind since `{first_after}` "
                f"was tagged {days:.1f} days ago")
        if days > grace_days:
            problems.append(f"{text}, more than the {grace_days}-day grace period. Merge its spec-sync PR, "
                            "or run `SDK spec sync` by hand if it has none.")
        else:
            notes.append(f"{text}. It has {grace_days - days:.1f} days left to catch up.")
    return problems, notes


def check_files(manifests, specs):
    """Problems that stop an SDK being compared: no file, or a spec_tag whose spec can't be read."""
    problems = []
    for repo in SDK_REPOS:
        manifest = manifests.get(repo)
        if not isinstance(manifest, dict):
            problems.append(f"{short(repo)} has no readable {spec_coverage.MANIFEST} on its default branch.")
            continue
        tag = manifest.get("spec_tag")
        if not isinstance(tag, str) or not TAG_RE.match(tag):
            problems.append(f"{short(repo)}'s {spec_coverage.MANIFEST} has no valid `spec_tag`.")
        elif specs.get(tag) is None:
            problems.append(f"Could not read the spec at `{tag}`, {short(repo)}'s spec_tag.")
    return problems


def comparable(manifests, specs):
    """{repo: (manifest, {operationId: {"headers": [...]}})} for each SDK whose file and spec could be read."""
    found = {}
    for repo in SDK_REPOS:
        manifest = manifests.get(repo)
        tag = manifest.get("spec_tag") if isinstance(manifest, dict) else None
        spec = specs.get(tag) if isinstance(tag, str) else None
        if spec is not None:
            found[repo] = (manifest, spec_coverage.spec_operations(spec))
    return found


def parity_drift(manifests, specs):
    """Operations and headers that some SDKs expose and others don't.

    Returns a list of rows: {"id": ..., "states": {repo: state}}. An SDK whose
    spec doesn't have the operation or header is left out of that row, and so
    is an SDK that doesn't support the operation, from its header rows.
    """
    sdks = comparable(manifests, specs)
    operations = sorted({op for _, ops in sdks.values() for op in ops})
    rows = []
    for op in operations:
        states = {repo: state(m, op) for repo, (m, ops) in sdks.items() if op in ops}
        if YES in states.values() and set(states.values()) != {YES}:
            rows.append({"id": f"operation {op}", "states": states})
        headers = {}
        for repo, (m, ops) in sdks.items():
            if states.get(repo) == YES:
                for name in ops[op]["headers"]:
                    headers.setdefault(name.lower(), name)
        for key in sorted(headers):
            header_states = {repo: state(m, op, headers[key]) for repo, (m, ops) in sdks.items()
                             if states.get(repo) == YES
                             and key in {name.lower() for name in ops[op]["headers"]}}
            if YES in header_states.values() and set(header_states.values()) != {YES}:
                rows.append({"id": f"header {op} {headers[key]}", "states": header_states})
    return rows


def report(file_problems, lag_problems, lag_notes, rows, manifests, newest, grace_days=GRACE_DAYS):
    """The job summary, in Markdown, and whether the check failed."""
    failed = bool(file_problems or lag_problems or rows)
    lines = ["## SDK drift", ""]
    lines.append("Drift found. Each section below says what to fix." if failed
                 else "No drift. Every SDK is level with the others and with the spec.")
    lines += ["", f"Newest api-reference release: `{newest or 'unknown'}`. Grace period: {grace_days} days.", "",
              "| SDK | spec_tag |", "|---|---|"]
    for repo in SDK_REPOS:
        tag = (manifests.get(repo) or {}).get("spec_tag")
        shown = f"`{tag}`" if isinstance(tag, str) and TAG_RE.match(tag) else "unreadable"
        lines.append(f"| {short(repo)} | {shown} |")
    if file_problems:
        lines += ["", "### Files that couldn't be checked", ""] + [f"- {p}" for p in file_problems]
    if lag_problems or lag_notes:
        lines += ["", "### Behind the spec", ""] + [f"- {p}" for p in lag_problems + lag_notes]
    if rows:
        repos = [r for r in SDK_REPOS if any(r in row["states"] for row in rows)]
        lines += [
            "", "### Supported in some SDKs but not others", "",
            "yes: supported. no: unsupported, so a backfill adds it. never: marked `\"backfill\": false`. "
            "missing: not in the SDK's file. A blank cell means that SDK's spec doesn't have it, or, for a "
            "header, the SDK doesn't support the operation.",
            "",
            "To fix a row, add what's missing with a backfill run of `SDK spec sync`, or make the SDKs agree. "
            "A row stays red while any SDK differs, including one marked never.",
            "",
            "| | " + " | ".join(short(r) for r in repos) + " |",
            "|---|" + "---|" * len(repos),
        ]
        for row in rows:
            lines.append(f"| `{row['id']}` | " + " | ".join(row["states"].get(r, "") for r in repos) + " |")
    return "\n".join(lines) + "\n", failed


# ---------------------------------------------------------------------------
# Command line


def api_tags():
    out = spec_sync.run(["git", "ls-remote", "--tags", "--refs", f"https://github.com/{API_REFERENCE}.git"])
    return [line.split("refs/tags/", 1)[1] for line in out.splitlines() if "refs/tags/" in line]


def tag_date(tag, token):
    """When an api-reference tag's commit was made, or None if it can't be read."""
    code, out, err = spec_sync.gh(["api", f"repos/{API_REFERENCE}/commits/{tag}", "--jq", ".commit.committer.date"],
                                  token, check=False)
    if code != 0:
        print(f"::warning::Could not read the date of {tag}: {err.strip()[:200]}")
        return None
    try:
        return parse_date(out.strip())
    except ValueError:
        return None


def main(argv=None, now=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--grace-days", type=int, default=GRACE_DAYS)
    p.add_argument("--summary", help="append the report to this file, such as $GITHUB_STEP_SUMMARY")
    args = p.parse_args(argv)
    now = now or dt.datetime.now(dt.UTC)

    manifests = {repo: spec_sync.fetch_manifest(repo, os.environ.get("READ_TOKEN", "")) for repo in SDK_REPOS}
    tags = {m.get("spec_tag") for m in manifests.values() if isinstance(m, dict)}
    specs = {tag: spec_sync.fetch_spec(tag) for tag in tags if isinstance(tag, str) and TAG_RE.match(tag)}
    releases = sorted({t for t in api_tags() if TAG_RE.match(t)}, key=tag_key)
    newest = releases[-1] if releases else None

    # Only the tags after the oldest SDK's need a date.
    oldest = min((t for t in specs), key=tag_key, default=newest)
    token = os.environ.get("API_TOKEN", "")
    dates = {t: tag_date(t, token) for t in releases if oldest and tag_key(t) > tag_key(oldest)}
    dates = {t: d for t, d in dates.items() if d is not None}

    lag_problems, lag_notes = tag_lag(manifests, releases, dates, now, args.grace_days)
    text, failed = report(check_files(manifests, specs), lag_problems, lag_notes, parity_drift(manifests, specs),
                          manifests, newest, args.grace_days)
    print(text, end="")
    if args.summary:
        with Path(args.summary).open("a") as f:
            f.write(text)
    if failed:
        print("::error::SDK drift found. See the job summary.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
