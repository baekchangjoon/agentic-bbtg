"""One read-only HTTP request to the SUT from the build container.

``run_probe`` runs a single ``curl`` through the build runner and returns the
status, headers and the first :data:`MAX_BODY_CHARS` characters of the body.

The request is built here from checked parts (method ``GET`` or ``HEAD``, a
path that starts with one ``/``, header names from :data:`ALLOWED_HEADERS`,
values without line breaks) and handed over as an argument list; nothing goes
through a shell. Bad parts raise ``ValueError`` before any command runs.

A header or query parameter must not turn the read into something else: many
frameworks take the method from ``X-HTTP-Method-Override`` and the like or
from a ``_method`` parameter, and ``Host``, ``Content-Length`` or
``Transfer-Encoding`` change where a request goes or where it ends. So only
the listed header names are sent, each once, and a query is refused when the
name of any of its parameters contains ``method``: the name is percent-decoded
until it no longer changes (at most :data:`MAX_DECODE_ROUNDS` times; a name
that still changes after that is refused as well) and compared in lower case.
``_method``, ``.method``, ``_method[x]``, ``httpMethod`` and
``X-HTTP-Method-Override`` as a parameter are all refused, and so is an
ordinary ``my_method``; a value that says ``method`` and a path segment named
``method`` are not.

The build runner keeps only the last 4000 characters of a command's output, so
a long body would push the status line out. curl therefore writes the response
(``-i``: header blocks, then body) to a file in the build root, which is the
runner's working directory and is mounted from this machine; the file is read
here, up to :data:`MAX_READ_BYTES`, and removed. curl has no reliable byte cap
for a streamed body, so ``--max-filesize`` and ``--max-time`` bound what one
probe can write.
"""

from __future__ import annotations

import math
import os
import re
import stat
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import unquote_plus

MAX_BODY_CHARS = 4000
MAX_READ_BYTES = 256 * 1024
MAX_FILE_BYTES = 1024 * 1024
RUNNER_MARGIN_SEC = 10.0
METHODS = ("GET", "HEAD")
CURL_FILESIZE_EXCEEDED = 63
# The only header names a probe may send, compared without regard to case.
ALLOWED_HEADERS = ("accept", "accept-language", "accept-encoding", "authorization", "cookie",
                   "if-none-match", "if-modified-since", "user-agent", "x-request-id",
                   "x-correlation-id", "x-api-key")
# A query parameter whose decoded, lower-cased name contains this is refused.
METHOD_OVERRIDE_MARK = "method"
MAX_DECODE_ROUNDS = 3

_BASE_URL = re.compile(r"http://[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?:[0-9]{1,5}")
_PATH = re.compile(r"/(?!/)[\x21-\x5b\x5d-\x7e]*")  # printable ASCII, no space or backslash
_HEADER_NAME = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+")
_HEADER_VALUE = re.compile(r"[^\x00-\x08\x0a-\x1f\x7f]*")
_STATUS_LINE = re.compile(rb"HTTP/[0-9](?:\.[0-9])? ([0-9]{3})(?: [^\r\n]*)?")
_BLANK_LINE = re.compile(rb"\r?\n\r?\n")
_LINE_END = re.compile(rb"\r?\n")
_QUERY_SEPARATOR = re.compile(r"[&;]")
_READ_FLAGS = (os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
               | getattr(os, "O_NONBLOCK", 0))


class ProbeError(Exception):
    """The request got no usable HTTP response (connection refused, timeout,
    no SUT). A response with an error status is not a ``ProbeError``."""


@dataclass(frozen=True)
class ProbeResponse:
    """``headers``: lower-case names, repeated headers joined with ``", "``.
    ``body``: at most :data:`MAX_BODY_CHARS` characters, decoded as UTF-8."""

    status: int
    headers: dict[str, str] = field(default_factory=dict)
    body: str = ""


def check_request(method: Any, path: Any, headers: Any, timeout: Any) -> None:
    """Raise ``ValueError`` unless the parts make a plain read-only request."""
    if method not in METHODS:
        raise ValueError(f"probe method must be GET or HEAD, not {str(method)[:20]!r}")
    if not isinstance(path, str) or not _PATH.fullmatch(path):
        raise ValueError("probe path must start with a single '/' and hold only printable "
                         f"ASCII without spaces or backslashes: {str(path)[:80]!r}")
    problem = _query_problem(path)
    if problem is not None:
        raise ValueError(problem)
    if not isinstance(headers, Mapping):
        raise ValueError("probe headers must be a mapping of names to values")
    seen: set[str] = set()
    for name, value in headers.items():
        if not isinstance(name, str) or not _HEADER_NAME.fullmatch(name):
            raise ValueError(f"bad probe header name: {str(name)[:80]!r}")
        lowered = name.lower()
        if lowered not in ALLOWED_HEADERS:
            raise ValueError(f"probe header {name[:80]} is not allowed; "
                             f"allowed: {', '.join(ALLOWED_HEADERS)}")
        if lowered in seen:
            raise ValueError(f"probe header {name[:80]} is given more than once")
        seen.add(lowered)
        if not isinstance(value, str) or not _HEADER_VALUE.fullmatch(value):
            raise ValueError(f"bad value for probe header {name}")
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout) or timeout <= 0):
        raise ValueError(f"probe timeout must be a positive number of seconds: {timeout!r}")


