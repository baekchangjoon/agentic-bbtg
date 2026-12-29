"""A plain GET of a service's JSON, made by a test itself: what the adapters are compared with.

The token never leaves this module: the header is built here and the callers get parsed data only, so that no local
variable of a test, no assertion message and no traceback can show it."""
from __future__ import annotations

import base64
import http.client
import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime
from urllib.parse import urlencode, urlsplit

from harness.context_store.adapters._http import Secret



def _opener() -> urllib.request.OpenerDirector:
    """Follows no redirect: one would carry the token header to another host. build_opener would add the handler."""
    opener = urllib.request.OpenerDirector()
    for handler in (urllib.request.ProxyHandler(), urllib.request.HTTPHandler(), urllib.request.HTTPSHandler(),
                    urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPErrorProcessor()):
        opener.add_handler(handler)
    return opener


NEXT_LINK = re.compile(r'<([^>]+)>\s*;\s*rel="next"')


def _request(url: str, headers: dict) -> urllib.request.Request:
    __tracebackhide__ = True
    return urllib.request.Request(url, headers={"User-Agent": "bbtg-live-test", **headers})


def _get(url: str, headers: dict) -> tuple:
    __tracebackhide__ = True
    request = _request(url, headers)
    try:
        with _opener().open(request, timeout=20) as answer:
            return json.loads(answer.read()), answer.headers
    except urllib.error.HTTPError as failure:
        raise AssertionError(f"GET {urlsplit(url).path} was answered with status {failure.code}") from None
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as failure:
        raise AssertionError(f"GET {urlsplit(url).path} failed: {type(failure).__name__}") from None


def _gitlab_headers() -> dict:
    __tracebackhide__ = True
    return {"PRIVATE-TOKEN": Secret(os.environ["BBTG_GITLAB_TOKEN"])}


def gitlab_token_is_set() -> bool:
    return bool(os.environ.get("BBTG_GITLAB_TOKEN", "").strip())


def gitlab_get_all(base_url: str, path: str, **query: str) -> list | dict:
    """A whole listing of the REST API v4 (all pages), or the one object a path gives."""
    __tracebackhide__ = True
    base_url, page, rows = base_url.rstrip("/"), "1", []
    while True:
        data, headers = _get(f"{base_url}/api/v4{path}?{urlencode({**query, 'per_page': '100', 'page': page})}",
                             _gitlab_headers())
        if not isinstance(data, list):
            return data
        rows.extend(data)
        page = headers.get("x-next-page", "")
        if not page:
            return rows


def _jira_headers() -> dict:
    __tracebackhide__ = True
    account = Secret(f"{os.environ['BBTG_JIRA_USER']}:{os.environ['BBTG_JIRA_TOKEN']}")
    basic = Secret("Basic " + base64.b64encode(account.encode()).decode())
    return {"Authorization": basic, "Accept": "application/json"}


def _without_addresses(data):
    """The e-mail address of a person is of no use to a test, and a test must not hold it (it could be printed)."""
    if isinstance(data, dict):
        return {key: _without_addresses(value) for key, value in data.items() if key != "emailAddress"}
    if isinstance(data, list):
        return [_without_addresses(each) for each in data]
    return data


def jira_get(base_url: str, path: str, **query: str) -> dict:
    """One GET of the REST API of a Jira Cloud site, asked of the given address only. The account and the token are
    read here and go nowhere but into the header, and no `emailAddress` of the answer is given back."""
    __tracebackhide__ = True
    url = base_url.rstrip("/") + path + (f"?{urlencode(query)}" if query else "")
    return _without_addresses(_get(url, _jira_headers())[0])


def github_get_all(path: str, pages: int = 100, **query: str) -> list | dict:
    """As gitlab_get_all for GitHub, without a token, but at most `pages` pages: GitHub gives 60 requests an hour."""
    __tracebackhide__ = True
    url = f"https://api.github.com{path}?{urlencode({**query, 'per_page': '100'})}"
    rows = []
    while url and pages > 0:
        pages -= 1
        data, headers = _get(url, {"Accept": "application/vnd.github+json",
                                         "X-GitHub-Api-Version": "2022-11-28"})
        if not isinstance(data, list):
            return data
        rows.extend(data)
        link = NEXT_LINK.search(headers.get("link", ""))
        url = link[1] if link else ""
    return rows


def moment(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))
