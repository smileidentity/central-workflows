#!/usr/bin/env python3
"""Check that the seven V3 SDKs keep level with each other and with the spec. Standard library only.

Each SDK's own CI checks its spec-coverage.json against the spec at its own
spec_tag. Nothing there notices an SDK whose file is correct but old, or one
SDK marking an operation unsupported while the other six support it. This
check reads all seven files from each SDK's default branch and fails when:

- an SDK's spec_tag has been behind the newest api-reference release with an
  SDK change for longer than the grace period
- an operation is supported in some SDKs but unsupported or missing in others
- a response header is exposed in some SDKs but not in others

Operations and headers are compared only between SDKs whose spec, at their
own spec_tag, has them. An SDK that hasn't synced a new operation yet is
caught by the spec_tag check once the grace period ends, not straight away.

api-reference gets a release for any change to the public spec, descriptions
and examples included. Lambda tells spec sync only about releases that change
the SDK spec, and spec sync records each one on the spec-sync-state branch. So
only the api-reference releases those records map to count: an SDK on an older
release that differs only in descriptions is not behind, and spec sync would
open no PR for it.

Usage:
  sdk_drift.py --state-dir DIR [--grace-days 7] [--summary FILE]

DIR is a checkout of the spec-sync-state branch.

Reads the SDK files with the token in READ_TOKEN, and api-reference, which is
public, with the token in API_TOKEN. Each read is tried 3 times. Writes the
report to stdout and, with --summary, appends it to FILE. Exits 1 if it finds
drift or can't read something it needs.

Some SDK repositories are private and this repository's run summaries are
public. The report shows each SDK's spec_tag and whether it supports each
operation and header (yes, no, never or missing), which the published
packages show anyway. It never quotes method names or reasons from the files.
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
import time
from pathlib import Path

import spec_coverage
import spec_sync
from spec_sync import (GIT_BASE, ORG, SDK_REPOS, TAG_RE, SpecSyncError, is_behind, latest_tag, parity_cell, short,
                       tag_key)

API_REFERENCE = f"{ORG}/api-reference"
# Spec sync opens its PRs at 06:00 UTC the day after a release and marks them
# ready within the hour once checks pass. The SDKs then merge as one batch, once
# all seven are approved, and a new commit dismisses approvals. v3.1242.0 took
# 4 days 16 hours to reach every SDK over a weekend, so 7 days covers a slow
# week without letting an SDK fall a whole release cycle behind.
GRACE_DAYS = 7
# Seconds to wait before the second and third tries of a network read.
RETRY_DELAYS = (2, 5)

YES = "yes"
MISSING = "missing"


def state(manifest, operation, header=None):
    """yes, no, never (marked "backfill": false) or missing (not in the file)."""
    return parity_cell(manifest, operation, header, missing=MISSING)


def retry(read):
    """Call read() up to 3 times, until it returns something other than None or raising SpecSyncError.

    After the last try, return None or raise, as read() did, so the check
    still fails closed.
    """
    for delay in (*RETRY_DELAYS, None):
        try:
            found = read()
        except SpecSyncError:
            if delay is None:
                raise
        else:
            if found is not None or delay is None:
                return found
        time.sleep(delay)
    return None


def parse_date(text):
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00"))


def release_tags(tags):
    """The api-reference release tags, oldest first. Other tags, such as sdk-notified/..., are left out."""
    return sorted({t for t in tags if TAG_RE.match(t)}, key=tag_key)


def mapped_release(record, releases):
    """The api-reference release a spec sync record syncs the SDKs to, or None if it syncs them to nothing new.

    A record is one lambda release that changed the SDK spec. It maps to the
    newest api-reference release at or before it, as spec sync maps it when it
    opens its PRs (spec_sync.api_tag_for). Like spec_sync.map_units, a record
    that maps to the same release as its previous_tag syncs nothing new, nor
    does one with no release at or before it. In practice lambda creates the
    api-reference tag before it sends the record, so a record normally maps to
    its own tag.
    """
    try:
        tag = spec_sync.api_tag_for(record["tag"], releases)
    except SpecSyncError:
        return None
    previous = record.get("previous_tag")
    if previous and any(tag_key(t) <= tag_key(previous) for t in releases):
        if spec_sync.api_tag_for(previous, releases) == tag:
            return None
    return tag


def parse_received(text):
    """A record's received_at, such as "2026-12-17 14:59 UTC", or None if it isn't in that form."""
    try:
        return dt.datetime.strptime(str(text), "%Y-%m-%d %H:%M UTC").replace(tzinfo=dt.UTC)
    except ValueError:
        return None


def sdk_releases(releases, records):
    """{release: when spec sync first recorded an SDK change that maps to it, or None} for the api-reference releases that carry one.

    Iterating the result gives the releases oldest first, as release_tags does.
    """
    found = {}
    for record in records:
        tag = mapped_release(record, releases)
        if tag is None:
            continue
        received = parse_received(record.get("received_at"))
        found.setdefault(tag, None)
        if received and (found[tag] is None or received < found[tag]):
            found[tag] = received
    return {t: found[t] for t in sorted(found, key=tag_key)}


def behind_since(commit_date, recorded):
    """When an SDK started to be behind a release: its commit date, or, if later, when spec sync recorded its SDK change.

    A release only counts once a record maps to it, so the clock can't start
    before that.
    """
    if commit_date is None:
        return None
    return max(commit_date, recorded) if recorded else commit_date


def load_state(state_dir):
    """spec sync's pending and processed records, from a checkout of the spec-sync-state branch.

    Raises SpecSyncError when there are none or one can't be read, so the check
    fails rather than calling every SDK level.
    """
    if not (Path(state_dir) / "state").is_dir():
        raise SpecSyncError(f"{state_dir} has no state folder, so the spec-sync-state branch couldn't be read")
    try:
        records = spec_sync.load_records(state_dir, "pending") + spec_sync.load_records(state_dir, "processed")
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise SpecSyncError(f"a spec sync record couldn't be read: {str(e)[:200]}") from e
    if not records:
        raise SpecSyncError("the spec-sync-state branch has no pending or processed records")
    for record in records:
        previous = record.get("previous_tag")
        if previous is not None and not (isinstance(previous, str) and TAG_RE.match(previous)):
            raise SpecSyncError(f"a spec sync record couldn't be read: {record['tag']} has a previous_tag that "
                                "is not a release tag")
    return records


def first_releases_after(manifests, releases):
    """{repo: the first release after its spec_tag} for each SDK behind the newest release.

    This is the release an SDK has been behind since, so it's the only date
    the check needs.
    """
    newest = latest_tag(releases)
    found = {}
    for repo in SDK_REPOS:
        tag = (manifests.get(repo) or {}).get("spec_tag")
        if isinstance(tag, str) and is_behind(tag, newest):
            found[repo] = next(t for t in releases if tag_key(t) > tag_key(tag))
    return found


def tag_lag(manifests, releases, tag_dates, now, grace_days=GRACE_DAYS):
    """Each SDK's spec_tag against the newest api-reference release with an SDK change.

    releases is the sorted list from sdk_releases. An SDK counts as behind
    since the first release after its own, not the newest one. Otherwise a new
    release every few days would restart the clock and an SDK could stay behind
    for ever. An SDK with no file or no valid spec_tag is left to check_files.

    Returns (problems, notes): problems fail the check, notes are SDKs still
    within the grace period.
    """
    newest = latest_tag(releases)
    if newest is None:
        return ["Could not find any api-reference release with an SDK change."], []
    problems, notes = [], []
    for repo, first_after in first_releases_after(manifests, releases).items():
        tag = manifests[repo]["spec_tag"]
        since = tag_dates.get(first_after)
        if since is None:
            problems.append(f"{short(repo)} is on `{tag}`, behind `{newest}`, and the release date of "
                            f"`{first_after}` couldn't be read, so how long it has been behind is unknown.")
            continue
        days = (now - since).total_seconds() / 86400
        text = (f"{short(repo)} is on `{tag}`, behind `{newest}`. It has been behind `{first_after}` "
                f"for {days:.1f} days")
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


def differs(states):
    return YES in states.values() and set(states.values()) != {YES}


def parity_drift(manifests, specs):
    """Operations and headers that some SDKs expose and others don't.

    Returns a list of rows: {"id": ..., "states": {repo: state}}. An SDK whose
    spec doesn't have the operation or header is left out of that row, and so
    is an SDK that doesn't support the operation, from its header rows. Header
    names are matched without case, as in spec_coverage.
    """
    sdks = comparable(manifests, specs)
    rows = []
    for op in sorted({op for _, ops in sdks.values() for op in ops}):
        states = {repo: state(m, op) for repo, (m, ops) in sdks.items() if op in ops}
        if differs(states):
            rows.append({"id": f"operation {op}", "states": states})
        # Each supporting SDK's headers for this operation, keyed by lower-cased name.
        headers = {repo: {name.lower(): name for name in sdks[repo][1][op]["headers"]}
                   for repo, found in states.items() if found == YES}
        names = {}
        for listed in headers.values():
            for key, name in listed.items():
                names.setdefault(key, name)
        for key in sorted(names):
            header_states = {repo: state(sdks[repo][0], op, listed[key])
                             for repo, listed in headers.items() if key in listed}
            if differs(header_states):
                rows.append({"id": f"header {op} {names[key]}", "states": header_states})
    return rows


def report(file_problems, lag_problems, lag_notes, rows, manifests, newest, grace_days=GRACE_DAYS, newest_any=None):
    """The job summary, in Markdown, and whether the check failed."""
    failed = bool(file_problems or lag_problems or rows)
    lines = ["## SDK drift", ""]
    lines.append("The check failed. The sections below say what is wrong." if failed
                 else "No drift. Every SDK is level with the others and with the spec.")
    any_text = f" The newest of any kind is `{newest_any}`." if newest_any and newest_any != newest else ""
    lines += ["", f"Newest api-reference release with an SDK change: `{newest or 'unknown'}`.{any_text} "
              f"Grace period: {grace_days} days.", "",
              "| SDK | spec_tag |", "|---|---|"]
    for repo in SDK_REPOS:
        tag = (manifests.get(repo) or {}).get("spec_tag")
        shown = f"`{tag}`" if isinstance(tag, str) and TAG_RE.match(tag) else "unreadable"
        lines.append(f"| {short(repo)} | {shown} |")
    if file_problems:
        lines += ["", "### Could not check", "",
                  "Check that the `SPEC_SYNC_READER` app can read the SDK, and that the SDK's "
                  f"{spec_coverage.MANIFEST} is valid, then run this workflow again. A network failure clears "
                  "on the next run.", ""] + [f"- {p}" for p in file_problems]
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
    out = spec_sync.run(["git", "ls-remote", "--tags", "--refs", f"{GIT_BASE}/{API_REFERENCE}.git"])
    return [line.split("refs/tags/", 1)[1] for line in out.splitlines() if "refs/tags/" in line]


def tag_date(tag, token):
    """The date of the commit an api-reference tag points to, or None if it can't be read."""
    code, out, err = spec_sync.gh(["api", f"repos/{API_REFERENCE}/commits/{tag}", "--jq", ".commit.committer.date"],
                                  token, check=False)
    if code != 0:
        print(f"::warning::Could not read the date of {tag}: {err.strip()[:200]}")
        return None
    try:
        return parse_date(out.strip())
    except ValueError:
        print(f"::warning::The date of {tag} is not an ISO 8601 date: {out.strip()[:100]!r}")
        return None


