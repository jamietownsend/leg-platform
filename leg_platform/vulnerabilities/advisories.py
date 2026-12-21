"""Published vulnerabilities of the installed Python packages (D-145). Standard library only: the root tools (unlock,
automatic patch update) import this module with the system Python and never import Django or the virtual environment.

* **What is sent.** Only package names and exact versions to OSV.dev (``POST /v1/querybatch``), then advisory IDs
  (``GET /v1/vulns/<id>``); the CISA KEV feed is downloaded as a whole. Owner consent 2026-12-20; docs/SERVICES.md.
* **Severe** (owner decision 2026-12-20): a CVSS base score of at least 9.0, or of at least 7.0 with the
  confidentiality impact High (v3 ``C:H``, v4 ``VC:H``), computed from a vector of the OSV record (``cvss``), never from
  a label of the project. Every v3 and v4 vector of the record for the package (and of records merged as aliases) counts; the advisory is severe
  when any of them meets the rule (``_rank``). An
  advisory without such a vector is not severe until it has one.
* **Same release line.** A fix counts for the automatic update only when its version has the same first two release
  numbers as the installed one (patch level). Versions with anything but release numbers (pre, post, dev, local,
  epoch) are never compared: no fix in the line.

Sources: OSV API https://google.github.io/osv.dev/post-v1-querybatch/ and /get-v1-vulns/; OSV schema
https://ossf.github.io/osv-schema/ (``severity``, ``affected[].ranges[].events``, ``aliases``, ``withdrawn``); PEP 503
(normalized names); CISA KEV https://www.cisa.gov/known-exploited-vulnerabilities-catalog (JSON feed, field ``cveID``).
"""

import http.client
import json
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from email.parser import HeaderParser
from importlib import metadata
from pathlib import Path

from leg_platform.vulnerabilities import cvss

# The only hosts the client talks to; a redirect is never followed (security review L-B).
ALLOWED_HOSTS = frozenset({"api.osv.dev", "www.cisa.gov"})
OSV_BATCH_URL = "https://api.osv.dev/v1/querybatch"
OSV_RECORD_URL = "https://api.osv.dev/v1/vulns/"
KEV_URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"
TIMEOUT_SECONDS = 30
MAX_OSV_BYTES = 4 * 1024 * 1024
MAX_KEV_BYTES = 16 * 1024 * 1024
MAX_PAGES = 10
# The distribution of this project is not on PyPI under its name: never sent, never matched.
OWN_DISTRIBUTIONS = frozenset({"leg-platform"})
SEVERE_SCORE = 9.0
SEVERE_CONFIDENTIALITY_SCORE = 7.0
ADVISORY_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,99}$")
PACKAGE_NAME = re.compile(r"^[a-z0-9]([a-z0-9-]{0,98}[a-z0-9])?$")
RELEASE_VERSION = re.compile(r"^(0|[1-9][0-9]{0,5})(\.(0|[1-9][0-9]{0,5})){1,3}$")
ANY_VERSION = re.compile(r"^[A-Za-z0-9.+!_-]{1,64}$")
CVE_ID = re.compile(r"^CVE-[0-9]{4}-[0-9]{4,}$")


class CheckError(Exception):
    """The check could not run (network, answer). The message is a fixed sentence without upstream text."""


def normalize_name(name):
    """PEP 503: lower case, runs of ``-``, ``_`` and ``.`` become one ``-``."""
    return re.sub(r"[-_.]+", "-", name).lower()


def release(version):
    """The release numbers of a plain release version (``6.1.4`` -> (6, 1, 4)), else None."""
    if not isinstance(version, str) or not RELEASE_VERSION.fullmatch(version):
        return None
    return tuple(int(part) for part in version.split("."))


def same_line(installed, candidate):
    """True when ``candidate`` is a later patch release of the line of ``installed`` (same first two numbers)."""
    a, b = release(installed), release(candidate)
    if a is None or b is None:
        return False
    padded_a = a + (0,) * (4 - len(a))
    padded_b = b + (0,) * (4 - len(b))
    return padded_a[:2] == padded_b[:2] and padded_b > padded_a


