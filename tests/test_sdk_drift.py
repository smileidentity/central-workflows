"""Tests for scripts/spec_sync/sdk_drift.py. Run: python3 -m unittest discover -s tests"""

import copy
import datetime as dt
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "spec_sync"))

import sdk_drift as d
import spec_sync as s

SDKS = s.SDK_REPOS
SYNC_HEADERS = {"SmileID-Job-ID": {"schema": {"type": "string"}}, "Response-Signature": {"schema": {"type": "string"}}}
OLD_SPEC = {"paths": {
    "/v3/basic_kyc/sync": {"post": {"operationId": "submitBasicKycSync",
                                    "responses": {"200": {"headers": SYNC_HEADERS}}}},
    "/v3/phone": {"post": {"operationId": "v3PhoneVerification", "responses": {"200": {}}}},
}}
# The newer spec adds an operation and a header.
NEW_SPEC = copy.deepcopy(OLD_SPEC)
NEW_SPEC["paths"]["/v3/address"] = {"post": {"operationId": "v3AddressVerification", "responses": {"200": {}}}}
NEW_SPEC["paths"]["/v3/basic_kyc/sync"]["post"]["responses"]["200"]["headers"]["User-ID"] = {"schema": {}}
SPECS = {"v3.10.0": OLD_SPEC, "v3.20.0": NEW_SPEC}


def coverage(tag="v3.20.0", **operations):
    sync_headers = {"SmileID-Job-ID": "Result.job_id", "Response-Signature": "Result.signature"}
    if tag == "v3.20.0":
        sync_headers["User-ID"] = "Result.user_id"
    ops = {
        "submitBasicKycSync": {"method": "basic_kyc.verify_sync", "path": "POST /v3/basic_kyc/sync",
                               "response_headers": sync_headers},
        "v3PhoneVerification": {"method": "phone.verify", "path": "POST /v3/phone"},
    }
    if tag == "v3.20.0":
        ops["v3AddressVerification"] = {"method": "address.verify", "path": "POST /v3/address"}
    ops.update(operations)
    return {"spec_tag": tag, "operations": {k: v for k, v in ops.items() if v is not None}}


def level(**changes):
    """Every SDK on v3.20.0 with full support, with some SDKs' files replaced."""
    found = {repo: coverage() for repo in SDKS}
    found.update({f"smileid-sdk-{name}": value for name, value in changes.items()})
    return found


NOW = dt.datetime(2026, 12, 10, tzinfo=dt.UTC)
RELEASES = ["v3.5.0", "v3.10.0", "v3.15.0", "v3.20.0", "sdk-notified/v3.21.0"]
DATES = {"v3.15.0": NOW - dt.timedelta(days=9), "v3.20.0": NOW - dt.timedelta(days=2)}


class StateTest(unittest.TestCase):
    def test_states(self):
        m = coverage(v3PhoneVerification={"unsupported": "Later."},
                     v3AddressVerification={"unsupported": "Never.", "backfill": False},
                     submitBasicKycSync=None)
        self.assertEqual(d.state(coverage(), "v3PhoneVerification"), "yes")
        self.assertEqual(d.state(coverage(), "submitBasicKycSync", "smileid-job-id"), "yes")
        self.assertEqual(d.state(m, "v3PhoneVerification"), "no")
        self.assertEqual(d.state(m, "v3AddressVerification"), "never")
        self.assertEqual(d.state(m, "submitBasicKycSync"), "missing")
        # The backfill parity table in spec_sync still shows a left-out entry as no.
        self.assertEqual(s.parity_cell(m, "submitBasicKycSync"), "no")
        self.assertEqual(s.parity_cell(None, "submitBasicKycSync"), "no file")