def main(argv=None, now=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--grace-days", type=int, default=GRACE_DAYS)
    p.add_argument("--summary", help="append the report to this file, such as $GITHUB_STEP_SUMMARY")
    p.add_argument("--state-dir", required=True, help="a checkout of the spec-sync-state branch")
    args = p.parse_args(argv)
    now = now or dt.datetime.now(dt.UTC)

    read_token = os.environ.get("READ_TOKEN", "")
    manifests = {repo: retry(lambda repo=repo: spec_sync.fetch_manifest(repo, read_token)) for repo in SDK_REPOS}
    tags = {m.get("spec_tag") for m in manifests.values() if isinstance(m, dict)}
    specs = {tag: retry(lambda tag=tag: spec_sync.fetch_spec(tag))
             for tag in tags if isinstance(tag, str) and TAG_RE.match(tag)}
    file_problems = check_files(manifests, specs)

    try:
        all_releases = release_tags(retry(api_tags))
    except SpecSyncError as e:
        all_releases = None
        file_problems.append(f"Could not list the api-reference tags: {str(e)[:200]}")
    try:
        records = load_state(args.state_dir)
    except SpecSyncError as e:
        records = None
        file_problems.append(f"Could not read spec sync's records: {e}")
    recorded = sdk_releases(all_releases, records) if all_releases is not None and records is not None else None
    releases = list(recorded) if recorded is not None else None

    lag_problems, lag_notes = [], []
    if releases == []:
        lag_notes = ["No recorded SDK change maps to an api-reference release yet, so no SDK can be behind."]
    elif releases is not None:
        api_token = os.environ.get("API_TOKEN", "")
        needed = set(first_releases_after(manifests, releases).values())
        dates = {t: retry(lambda t=t: tag_date(t, api_token)) for t in sorted(needed, key=tag_key)}
        since = {t: behind_since(d, recorded[t]) for t, d in dates.items() if d}
        lag_problems, lag_notes = tag_lag(manifests, releases, since, now, args.grace_days)

    text, failed = report(file_problems, lag_problems, lag_notes, parity_drift(manifests, specs),
                          manifests, latest_tag(releases or []), args.grace_days, latest_tag(all_releases or []))
    print(text, end="")
    if args.summary:
        with Path(args.summary).open("a") as f:
            f.write(text)
    if failed:
        print("::error::SDK drift found. See the job summary.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
