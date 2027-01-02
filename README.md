# Central workflows

Shared GitHub Actions workflows for Smile Identity's public and private repositories.

- `auto-author-assign.yml` adds the PR author as an assignee when a PR opens or reopens. It skips bot authors and keeps existing assignees.
- `stale.yml` labels PRs after 14 days without activity and removes the label when activity resumes. It does not mark issues or close issues or PRs.
- `deploy-status.yml` records what each environment is running. After a deploy it updates a badge for that environment on the calling repository's `deploy-status` branch and, if given a Slack token and canvas, that environment's line on a shared Slack canvas.
- `scheduled-run-status.yml` keeps one issue open while a scheduled workflow fails. A failed run opens the issue or comments on it, and the next passing run closes it. Given a Slack webhook, it posts each change to Slack too.
- `sdk-spec-sync-record.yml` and `sdk-spec-sync.yml` keep the V3 server-side SDKs in step with the API spec. They run in this repository only; nothing calls them. See [Sync the SDKs with the API spec](#sync-the-sdks-with-the-api-spec).
- `sdk-drift.yml` checks each night that the V3 SDKs are level with each other and with the API spec. It runs in this repository only. See [Check the SDKs for drift](#check-the-sdks-for-drift).
- `sdk-release-train.yml` releases the V3 SDKs at one shared version. It runs in this repository only. See [Release the SDKs](#release-the-sdks).
- `merge-safety.yml` sorts each PR into a risk class from its changed files and author, and shows it as a `merge-safety/<class>` label and a job summary. It is advisory and always passes.

`Check shared PR workflows` calls this repository's workflows too, pinned by commit SHA like any other caller. Update its pins when you update the distributed callers. It assigns PR authors and supports manual dry runs of stale handling.

## Use the workflows

Each consuming repository needs a caller in `.github/workflows/` with its own event or schedule. The caller jobs use:

```yaml
on:
  pull_request:
    types: [opened, reopened]

permissions:
  pull-requests: write

jobs:
  assign:
    if: github.event.pull_request.head.repo.full_name == github.repository
    uses: smileidentity/central-workflows/.github/workflows/auto-author-assign.yml@<full commit SHA from main>
```

Trigger the author caller on `pull_request`, not `pull_request_target`. GitHub blocks `pull_request_target` on public repositories by default, and a caller using it ends every run in `startup_failure`. A fork's `pull_request` token can't write to the pull request, and its author can't be assigned unless they're a collaborator, so the caller skips forks.

```yaml
jobs:
  stale:
    uses: smileidentity/central-workflows/.github/workflows/stale.yml@<full commit SHA from main>
```

The author caller needs `pull-requests: write`. The stale caller needs `issues: write` and `pull-requests: write`. No shared secrets are required: each workflow uses the calling repository's `GITHUB_TOKEN`.

An internal distribution job holds the complete caller templates and opens PRs to distribute them. It excludes this repository so it cannot replace these implementations with callers to themselves.

Repository and organisation Actions policies must allow these workflows and the actions they use. The author workflow only reads and sets PR metadata; never add a checkout of PR code or execute code from a PR.

## Record deploy status

Add a job after the deploy job, so it runs only when the deploy succeeds:

```yaml
  deploy-status:
    needs: deploy
    permissions:
      contents: write
    uses: smileidentity/central-workflows/.github/workflows/deploy-status.yml@<full commit SHA from main>
    with:
      environment: production
      ref: ${{ github.ref_name }}
      sha: ${{ github.sha }}
      canvas-id: ${{ vars.DEPLOY_STATUS_CANVAS_ID }}
    secrets:
      slack-token: ${{ secrets.SLACK_BOT_TOKEN }}
```

Pass the ref and commit that were actually deployed, which may differ from the ref the workflow ran from.

The badge for each environment is `<environment>.svg` on the `deploy-status` branch. A tag shows green and a branch shows orange. Show it in a private repository's README with:

```markdown
[![production](https://github.com/OWNER/REPO/blob/deploy-status/production.svg?raw=true)](https://github.com/OWNER/REPO/deployments/production)
```

The image only loads for people who can read the repository, and only on github.com. The link goes to the environment's deployment history, which exists when the deploy job uses a GitHub environment of that name; otherwise link to the deploy workflow instead.

The Slack step needs a bot token with the `canvases:read` and `canvases:write` scopes, and the bot needs edit access to the canvas. Each environment gets one line under a heading for its repository. The workflow adds the heading and the line on the first deploy and replaces the line after that. A Slack failure shows as a warning and does not fail the job.

## Report scheduled run status

Add a job at the end of the scheduled workflow that needs every other job:

```yaml
  report:
    needs: [build, test]
    if: ${{ !cancelled() }}
    permissions:
      issues: write
    uses: smileidentity/central-workflows/.github/workflows/scheduled-run-status.yml@<full commit SHA from main>
    with:
      failed: ${{ contains(needs.*.result, 'failure') || contains(needs.*.result, 'cancelled') }}
      team: team:api
    secrets:
      slack-webhook-url: ${{ secrets.NIGHTLY_SLACK_WEBHOOK_URL }}
```

List every job in `needs`: a job left out cannot turn the report red. `failed` counts cancelled jobs as well as failed ones, so a job that stops part-way still opens an issue. `!cancelled()` skips the report when someone cancels the whole run. A skipped job counts as a pass, so a job skipped by its own `if:`, such as a check for a missing secret, closes the issue. Make such a guard fail the job instead of skipping it.

The job only acts on `schedule` and `workflow_dispatch` runs of the default branch, so the same workflow can also run on pull requests. A manual run on another branch leaves the issue alone.

It finds the issue by the label `red-lane:<workflow file name without extension>`, and adds the `team` label when it opens one. It creates both labels if they do not exist. A name too long for GitHub's 50-character limit is cut and ends in a short hash of the full name. Do not remove the `red-lane` label from an open issue, or the next failure opens a second one. If you rename the workflow file, close its open issue by hand.

The caller job needs `issues: write`, which works even when the workflow sets tighter defaults. The workflow uses the calling repository's `GITHUB_TOKEN`. The Slack webhook is optional: leave out `secrets` to skip Slack. A Slack failure shows as a warning and does not fail the job.

## Sync the SDKs with the API spec

When a lambda release changes the SDK spec, lambda sends a `sdk-spec-changed` repository dispatch here with the tag, the tag it was compared with, an `oasdiff` change summary, whether the change is breaking, and the lambda PR numbers.

1. `sdk-spec-sync-record.yml` checks the payload and stores it as `state/pending/<tag>.json` on the `spec-sync-state` branch. It does nothing else, so many releases in a day cause no noise in the SDKs.
2. `sdk-spec-sync.yml` runs at 06:00 UTC each day. It runs one job per repository that still needs a pending release: the seven `smileid-sdk-*` SDKs and `smileid-sdk-fixtures`. Each job gives Claude (`anthropics/claude-code-action`, on Amazon Bedrock) the repository's `AGENTS.md`, the public spec `api-reference/specs/v3/openapi.yaml` at the old and new tags (api-reference only tags releases that change the public spec, so each lambda tag maps to the newest api-reference tag at or before it), the change summaries and the lambda PR descriptions. Claude makes the change with tests, golden fixtures and coverage, and runs the repository's checks. The prompt is `scripts/spec_sync/prompt.md`.
3. A separate publish job, on a fresh runner, clones the repository again and checks the change (no edits under `.github/`, no coverage exclusions, no conflict markers, and the branch hasn't moved since Claude started). It then commits it as `SMILE_GHA_BOT` and updates the repository's open `spec-sync/rolling` PR, or opens one as a draft labelled `spec-sync`. Each breaking release gets its own draft PR on `spec-sync/breaking-<tag>`, also labelled `breaking`. Each run rewrites the PR description; it never comments.

   In the SDK repositories, the workflow also lists every change between the two spec tags itself. It compares operations whole, schemas field by field, and each operation's response headers with the statuses that return them. It leaves out documentation-only changes and anything marked `x-internal` or `x-smile-sdk-exclude`. Claude gets the list and must report on each entry in `result.json`: `changed` with the files it changed, `already_matches` or `not_applicable` with a reason. The publish job builds the list again from its own copy of the specs. It adds a gap for any entry Claude didn't account for, and for any `changed` entry that names no file the PR changes. A PR with gaps stays a draft. This catches a change Claude didn't notice: Java's AML PR claimed spec v3.1192.0 but kept the v3.1188.0 types for `AmlPersonMatch`. A response header counts as handled only when a caller can read it from the SDK's result or error. The Basic KYC PRs documented reading `SmileID-Job-ID` after a 408, which no SDK exposed. The prompt also says that any steps the docs give callers need a test that follows them through the public API, or the advice is left out and listed as a gap.
4. Progress is kept for each repository. When a repository's job succeeds, each record it covered lists that repository under `processed_repos`. A record moves to `state/processed/` once every repository has synced it. If a job fails, only that repository runs again the next day. A job where Claude reports it is blocked still succeeds: its PR lists the gaps and stays a draft for a person to finish, and the record counts as processed for that repository. A record whose old and new tags map to the same api-reference tag changes nothing in the public spec, so it needs no job and is marked processed straight away. Records written before this change have no `processed_repos`, so every repository still needs them.
5. Each daily run also refreshes open spec-sync PRs that are behind the spec. A PR is behind when the spec tag in its description is older than the newest api-reference tag. A scoped or breaking PR is refreshed only where the newer spec affects code the PR adds or changes. Changes outside the PR are left to the rolling PR. Without this, a spec fix that lands while a scoped PR is open never reaches it: the code isn't on `main` yet, so the rolling job finds nothing to change. The plan job lists open PRs with a read-only `SPEC_SYNC_READER` token. If that token can't be made, the run carries on without refreshing. A re-run of an open PR keeps its description's summary of the whole PR. If Claude changes nothing, the earlier summary stays. If the PR's diff with `main` is empty, because the same change reached `main` another way, the publish job closes the PR and deletes its branch instead of updating it. A spec-sync PR that conflicts with `main` is refreshed too, though it matches the spec: the refresh merges `main` in and Claude resolves the conflicts. Without that, a PR merged by hand into the same files would hold the whole spec-sync set back until the spec next changed.
6. Every hour, the workflow marks draft spec-sync PRs ready for review once all their checks pass and Claude reported no gaps. It asks the people in `SDK_RELEASE_REVIEWERS` to review each ready spec-sync and port PR. It skips anyone already asked or whose latest review still stands. Someone whose approval a refresh dismissed is asked again. Drafts get no request: they wait for a person to close their gaps. A PR behind the newest api-reference tag goes back to draft, and isn't marked ready, until a daily run refreshes it, so it can't be merged with code the newer spec changed. A spec-sync PR that no longer changes anything is closed. The workflow also rewrites the pinned "SDK spec sync status" issue, which shows each repository's open spec-sync PRs, spec tag and last run result, which PRs are waiting for a refresh, and how many repositories have synced each pending release. When a spec-sync PR conflicts with `main`, the hourly job starts a sync of that SDK to refresh it. It records the PR's commit and the time in the status issue. A PR still at that commit three hours later is asked for again, because a waiting run can be replaced by a newer one; after two tries it goes to a person. No sync is started while another run of the workflow is waiting to start, since a new one would cancel it. A PR the workflow can't refresh goes to a person straight away. The run log says why each set isn't merging yet.

7. The same hourly run merges each set of PRs that people have approved. Approving every SDK's PR for a change is the permission to merge it, so a set merges together or not at all:
   - Spec sync is one set: the open spec-sync PRs in all seven SDKs. It is complete once every SDK has synced every pending release, so no SDK still has a PR to come.
   - Each port is a set: the PRs on one `parity-port/<sdk>-<number>` branch. It is complete once every other SDK has taken the source PR and none was given up on.
   - An SDK that needed no change has no PR in the set. The fixtures repository isn't an SDK, so its PRs are always merged by a person.
   - Every PR in the set must be out of draft, with no gaps, not behind the spec, with green checks, and clean to merge. GitHub must count it approved, nobody's review may ask for changes, and a person's latest review must approve its current commit, so a refresh pushed after the approval stops the set. A bot's approval doesn't count. If any repository can't be read, no set merges.
   - Each PR is squash-merged at the commit that was approved. A merge that fails is warned about in the run log and left open for a person; the others stay merged, as with the release train.
   - When anything merged, the run starts `sdk-release-train.yml` by hand, which releases every SDK with unreleased changes at once, whatever its cadence. A person still approves the release PRs it opens.

Spec sync raises an alert when something needs a person:

- While a spec-sync or port PR has gaps Claude couldn't fill, is behind the spec and can't be refreshed automatically, or conflicts with `main` and no refresh will fix it (a port PR, or a spec-sync PR still in conflict after its refresh), the status job keeps one issue open here. It is titled "SDK spec sync needs a person" and labelled `sdk-spec-sync-needs-a-person`. Each hourly run rewrites the issue only when the list changes, and closes it once a person has finished, refreshed, merged or closed every PR on it. A run that can't read a repository leaves the issue open.
- A failed daily or manual run opens an issue labelled `red-lane:sdk-spec-sync` and `team:sdk` through the scheduled run status workflow above. The next passing daily or manual run closes it. Hourly runs don't report.
- Each posts to Slack when the `SDK_ALERTS_SLACK_WEBHOOK_URL` secret holds an incoming webhook: the "needs a person" issue when it opens and closes, and the red-lane issue as described above. A port the workflow gives up on is posted too, by the run that gave up.

Claude never shares a runner with a write token or with `SMILE_GHA_BOT`'s private key. Its job gets read-only tokens from a separate app, `SPEC_SYNC_READER`, and the Bedrock credentials. The token steps don't revoke their tokens, which expire after an hour. Before Claude starts, the job turns off passwordless sudo and stops Docker. The runner process holds the job's secrets in memory, and without root, Claude's Bash can't read it. When Claude finishes, a step with no token or AWS credential in its environment bundles the change as a binary patch, running git with hooks and fsmonitor turned off. The bundle is encrypted to the certificate in `sdk-spec-sync.yml`, because this repository's artifacts are public and two of the target repositories are private. The publish job runs this repository's own scripts, decrypts the bundle with `SPEC_SYNC_BUNDLE_KEY`, and accepts only plain files. It checks that the bundle is for its own repository and branch, and applies the patch to a fresh clone.

A compromised Claude step can propose a bad change, and the same checks and a person's review apply to it as to any other spec-sync PR. It can also use what its own runner holds until the job ends: read tokens for its SDK, lambda and fixtures, which expire within an hour, and Bedrock credentials that can only call Claude. If it got round the root lockdown, it could read the reader app's key, which still only reads. That assumes GitHub sends a runner only the secrets its own job references. If the runner also received the secrets used by the publish and status jobs, the root lockdown would be the only thing keeping `SMILE_GHA_BOT`'s key from Claude. It can't push or approve anything. Claude's output is not printed, because this repository's logs are public. Lambda PR descriptions are read on the runner and never published. The change summaries on the `spec-sync-state` branch come from `v3-sdk.yaml`. That spec is the public spec with some parts removed, so the summaries describe only what api-reference already shows.

To clear a backlog, run `SDK spec sync` by hand with `from_tag` set to the spec tag the SDKs already match. Add `scope`, such as `AML operations`, to open a separate `spec-sync/<scope>` PR for one part of the spec. Use `repos`, such as `go`, to run only some repositories. The release is marked processed for those that succeed, and stays pending for the rest.

To add what the SDKs are missing, run it by hand with `backfill` ticked. See [Backfill what an SDK is missing](#backfill-what-an-sdk-is-missing).

Daily and manual syncs share one concurrency group, because two syncs at once would push to the same spec-sync branches. GitHub keeps only one waiting run in a group, so if you start a second manual run while another is still waiting, GitHub cancels the waiting one. The plan job adds a notice for any run that was cancelled before it started in the last day. Run it again if it is still needed. To avoid this, wait for a manual run to start before starting another.

GitHub turns off scheduled workflows in a public repository after 60 days with no activity. Each scheduled run of `sdk-spec-sync.yml` enables `sdk-spec-sync.yml`, `sdk-fixtures-personas.yml`, `pr-hygiene.yml`, `sdk-release-train.yml` and `sdk-drift.yml` through the API, which restarts that count. It leaves alone a workflow that a person turned off. It only writes to the run's log. `tests/test_workflows.py` checks that every scheduled workflow is in its list.

Claude runs on Smile ID's Amazon Bedrock account, so there is no Anthropic API key. The sync job swaps GitHub's OIDC token for AWS credentials that last 3 hours and can only call Claude.

The workflows need these secrets and variables. Until they exist, the daily run skips with a warning that names what is missing, and records stay pending.

- `SPEC_SYNC_BEDROCK_ROLE_ARN` (variable): an IAM role in the Bedrock account, set up like `sievals-ci-bedrock`.
  - Its trust policy allows `token.actions.githubusercontent.com` with `aud` `sts.amazonaws.com` and `sub` exactly `repo:smileidentity@24418837/central-workflows@1360252165:ref:refs/heads/main`. This repository uses GitHub's immutable subject format, with the owner and repository IDs, so `repo:smileidentity/central-workflows:...` never matches. This repository is public, so the role must not trust pull requests, other branches or a wildcard.
  - Its only policy allows `bedrock:InvokeModel` and `bedrock:InvokeModelWithResponseStream` on the model in `SDK_SPEC_SYNC_MODEL` (the inference profile and the foundation models behind it), `bedrock:GetInferenceProfile` on that profile, and `bedrock:ListInferenceProfiles`, which Claude Code uses at startup. Claude Code's background requests to its smaller model use the same model.
  - Its maximum session duration is at least 3 hours, because a sync job can run for 2.5 hours.
  - Claude's step can request its own OIDC token, so no other AWS role may trust this repository.
- `SPEC_SYNC_BEDROCK_REGION` (variable): the region the role calls Bedrock in, where access to the model is enabled.
- `SDK_SPEC_SYNC_MODEL` (variable): the Bedrock inference profile ID of the Claude model, such as `global.anthropic.claude-...`. When it changes, update the role's policy first, or the sync fails with `AccessDeniedException`.
- `SPEC_SYNC_READER_CLIENT_ID` and `SPEC_SYNC_READER_PRIVATE_KEY` (secrets): a GitHub App used by Claude's job, and by the persona sync's build job (see below) to read lambda and the fixtures. Give it contents read and pull requests read access, and nothing else, and install it on the SDK, fixtures and lambda repositories.
- `SMILE_GHA_BOT_CLIENT_ID` and `SMILE_GHA_BOT_PRIVATE_KEY` (organisation secrets): used by the publish and status jobs here, and by the persona sync. None of these runs Claude, and the persona sync is a separate workflow, so its runner never runs Claude either. An organisation admin must give this repository access to them. The app must be installed on the SDK, fixtures and lambda repositories. It needs contents, pull requests and issues write access on the SDK and fixtures repositories, actions, checks and commit statuses read access, and pull requests read access on lambda. The status job needs actions read because `gh pr list --json statusCheckRollup` reads each check's workflow run.
- `SDK_ALERTS_SLACK_WEBHOOK_URL` (organisation secret, optional): a Slack incoming webhook for the #notifications channel. Spec sync, the persona sync, the release train and each SDK's nightly e2e workflow post there when something needs a person or a run fails. Give this repository and the seven SDK repositories access to it. Without it, the alerts are GitHub issues only.
- `SPEC_SYNC_BUNDLE_KEY` (secret): the private key that matches `BUNDLE_CERT` in `sdk-spec-sync.yml` and `sdk-fixtures-personas.yml`. To replace them, run `openssl req -x509 -newkey rsa:4096 -nodes -keyout key.pem -out cert.pem -days 3650 -subj "/CN=central-workflows spec-sync bundle"`. Paste `cert.pem` into both workflows, store `key.pem` as the secret, then delete it.

The `spec-sync` and `breaking` labels must exist in every target repository, including `smileid-sdk-fixtures`.

Merge order: smileid-sdk-rust#2 and #3, and smileid-sdk-fixtures#1, before the Bedrock variables are set. Merge this workflow before lambda#5217, or lambda's dispatches are lost until a `from_tag` run.

## Port SDK changes to the other SDKs

A change made by hand in one V3 SDK, such as a bug fix or new validation, should reach the other six. Each daily spec-sync run ports these changes, in the same workflow:

1. The plan job looks for PRs merged into each SDK's default branch since its last look. The first run only records where to start, so nothing from before it is ported.
2. It skips PRs labelled `spec-sync`, `parity-port`, `parity:skip`, `release` or `dependencies`, PRs a bot opened, dependency updates, and PRs that change no library source, such as test, docs or CI changes.
3. For up to three source PRs a run, oldest first, there is one job per other SDK. Claude gets the source PR's diff and the source SDK as merged, with a read-only token for that repository. It also gets the PR's description when its author is a member or collaborator: anyone else could edit it after it merged. It makes the same change the target SDK's way, or changes nothing if the SDK already behaves that way or the change doesn't apply.
4. The publish job checks and pushes the change as for a sync. It opens a draft PR on `parity-port/<sdk>-<number>`, labelled `parity-port`, and `breaking` too when the source PR was. So a breaking change made in one SDK reaches every other SDK as a `breaking` PR, and the release train can release the major version together.
5. The finish job records, in the `spec-sync-state` branch (`state/ports/`), which SDKs have taken each source PR. An SDK whose job failed is tried again the next day. After three failed runs the workflow gives up on that SDK, so one stuck port can't hold up the others. It warns in the run log and posts to Slack once.

The hourly status job marks green port PRs ready, as it does spec-sync PRs, closes ones that no longer change anything, and merges a port's PRs once people have approved all of them (step 7 above). Port PRs record no spec tag, so a new spec never moves them back to draft. A port PR that conflicts with the default branch later needs a person: it goes on the "SDK spec sync needs a person" issue.

Because ports run as jobs in this workflow, they share its concurrency group: they never run at the same time as another sync, and each port has its own branch. Port PRs carry the `parity-port` label, so they are never ported back.

To keep a PR from being ported, label it `parity:skip` before the next daily run. The `parity-port` and `parity:skip` labels must exist in all seven SDK repositories.

## Check that each SDK covers the whole spec

spec-sync only sees the changes between two spec tags. An operation that was already in the spec when an SDK started syncing never shows up in a diff, so nothing noticed that Enhanced KYC sync, address, phone and Smile Links were missing from every SDK.

Each SDK keeps a `spec-coverage.json` at its root. It maps every public operation in the spec, by operationId, to the SDK method that calls it, and every response header the operation returns to the result or error field a caller reads it from. Anything the SDK doesn't do is marked `unsupported` with a reason, so a gap is a decision someone can see in review, not an accident:

```json
{
  "spec_tag": "v3.1215.0",
  "operations": {
    "submitBasicKycSync": {
      "method": "basic_kyc.verify_sync",
      "path": "POST /v3/basic_kyc/sync",
      "response_headers": {
        "SmileID-Job-ID": "BasicKycResult.job_id, SmileIDError.job_id",
        "Response-Signature": {"unsupported": "The SDK doesn't verify response signatures."}
      }
    },
    "createSmileLink": {"unsupported": "Planned for 13.3.0."}
  }
}
```

`scripts/spec_sync/spec_coverage.py` compares the file with the public spec at its `spec_tag`, leaving out anything marked `x-internal` or `x-smile-sdk-exclude`. It fails when the spec has an operation or response header the file doesn't account for, when the file names one the spec doesn't have, or when a `path` doesn't match the spec. Each SDK's own tests check the other direction: that every `method` exists and every supported operation is in the SDK's operation table, so the file can't claim support the SDK doesn't have.

- In the SDKs, the `spec-coverage` action runs the check on every pull request: `uses: smileidentity/central-workflows/.github/actions/spec-coverage@<commit SHA>`. It downloads the spec at the file's `spec_tag` from api-reference, which is public, so it needs no token.
- In spec-sync, rolling and breaking runs give Claude the check's findings against the new spec tag, including gaps that were there before the run. Claude must bring the file up to the new tag. The publish job runs the check again on the result, and any problem keeps the PR a draft. Scoped runs cover part of the spec only, so they skip it. An SDK without the file is skipped.

To say something should never be added, add `"backfill": false` to its `unsupported` entry, for an operation or a header: `{"unsupported": "The body has the same values.", "backfill": false}`. Backfill runs leave it alone. An SDK needs the action pinned to a commit that has this change before its file can use it.

### Backfill what an SDK is missing

Run `SDK spec sync` by hand with `backfill` ticked to have Claude add everything the SDKs' `spec-coverage.json` files leave out or mark unsupported. Use `repos` to limit it. It can't be combined with `from_tag` or `scope`, and it leaves pending lambda releases for the daily run.

- The plan job reads every SDK's file from its default branch, and the spec at each file's `spec_tag`. Its run summary has a parity table: each operation or header that at least one SDK doesn't support, and which SDKs do.
- Each SDK with something missing gets one PR, `spec-sync/backfill`, against the spec tag its file names. A second backfill run adds to that PR. One PR per SDK keeps reviews from tripping over each other: two PRs that both change `spec-coverage.json` would mean whichever merged second needed a new commit, which dismisses its approvals.
- For the same reason, an SDK with any other spec-sync PR open is skipped with a warning. Merge or close that PR first. An SDK whose open PRs can't be listed is skipped too.
- Claude gets the list, with how the other SDKs expose each item as a guide to naming. It works like any other spec-sync job: no write token, and the publish job checks and pushes the change. The publish job runs the coverage check, and lists as a gap anything still unsupported, an added operation whose headers are still unsupported, and anything Claude marked `"backfill": false`. Only a maintainer decides that.
- A backfill PR that falls behind the newest spec is refreshed like a scoped PR. The refresh leaves `spec-coverage.json` to the rolling PR.
- The PR opens as a draft and the hourly status job marks it ready once its checks pass, so a maintainer reviews and approves it like any other. Only PRs `SMILE_GHA_BOT` opened count, matched as `gh` shows an app (`app/<slug>`, flagged as a bot), because anyone who can edit a PR can write its state marker. A person's PR with the `spec-sync` label is never refreshed, marked ready, moved to draft or closed, and the publish job won't push to a branch a person's PR uses.

## Check the SDKs for drift

Each SDK's own checks compare its `spec-coverage.json` with the spec at its own `spec_tag`. They don't notice an SDK whose file is correct but old, or one SDK marking an operation unsupported while the other six support it.

`sdk-drift.yml` runs at 02:17 UTC each night, and can be run by hand. It reads all seven files from each SDK's default branch, with a read-only `SPEC_SYNC_READER` token for the seven SDKs, and the spec at each file's `spec_tag`. It fails when:

- an SDK's `spec_tag` has been behind the newest api-reference release with an SDK change for more than 7 days
- an operation is supported in some SDKs but unsupported or missing in others
- a response header is exposed in some SDKs but not in others

api-reference gets a release for any change to the public spec, including descriptions and examples. Lambda tells spec sync only about releases that change the SDK spec, and spec sync records each one on the `spec-sync-state` branch. Lambda also tags api-reference with `sdk-notified/<tag>` once it has sent the change or found nothing to send. So the first check counts a release when a record maps to it, the same way spec sync maps records when it opens its PRs, or when it has no `sdk-notified` tag, because then lambda never confirmed whether it had an SDK change. A release with the tag and no record changed only descriptions, so an SDK on an older release isn't behind: spec sync would open no PR for it. If the `spec-sync-state` branch or its records can't be read, the run fails.

One case isn't caught: lambda sends the change, but `sdk-spec-sync-record.yml` fails to record it. That run fails on its own, so look at it when it does.

The clock for the first check starts when the first such release after the SDK's own `spec_tag` came out, not the newest one. A release's date is the date of the api-reference commit its tag points to. Otherwise a new release every few days would restart it and an SDK could stay behind for ever. The grace period is 7 days because spec sync opens its PRs the morning after a release and the SDKs merge them as one batch once all seven are approved. `v3.1242.0` took 4 days 16 hours to reach every SDK, over a weekend. While an SDK is within the grace period, the run summary says how long it has left, and the run passes.

Operations and headers are compared only between SDKs whose spec, at their own `spec_tag`, has them. So an SDK that hasn't synced a new release yet is left to the first check, and isn't reported for every operation the release added. A header is compared only between SDKs that support its operation. An operation or header that no SDK supports isn't drift. One that some SDKs support and others mark `"backfill": false` is: the check fails until the SDKs agree.

This is on purpose. The SDKs offer the same operations, so a deliberate difference between them needs a team decision, not one SDK's PR. If the team decides an operation or header shouldn't be offered, mark it `"backfill": false` with the same reason in every SDK. Otherwise, add it to every SDK.

The run summary has each SDK's `spec_tag`, what is behind, and a table of each operation or header that differs, with yes, no, never or missing for each SDK. Some SDK repositories are private and this repository's run summaries are public. The summary shows each SDK's `spec_tag` and whether it supports each operation and header, which the published packages show anyway. It never quotes method names or reasons from the files.

Each network read is tried 3 times, a few seconds apart. If a file, spec or release date still can't be read, the run fails rather than passing without checking. The summary says what couldn't be checked: make sure the `SPEC_SYNC_READER` app can read the SDK and that its `spec-coverage.json` is valid, then run the workflow again.

To fix drift, merge the SDK's open spec-sync PR, or run `SDK spec sync` by hand with `backfill` ticked to add what an SDK is missing. See [Backfill what an SDK is missing](#backfill-what-an-sdk-is-missing).

A failed run opens an issue labelled `red-lane:sdk-drift` and `team:sdk` through the scheduled run status workflow, and posts to Slack through `SDK_ALERTS_SLACK_WEBHOOK_URL`. Each further failed run comments on the issue, and the next passing run closes it. If the `SPEC_SYNC_READER` secrets aren't set, the run fails rather than passing without checking.

To try a change locally, put a copy of the `spec-sync-state` branch in a folder, such as with `git clone --depth 1 --branch spec-sync-state https://github.com/smileidentity/central-workflows.git /tmp/state`, then run `READ_TOKEN=$(gh auth token) API_TOKEN=$(gh auth token) python3 scripts/spec_sync/sdk_drift.py --state-dir /tmp/state`. It needs `yq` to read the spec.

## Keep the SDK fixtures in step with sandbox

The SDKs' integration cases in `smileid-sdk-fixtures` are generated from lambda's sandbox test identities (`packages/shared/v3/testIdentities.ts`), so they can't drift from what sandbox returns.

`sdk-fixtures-personas.yml` runs at 05:15 UTC each day, before the spec sync. It checks out `packages/shared` from lambda's latest release tag, the code sandbox runs, and runs the fixtures repository's `scripts/sync_personas.sh`, which rebuilds `personas.json` and `cases/`. If anything changed apart from the recorded lambda commit, it commits as `SMILE_GHA_BOT` to `personas-sync/lambda` and opens or updates one pull request in `smileid-sdk-fixtures`. Run it by hand with `lambda_ref` to sync from a particular tag.

No model runs in this workflow. It has two jobs, split the same way as the spec sync's `sync` and `publish` jobs:

- The build job runs pip, npx and lambda's code with read-only tokens from `SPEC_SYNC_READER`, for lambda and the fixtures repository. It turns off passwordless sudo and stops Docker first, because the runner holds the reader app's key. It never gets the bot's key or the bundle key: a small plan job checks those secrets are set. It hands `personas.json` and `cases/` to the publish job encrypted to `BUNDLE_CERT`, because this repository's artifacts are public.
- The publish job runs on a fresh runner with `SMILE_GHA_BOT` (contents and pull requests write on `smileid-sdk-fixtures`) and runs only `git`, `gh`, `tar`, `openssl` and `jq`. It accepts the bundle only if it holds plain files named `personas.json` or `cases/<operationId>.json`, all valid JSON. It checks the archive's listing, extracts into an empty directory outside the checkout, checks what landed, and copies in only those files, so nothing can reach `.git`. So code that runs in the build job can't reach the bot's key or token.

The workflow prints only file names, because this repository's logs are public and the fixtures repository is private.

When the open sync PR already has the rebuilt content, the workflow pushes nothing, so CI doesn't re-run and approvals stay. When the fixtures on `main` match lambda again, it closes the open sync PR. Closing a sync PR yourself doesn't stop the sync: while `main` differs from lambda, the next run opens a new one. To keep the fixtures from following a lambda change, change lambda's identities, not the fixtures.

A failed run opens an issue here labelled `red-lane:sdk-fixtures-personas` and `team:sdk`, through the scheduled run status workflow above. The next passing run closes it.

## Release the SDKs

All seven V3 SDKs share one version number. `sdk-release-train.yml` releases only the SDKs with unreleased changes, all at the same version, and a person approves every release.

1. At 07:00 UTC each day, after the spec sync, the plan job reads each SDK's tags, the `## [Unreleased]` section of its `CHANGELOG.md` and its changelog fragments (see "Changelog entries" below). An SDK is released when it has entries in either and its cadence is due.
2. The plan works out the bump each of those SDKs needs:
   - major if a PR labelled `breaking` merged since its last release
   - minor if Unreleased or a fragment has an Added or Deprecated section
   - patch otherwise
3. It applies the highest of those bumps to the highest version any SDK has released. That is the version for the run. SDKs with nothing to release skip it, so an SDK can go from 13.1.0 straight to 13.3.0.
   - While a batch is still landing, its version is kept. An SDK whose release PR is still open is planned at that version again, and tags from that batch don't raise the base. So when one SDK of a v14.0.0 batch is merged and tagged, the others stay at v14.0.0, not v15.0.0.
   - A new SDK joins the open batch when its version covers what that SDK needs. Only a bigger bump moves the batch to a new version, which rebuilds its PRs.
4. For each SDK, a bump job folds the fragments into Unreleased in `CHANGELOG.md` and deletes them, then runs the SDK's own `scripts/bump-version.sh <version>` on its default branch and hands the change to a publish job as a patch. The publish job applies it to a fresh clone, pushes `release/v<version>` and opens one PR labelled `release`, or updates the open one. It asks the people in `SDK_RELEASE_REVIEWERS` to review, both when it opens the PR and when it rebuilds it. A release PR already at that version and built on the current default branch is left alone, so its approvals are kept. A release PR for an older version is closed. If the default branch moves while the bump job runs, the publish job pushes nothing. When the SDK has an open release PR at that version, it skips the SDK without failing the run, and the next hourly run rebuilds the PR. When it has none, the run fails, because nothing would try again until the SDK is next due.
5. Every hour, the land job looks at the open release PRs at the newest version. It merges them all, by squash, once every one is approved, has passing checks and is up to date with its base branch. Then it pushes a `v<version>` tag on each merge commit, and each SDK's `release.yml` publishes the package.

### Changelog entries

A pull request in an SDK adds its changelog entries as fragments, not by editing `CHANGELOG.md`. Each fragment is a file `changelog.d/<name>.<section>.md`, where the section is `added`, `changed`, `deprecated`, `removed`, `fixed` or `security`. It holds only the entries, in the list style the SDK's `CHANGELOG.md` uses, with no heading:

```text
changelog.d/enhanced-kyc-id-fields.added.md
- `EnhancedKycResult` now has typed `idFields`, matching API spec v3.1271.0.
```

Pick a name no other open pull request uses, such as the branch name. Spec sync and parity ports name theirs after their branch, such as `spec-sync-rolling.added.md`, and their guard refuses a pull request that edits `CHANGELOG.md`.

Many pull requests editing the top of one file conflict with each other. Worse, when a release lands while a pull request is open, git can merge the pull request's entries into the section the release just dated, without a conflict. The release train then finds nothing under Unreleased and skips the SDK. Fragments never conflict, and they can't land in a released section.

The bump job folds the fragments into `## [Unreleased]` in name order, after any entries already there, under Keep a Changelog's section headings, and deletes them. The SDK's `scripts/bump-version.sh` then dates the section as before, so the release PR shows the whole changelog. It reads each fragment from git and refuses one that is a symlink, is empty, has a heading or is named some other way. A release made by hand must fold the fragments into `CHANGELOG.md` first.

The train never merges a major release. It judges this against each SDK's own last release, and records it in the PR, so the rest of a major batch stays manual after one SDK is tagged. Merge each major release PR yourself once it's approved, and the next hourly run pushes its tag. The train also tags any other release PR merged in the last 14 days whose version is newer than the SDK's last tag.

Each SDK's release check refuses a major version unless a PR labelled `breaking` merged in that SDK since its last release. So when the shared version would be a new major for an SDK with no such PR, the train holds that SDK back and lists it in the alert issue below. The held SDK doesn't set the version for the others. This covers two cases:

- A breaking change that is merged in some SDKs but not yet in others. The others release once their own `breaking` PR merges. If the first SDK has already released the major by then, their breaking PR catches them up to it, so they release at, say, v14.0.1, not v15.0.0.
- A breaking change in one SDK only, such as a fix that applies to that SDK alone. The other SDKs stay held until each has a `breaking` PR of its own, so a person has to decide how they release.

A release PR must be up to date with its base branch to merge. So the plan job runs every hour as well as daily. On the hourly runs, it plans only `on-merge` SDKs and any SDK whose release PR in the open batch is behind its default branch, whatever that SDK's cadence. The rebuild runs through the same bump and publish jobs as the daily run, so the release notes include the new commit's changelog entries, and no SDK code runs in a job with a write token.

A rebuild dismisses the PR's approvals, so the publish job asks the people in `SDK_RELEASE_REVIEWERS` to review it again, and GitHub notifies them. The batch waits until the PR is approved again.

A check still running two hours after it started is treated as stuck. The land job lists it in the "SDK release needs a person" issue, because the batch can't merge until someone re-runs or cancels it.

An SDK that isn't due is only rebuilt at the batch's version. If rebuilding it would take it to another version, because its new commit needs a bigger bump or another SDK's changes move the run on, its PR stays behind until the SDK's cadence is next due. The alert issue below lists it. For an SDK with a `manual` cadence, that means a person has to start a manual run, leaving `repos` empty so the whole batch moves on together.

SDKs with different cadences can share a batch. For example, with `{"rust": "weekly"}`, Monday's run can put Go and Rust in one batch. Go's PR stays at that version on the following days, and the batch merges once Rust's PR is approved too.

Release PRs a person opens, such as one cut by hand, are left alone. They never join a batch and the train never tags them. If someone pushes a commit to one of the train's own release PRs, the train won't rebuild that PR over it: the publish job fails until the PR is closed or its branch is reset. The train also refuses to push to an existing `release/v<version>` branch unless one of its own open PRs uses it. That publish job fails, which raises the failed-run alert. If the train pushes a branch but can't open its PR, it deletes the branch so the next run isn't blocked.

### Alerts

Breaking changes and anything else the train can't settle wait for a person, and the train says so:

- While a release needs a person, the land job keeps one issue open here, titled "SDK release needs a person" and labelled `sdk-release-needs-a-person`. That covers a major release waiting to be merged, an SDK held back from a major release, a release PR with failing checks, a release PR left behind its default branch until its SDK is next due, and a merge or tag the train couldn't do. Each hourly run rewrites the issue only when the list changes, and closes it once nothing is left. A run whose plan job failed, or didn't plan every SDK, leaves the issue open. Waiting for an approval doesn't count, including after a rebuild.
- A failed run opens an issue labelled `red-lane:sdk-release-train` and `team:sdk`, through the scheduled run status workflow above. The next passing run closes it.
- Both post to Slack when the `SDK_ALERTS_SLACK_WEBHOOK_URL` secret holds an incoming webhook: the "needs a person" issue when it opens and closes, the red-lane issue as described above.

### Settings

| Variable | Use |
|---|---|
| `SDK_RELEASE_CADENCE` | `manual`, `on-merge`, `daily`, `weekly` (Mondays) or `monthly` (first Monday). Unset means `manual`. |
| `SDK_RELEASE_CADENCE_OVERRIDES` | Optional JSON giving some SDKs a different cadence, such as `{"rust": "weekly"}`. |
| `SDK_RELEASE_REVIEWERS` | Optional comma-separated GitHub logins to ask for review on new release PRs. The spec sync asks the same people to review its ready PRs. |

`on-merge` SDKs are checked every hour, not once a day. A manual run ignores the cadence and can name the SDKs to release in `repos`.

The SDK's bump script never shares a job with a write token, as Claude never does in the spec sync:

- The bump job has no `SMILE_GHA_BOT` key, no bundle key and no `GITHUB_TOKEN` permissions. It clones with a `SPEC_SYNC_READER` token in an earlier step (`smileid-sdk-rust` is private), then turns off root and Docker. The script runs as its own unprivileged user, `bumper`, with an empty environment and its own copy of the clone. That user can't read the job's processes or files, such as the reader key or the artifact upload token, and all its processes are killed before the next step. It uploads the patch encrypted to `BUNDLE_CERT`, because this repository's artifacts are public.
- The publish job holds `SMILE_GHA_BOT` (contents and pull requests write on that one SDK) and runs only `git`, `gh`, `tar` and `openssl`. It decrypts the bundle with `SPEC_SYNC_BUNDLE_KEY`, accepts only `meta.json` and `patch.diff`, and applies the patch to a fresh clone that nothing else has touched. It refuses a patch that changes `.github/` or `.gitmodules` (checking raw paths, so unusual characters can't hide one), and a bundle made against an older commit than the default branch. It takes the PR's changelog notes from its own clone, not from the bundle, and only the last state marker in a PR description counts.

The plan job reads with `SPEC_SYNC_READER`, and mints a `SMILE_GHA_BOT` token that can only read pull requests, just to learn the bot's name. The land job uses `SMILE_GHA_BOT` with contents and pull requests write. The train merges and tags only release PRs its bot opened: the state marker in a PR description isn't enough, because anyone who can edit the PR can write it. Merging needs an approval, as for any other PR: the bot has no bypass. Because the bot pushes the tags, not `GITHUB_TOKEN`, the SDKs' release workflows run.

## Merge safety

`merge-safety.yml` has no caller. An org ruleset with a "require workflow" rule runs it on every PR, pinned to a commit SHA from `main`. The ruleset is in evaluate mode, so GitHub runs the workflow but never blocks a merge on it.

It reads the PR's file list and commits through the API and never checks out PR code. It gives each PR one class:

| Class | When |
|---|---|
| `docs-only` | Every file is documentation: Markdown and other prose anywhere, or images directly under `docs/` |
| `tests-only` | Every file is a test, fixture or documentation |
| `deps-patch`, `deps-minor` | Dependabot opened it, every commit is authored by Dependabot and signed by GitHub, and it changes only manifests, lockfiles and workflow pins. The class is the largest update type |
| `deps-major` | As above, with a major update or an update with no stated type, such as a bump to a commit SHA |
| `ci-config` | It changes `.github/`, other CI files or CODEOWNERS, plus at most tests and documentation |
| `code` | Anything else, including dependency changes by a person, instructions for coding agents such as `AGENTS.md` or `.github/copilot-instructions.md`, MDX, which can run code when a docs site builds, and code under `docs/` |
| `unknown` | The file list could not be read in full |

A file that is renamed counts under its old and new paths, so moving code into `docs/` is still a code change. Fork PRs get the summary but no label, because their token is read-only.

The classes are a first cut. Their labels over a few weeks show which ones are safe to auto-merge. Anyone who can triage can change a label, so anything that acts on the class must read this job's result for the PR's head commit, not the label.

The workflow also runs on `merge_group`, so a repository that uses a merge queue can still merge once the ruleset is active. In a merge queue it only reports success: the PR was classified on its last push. Ruleset workflows run only on the default `pull_request` activity types, so a PR whose base branch changes keeps its old class until its next push.

## Releases

Callers pin each workflow to a full commit SHA from `main`, as we do for third-party actions. A change reaches a caller only when its SHA is updated. The internal distribution job updates the author and stale callers; deploy-status callers are updated by a PR in each repository. The `v1` branch is no longer updated.

Third-party actions inside these workflows are pinned to commit SHAs too. Keep this public repository free of credentials and private configuration.

## Check changes

Run `actionlint .github/workflows/*.yml`, `tests/deploy-status.sh` (needs `yq` and `xmllint`), `tests/merge-safety.sh` (needs `yq` and `jq`), `tests/scheduled-run-status.sh` (needs `yq` and `jq`), `python3 -m unittest discover -s tests` (the spec sync, drift check and release train tests) and `tests/spec-sync-state.sh`. The `Check workflows` workflow runs them on every PR. Before updating callers to a new commit, test it here. On a branch, change the pins in `pr-hygiene.yml` to that commit and run `Check shared PR workflows` manually from that branch with `dry-run` enabled. Author assignment runs on `pull_request`, from the PR's branch, so the PR that changes the pin checks it.
