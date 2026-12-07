import json
from functools import partial
from io import BytesIO
from unittest.mock import patch
from zipfile import ZipFile

import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import cache, github
from app.main import app

WORKFLOW_RUNS_URL = (
    "/repos/tiangolo/example/actions/workflows/test.yml/runs"
    "?branch=release%2Fstable&event=push&per_page=5"
)


def test_github_app_installation_token(monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY", pem.decode())
    monkeypatch.setenv("GITHUB_CLIENT_ID", "artifact-viewer")
    requests = []

    def github_api(request):
        requests.append((request.method, request.url.path))
        signed = request.headers["authorization"].removeprefix("Bearer ")
        jwt.decode(
            signed, key.public_key(), algorithms=["RS256"], issuer="artifact-viewer"
        )
        if request.method == "GET":
            return httpx2.Response(200, json={"id": 123})
        assert json.loads(request.content) == {
            "permissions": {"actions": "read"},
            "repositories": ["typer"],
        }
        return httpx2.Response(201, json={"token": "installation-token"})

    with httpx2.Client(
        base_url="https://api.github.com", transport=httpx2.MockTransport(github_api)
    ) as client:
        assert (
            github.installation_token(client=client, repository="fastapi/typer")
            == "installation-token"
        )
    assert requests == [
        ("GET", "/repos/fastapi/typer/installation"),
        ("POST", "/app/installations/123/access_tokens"),
    ]


@pytest.fixture
def upstream(monkeypatch):
    cache.artifacts.clear()
    artifact = {
        "id": 42,
        "name": "coverage-summary",
        "size_in_bytes": 3,
        "expired": False,
        "workflow_run": {"id": 12},
    }
    run = {"path": ".github/workflows/test.yml"}
    responses = {
        "/repos/tiangolo/example": httpx2.Response(
            200, json={"visibility": "public", "default_branch": "release/stable"}
        ),
        "/tiangolo/example/refs/heads/release/stable/.github/artifact-viewer.yml": httpx2.Response(
            200,
            text="workflows:\n  .github/workflows/test.yml: [coverage-html, coverage-summary]\n  .github/workflows/docs.yml: [site]",
        ),
        WORKFLOW_RUNS_URL: httpx2.Response(
            200, json={"workflow_runs": [workflow_run(12)]}
        ),
        "/repos/tiangolo/example/actions/runs/12/artifacts?name=coverage-summary": httpx2.Response(
            200, json={"artifacts": [artifact]}
        ),
        "/repos/tiangolo/example/actions/artifacts/42": httpx2.Response(
            200, json=artifact
        ),
        "/repos/tiangolo/example/actions/runs/12": httpx2.Response(200, json=run),
        "/repos/tiangolo/example/actions/artifacts/42/zip": httpx2.Response(
            302, headers={"Location": "https://storage.example/file"}
        ),
        "/file": httpx2.Response(200, content=b"zip"),
    }

    def handle(request):
        if request.url.host in {"storage.example", "raw.githubusercontent.com"}:
            assert "authorization" not in request.headers
        else:
            assert request.url.host == "api.github.com"
            assert request.headers["authorization"] == "Bearer test-token"
        return responses[request.url.raw_path.decode()]

    monkeypatch.setenv("ARTIFACT_VIEWER_TOKEN", "test-token")
    monkeypatch.setattr(
        httpx2, "Client", partial(httpx2.Client, transport=httpx2.MockTransport(handle))
    )
    return responses


def download_example():
    return github.download_artifact(
        repository="tiangolo/example",
        artifact_id=42,
        max_zip_bytes=github.DownloadSettings().max_zip_bytes,
    )


@pytest.mark.parametrize(
    ("field", "value", "status"),
    [
        ("name", "build", 404),
        ("expired", True, 410),
        ("size_in_bytes", 4, 413),
    ],
)
def test_artifact_metadata(*, upstream, monkeypatch, field, value, status):
    monkeypatch.setenv("MAX_ZIP_BYTES", "3")
    path = "/repos/tiangolo/example/actions/artifacts/42"
    upstream[path] = httpx2.Response(200, json={**upstream[path].json(), field: value})
    with pytest.raises(HTTPException) as exc:
        download_example()
    assert exc.value.status_code == status


@pytest.mark.parametrize(
    ("path", "response", "status"),
    [
        ("runs/12", httpx2.Response(200, json={"path": "other"}), 404),
        ("artifacts/42/zip", httpx2.Response(410), 410),
        ("artifacts/42/zip", httpx2.Response(302), 502),
    ],
)
def test_unavailable_artifact(*, upstream, path, response, status):
    upstream[f"/repos/tiangolo/example/actions/{path}"] = response
    with pytest.raises(HTTPException) as exc:
        download_example()
    assert exc.value.status_code == status


def test_download_size_limit(*, upstream, monkeypatch):
    monkeypatch.setenv("MAX_ZIP_BYTES", "3")
    assert download_example().getvalue() == b"zip"
    upstream["/file"] = httpx2.Response(200, content=b"too large")
    with pytest.raises(HTTPException) as exc:
        download_example()
    assert exc.value.status_code == 413


@pytest.mark.parametrize("visibility", ["private", "internal"])
def test_only_public_repositories(*, upstream, visibility):
    upstream.clear()
    upstream["/repos/tiangolo/example"] = httpx2.Response(
        200, json={"visibility": visibility}
    )
    with pytest.raises(HTTPException) as exc:
        download_example()
    assert exc.value.status_code == 404


def test_second_workflow_and_artifact(upstream):
    path = "/repos/tiangolo/example/actions"
    metadata = upstream[f"{path}/artifacts/42"].json()
    upstream[f"{path}/artifacts/42"] = httpx2.Response(
        200, json={**metadata, "name": "site"}
    )
    with pytest.raises(HTTPException) as exc:
        download_example()
    assert exc.value.status_code == 404
    upstream[f"{path}/runs/12"] = httpx2.Response(
        200, json={"path": ".github/workflows/docs.yml"}
    )
    assert download_example().getvalue() == b"zip"


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (httpx2.Response(404), 404),
        (httpx2.Response(200, text="workflows: ["), 422),
        (httpx2.Response(200, text="workflows: {test: not-a-list}"), 422),
        (
            httpx2.Response(
                200, content=b"x" * (github.MAX_PUBLICATION_FILE_BYTES + 1)
            ),
            422,
        ),
        (httpx2.Response(200, text="workflows: {}"), 404),
    ],
)
def test_config_errors(*, upstream, config, expected):
    upstream[
        "/tiangolo/example/refs/heads/release/stable/.github/artifact-viewer.yml"
    ] = config
    response = TestClient(app).get("/artifacts/tiangolo/example/42/")
    assert response.status_code == expected


