# Plan — the pages deployment cancels CI, and the publish gate then skips the release

**Status: source-bound on `095c469ff`.** The GitHub workflows only; nothing under `src/` or
`scripts/` changes, so `invoke downstream` is not part of the gate.

## The defect

**Now.** `ci.yml` job `primary-build` (tests + Allure report pushed to `gh-pages`) and
`docs.yml` job `deploy` share `concurrency: group: github-pages`. On a push both queue; GitHub
cancels the older pending job in a concurrency group, so `primary-build` is cancelled seconds
after it starts. The run's conclusion becomes `cancelled` although every test job passed, and
`pip_publish.yml` — whose publish job requires `workflow_run.conclusion == 'success'` — skips
the release. v1.10.2 (run `34960328603`) and v1.10.4 are missing from PyPI for this reason.

**Do.** Keep serializing writes to `gh-pages`, but never inside a job the release gate's
conclusion depends on:
- `primary-build` keeps running the tests with the Allure results, and no longer carries the
  `github-pages` concurrency group;
- the Allure report generation and the `gh-pages` push move to a separate workflow triggered by
  `workflow_run` of `CI` (the same shape as `pip_publish.yml`, checking out
  `workflow_run.head_sha`, downloading the results uploaded as an artifact by `primary-build`),
  and that workflow carries the `github-pages` group;
- a cancelled or failed report deployment affects neither CI's conclusion nor the publish.

## The hosts — read, not edited

Checked 2026-10-16. All three hosts put `ci.yml` and `docs.yml` in the same `github-pages`
group. dinary's and echo-words' `pip_publish.yml` publish on a version tag without reading CI's
conclusion, so a cancelled run does not skip their release (and a failed one does not stop it).
lexiflux's `dockerhub.yml` requires `conclusion == 'success'`, so its image push has the same
skip. This plan does not edit those repos; the handover repeats this for their maintainers.

## Tests

New `tests/test_workflows.py`, failing before the fix: load both workflow files with PyYAML
(already a direct dependency) and assert that no job of `ci.yml` carries a concurrency group,
that the report workflow is triggered by `workflow_run` of `CI` and carries `github-pages`, and
that `primary-build` uploads the Allure results artifact.

## Gate

`. ./activate.sh`, `invoke pre`, `invoke test` (both passes). GitHub Actions cannot be run
locally: validate the YAML and state in the handover what is unverified — the first tagged
release after the change is the real check. No version bump, no commit.

## Handover

- **CI and report deployment.** `primary-build` runs pytest with Allure and uploads
  its results on non-cancelled pushes, including failed tests. The upload is best
  effort. The report workflow runs after CI completes, uses the triggering commit
  and run's artifact, and shares the `github-pages` concurrency group with docs.
  The deployment accepts artifacts from pushes to this repository. A failure
  loading the Pages branch stops the report deployment to protect existing history.
- **Report history.** Allure uses a per-workflow run number for report directories.
  New reports use `builds/tests/runs` to avoid collisions with existing reports.
  The first deployment seeds its trend history from the existing site and the
  original report landing page points to the latest report. The Pages action
  moved to v4 after workflow lint flagged v3's retired runner runtime.
- **Hosts.** A read of each host's default-branch workflows confirmed that all
  three still share `github-pages` between CI and docs. The dinary and echo-words
  publishers now trigger on CI completion and check for a semver tag. They can
  publish after a failed or cancelled run because their publish conditions use
  only the tag check. Lexiflux's Docker Hub workflow requires successful CI,
  so a Pages collision can still suppress an image release there. Host changes
  are outside this plan.
- **Local gate.** `invoke pre` passed. `invoke test` passed with 2,031 tests on
  the native clock and 1,540 on the coarse clock with 491 Docker cases deselected.
  Both passes had zero failures, errors, or skips. The regression tests failed
  before the fix and passed afterward. `actionlint` passed on all workflows.
  Smoke checks covered Allure result generation, report history seeding, and the
  report landing page. The plan's workflow-only scope excludes `invoke downstream`.
- **GitHub verification.** The working tree requires a GitHub Actions run to
  verify artifact transfer and the Pages push. The first tagged release after
  the change will verify PyPI publishing against the independent CI conclusion.
