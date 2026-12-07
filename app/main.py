from mimetypes import guess_file_type
from stat import S_ISLNK
from threading import Lock
from typing import Annotated
from urllib.parse import quote
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile
from zlib import error as ZlibError

import httpx2
from fastapi import Depends, FastAPI, HTTPException, Path, Response
from fastapi.responses import JSONResponse, RedirectResponse

from app.cache import Archive, cached_artifact
from app.github import DownloadSettings, download_artifact, latest_artifact_id

app = FastAPI(title="Artifact Viewer", openapi_url=None)

ZIP_CENTRAL_DIRECTORY_SIGNATURE = b"PK\x01\x02"
ARTIFACT_HEADERS = {
    "Cache-Control": "public, max-age=300, s-maxage=3600",
    "Content-Security-Policy": (
        "sandbox allow-scripts allow-same-origin; default-src 'none'; "
        "script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; font-src 'self'; connect-src 'self'; "
        "worker-src 'none'; base-uri 'none'; "
        "form-action 'none'; frame-ancestors 'none'"
    ),
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}

# Limit simultaneous ZIP downloads on a memory-limited worker.
_lock = Lock()


@cached_artifact(key=lambda *, repository, artifact_id, **_: (repository, artifact_id))
def get_artifact(
    *, repository: str, artifact_id: int, settings: DownloadSettings
) -> Archive:
    with _lock:
        data = download_artifact(
            repository=repository,
            artifact_id=artifact_id,
            max_zip_bytes=settings.max_zip_bytes,
        )
        # Bound the number of central directory records before ZipFile builds its index.
        raw = data.getvalue()
        if raw.count(ZIP_CENTRAL_DIRECTORY_SIGNATURE) > settings.max_zip_entries:
            raise HTTPException(413, "Artifact has too many files")
        return Archive(file=ZipFile(data), size=len(raw))


def repository_name(
    *,
    owner: Annotated[str, Path(pattern=r"^[A-Za-z0-9_-]+$")],
    repo: Annotated[str, Path(pattern=r"^\.*[A-Za-z0-9_-][A-Za-z0-9._-]*$")],
) -> str:
    return f"{owner}/{repo}".lower()


@app.exception_handler(httpx2.HTTPError)
async def github_error(request, exc: httpx2.HTTPError):
    if isinstance(exc, httpx2.HTTPStatusError) and exc.response.status_code == 404:
        return JSONResponse({"detail": "Artifact not found"}, status_code=404)
    return JSONResponse(
        {"detail": "Could not fetch artifact from GitHub"}, status_code=502
    )


@app.get("/health")
def health():
    return {"status": "ok"}


def member_name(filename: str) -> str:
    if not filename or filename.endswith("/"):
        filename += "index.html"
    if (
        "\\" in filename
        or not filename.isprintable()
        or any(not part or part.startswith(".") for part in filename.split("/"))
    ):
        raise HTTPException(404, "File not found")
    return filename


@app.get(
    "/latest/{owner}/{repo}/{workflow}/{name}/{filename:path}",
    dependencies=[Depends(member_name)],
)
def latest(
    *,
    repository: Annotated[str, Depends(repository_name)],
    workflow: str,
    name: str,
    filename: str,
) -> RedirectResponse:
    artifact_id = latest_artifact_id(
        repository=repository, workflow=workflow, name=name
    )
    return RedirectResponse(
        f"/artifacts/{repository}/{artifact_id}/{quote(filename)}",
        headers={"Cache-Control": "public, max-age=60"},
    )


@app.get("/artifacts/{owner}/{repo}/{artifact_id}/{filename:path}")
def artifact_file(
    *,
    repository: Annotated[str, Depends(repository_name)],
    artifact_id: Annotated[int, Path(gt=0, le=2**63 - 1)],
    filename: Annotated[str, Depends(member_name)],
) -> Response:
    settings = DownloadSettings()
    try:
        archive = get_artifact(
            repository=repository, artifact_id=artifact_id, settings=settings
        ).file
        try:
            member = archive.getinfo(filename)
        except KeyError:
            if f"{filename}/index.html" in archive.namelist():
                directory = quote(filename.rsplit("/", 1)[-1], safe="")
                return RedirectResponse(f"./{directory}/")
            raise HTTPException(404, "File not found") from None
        if S_ISLNK(member.external_attr >> 16) or member.compress_type not in (
            ZIP_STORED,
            ZIP_DEFLATED,
        ):
            raise HTTPException(404, "Unsupported artifact file")
        if member.file_size > settings.max_file_bytes:
            raise HTTPException(413, "Artifact file is too large")
        with archive.open(member) as source:
            content = source.read(member.file_size)
    except BadZipFile, ZlibError, RuntimeError, EOFError:
        raise HTTPException(502, "Invalid artifact archive") from None
    media_type, encoding = guess_file_type(filename)
    if media_type is None or encoding:
        media_type = "application/octet-stream"
    return Response(content, media_type=media_type, headers=ARTIFACT_HEADERS)