class TagLagTest(unittest.TestCase):
    def test_level_sdks_pass(self):
        self.assertEqual(d.tag_lag(level(), d.release_tags(RELEASES), DATES, NOW), ([], []))

    def test_an_sdk_within_the_grace_period_is_a_note(self):
        problems, notes = d.tag_lag(level(go=coverage("v3.15.0")), d.release_tags(RELEASES), DATES, NOW)
        self.assertEqual(problems, [])
        self.assertEqual(notes, ["go is on `v3.15.0`, behind `v3.20.0`. It has been behind `v3.20.0` for 2.0 "
                                 "days. It has 5.0 days left to catch up."])

    def test_the_clock_starts_at_the_first_release_after_the_sdks_tag(self):
        # v3.20.0 is only 2 days old, but go has been behind since v3.15.0, 9 days ago.
        problems, notes = d.tag_lag(level(go=coverage("v3.10.0")), d.release_tags(RELEASES), DATES, NOW)
        self.assertEqual(notes, [])
        self.assertEqual(len(problems), 1)
        self.assertIn("go is on `v3.10.0`, behind `v3.20.0`. It has been behind `v3.15.0` for 9.0 days, "
                      "more than the 7-day grace period.", problems[0])

    def test_exactly_the_grace_period_still_passes(self):
        dates = {"v3.20.0": NOW - dt.timedelta(days=7)}
        problems, notes = d.tag_lag(level(go=coverage("v3.15.0")), d.release_tags(RELEASES), dates, NOW)
        self.assertEqual(problems, [])
        self.assertIn("It has 0.0 days left", notes[0])
        problems, _ = d.tag_lag(level(go=coverage("v3.15.0")), d.release_tags(RELEASES),
                                {"v3.20.0": NOW - dt.timedelta(days=7, seconds=1)}, NOW)
        self.assertEqual(len(problems), 1)

    def test_only_the_first_release_after_each_lagging_sdk_is_needed(self):
        found = level(go=coverage("v3.10.0"), java=coverage("v3.15.0"), js=None, php={"spec_tag": "main"})
        self.assertEqual(d.first_releases_after(found, d.release_tags(RELEASES)),
                         {"smileid-sdk-go": "v3.15.0", "smileid-sdk-java": "v3.20.0"})

    def test_grace_days_can_be_changed(self):
        problems, _ = d.tag_lag(level(go=coverage("v3.15.0")), d.release_tags(RELEASES), DATES, NOW, grace_days=1)
        self.assertIn("more than the 1-day grace period", problems[0])

    def test_an_unknown_date_fails(self):
        problems, _ = d.tag_lag(level(go=coverage("v3.15.0")), d.release_tags(RELEASES), {}, NOW)
        self.assertIn("the release date of "
                      "`v3.20.0` couldn't be read", problems[0])

    def test_unreadable_files_and_bad_tags_are_left_to_check_files(self):
        found = level(go=None, java={"spec_tag": "main"})
        self.assertEqual(d.tag_lag(found, d.release_tags(RELEASES), DATES, NOW), ([], []))

    def test_no_release_tags(self):
        self.assertEqual(d.tag_lag(level(), d.release_tags(["sdk-notified/v3.1.0"]), {}, NOW),
                         (["Could not find any api-reference release with an SDK change."], []))


def write_state(folder, pending=(), processed=()):
    """A spec-sync-state checkout holding one record per lambda tag."""
    for kind, tags in (("pending", pending), ("processed", processed)):
        (Path(folder) / "state" / kind).mkdir(parents=True, exist_ok=True)
        for tag in tags:
            (Path(folder) / "state" / kind / f"{tag}.json").write_text(f'{{"tag": "{tag}", "previous_tag": "v3.0.0"}}')


def counted(records, releases=RELEASES):
    return list(d.sdk_releases(d.release_tags(releases), records))


