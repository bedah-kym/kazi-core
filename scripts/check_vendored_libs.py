#!/usr/bin/env python3
"""Check the vendored chat libraries for published advisories and newer releases."""
from __future__ import annotations

import http.client
import json
import os
import re
import socket
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
MANIFEST_PATH = (
    REPO_ROOT / "Backend" / "chatbot" / "static" / "vendor" / "MANIFEST.json"
)
ADVISORIES_URL = "https://api.github.com/advisories"
REGISTRY_PACKAGE_URL = "https://registry.npmjs.org/-/package/"
USER_AGENT = "vendor-check"
REQUEST_TIMEOUT = 5.0
TOTAL_TIMEOUT = 45.0
MAX_PAGES = 10
MAX_BODY = 20 * 1024 * 1024
# GitHub answers with reviewed advisories only unless a type is asked for. Its
# third type, unreviewed, names no package, so it can't be matched to a library.
ADVISORY_TYPES = ("reviewed", "malware")
CANARIES = (
    ("reviewed", "marked", "1.0.0", {"GHSA-5v2h-r2cx-5xgj", "GHSA-rrrm-qjm4-v8hf"}),
    ("malware", "chalk", "5.6.1", {"GHSA-2v46-p5h4-248w"}),
)
LINK_PART = re.compile(r"<([^>]*)>([^<]*)")
NEXT_REL = re.compile(r';\s*rel\s*=\s*"?[^";]*\bnext\b', re.I)
COMPARATOR = re.compile(r"^(<=|>=|<|>|=)\s*(\S+)$")
VERSION = re.compile(r"^\d+(?:\.\d+){0,2}(?:[-+][0-9A-Za-z.-]+)?$")


class CheckError(Exception):
    pass


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"redirect to {newurl} is not allowed",
            headers,
            fp,
        )


_OPENER = None


def _opener():
    global _OPENER
    if _OPENER is None:
        _OPENER = urllib.request.build_opener(_NoRedirectHandler())
    return _OPENER


def _urlopen(request, timeout):
    # urlopen has no opener argument, so install the refusing opener for this call.
    previous = getattr(urllib.request, "_opener", None)
    urllib.request._opener = _opener()
    try:
        return urllib.request.urlopen(  # nosec B310 - https only, checked before request
            request, timeout=timeout,
        )
    finally:
        urllib.request._opener = previous


def _clean(value):
    return "".join(
        ch
        for ch in str(value)
        if not unicodedata.category(ch).startswith(("C", "Zl", "Zp"))
    )


def _emit(text):
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    print(text.encode(encoding, "backslashreplace").decode(encoding), flush=True)


def _drop_output():
    """Point stdout at nothing, so Python's flush at exit can't change the exit code."""
    try:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    except Exception:
        pass


def _header(headers, name):
    if headers is None or not hasattr(headers, "get"):
        return None
    value = headers.get(name)
    if value is None:
        value = headers.get(name.lower())
    return value


def _read_body(response, deadline):
    chunks = []
    size = 0
    while True:
        # The socket timeout covers one read, so a slow body needs its own check.
        if time.monotonic() >= deadline:
            raise CheckError("timed out reading the answer")
        chunk = response.read1(65536)
        if not chunk:
            if getattr(response, "length", None):
                raise CheckError("the answer was cut short")
            return b"".join(chunks).decode("utf-8", errors="replace")
        size += len(chunk)
        if size > MAX_BODY:
            raise CheckError("the answer is too large")
        chunks.append(chunk)


def _http_error_message(exc, url, deadline):
    code = getattr(exc, "code", None)
    headers = getattr(exc, "headers", None)
    try:
        body = _read_body(exc, deadline)
    except Exception:
        body = ""
    if code == 429 or (
        code == 403
        and (
            str(_header(headers, "x-ratelimit-remaining")) == "0"
            or "rate limit" in body.lower()
        )
    ):
        return f"rate limited (HTTP {code}) from {url}"
    return f"HTTP {code} from {url}"


