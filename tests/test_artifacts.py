from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from stat import S_IFLNK
from threading import Barrier
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import httpx2
import pytest
from fastapi.testclient import TestClient

from app import cache, main

client = TestClient(main.app)


@pytest.fixture
def downloads(monkeypatch):
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        archive.writestr("index.html", "Coverage report")
        archive.writestr("style.css", "body {}")
        archive.writestr(
            "guide/index.html", '<link rel="stylesheet" href="../assets/site.min.css">'
        )
        archive.writestr("assets/site.min.css", "p {}")
        archive.writestr("search/index.json", '{"version": 1}')
        archive.writestr("results", b"\x00\xff")
        archive.writestr("guide/.private.txt", "hidden")
        link = ZipInfo("link.html")
        link.external_attr = (S_IFLNK | 0o777) << 16
        archive.writestr(link, "index.html")
    calls = []

    def download(*, repository, artifact_id, max_zip_bytes):
        calls.append((repository, artifact_id))
        return BytesIO(buffer.getvalue())

    monkeypatch.setattr(main, "download_artifact", download)
    cache.artifacts.clear()
    return calls


def test_health():
    assert client.get("/health").json() == {"status": "ok"}


def test_artifact_navigation_and_cache(downloads):
    response = client.get("/artifacts/fastapi/fastapi/42/")
    assert response.text == "Coverage report"
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "public, max-age=300, s-maxage=3600"
    assert "worker-src 'none'" in response.headers["content-security-policy"]
    assert response.headers["x-content-type-options"] == "nosniff"
    css = client.get("/artifacts/fastapi/fastapi/42/style.css")
    assert css.text == "body {}"
    assert css.headers["content-type"].startswith("text/css")
    assert downloads == [("fastapi/fastapi", 42)]
    cache.artifacts.expire(cache.artifacts.timer() + 300)
    assert client.get("/artifacts/fastapi/fastapi/42/index.html").status_code == 200
    assert client.get("/artifacts/fastapi/fastapi/43/").status_code == 200
    assert downloads == [
        ("fastapi/fastapi", 42),
        ("fastapi/fastapi", 42),
        ("fastapi/fastapi", 43),
    ]


@pytest.mark.parametrize(
    "filename",
    ["missing.html", "link.html", ".gitignore", "sub/file.html", "guide/.private.txt"],
)
def test_only_public_artifact_files(*, downloads, filename):
    response = client.get(f"/artifacts/fastapi/fastapi/42/{filename}")
    assert response.status_code == 404


def test_file_size_limit(*, downloads, monkeypatch):
    monkeypatch.setenv("MAX_FILE_BYTES", str(len("body {}")))
    base = "/artifacts/fastapi/fastapi/42/"
    assert client.get(base + "style.css").status_code == 200
    assert client.get(base).status_code == 413


def test_zip_entry_limit(*, downloads, monkeypatch):
    monkeypatch.setenv("MAX_ZIP_ENTRIES", "1")
    url = "/artifacts/fastapi/fastapi/42/"
    assert client.get(url).status_code == 413
    monkeypatch.delenv("MAX_ZIP_ENTRIES")
    assert client.get(url).status_code == 200


def test_invalid_archive(*, downloads, monkeypatch):
    monkeypatch.setattr(main, "download_artifact", lambda **_: BytesIO(b"invalid"))
    assert client.get("/artifacts/fastapi/fastapi/43/").status_code == 502


def test_transient_failure_is_retried(*, downloads, monkeypatch):
    def unavailable(**_):
        raise httpx2.ReadTimeout("timeout")

    with monkeypatch.context() as patch:
        patch.setattr(main, "download_artifact", unavailable)
        response = client.get("/artifacts/fastapi/fastapi/42/")
        assert response.status_code == 502
    assert client.get("/artifacts/fastapi/fastapi/42/").status_code == 200


def test_repository_cache_key(downloads):
    for repository in ["fastapi/typer", "tiangolo/typer", "FastAPI/Typer"]:
        assert client.get(f"/artifacts/{repository}/42/").status_code == 200
    assert downloads == [("fastapi/typer", 42), ("tiangolo/typer", 42)]


def test_concurrent_archive_misses_share_one_download(downloads):
    ready = Barrier(2)

    def request_file(filename):
        ready.wait(timeout=5)
        return client.get(f"/artifacts/fastapi/typer/42/{filename}").status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(request_file, ["index.html", "style.css"])) == [200, 200]
    assert downloads == [("fastapi/typer", 42)]


def test_static_site_artifact(downloads):
    base = "/artifacts/tiangolo/example/42/"
    page = client.get(base + "guide")
    assert page.status_code == 200
    assert page.url.path == base + "guide/"
    assert "../assets/site.min.css" in page.text
    assert client.get(base + "assets/site.min.css").text == "p {}"
    assert client.get(base + "search/index.json").json() == {"version": 1}
    binary = client.get(base + "results")
    assert binary.content == b"\x00\xff"
    assert binary.headers["content-type"] == "application/octet-stream"