class SdkReleasesTest(unittest.TestCase):
    def test_only_releases_a_record_maps_to_count(self):
        # Lambda v3.17.0 changed the SDK spec and maps to api-reference v3.15.0. v3.10.0 and v3.20.0
        # changed only descriptions, so lambda sent nothing for them.
        self.assertEqual(counted([{"tag": "v3.5.0"}, {"tag": "v3.17.0"}]), ["v3.5.0", "v3.15.0"])

    def test_a_record_with_no_release_yet_is_left_out(self):
        self.assertEqual(counted([{"tag": "v3.1.0"}, {"tag": "v3.20.0"}]), ["v3.20.0"])

    def test_a_record_whose_own_release_is_missing_is_left_out(self):
        # Lambda v3.22.0 changed the SDK spec, but api-reference has no v3.22.0 tag. It and its previous
        # release, v3.21.0, both map to v3.20.0, a description-only release, so spec sync opens no PR.
        records = [{"tag": "v3.15.0", "previous_tag": "v3.14.0"}, {"tag": "v3.22.0", "previous_tag": "v3.21.0"}]
        self.assertEqual(counted(records), ["v3.15.0"])
        self.assertEqual(counted(records, RELEASES + ["v3.22.0"]), ["v3.15.0", "v3.22.0"])

    def test_a_previous_tag_with_no_release_before_it_still_counts(self):
        self.assertEqual(counted([{"tag": "v3.5.0", "previous_tag": "v3.1.0"}]), ["v3.5.0"])

    def test_a_docs_only_release_does_not_make_an_sdk_behind(self):
        self.assertEqual(d.tag_lag(level(go=coverage("v3.15.0")), counted([{"tag": "v3.15.0"}]), DATES, NOW), ([], []))

    def test_the_earliest_record_date_is_kept(self):
        records = [{"tag": "v3.20.0", "received_at": "2026-12-09 10:00 UTC"},
                   {"tag": "v3.21.0", "previous_tag": "v3.15.0", "received_at": "2026-12-08 09:30 UTC"},
                   {"tag": "v3.15.0", "received_at": "soon"}]
        self.assertEqual(d.sdk_releases(d.release_tags(RELEASES), records),
                         {"v3.15.0": None, "v3.20.0": dt.datetime(2026, 12, 8, 9, 30, tzinfo=dt.UTC)})


class BehindSinceTest(unittest.TestCase):
    def test_the_clock_starts_no_earlier_than_the_record(self):
        old = NOW - dt.timedelta(days=10)
        recorded = NOW - dt.timedelta(days=1)
        self.assertEqual(d.behind_since(old, recorded), recorded)
        self.assertEqual(d.behind_since(recorded, old), recorded)
        self.assertEqual(d.behind_since(old, None), old)
        self.assertIsNone(d.behind_since(None, recorded))

    def test_a_late_record_gives_the_sdks_the_whole_grace_period(self):
        # v3.20.0 was committed 10 days ago, but its SDK change was only recorded a day ago.
        dates = {"v3.20.0": d.behind_since(NOW - dt.timedelta(days=10), NOW - dt.timedelta(days=1))}
        problems, notes = d.tag_lag(level(go=coverage("v3.15.0")), ["v3.15.0", "v3.20.0"], dates, NOW)
        self.assertEqual(problems, [])
        self.assertIn("for 1.0 days. It has 6.0 days left", notes[0])