def _fetch_json(url, deadline):
    if not url.startswith("https://"):
        raise CheckError(f"refused non-https URL {url}")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CheckError(f"timed out before requesting {url}")
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    try:
        response = _urlopen(
            request,
            timeout=min(REQUEST_TIMEOUT, remaining),
        )
    except urllib.error.HTTPError as exc:
        raise CheckError(_http_error_message(exc, url, deadline)) from exc
    except (TimeoutError, socket.timeout) as exc:
        raise CheckError(f"timeout for {url}: {exc}") from exc
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, (TimeoutError, socket.timeout)):
            raise CheckError(f"timeout for {url}: {reason}") from exc
        raise CheckError(f"network error for {url}: {reason}") from exc
    except http.client.HTTPException as exc:
        raise CheckError(f"network error for {url}: {exc}") from exc
    except OSError as exc:
        raise CheckError(f"network error for {url}: {exc}") from exc
    headers = getattr(response, "headers", None)
    try:
        status = getattr(response, "status", None)
        if status is None:
            status = response.getcode()
        if status != 200:
            if status == 429 or (
                status == 403
                and str(_header(headers, "x-ratelimit-remaining")) == "0"
            ):
                raise CheckError(f"rate limited (HTTP {status}) from {url}")
            raise CheckError(f"HTTP {status} from {url}")
        final_url = getattr(response, "geturl", lambda: None)()
        if final_url:
            final = urllib.parse.urlparse(str(final_url))
            original = urllib.parse.urlparse(url)
            if final.scheme != "https" or final.hostname != original.hostname:
                raise CheckError(f"response redirected to disallowed URL {final_url}")
        body = _read_body(response, deadline)
    except CheckError:
        raise
    except Exception as exc:
        raise CheckError(f"could not read response from {url}: {exc}") from exc
    finally:
        close = getattr(response, "close", None)
        if close is not None:
            close()
    try:
        return json.loads(body), headers
    except ValueError as exc:
        raise CheckError(f"invalid JSON from {url}: {exc}") from exc


def _next_link(headers):
    link = str(_header(headers, "Link") or "")
    for url, params in LINK_PART.findall(link):
        if NEXT_REL.search(params):
            return url
    if "next" in LINK_PART.sub("", link).lower():
        raise CheckError("could not read the next page link")
    return None


def _advisory_query_url(package, version, kind):
    query = urllib.parse.urlencode(
        {
            "ecosystem": "npm",
            "type": kind,
            "per_page": "100",
            "affects": f"{package}@{version}",
        }
    )
    return f"{ADVISORIES_URL}?{query}"


def _validate_advisory_page_url(url, original):
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or parsed.hostname != "api.github.com":
        raise CheckError(f"refusing next page URL {url} for {original}")


def _advisory_pages(package, version, kind, deadline):
    first_url = _advisory_query_url(package, version, kind)
    url = first_url
    pages = 0
    while url:
        if pages:
            _validate_advisory_page_url(url, first_url)
        if pages >= MAX_PAGES:
            raise CheckError(f"more than {MAX_PAGES} result pages for {first_url}")
        data, headers = _fetch_json(url, deadline)
        if not isinstance(data, list):
            raise CheckError(
                f"advisory response for {first_url} is not a JSON list"
            )
        if not all(isinstance(item, dict) for item in data):
            raise CheckError(
                f"advisory response for {first_url} has a non-object entry"
            )
        yield data
        pages += 1
        url = _next_link(headers)
        if url and pages >= MAX_PAGES:
            raise CheckError(f"more than {MAX_PAGES} result pages for {first_url}")


def _reason(exc):
    return str(exc) if isinstance(exc, CheckError) else f"{type(exc).__name__}: {exc}"


def _find_advisories(package, version, kind, deadline, advisories, failures):
    """Add what this lookup finds, even when a later advisory or page fails."""
    failed = f"{kind} advisory lookup failed for {package}@{version}: "
    try:
        for page in _advisory_pages(package, version, kind, deadline):
            for advisory in page:
                try:
                    advisories.extend(_advisory_rows([advisory], package, version))
                except Exception as exc:
                    failures.append(failed + _reason(exc))
    except Exception as exc:
        failures.append(failed + _reason(exc))