@pytest.mark.parametrize(
    "path", ["/repos/tiangolo/example", "/repos/tiangolo/example/actions/artifacts/42"]
)
def test_missing_repository_or_artifact(*, upstream, path):
    upstream[path] = httpx2.Response(404)
    assert TestClient(app).get("/artifacts/tiangolo/example/42/").status_code == 404


def workflow_run(run_id):
    return {
        "id": run_id,
        "path": ".github/workflows/test.yml",
        "head_repository": {"id": 1},
        "repository": {"id": 1},
    }


def test_latest_published_push(upstream):
    api = "/repos/tiangolo/example/actions"
    upstream[WORKFLOW_RUNS_URL] = httpx2.Response(
        200,
        json={
            "workflow_runs": [
                workflow_run(16) | {"path": ".github/workflows/other.yml"},
                workflow_run(15) | {"head_repository": {"id": 2}},
                workflow_run(14),
                workflow_run(13),
                workflow_run(12) | {"conclusion": "failure"},
            ]
        },
    )
    artifact = {"name": "coverage-html", "id": 42, "expired": False}
    for run_id, artifacts in [
        (14, []),
        (13, [{**artifact, "expired": True}]),
        (12, [artifact]),
    ]:
        upstream[f"{api}/runs/{run_id}/artifacts?name=coverage-html"] = httpx2.Response(
            200,
            json={"artifacts": artifacts},
        )
    base = "/latest/Tiangolo/Example/test.yml/coverage-html/"
    client = TestClient(app, follow_redirects=False)
    for suffix in ["", "guide/", "files/a%20b%23c.html"]:
        response = client.get(base + suffix)
        assert response.status_code == 307
        assert (
            response.headers["location"] == "/artifacts/tiangolo/example/42/" + suffix
        )
    assert client.get(base + ".hidden").status_code == 404


def test_cached_coverage_summary(upstream):
    data = BytesIO()
    with ZipFile(data, "w") as archive:
        archive.writestr("summary.json", '{"coverage": 98.75}')
    upstream["/file"] = httpx2.Response(200, content=data.getvalue())

    client = TestClient(app)
    url = "/latest/tiangolo/example/test.yml/coverage-summary/summary.json"
    assert client.get(url).json() == {"coverage": 98.75}
    with patch.object(github, "github_client") as create_client:
        assert client.get(url).json() == {"coverage": 98.75}
        create_client.assert_not_called()

    cache.artifacts.expire(cache.artifacts.timer() + 300)
    upstream[WORKFLOW_RUNS_URL] = httpx2.Response(200, json={"workflow_runs": []})
    assert client.get(url).status_code == 404


def test_latest_unpublished_or_missing(upstream):
    client = TestClient(app, follow_redirects=False)
    assert client.get("/latest/tiangolo/example/test.yml/secret/").status_code == 404
    api = "/repos/tiangolo/example/actions"
    upstream[WORKFLOW_RUNS_URL] = httpx2.Response(
        200,
        headers={"Link": '<https://api.github.com/older>; rel="next"'},
        json={"workflow_runs": [workflow_run(i) for i in range(5)]},
    )
    for i in range(5):
        upstream[f"{api}/runs/{i}/artifacts?name=coverage-html"] = httpx2.Response(
            200, json={"artifacts": []}
        )
    assert (
        client.get("/latest/tiangolo/example/test.yml/coverage-html/").status_code
        == 404
    )