def installed_packages(paths=None):
    """{normalized name: version} of the distributions on ``paths`` (default: the running interpreter), without this
    project. Names and versions are checked against strict patterns; anything else is left out."""
    found = {}
    for name, version in _distributions(paths):
        if not isinstance(name, str) or not isinstance(version, str) or not name or not version:
            continue
        name = normalize_name(name)
        if name in OWN_DISTRIBUTIONS or not PACKAGE_NAME.fullmatch(name) or not ANY_VERSION.fullmatch(version):
            continue
        found.setdefault(name, version)
    return dict(sorted(found.items()))


def _distributions(paths):
    """(name, version) pairs. For the running interpreter ``importlib.metadata``; for named folders (the venv the root
    tools inspect) the ``METADATA`` headers of each ``*.dist-info`` are read directly: ``importlib.metadata`` caches the
    listing of a folder by its modification time, which can be stale right after an installation into it."""
    if paths is None:
        for distribution in metadata.distributions():
            meta = distribution.metadata
            yield (meta.get("Name") if meta else None), (meta.get("Version") if meta else None)
        return
    for folder in paths:
        for info in sorted(Path(folder).glob("*.dist-info")):
            try:
                with open(info / "METADATA", encoding="utf-8") as handle:
                    headers = HeaderParser().parse(handle, headersonly=True)
            except (OSError, UnicodeDecodeError):
                continue
            yield headers.get("Name"), headers.get("Version")


UNREADABLE = "The answer of the vulnerability database is not readable."


def _list(value):
    """A JSON value that must be a list (missing: empty). A wrongly typed value fails the check, never silently counts
    as "no vulnerability" (security review L-1)."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise CheckError(UNREADABLE)
    return value


def _dict(value):
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise CheckError(UNREADABLE)
    return value


@dataclass(frozen=True)
class Finding:
    """One advisory for one installed package."""

    package: str
    installed: str
    advisory: str
    aliases: tuple
    score: float | None
    vector: str
    confidentiality_high: bool
    fixed: tuple = field(default=())
    kev: bool = False

    @property
    def severe(self):
        return is_severe(self.score, self.confidentiality_high)

    @property
    def line_fix(self):
        """The lowest fixed version in the same release line, or None."""
        candidates = sorted((v for v in self.fixed if same_line(self.installed, v)), key=release)
        return candidates[0] if candidates else None

    @property
    def cves(self):
        return tuple(name for name in (self.advisory, *self.aliases) if CVE_ID.fullmatch(name))

    def with_kev(self, kev_ids):
        return Finding(**{**self.__dict__, "kev": any(cve in kev_ids for cve in self.cves)})

    def as_dict(self):
        return {
            "package": self.package, "installed": self.installed, "advisory": self.advisory,
            "aliases": list(self.aliases), "score": self.score, "vector": self.vector,
            "confidentiality_high": self.confidentiality_high, "fixed": list(self.fixed), "kev": self.kev,
            "severe": self.severe, "line_fix": self.line_fix,
        }


def is_severe(score, confidentiality_high):
    """The owner's rule (2026-12-20). No score: not severe."""
    if score is None:
        return False
    return score >= SEVERE_SCORE or (score >= SEVERE_CONFIDENTIALITY_SCORE and confidentiality_high)


def _rank(base, confidentiality_high):
    """The order of the decisive vector: any vector that meets the rule wins, then the higher score, then C:H
    (security review L-2, coordinator decision 2026-12-20)."""
    return (is_severe(base, confidentiality_high), base if base is not None else -1.0, confidentiality_high)


def _best_score(vectors):
    """The decisive vector of a record (``_rank``)."""
    scored = [s for s in (cvss.score(vector) for vector in vectors) if s is not None]
    if not scored:
        return None
    return max(scored, key=lambda s: _rank(s.base, s.confidentiality_high))


