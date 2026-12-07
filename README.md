# Artifact Viewer

A GitHub App for browsing coverage reports, documentation previews, and other GitHub Actions artifacts from public repositories.

## Publish an artifact

[Install Artifact Viewer](https://github.com/apps/artifact-viewer/installations/new) on your repository. In `.github/artifact-viewer.yml` on the default branch, list the artifacts each workflow can publish.

```yaml
workflows:
  .github/workflows/test.yml:
    - coverage-html
    - coverage-summary
```

Matching artifacts are public, including uploads from fork pull requests. Use the `artifact-id` output from `actions/upload-artifact` to link to a specific upload.

```text
https://artifact-viewer.fastapicloud.dev/artifacts/<owner>/<repo>/<artifact-id>/
https://artifact-viewer.fastapicloud.dev/latest/<owner>/<repo>/<workflow-file>/<artifact-name>/
```

`/latest/` searches the workflow's five newest push runs on the default branch, including failed runs. It caches the first unexpired match for five minutes and redirects to it, or returns 404 if there is no match. Both URLs open `index.html` unless you append a file path.

## Coverage

Generate the HTML report and percentage in the same job.

```sh
coverage html --fail-under=0
total=$(coverage report --format=total --precision=2 --fail-under=0)
printf '{"coverage": %s}\n' "$total" > summary.json
```

Upload `htmlcov/` as `coverage-html` and `summary.json` as `coverage-summary` before enforcing your coverage threshold so failing runs still have reports.

### README badge

Replace `OWNER/REPO` and `test.yml` with your repository and workflow filename. The Shields.io badge reads the percentage from `summary.json` and links to the HTML report.

```markdown
[![Coverage](https://img.shields.io/badge/dynamic/json?url=https://artifact-viewer.fastapicloud.dev/latest/OWNER/REPO/test.yml/coverage-summary/summary.json&query=$.coverage&label=coverage&suffix=%25)](https://artifact-viewer.fastapicloud.dev/latest/OWNER/REPO/test.yml/coverage-html/)
```

### PR status

Add this workflow to the default branch to post the coverage job's result, percentage, and report link on the PR. Replace `Test` with your test workflow's name.

```yaml
name: Coverage status
on:
  workflow_run:
    workflows: [Test]
    types: [completed]

permissions: {}

jobs:
  report:
    if: github.event.workflow_run.event == 'pull_request'
    runs-on: ubuntu-latest
    permissions:
      actions: read
      statuses: write
    steps:
      - uses: tiangolo/artifact-viewer@<commit-sha>
```

For a different workflow path, coverage job, or viewer URL, see the [action inputs and defaults](action.yml).

## Self-host

Create a GitHub App with read-only Actions access and webhooks disabled. Set `GITHUB_CLIENT_ID` to its client ID and store the full PEM private key in the `GITHUB_APP_PRIVATE_KEY` secret.

Deploy to FastAPI Cloud with `uv run fastapi deploy`. Use a dedicated hostname without login cookies because artifacts can run JavaScript from forks.

To run locally, sign in with the GitHub CLI first.

```sh
ARTIFACT_VIEWER_TOKEN="$(gh auth token)" uv run fastapi dev
```

## License

This project is licensed under the terms of the MIT license.