def _find_update(package, version, deadline, updates, failures):
    try:
        latest = _fetch_latest(package, deadline)
        if _is_newer(latest, version):
            updates.append((package, version, latest))
    except Exception as exc:
        failures.append(f"latest lookup failed for {package}: {_reason(exc)}")


def _covers(version_range, version):
    """Whether an advisory's range holds our version; a range we can't read counts."""
    ours = _version_key(version)
    for part in str(version_range).split(","):
        match = COMPARATOR.match(part.strip())
        if not match or not VERSION.match(match.group(2)):
            return True
        other = _version_key(match.group(2))
        if not {
            "<": ours < other,
            "<=": ours <= other,
            ">": ours > other,
            ">=": ours >= other,
            "=": ours == other,
        }[match.group(1)]:
            return False
    return True


def _own_rows(vulnerabilities, ghsa_id, package, version):
    own = []
    for row in vulnerabilities:
        if not isinstance(row, dict):
            raise CheckError(f"advisory {ghsa_id} vulnerability row is not an object")
        pkg = row.get("package")
        if not isinstance(pkg, dict):
            raise CheckError(f"advisory {ghsa_id} vulnerability row has no package")
        if pkg.get("name") == package and pkg.get("ecosystem", "npm") == "npm":
            own.append(row)
    if not own:
        raise CheckError(f"advisory {ghsa_id} has no npm row for {package}")
    # The source says our version is affected, so never drop every row over a range.
    return [
        row for row in own if _covers(row.get("vulnerable_version_range"), version)
    ] or own


def _advisory_rows(entries, package, version):
    rows = []
    for advisory in entries:
        if advisory.get("withdrawn_at"):
            continue
        advisories = advisory.get("vulnerabilities")
        if not isinstance(advisories, list):
            raise CheckError(
                f"advisory {advisory.get('ghsa_id', '?')} has no vulnerabilities list"
            )
        ghsa_id = advisory.get("ghsa_id")
        if not isinstance(ghsa_id, str) or not ghsa_id.strip():
            raise CheckError("advisory entry is missing ghsa_id")
        severity = advisory.get("severity")
        if not isinstance(severity, str) or not severity.strip():
            severity = "unknown"
        url = (
            advisory.get("html_url")
            or advisory.get("url")
            or f"https://github.com/advisories/{ghsa_id}"
        )
        title = advisory.get("summary") or advisory.get("title") or ""
        if not isinstance(title, str):
            title = str(title)
        for row in _own_rows(advisories, ghsa_id, package, version):
            fixed = row.get("first_patched_version")
            if fixed is not None and not isinstance(fixed, str):
                fixed = str(fixed)
            rows.append(
                {
                    "package": package,
                    "version": version,
                    "id": ghsa_id,
                    "severity": severity,
                    "fixed": fixed,
                    "url": str(url),
                    "title": title,
                }
            )
    return rows


def _dist_tags_url(package):
    encoded = urllib.parse.quote(package, safe="@").replace("%2F", "%2f")
    return f"{REGISTRY_PACKAGE_URL}{encoded}/dist-tags"


def _fetch_latest(package, deadline):
    url = _dist_tags_url(package)
    data, _ = _fetch_json(url, deadline)
    if not isinstance(data, dict):
        raise CheckError(f"registry response for {url} is not a JSON object")
    latest = data.get("latest")
    if not isinstance(latest, str) or not latest.strip():
        raise CheckError(f"registry response for {url} has no latest version")
    latest = latest.strip()
    if not VERSION.match(latest):
        raise CheckError(f"registry response for {url} has invalid latest {latest!r}")
    return latest


def _version_key(version):
    text = str(version).strip()
    if not VERSION.match(text):
        raise CheckError(f"invalid version {text!r}")
    core = re.split(r"[-+]", text, maxsplit=1)[0]
    parts = [int(part) for part in core.split(".")]
    while len(parts) < 3:
        parts.append(0)
    prerelease = 0 if "-" in text else 1
    return (tuple(parts[:3]), prerelease)


def _is_newer(latest, ours):
    return _version_key(latest) > _version_key(ours)