def parse_record(record, package, installed):
    """A ``Finding`` for ``package`` from one OSV record, or None (withdrawn, other package). A malformed record raises
    ``CheckError``: the check fails instead of missing an advisory."""
    if not isinstance(record, dict):
        raise CheckError(UNREADABLE)
    if record.get("withdrawn"):
        return None
    advisory = record.get("id")
    if not isinstance(advisory, str) or not ADVISORY_ID.fullmatch(advisory):
        raise CheckError(UNREADABLE)
    aliases = tuple(
        sorted(a for a in _list(record.get("aliases")) if isinstance(a, str) and ADVISORY_ID.fullmatch(a))
    )
    vectors = []
    fixed = set()
    matched = False
    for severity in _list(record.get("severity")):
        if isinstance(severity, dict) and severity.get("type") in ("CVSS_V3", "CVSS_V4"):
            vectors.append(severity.get("score"))
    for affected in _list(record.get("affected")):
        affected = _dict(affected)
        package_info = _dict(affected.get("package"))
        name = package_info.get("name")
        if package_info.get("ecosystem") != "PyPI" or not isinstance(name, str):
            continue
        if normalize_name(name) != package:
            continue
        matched = True
        for severity in _list(affected.get("severity")):
            if isinstance(severity, dict) and severity.get("type") in ("CVSS_V3", "CVSS_V4"):
                vectors.append(severity.get("score"))
        for version_range in _list(affected.get("ranges")):
            if not isinstance(version_range, dict) or version_range.get("type") != "ECOSYSTEM":
                continue
            for event in _list(version_range.get("events")):
                value = event.get("fixed") if isinstance(event, dict) else None
                if isinstance(value, str) and ANY_VERSION.fullmatch(value):
                    fixed.add(value)
    if not matched:
        return None
    best = _best_score(vectors)
    return Finding(
        package=package,
        installed=installed,
        advisory=advisory,
        aliases=aliases,
        score=best.base if best else None,
        vector=best.vector if best else "",
        confidentiality_high=bool(best and best.confidentiality_high),
        fixed=tuple(sorted(fixed)),
    )


def merge_aliases(findings):
    """One finding per vulnerability and package: records that name each other as aliases (for example a GHSA and a
    PYSEC record) are merged; the GHSA identifier is preferred, the decisive vector of all of them kept (``_rank``: a
    vector that meets the rule in any of the records makes the merged finding severe)."""
    result = []
    for finding in sorted(findings, key=lambda f: (not f.advisory.startswith("GHSA-"), f.advisory)):
        names = {finding.advisory, *finding.aliases}
        duplicate = next(
            (i for i, kept in enumerate(result)
             if kept.package == finding.package and names & {kept.advisory, *kept.aliases}),
            None,
        )
        if duplicate is None:
            result.append(finding)
            continue
        kept = result[duplicate]
        better = (
            finding if _rank(finding.score, finding.confidentiality_high) > _rank(kept.score, kept.confidentiality_high)
            else kept
        )
        result[duplicate] = Finding(
            package=kept.package, installed=kept.installed, advisory=kept.advisory,
            aliases=tuple(sorted(({*kept.aliases, *finding.aliases, finding.advisory}) - {kept.advisory})),
            score=better.score, vector=better.vector, confidentiality_high=better.confidentiality_high,
            fixed=tuple(sorted({*kept.fixed, *finding.fixed})),
        )
    return sorted(result, key=lambda f: (f.package, f.advisory))


# --- network --------------------------------------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuses every redirect: a 3xx answer is an error of the check (security review L-B)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, fp)


def _opener():
    """HTTPS only, certificate and host name verified, no proxy from the environment, no redirect at all."""
    context = ssl.create_default_context()
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context), _NoRedirect(),
    )