def _query_problem(path: str) -> str | None:
    """Why the query of ``path`` is refused, or None: a parameter whose name
    contains ``method`` once it is percent-decoded and lower-cased, or whose
    name is still encoded after :data:`MAX_DECODE_ROUNDS` rounds of decoding."""
    query = path.partition("#")[0].partition("?")[2]
    for part in _QUERY_SEPARATOR.split(query):
        # Decoded whole: an encoded "=" must not hide the rest of the name.
        # What follows a real "=" is the value and is not looked at.
        name = part.partition("=")[0]
        for _ in range(MAX_DECODE_ROUNDS):
            decoded = unquote_plus(name)
            if decoded == name:
                break
            name = decoded
        if METHOD_OVERRIDE_MARK in name.lower():
            return (f"probe path must not have a query parameter whose name contains "
                    f"{METHOD_OVERRIDE_MARK!r} (a method override)")
        if unquote_plus(name) != name:
            return ("probe path has a query parameter name that is percent-encoded more than "
                    f"{MAX_DECODE_ROUNDS} times")
    return None


def curl_argv(base_url: str, method: str, path: str, headers: Mapping[str, str],
              timeout: float, output: str) -> list[str]:
    """The curl command for one request; ``output`` is the capture file, relative
    to the runner's working directory. Raises ``ValueError`` on bad parts."""
    if not isinstance(base_url, str) or not _BASE_URL.fullmatch(base_url):
        raise ValueError(f"probe base URL must be http://<host>:<port>: {str(base_url)[:80]!r}")
    check_request(method, path, headers, timeout)
    argv = ["curl", "-sS", "-i", "--globoff", "--noproxy", "*", "--max-time", f"{timeout:g}",
            "--max-filesize", str(MAX_FILE_BYTES), "-o", output]
    # -X HEAD would make curl wait for a body that never comes.
    argv += ["--head"] if method == "HEAD" else ["-X", method]
    for name, value in headers.items():
        # "Name:" would remove the header; "Name;" sends it empty.
        argv += ["-H", f"{name}: {value}" if value.strip() else f"{name};"]
    return [*argv, base_url + path]


def parse_http_response(raw: bytes | str) -> ProbeResponse:
    """Parse ``curl -i`` output: header blocks, a blank line, the body.

    Interim (1xx) blocks are skipped and the last block before the body is
    used. Line ends may be CRLF or LF. Raises ``ProbeError`` when the text does
    not start with an HTTP status line.
    """
    rest = raw.encode("utf-8", "surrogatepass") if isinstance(raw, str) else bytes(raw)
    while True:
        blank = _BLANK_LINE.search(rest)
        if blank is None:  # headers only, without the closing blank line
            head, body = rest.rstrip(b"\r\n"), b""
        else:
            head, body = rest[:blank.start()], rest[blank.end():]
        lines = _LINE_END.split(head)
        status_line = _STATUS_LINE.fullmatch(lines[0])
        if status_line is None:
            raise ProbeError(f"not an HTTP response: {lines[0][:80].decode('latin-1')!r}")
        status = int(status_line.group(1))
        if status < 100:
            raise ProbeError(f"not an HTTP status: {status}")
        if status < 200 and _STATUS_LINE.match(body):
            rest = body
            continue
        return ProbeResponse(status, _headers(lines[1:]),
                             body.decode("utf-8", "replace")[:MAX_BODY_CHARS])


def _headers(lines: list[bytes]) -> dict[str, str]:
    out: dict[str, str] = {}
    last: str | None = None
    for line in lines:
        text = line.decode("latin-1")
        if text[:1] in (" ", "\t") and last is not None:  # folded continuation
            out[last] = f"{out[last]} {text.strip()}"
            continue
        name, sep, value = text.partition(":")
        name = name.strip().lower()
        if not sep or not name:
            continue
        value = value.strip()
        out[name] = f"{out[name]}, {value}" if name in out else value
        last = name
    return out


def _read_capture(path: Path) -> bytes | None:
    """The first :data:`MAX_READ_BYTES` of the capture file; None when curl wrote
    none. The file comes from the build container, so links are not followed."""
    try:
        fd = os.open(path, _READ_FLAGS)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ProbeError(f"probe output is not readable: {exc.strerror}") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ProbeError("probe output is not a regular file")
        chunks, left = [], MAX_READ_BYTES
        while left > 0:
            chunk = os.read(fd, left)
            if not chunk:
                break
            chunks.append(chunk)
            left -= len(chunk)
        return b"".join(chunks)
    except OSError as exc:
        raise ProbeError(f"probe output is not readable: {exc.strerror}") from exc
    finally:
        os.close(fd)


def run_probe(runner: Any, workdir: Path, base_url: str, method: str, path: str,
              headers: Mapping[str, str], timeout: float) -> ProbeResponse:
    """Send one request with curl through ``runner`` (a build runner whose
    working directory is ``workdir``) and return the response.

    Raises ``ValueError`` for bad parts (no command runs) and ``ProbeError``
    when there is no HTTP response.
    """
    name = f".probe-{uuid.uuid4().hex}.http"
    argv = curl_argv(base_url, method, path, headers, timeout, name)
    capture = Path(workdir) / name
    try:
        res = runner.run(argv, float(timeout) + RUNNER_MARGIN_SEC)
        if res.timed_out:
            raise ProbeError(f"probe timed out after {timeout:g}s")
        if res.returncode not in (0, CURL_FILESIZE_EXCEEDED):
            raise ProbeError(f"probe failed (curl exit {res.returncode}): "
                             f"{(res.output or '').strip()[-300:]}")
        raw = _read_capture(capture)
        if raw is None:
            raise ProbeError("probe failed: curl wrote no response")
        return parse_http_response(raw)
    finally:
        try:
            capture.unlink(missing_ok=True)
        except OSError:
            pass  # the build root is removed with the run
