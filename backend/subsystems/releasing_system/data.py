"""Read release artifacts from the configured release storage."""

from __future__ import annotations

import http.client
from collections.abc import Callable, Iterator
from urllib.parse import quote, unquote, urlsplit

from infra.flow_upload import DEFAULT_BUCKET, DEFAULT_REGION

CLI_COS_FOLDER = "flops-cli"


def open_cli_archive(url: str, version: str, filename: str) -> tuple[int, Iterator[bytes], Callable[[], None]]:
    target = urlsplit(url)
    host = f"{DEFAULT_BUCKET}.cos.{DEFAULT_REGION}.myqcloud.com"
    parts = unquote(target.path).split("/")[1:]
    expected = ([CLI_COS_FOLDER, version, filename], [CLI_COS_FOLDER, filename])
    if (
        target.scheme != "https" or target.netloc != host
        or target.query or target.fragment or parts not in expected
        or any(part in ("", ".", "..") or "\\" in part for part in parts)
    ):
        raise OSError("CLI archive is unavailable on the relay")
    connection = http.client.HTTPSConnection(host, timeout=30)
    try:
        connection.request("GET", quote(target.path, safe="/%"))
        upstream = connection.getresponse()
        length = upstream.getheader("Content-Length")
        if upstream.status != 200 or length is None or not length.isdecimal() or int(length) <= 0:
            raise OSError("Unexpected COS archive response")
    except (OSError, http.client.HTTPException) as exc:
        connection.close()
        raise OSError("Could not retrieve CLI archive from storage") from exc

    size = int(length)

    def close() -> None:
        upstream.close()
        connection.close()

    def chunks() -> Iterator[bytes]:
        remaining = size
        try:
            while remaining:
                chunk = upstream.read(min(256 * 1024, remaining))
                if not chunk:
                    raise OSError("CLI archive ended early")
                remaining -= len(chunk)
                yield chunk
        finally:
            close()

    return size, chunks(), close