def _allowed(url):
    parts = urllib.parse.urlsplit(url)
    return parts.scheme == "https" and parts.hostname in ALLOWED_HOSTS and parts.port in (None, 443)


def _read_json(request, limit, opener):
    try:
        with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            if response.status != 200 or not _allowed(request.full_url) or not _allowed(response.geturl()):
                raise CheckError("The vulnerability database gave an unexpected answer.")
            body = response.read(limit + 1)
    except CheckError:
        raise
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as error:
        raise CheckError("The vulnerability database could not be reached.") from error
    if len(body) > limit:
        raise CheckError("The answer of the vulnerability database is too large.")
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise CheckError("The answer of the vulnerability database is not readable.") from error


def query_ids(packages, opener=None):
    """{package: set of advisory ids} for {normalized name: version} (``POST /v1/querybatch``, with pagination)."""
    opener = opener or _opener()
    names = [name for name in packages if PACKAGE_NAME.fullmatch(name)]
    result = {name: set() for name in names}
    pending = {index: None for index in range(len(names))}
    for _page in range(MAX_PAGES):
        if not pending:
            return result
        order = list(pending)
        queries = []
        for index in order:
            query = {"package": {"name": names[index], "ecosystem": "PyPI"}, "version": packages[names[index]]}
            if pending[index]:
                query["page_token"] = pending[index]
            queries.append(query)
        request = urllib.request.Request(
            OSV_BATCH_URL, data=json.dumps({"queries": queries}).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": "leg-platform-vulnerability-check"},
            method="POST",
        )
        answer = _read_json(request, MAX_OSV_BYTES, opener)
        results = answer.get("results") if isinstance(answer, dict) else None
        if not isinstance(results, list) or len(results) != len(order):
            raise CheckError("The answer of the vulnerability database is not readable.")
        pending = {}
        for index, item in zip(order, results):
            item = _dict(item)
            for vuln in _list(item.get("vulns")):
                advisory = vuln.get("id") if isinstance(vuln, dict) else None
                if isinstance(advisory, str) and ADVISORY_ID.fullmatch(advisory):
                    result[names[index]].add(advisory)
            token = item.get("next_page_token")
            if isinstance(token, str) and token:
                pending[index] = token
    raise CheckError("The vulnerability database gave too many pages.")


def fetch_record(advisory, opener=None):
    if not ADVISORY_ID.fullmatch(advisory):
        raise CheckError("An advisory identifier is not valid.")
    request = urllib.request.Request(
        OSV_RECORD_URL + urllib.request.quote(advisory, safe=""),
        headers={"User-Agent": "leg-platform-vulnerability-check"},
    )
    return _read_json(request, MAX_OSV_BYTES, opener or _opener())


def find(packages, opener=None, fetch=None):
    """Every ``Finding`` of the installed ``packages`` ({name: version}); raises ``CheckError``."""
    opener = opener or _opener()
    fetch = fetch or (lambda advisory: fetch_record(advisory, opener))
    ids = query_ids(packages, opener)
    records = {}
    findings = []
    for package, advisories in ids.items():
        for advisory in sorted(advisories):
            if advisory not in records:
                records[advisory] = fetch(advisory)
            finding = parse_record(records[advisory], package, packages[package])
            if finding is not None:
                findings.append(finding)
    return merge_aliases(findings)


def kev_ids(opener=None):
    """The CVE identifiers of the CISA catalogue of known exploited vulnerabilities."""
    request = urllib.request.Request(KEV_URL, headers={"User-Agent": "leg-platform-vulnerability-check"})
    return parse_kev(_read_json(request, MAX_KEV_BYTES, opener or _opener()))


def parse_kev(feed):
    entries = feed.get("vulnerabilities") if isinstance(feed, dict) else None
    if not isinstance(entries, list):
        raise CheckError("The catalogue of exploited vulnerabilities is not readable.")
    return frozenset(
        entry["cveID"] for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("cveID"), str) and CVE_ID.fullmatch(entry["cveID"])
    )