class LoadStateTest(unittest.TestCase):
    def test_reads_pending_and_processed(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_state(tmp, pending=["v3.20.0"], processed=["v3.15.0", "v3.5.0"])
            self.assertEqual([r["tag"] for r in d.load_state(tmp)], ["v3.20.0", "v3.5.0", "v3.15.0"])

    def test_no_state_folder_fails(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(s.SpecSyncError, "has no state folder"):
            d.load_state(tmp)

    def test_no_records_fails(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(s.SpecSyncError, "no pending or processed"):
            write_state(tmp)
            d.load_state(tmp)

    def test_a_folder_named_like_a_record_fails_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_state(tmp, processed=["v3.15.0"])
            (Path(tmp) / "state" / "processed" / "x.json").mkdir()
            with self.assertRaisesRegex(s.SpecSyncError, "couldn't be read"):
                d.load_state(tmp)

    def test_a_previous_tag_that_is_not_a_release_tag_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_state(tmp, processed=["v3.15.0"])
            (Path(tmp) / "state" / "processed" / "v3.16.0.json").write_text('{"tag": "v3.16.0", "previous_tag": 3}')
            with self.assertRaisesRegex(s.SpecSyncError, "v3.16.0 has a previous_tag that is not a release tag"):
                d.load_state(tmp)

    def test_an_unreadable_record_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_state(tmp, processed=["v3.15.0"])
            (Path(tmp) / "state" / "processed" / "bad.json").write_text("{")
            with self.assertRaisesRegex(s.SpecSyncError, "couldn't be read"):
                d.load_state(tmp)


class CheckFilesTest(unittest.TestCase):
    def test_problems(self):
        found = level(go=None, java={"spec_tag": "latest", "operations": {}}, js=coverage("v3.30.0"))
        self.assertEqual(d.check_files(found, SPECS), [
            "go has no readable spec-coverage.json on its default branch.",
            "java's spec-coverage.json has no valid `spec_tag`.",
            "Could not read the spec at `v3.30.0`, js's spec_tag.",
        ])
        self.assertEqual(d.check_files(level(), SPECS), [])


class ParityDriftTest(unittest.TestCase):
    def test_level_sdks_have_no_drift(self):
        self.assertEqual(d.parity_drift(level(), SPECS), [])

    def test_an_operation_unsupported_in_one_sdk(self):
        rows = d.parity_drift(level(php=coverage(v3PhoneVerification={"unsupported": "Later."})), SPECS)
        self.assertEqual(rows, [{"id": "operation v3PhoneVerification",
                                 "states": {r: "no" if r.endswith("php") else "yes" for r in SDKS}}])

    def test_an_operation_missing_from_one_file(self):
        rows = d.parity_drift(level(rust=coverage(v3PhoneVerification=None)), SPECS)
        self.assertEqual(rows[0]["states"]["smileid-sdk-rust"], "missing")

    def test_an_operation_no_sdk_supports_is_not_drift(self):
        never = {"unsupported": "No.", "backfill": False}
        found = {repo: coverage(v3PhoneVerification=never if i % 2 else {"unsupported": "Later."})
                 for i, repo in enumerate(SDKS)}
        self.assertEqual(d.parity_drift(found, SPECS), [])

    def test_an_sdk_on_an_older_spec_is_left_out_of_what_it_lacks(self):
        # go hasn't synced v3.20.0, so it has no address operation and no User-ID header yet.
        self.assertEqual(d.parity_drift(level(go=coverage("v3.10.0")), SPECS), [])
        # But it still counts for what its spec has.
        rows = d.parity_drift(level(go=coverage("v3.10.0", v3PhoneVerification={"unsupported": "Later."})), SPECS)
        self.assertEqual([r["id"] for r in rows], ["operation v3PhoneVerification"])

    def test_a_header_exposed_in_some_sdks(self):
        m = coverage()
        m["operations"]["submitBasicKycSync"]["response_headers"]["Response-Signature"] = {"unsupported": "No."}
        rows = d.parity_drift(level(ruby=m), SPECS)
        self.assertEqual(rows, [{"id": "header submitBasicKycSync Response-Signature",
                                 "states": {r: "no" if r.endswith("ruby") else "yes" for r in SDKS}}])

    def test_a_header_marked_never_still_differs(self):
        m = coverage()
        m["operations"]["submitBasicKycSync"]["response_headers"]["SmileID-Job-ID"] = {"unsupported": "No.",
                                                                                         "backfill": False}
        (row,) = d.parity_drift(level(js=m), SPECS)
        self.assertEqual(row["states"]["smileid-sdk-js"], "never")

    def test_headers_are_compared_only_where_the_operation_is_supported(self):
        found = level(java=coverage(submitBasicKycSync={"unsupported": "Later."}))
        rows = d.parity_drift(found, SPECS)
        self.assertEqual([r["id"] for r in rows], ["operation submitBasicKycSync"])

    def test_header_names_match_without_case_across_spec_versions(self):
        # The older spec spells the header in lower case; both files expose it.
        old = copy.deepcopy(OLD_SPEC)
        headers = old["paths"]["/v3/basic_kyc/sync"]["post"]["responses"]["200"]["headers"]
        headers["smileid-job-id"] = headers.pop("SmileID-Job-ID")
        specs = {"v3.10.0": old, "v3.20.0": NEW_SPEC}
        go = coverage("v3.10.0")
        sync = go["operations"]["submitBasicKycSync"]["response_headers"]
        sync["smileid-job-id"] = sync.pop("SmileID-Job-ID")
        self.assertEqual(d.parity_drift(level(go=go), specs), [])
        # One row for the header, whatever the spelling, when one SDK doesn't expose it.
        sync["smileid-job-id"] = {"unsupported": "No."}
        (row,) = d.parity_drift(level(go=go), specs)
        self.assertEqual(row["id"].lower(), "header submitbasickycsync smileid-job-id")
        self.assertEqual(row["states"]["smileid-sdk-go"], "no")
        self.assertEqual(len(row["states"]), 7)

    def test_unreadable_sdks_are_left_out(self):
        self.assertEqual(d.parity_drift(level(go=None, java=coverage("v3.99.0")), SPECS), [])


class ReportTest(unittest.TestCase):
    def test_no_drift(self):
        text, failed = d.report([], [], [], [], level(), "v3.20.0")
        self.assertFalse(failed)
        self.assertIn("No drift.", text)
        self.assertIn("| rust | `v3.20.0` |", text)

    def test_notes_alone_pass(self):
        text, failed = d.report([], [], ["go is behind."], [], level(), "v3.20.0")
        self.assertFalse(failed)
        self.assertIn("### Behind the spec\n\n- go is behind.", text)

    def test_drift(self):
        found = level(php=coverage(v3PhoneVerification={"unsupported": "Secret reason."}), go=None)
        rows = d.parity_drift(found, SPECS)
        text, failed = d.report(["go has no file."], [], [], rows, found, "v3.20.0")
        self.assertTrue(failed)
        self.assertIn("| go | unreadable |", text)
        self.assertIn("| | java | js | php | python | ruby | rust |", text)
        self.assertIn("| `operation v3PhoneVerification` | yes | yes | no | yes | yes | yes |", text)
        # Method names and reasons come from private repositories and never reach the public summary.
        self.assertNotIn("Secret reason", text)
        self.assertNotIn("phone.verify", text)


class RetryTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(d.time, "sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def test_tries_three_times_then_gives_up(self):
        read = mock.Mock(return_value=None)
        self.assertIsNone(d.retry(read))
        self.assertEqual(read.call_count, 3)
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], list(d.RETRY_DELAYS))

    def test_stops_at_the_first_answer(self):
        read = mock.Mock(side_effect=[None, s.SpecSyncError("502"), {"ok": 1}])
        self.assertEqual(d.retry(read), {"ok": 1})
        read = mock.Mock(return_value=[])
        self.assertEqual(d.retry(read), [])
        self.assertEqual(read.call_count, 1)

    def test_raises_after_the_last_error(self):
        read = mock.Mock(side_effect=s.SpecSyncError("down"))
        with self.assertRaises(s.SpecSyncError):
            d.retry(read)
        self.assertEqual(read.call_count, 3)


class MainTest(unittest.TestCase):
    def run_main(self, manifests, dates=None, tags_error=None, records=("v3.15.0", "v3.20.0")):
        dates = {"v3.15.0": "2026-12-01T00:00:00Z", "v3.20.0": "2026-12-08T00:00:00Z"} if dates is None else dates
        tags = "".join(f"abc\trefs/tags/{t}\n" for t in RELEASES)
        calls = []

        def fake_gh(args, token, check=True, **kwargs):
            calls.append((args, token))
            tag = args[1].rsplit("/", 1)[1]
            return (0, dates[tag] + "\n", "") if tag in dates else (1, "", "HTTP 404")

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict("os.environ", {"READ_TOKEN": "reader", "API_TOKEN": "public"}), \
                mock.patch.object(s, "fetch_manifest", lambda repo, token: manifests[repo]), \
                mock.patch.object(s, "fetch_spec", lambda tag: SPECS.get(tag)), \
                mock.patch.object(s, "run", return_value=tags, side_effect=tags_error) as run, \
                mock.patch.object(d.time, "sleep"), \
                mock.patch.object(s, "gh", fake_gh), \
                mock.patch("builtins.print") as printed:
            summary = Path(tmp) / "summary.md"
            state = Path(tmp) / "state-branch"
            if records is not None:
                write_state(state, processed=records)
            code = d.main(["--summary", str(summary), "--state-dir", str(state)], now=NOW)
            self.run_calls = run.call_args_list
            return code, summary.read_text(), printed, calls

    def test_passes_when_level(self):
        code, summary, printed, calls = self.run_main(level())
        self.assertEqual(code, 0)
        self.assertIn("No drift.", summary)
        self.assertEqual(calls, [])  # Nothing is behind, so no dates are needed.

    def test_fails_on_lag_and_reads_dates_with_the_public_token(self):
        code, summary, printed, calls = self.run_main(level(go=coverage("v3.10.0")))
        self.assertEqual(code, 1)
        self.assertIn("behind `v3.15.0` for 9.0 days", summary)
        self.assertEqual({token for _, token in calls}, {"public"})
        # Only the first release after go's tag is needed, not every later one.
        self.assertEqual([a[1] for a, _ in calls], ["repos/smileidentity/api-reference/commits/v3.15.0"])
        self.assertEqual(self.run_calls[0].args[0][-1], "https://github.com/smileidentity/api-reference.git")
        printed.assert_any_call("::error::SDK drift found. See the job summary.")

    def test_fails_when_a_date_cant_be_read(self):
        code, summary, _, _ = self.run_main(level(go=coverage("v3.15.0")), dates={})
        self.assertEqual(code, 1)
        self.assertIn("couldn't be read", summary)

    def test_a_date_is_retried_then_fails(self):
        code, summary, _, calls = self.run_main(level(go=coverage("v3.15.0")), dates={})
        self.assertEqual(len(calls), 3)

    def test_a_malformed_date_fails_with_a_warning(self):
        code, summary, printed, calls = self.run_main(level(go=coverage("v3.15.0")), dates={"v3.20.0": "yesterday"})
        self.assertEqual(code, 1)
        self.assertIn("release date of `v3.20.0` couldn't be read", summary)
        printed.assert_any_call("::warning::The date of v3.20.0 is not an ISO 8601 date: 'yesterday'")

    def test_a_release_with_no_sdk_change_is_not_a_target(self):
        # Every SDK is on v3.10.0. v3.15.0 and v3.20.0 changed only descriptions, so spec sync has no record for them.
        manifests = {repo: coverage("v3.10.0") for repo in SDKS}
        code, summary, _, calls = self.run_main(manifests, records=("v3.10.0",))
        self.assertEqual(code, 0)
        self.assertIn("Newest api-reference release with an SDK change: `v3.10.0`. "
                      "The newest of any kind is `v3.20.0`.", summary)
        self.assertEqual(calls, [])

    def test_records_that_map_to_nothing_yet_pass_with_a_note(self):
        code, summary, _, _ = self.run_main(level(), records=("v3.1.0",))
        self.assertEqual(code, 0)
        self.assertIn("No recorded SDK change maps to an api-reference release yet", summary)

    def test_fails_when_the_records_cant_be_read(self):
        code, summary, _, _ = self.run_main(level(), records=None)
        self.assertEqual(code, 1)
        self.assertIn("### Could not check", summary)
        self.assertIn("- Could not read spec sync's records:", summary)

    def test_a_failed_tag_listing_is_reported(self):
        code, summary, printed, _ = self.run_main(level(), tags_error=s.SpecSyncError("git ls-remote failed (128)"))
        self.assertEqual(code, 1)
        self.assertEqual(len(self.run_calls), 3)
        self.assertIn("### Could not check", summary)
        self.assertIn("- Could not list the api-reference tags: git ls-remote failed (128)", summary)
        # The rest of the summary is still there.
        self.assertIn("Newest api-reference release with an SDK change: `unknown`", summary)
        self.assertIn("| rust | `v3.20.0` |", summary)

    def test_fails_when_a_file_is_missing(self):
        code, summary, _, _ = self.run_main(level(go=None))
        self.assertEqual(code, 1)
        self.assertIn("go has no readable spec-coverage.json", summary)


if __name__ == "__main__":
    unittest.main()
