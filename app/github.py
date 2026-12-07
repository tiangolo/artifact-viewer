import os
from datetime import UTC, datetime, timedelta
from io import BytesIO
from urllib.parse import quote

import httpx2
import jwt
import yaml
from fastapi import HTTPException
from pydantic import BaseModel, Field, PositiveInt, SecretStr, ValidationError
from pydantic_settings import BaseSettings

from app.cache import cached_artifact

PUBLICATION_FILE = ".github/artifact-viewer.yml"
MAX_PUBLICATION_FILE_BYTES = 64 * 1024
LATEST_RUN_LIMIT = 5


class Publications(BaseModel):
    workflows: dict[str, list[str]]


class DownloadSettings(BaseSettings):
    max_zip_bytes: PositiveInt = 64 * 1024 * 1024
    max_file_bytes: PositiveInt = 32 * 1024 * 1024
    max_zip_entries: PositiveInt = 5_000


class GitHubAppSettings(BaseSettings):
    github_client_id: str = Field(min_length=1)
    github_app_private_key: SecretStr = Field(min_length=1)


def download_file(
    *, client: httpx2.Client, url: str, max_bytes: int, too_large: HTTPException
) -> BytesIO:
    with client.stream("GET", url) as response:
        response.raise_for_status()
        data = BytesIO()
        for chunk in response.iter_bytes(chunk_size=64 * 1024):
            if data.tell() + len(chunk) > max_bytes:
                raise too_large
            data.write(chunk)
    data.seek(0)
    return data


def read_publications(
    *, client: httpx2.Client, repository: str, default_branch: str
) -> Publications:
    # Read the public default branch, independently of the workflow run or PR.
    branch = quote(default_branch)
    url = f"https://raw.githubusercontent.com/{repository}/refs/heads/{branch}/{PUBLICATION_FILE}"
    content = download_file(
        client=client,
        url=url,
        max_bytes=MAX_PUBLICATION_FILE_BYTES,
        too_large=HTTPException(
            422, f"{PUBLICATION_FILE} exceeds {MAX_PUBLICATION_FILE_BYTES // 1024} KiB"
        ),
    )
    try:
        return Publications.model_validate(yaml.safe_load(content))
    except yaml.YAMLError, ValidationError, RecursionError:
        raise HTTPException(422, f"Invalid {PUBLICATION_FILE}") from None


def installation_token(*, client: httpx2.Client, repository: str) -> str:
    settings = GitHubAppSettings()
    now = datetime.now(UTC)
    app_jwt = jwt.encode(
        {
            "iat": now - timedelta(seconds=60),
            "exp": now + timedelta(minutes=9),
            "iss": settings.github_client_id,
        },
        settings.github_app_private_key.get_secret_value(),
        algorithm="RS256",
    )
    headers = {"Authorization": f"Bearer {app_jwt}"}
    installation = client.get(f"/repos/{repository}/installation", headers=headers)
    installation_id = installation.raise_for_status().json()["id"]
    response = client.post(
        f"/app/installations/{installation_id}/access_tokens",
        headers=headers,
        json={
            "repositories": [repository.split("/")[1]],
            "permissions": {"actions": "read"},
        },
    )
    return response.raise_for_status().json()["token"]


def github_client() -> httpx2.Client:
    return httpx2.Client(
        base_url="https://api.github.com",
        headers={"X-GitHub-Api-Version": "2026-03-10"},
        timeout=30,
    )


def repository_headers(*, client: httpx2.Client, repository: str) -> dict[str, str]:
    token = os.environ.get("ARTIFACT_VIEWER_TOKEN") or installation_token(
        client=client, repository=repository
    )
    return {"Authorization": f"Bearer {token}"}


def public_default_branch(
    *, client: httpx2.Client, repository: str, headers: dict[str, str]
) -> str:
    repo = client.get(f"/repos/{repository}", headers=headers).raise_for_status().json()
    if repo["visibility"] != "public":
        raise HTTPException(404, "Artifact not found")
    return repo["default_branch"]


@cached_artifact()
def latest_artifact_id(*, repository: str, workflow: str, name: str) -> int:
    path = f".github/workflows/{workflow}"
    with github_client() as client:
        headers = repository_headers(client=client, repository=repository)
        branch = public_default_branch(
            client=client, repository=repository, headers=headers
        )
        publications = read_publications(
            client=client, repository=repository, default_branch=branch
        )
        if name not in publications.workflows.get(path, []):
            raise HTTPException(404, "Artifact not published")

        api = f"/repos/{repository}/actions"
        runs = client.get(
            f"{api}/workflows/{quote(workflow, safe='')}/runs",
            headers=headers,
            params={"branch": branch, "event": "push", "per_page": LATEST_RUN_LIMIT},
        ).raise_for_status()
        for run in runs.json()["workflow_runs"]:
            if (
                run["path"] != path
                or run["head_repository"]["id"] != run["repository"]["id"]
            ):
                continue
            artifacts = client.get(
                f"{api}/runs/{run['id']}/artifacts",
                headers=headers,
                params={"name": name},
            ).raise_for_status()
            for artifact in artifacts.json()["artifacts"]:
                if artifact["name"] == name and not artifact["expired"]:
                    return artifact["id"]
        raise HTTPException(404, "No published artifact in recent default-branch runs")


def download_artifact(
    *, repository: str, artifact_id: int, max_zip_bytes: int
) -> BytesIO:
    with github_client() as client:
        headers = repository_headers(client=client, repository=repository)
        branch = public_default_branch(
            client=client, repository=repository, headers=headers
        )
        publications = read_publications(
            client=client, repository=repository, default_branch=branch
        )
        repo_path = f"/repos/{repository}"
        path = f"{repo_path}/actions/artifacts/{artifact_id}"
        artifact = client.get(path, headers=headers).raise_for_status().json()
        run_id = artifact["workflow_run"]["id"]
        run = client.get(f"{repo_path}/actions/runs/{run_id}", headers=headers)
        workflow_path = run.raise_for_status().json()["path"]
        if artifact["name"] not in publications.workflows.get(workflow_path, []):
            raise HTTPException(404, "Artifact not found")
        if artifact["expired"]:
            raise HTTPException(410, "Artifact expired")
        too_large = HTTPException(413, "Artifact is too large")
        if artifact["size_in_bytes"] > max_zip_bytes:
            raise too_large

        redirect = client.get(f"{path}/zip", headers=headers)
        if redirect.status_code == 410:
            raise HTTPException(410, "Artifact expired")
        location = redirect.headers.get("location", "")
        if redirect.status_code != 302 or not location.startswith("https://"):
            raise HTTPException(502, "GitHub did not return a download URL")
        # GitHub's signed download URL needs no Authorization header.
        return download_file(
            client=client, url=location, max_bytes=max_zip_bytes, too_large=too_large
        )