def _load_pairs(path):
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise CheckError(f"manifest not found: {path}") from exc
    except UnicodeDecodeError as exc:
        raise CheckError(f"manifest is not valid UTF-8: {path}") from exc
    except OSError as exc:
        raise CheckError(f"could not read manifest {path}: {exc}") from exc
    if not raw.strip():
        raise CheckError(f"manifest is empty: {path}")
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise CheckError(f"manifest is not valid JSON: {exc}") from exc
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("files"), list)
        or not payload["files"]
    ):
        raise CheckError(f"manifest has no files list or it is empty: {path}")
    pairs = []
    seen = set()
    for index, entry in enumerate(payload["files"]):
        if not isinstance(entry, dict):
            raise CheckError(f"manifest entry {index} is not an object")
        package = entry.get("package")
        version = entry.get("version")
        if not isinstance(package, str) or not package.strip():
            raise CheckError(f"manifest entry {index} is missing package")
        if not isinstance(version, str) or not version.strip():
            raise CheckError(f"manifest entry {index} is missing version")
        package = package.strip()
        version = version.strip()
        if not VERSION.match(version):
            raise CheckError(
                f"manifest entry {index} has invalid version {version!r}"
            )
        key = (package, version)
        if key in seen:
            continue
        seen.add(key)
        pairs.append(key)
    return pairs


def _check_canary(kind, package, version, known_ids, deadline):
    """Ask about a version known to be bad, so a silent empty answer is noticed."""
    try:
        entries = [
            entry
            for page in _advisory_pages(package, version, kind, deadline)
            for entry in page
        ]
    except Exception as exc:
        return f"{kind} canary lookup failed: {_reason(exc)}"
    published = [entry for entry in entries if not entry.get("withdrawn_at")]
    if not any(entry.get("ghsa_id") in known_ids for entry in published):
        return (
            f"{kind} canary lookup returned no known advisories for "
            f"{package}@{version}"
        )
    return None


def _run(argv):
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) > 1:
        print("error: usage: check_vendored_libs.py [MANIFEST]")
        return 2
    manifest_path = Path(args[0]) if args else MANIFEST_PATH
    try:
        pairs = _load_pairs(manifest_path)
    except CheckError as exc:
        _emit(f"error: {_clean(exc)}")
        return 2
    deadline = time.monotonic() + TOTAL_TIMEOUT
    updates = []
    advisories = []
    failures = []
    for canary in CANARIES:
        canary_failure = _check_canary(*canary, deadline)
        if canary_failure:
            failures.append(canary_failure)
    for package, version in pairs:
        for kind in ADVISORY_TYPES:
            _find_advisories(package, version, kind, deadline, advisories, failures)
        _find_update(package, version, deadline, updates, failures)
    lines = []
    for package, ours, latest in updates:
        lines.append(
            f"newer: {_clean(package)} {_clean(ours)} -> {_clean(latest)}"
        )
    for item in advisories:
        fixed = _clean(item["fixed"]) if item["fixed"] else "no fix yet"
        line = (
            f"advisory: {_clean(item['package'])} {_clean(item['version'])} "
            f"{_clean(item['id'])} severity={_clean(item['severity'])} "
            f"fixed={fixed} {_clean(item['url'])}"
        )
        if item["title"]:
            line += f" title={_clean(item['title'])}"
        lines.append(line)
    for failure in failures:
        lines.append(f"error: {_clean(failure)}")
    if advisories:
        lines.append(
            f"result: {len(advisories)} advisory row(s) affect shipped libraries"
        )
    elif failures:
        lines.append(f"result: {len(failures)} lookup(s) failed; check incomplete")
    else:
        lines.append("result: no reviewed or malware advisory affects a shipped library")
    _emit("\n".join(lines))
    if advisories:
        return 1
    if failures:
        return 2
    return 0


def main(argv=None):
    try:
        return _run(argv)
    except Exception as exc:
        # An uncaught error would exit 1, which means "advisory found".
        try:
            _emit(f"error: check crashed: {type(exc).__name__}: {_clean(exc)}")
        except Exception:  # the output itself is what failed
            _drop_output()
        return 2


if __name__ == "__main__":
    sys.exit(main())
