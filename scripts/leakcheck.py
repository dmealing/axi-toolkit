#!/usr/bin/env python3
"""Block installation-specific data from entering this public repository.

This package is the shared toolkit for AXI command-line tools, and it is built by
reading two of them and the installations they were developed against. That is
the failure mode: not a bug, but a commit that quietly describes, or grants
access to, somebody's home automation instance, media server or workstation. A
rule a human has to remember is not a control, so this scanner runs from a
pre-commit hook, a commit-msg hook, and the local checks (`scripts/ci-local.sh`).

The rule set is the union of the two source tools' own scanners rather than a
subset. A shared repository sees fixtures and captures from both domains, and a
scanner that catches more in a public repository is strictly better than one
tuned to what this repository happens to hold today.

It looks for shapes rather than a denylist of known-bad strings, because the
strings that matter are the ones nobody thought to list. See RULES below for the
current set.

Two passes run over every file:

* a line pass, which reports the exact line; and
* a condensed pass, which strips whitespace, quotes, backslashes and ``+`` from
  the whole file before re-applying the token rules. A credential split over
  several source lines, or assembled by concatenation, is invisible to a line
  pass -- and splitting a token over fragments is exactly how someone hides one,
  deliberately or not. The condensed pass is restricted to the token rules
  because joining arbitrary lines can fuse unrelated digits into a plausible
  address, and a guard that cries wolf gets bypassed.

Three surfaces reach a public page, and only two of them are files. A pull
request's title and body are published the moment they are written, are in no
checkout, pass under no hook, and can be edited after every other check has run
-- and this project's own pipeline writes into the body, pasting captured pytest
output that carries an absolute path on more lines than the header's
``rootdir:`` one: the warnings summary prints the site-packages path of the
interpreter that raised the warning, and running the capture from a scratch
directory hides the first line without touching the second. Both have now
published a home directory; only the second was caught, here, by this scan.
``--pull-request`` is the surface's own scan: the same rules, read from GitHub at
check time, reported without ever echoing what it found.

Usage:
  scripts/leakcheck.py                     scan every tracked file
  scripts/leakcheck.py --staged            scan the staged content of a commit
  scripts/leakcheck.py --commit-msg PATH   scan a commit message
  scripts/leakcheck.py --pull-request N    scan a pull request's title and body
  scripts/leakcheck.py --pull-request N --private-words
                                           scan a pull request against PRIVATE_WORDS (counts only;
                                           one literal entry per line, # comments need their own line)
  scripts/leakcheck.py PATH [PATH...]      scan explicit files or directories
  scripts/leakcheck.py --no-excerpt        omit matched excerpts (for public logs)
  scripts/leakcheck.py --demo              scan a synthetic dirty tree and expect failure
  scripts/leakcheck.py --rules             list the rules and what each one catches

A line may carry `leakcheck: allow=<rule>[,<rule>]` to exempt itself from those
named rules. The exemption is deliberately per-rule: a blanket marker would
switch off every rule on the line, including one nobody was thinking about when
they wrote it, which is how a live credential hides behind a suppressed lint.

PATH_ALLOWANCES says the same thing for a file that cannot carry a marker at
all. It is per-path AND per-rule for the same reason, and `--rules` prints it,
because an exemption nobody can see is one nobody re-examines.

Standard library only, so the hooks run without the project's virtualenv.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
import urllib.parse
from pathlib import Path

ALLOW_PREFIX = "leakcheck: allow="

#: Documentation-reserved domains (RFC 2606, RFC 6761). The local part of an
#: address is deliberately NOT consulted: `noreply@` on a real domain still
#: identifies a real organisation.
_ALLOWED_EMAIL_DOMAINS = (
    "example.com",
    "example.org",
    "example.net",
    "example.edu",
    "example",
    "invalid",
    "test",
    "localhost",
)


#: Trailers whose whole purpose is to carry a person's identity. Git already
#: records author and committer addresses in every commit, so flagging these
#: would block ordinary attribution without preventing anything -- and a guard
#: that blocks routine commits is a guard people learn to bypass. The same
#: applies to a pull request body, which GitHub's squash box offers as the
#: commit message.
_IDENTITY_TRAILER = re.compile(
    r"^(?:co-authored-by|signed-off-by|reported-by|reviewed-by|acked-by|tested-by"
    r"|suggested-by|helped-by|author|committer|cc)\s*:",
    re.IGNORECASE,
)

#: What an identity trailer is exempt from: the address it exists to carry, and
#: nothing else. A trailer is not a place to smuggle an address or a token.
_TRAILER_EXEMPT = frozenset({"personal-email"})


class Rule:
    """One detectable shape, and the guidance printed when it fires."""

    def __init__(self, name, pattern, message, allow=None, condensed=False):
        self.name = name
        self.pattern = re.compile(pattern)
        self.message = message
        self.allow = allow or (lambda match: False)
        #: Whether this rule also runs over the condensed whole-file view.
        self.condensed = condensed

    def scan(self, text):
        for match in self.pattern.finditer(text):
            if not self.allow(match):
                yield match


def _email_allowed(match):
    domain = match.group(2).lower()
    return any(
        domain == allowed or domain.endswith("." + allowed) for allowed in _ALLOWED_EMAIL_DOMAINS
    )


def _bearer_allowed(match):
    """Keep the bearer rule off prose and placeholders.

    The pattern restricts the value to the base64/hex alphabet, which excludes
    `Bearer <token>` and `Bearer $HA_TOKEN`. What is left to exclude is English
    prose, so a real value must also carry a digit, which encoded bytes do.
    """
    return not any(character.isdigit() for character in match.group(1))


def _hex_id_allowed(match):
    """Keep the MAC rule off content-addressed hex such as a git object id."""
    return match.group(0).count(":") not in (5, 7)


RULES = [
    Rule(
        "jwt",
        r"\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}",
        "a JSON Web Token, which is what both tools' access tokens look like",
        condensed=True,
    ),
    Rule(
        "bearer",
        r"[Bb]earer\s+([A-Za-z0-9._~+/=-]{16,})",
        "a literal bearer credential",
        allow=_bearer_allowed,
        condensed=False,
    ),
    Rule(
        "private-ip",
        r"\b(?:192\.168\.\d{1,3}\.\d{1,3}"
        r"|10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
        r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b",
        "an RFC1918 private address, which describes somebody's network",
    ),
    Rule(
        "cgnat-ip",
        r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b",
        "a carrier-grade NAT address (the 100.64/10 range), a common remote-access overlay",
    ),
    Rule(
        "link-local-ip",
        r"\b169\.254\.\d{1,3}\.\d{1,3}\b",
        "an IPv4 link-local address, which describes somebody's network",
    ),
    Rule(
        "private-ipv6",
        r"\b(?:[fF][cCdD][0-9a-fA-F]{2}|[fF][eE]80):[0-9a-fA-F]{0,4}(?::[0-9a-fA-F]{0,4}){1,7}",
        "a unique-local or link-local IPv6 address, which describes somebody's network",
    ),
    Rule(
        "remote-ui-host",
        r"\b[0-9a-z]{8,}\.ui\.nabu\.casa\b",
        "a per-installation remote-access hostname, which grants a route to somebody's home",
    ),
    Rule(
        "lan-hostname",
        r"\b[A-Za-z0-9][A-Za-z0-9-]*\.(?:local|lan|localdomain)\b(?![.\w])",
        "a LAN or mDNS hostname, which names somebody's machine",
    ),
    Rule(
        "coordinates",
        r"(?i)\b(?:latitude|longitude|\blat\b|\blon\b|\blng\b)\W{0,4}[-+]?\d{1,3}\.\d{3,}",
        "a geographic coordinate; /api/config returns the coordinates of the house",
    ),
    Rule(
        "mac-address",
        r"\b(?:[0-9a-fA-F]{2}:){5,7}[0-9a-fA-F]{2}\b",
        "a MAC or Zigbee IEEE address, which uniquely identifies somebody's hardware",
        allow=_hex_id_allowed,
    ),
    Rule(
        "home-path",
        r"(?:/home/|/Users/)[A-Za-z][A-Za-z0-9._-]*(?:/|\b)"
        r"|[A-Za-z]:\\\\?Users\\\\?[A-Za-z][A-Za-z0-9._-]*",
        "an absolute home directory, which names a person and a machine",
    ),
    Rule(
        "personal-email",
        r"\b([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b",
        "an email address outside the reserved documentation domains",
        allow=_email_allowed,
    ),
]

RULES_BY_NAME = {rule.name: rule for rule in RULES}

#: Files exempt from one named rule each, for content that cannot carry a
#: `leakcheck: allow=` marker. JSON has no comment syntax, and these files are
#: third-party data vendored byte-for-byte -- editing one to satisfy this
#: scanner would replace the specification's opinion with ours, which is the
#: opposite of what a conformance fixture is for. Scoped exactly like the
#: per-line marker: one path, one rule, every other rule still runs.
PATH_ALLOWANCES = {
    # One upstream TOON case escapes backslashes in a synthetic Windows drive path
    # under the users directory. It names nobody and reaches nothing -- and the
    # shape is deliberately not repeated here, or this file would trip too. The
    # fixture is vendored byte-for-byte and its checksum is asserted, so editing
    # it to satisfy this scanner would replace the specification's opinion with
    # ours, which is the opposite of what a conformance fixture is for.
    "python/src/axi_toolkit/toon_spec/encode/primitives.json": frozenset({"home-path"}),
    # The Rust crate's older (spec v4.1.1) fixture set carries the same case, for the same
    # reason and under its own checksum file.
    "rust/tests/fixtures/toon-4.1/encode/primitives.json": frozenset({"home-path"}),
}


def path_allowances(path):
    """Rule names ``path`` is exempt from.

    Compared exactly against the repository-relative name the caller holds. A
    path that merely ends with an allowed one is a different file -- a shadowing
    directory, a suffixed twin -- and exempting it would grant the entry every
    directory it is ever copied into.
    """
    return PATH_ALLOWANCES.get(str(path), frozenset())


SKIP_DIRECTORIES = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "dist",
    "build",
    ".tox",
}
SKIP_SUFFIXES = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".ico",
    ".pdf",
    ".zip",
    ".gz",
    ".whl",
    ".woff",
    ".woff2",
    ".ttf",
    ".mo",
    ".pyc",
    ".so",
}

#: Characters removed to build the condensed view: source syntax that can sit
#: between two halves of one secret without changing what it is.
_CONDENSE = re.compile(r"[\s\"'`\\+,]")


class Finding:
    def __init__(self, path, line_number, rule, excerpt, matched, pass_name="line", column=None):
        self.path = path
        self.line_number = line_number
        self.rule = rule
        self.excerpt = excerpt
        self.matched = matched
        self.pass_name = pass_name
        #: 1-based offset into the line, when the pass that found it read the
        #: line as written. A finding from a transformed view -- the
        #: percent-decoded variant, or the condensed pass -- carries none: no
        #: offset into those views points at anything the reader can open, and a
        #: number printed as though it did would send somebody to a position
        #: where nothing is. Carried so a finding can be located without the
        #: excerpt being printed, which is what the pull request report needs:
        #: a public CI log must say where the match is without republishing it.
        self.column = column

    @property
    def key(self):
        # Keyed on the matched value, not the excerpt: the same secret seen by
        # the line pass and the condensed pass has different surroundings but
        # is one leak, and reporting it twice buries the signal.
        return (self.path, self.rule.name, self.matched)


def allowed_rules(line):
    """Rule names this line exempts itself from."""
    index = line.find(ALLOW_PREFIX)
    if index < 0:
        return frozenset()
    tail = line[index + len(ALLOW_PREFIX) :]
    names = re.match(r"[A-Za-z0-9_,-]+", tail.strip())
    if not names:
        return frozenset()
    return frozenset(part for part in names.group(0).split(",") if part)


def line_exemptions(line, *, markers=True, trailers=False):
    """Rule names ``line`` is exempt from, under the caller's policy.

    ``markers`` is the per-line `leakcheck: allow=` escape hatch, and it is off
    for a pull request. That marker is committed, diffed and reviewed when it
    sits in a file; in a pull request body it is an off-switch anyone with write
    access can add after every check has run, on the one artefact whose being
    editable-after-the-fact is the reason this surface needs a guard at all. A
    body that must describe a shape can describe it instead of spelling it out.

    ``trailers`` exempts an attribution trailer from the address rule it exists
    to carry -- and from nothing else.
    """
    exempt = allowed_rules(line) if markers else frozenset()
    if trailers and _IDENTITY_TRAILER.match(line.strip()):
        exempt = exempt | _TRAILER_EXEMPT
    return exempt


def _decoded_variants(text):
    """The text plus a percent-decoded view, so encoded tokens still register."""
    variants = [text]
    if "%" in text:
        try:
            decoded = urllib.parse.unquote(text)
        except (UnicodeDecodeError, ValueError):
            decoded = ""
        if decoded and decoded != text:
            variants.append(decoded)
    return variants


def scan_text(path, text, *, markers=True, trailers=False):
    """Scan one text with both the line pass and the condensed pass.

    ``markers`` and ``trailers`` are the exemption policy; see
    ``line_exemptions``. The rules themselves never vary by surface -- a file, a
    commit message and a pull request body are all read by one rule set, so a
    rule added later covers all three without anyone remembering to wire it up.
    """
    findings = []
    seen = set()
    by_path = path_allowances(path)

    for number, line in enumerate(text.splitlines(), start=1):
        exempt = line_exemptions(line, markers=markers, trailers=trailers) | by_path
        for viewed, variant in enumerate(_decoded_variants(line)):
            for rule in RULES:
                if rule.name in exempt:
                    continue
                for match in rule.scan(variant):
                    finding = Finding(
                        path,
                        number,
                        rule,
                        _excerpt(variant, match),
                        match.group(0),
                        pass_name="line" if viewed == 0 else "decoded",
                        column=match.start() + 1 if viewed == 0 else None,
                    )
                    if finding.key not in seen:
                        seen.add(finding.key)
                        findings.append(finding)

    findings.extend(_scan_condensed(path, text, seen, by_path, markers=markers, trailers=trailers))
    findings.sort(key=lambda f: (f.line_number, f.rule.name))
    return findings


def _scan_condensed(path, text, seen, by_path, *, markers=True, trailers=False):
    """Re-scan the whole file with source-level separators removed."""
    condensed_chars = []
    line_of = []
    line_number = 1
    for character in text:
        if character == "\n":
            line_number += 1
            continue
        if _CONDENSE.match(character):
            continue
        condensed_chars.append(character)
        line_of.append(line_number)
    condensed = "".join(condensed_chars)
    if not condensed:
        return []

    findings = []
    for variant, offsets in _condensed_variants(condensed, line_of):
        for rule in RULES:
            if not rule.condensed:
                continue
            for match in rule.scan(variant):
                start = offsets[match.start()] if match.start() < len(offsets) else 1
                if rule.name in by_path or _line_is_exempt(
                    text, start, rule.name, markers=markers, trailers=trailers
                ):
                    continue
                finding = Finding(
                    path,
                    start,
                    rule,
                    _excerpt(variant, match),
                    match.group(0),
                    pass_name="joined",
                )
                if finding.key not in seen:
                    seen.add(finding.key)
                    findings.append(finding)
    return findings


def _condensed_variants(condensed, line_of):
    variants = [(condensed, line_of)]
    if "%" in condensed:
        decoded = urllib.parse.unquote(condensed)
        if decoded != condensed:
            # Offsets shift once characters are decoded; attribute the whole
            # match to the first line of the condensed region instead.
            variants.append((decoded, [line_of[0] if line_of else 1] * (len(decoded) + 1)))
    return variants


def _line_is_exempt(text, line_number, rule_name, *, markers=True, trailers=False):
    lines = text.splitlines()
    if 1 <= line_number <= len(lines):
        return rule_name in line_exemptions(
            lines[line_number - 1], markers=markers, trailers=trailers
        )
    return False


def _excerpt(line, match):
    start = max(match.start() - 12, 0)
    end = min(match.end() + 12, len(line))
    text = line[start:end].strip()
    return (text[:100] + "...") if len(text) > 100 else text


def _readable(path):
    return Path(path).suffix.lower() not in SKIP_SUFFIXES


def _decode(raw):
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def tracked_files(root):
    try:
        result = subprocess.run(
            ["git", "ls-files", "-z"], cwd=root, capture_output=True, check=True
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return [name for name in result.stdout.decode("utf-8").split("\0") if name]


def walk_files(target):
    target = Path(target)
    if target.is_file():
        yield target
        return
    for base, directories, names in os.walk(target):
        directories[:] = [d for d in directories if d not in SKIP_DIRECTORIES]
        for name in names:
            yield Path(base) / name


def scan_paths(paths, root="."):
    findings = []
    for path in paths:
        full = Path(root) / path
        if not full.is_file() or not _readable(full):
            continue
        text = _decode(full.read_bytes())
        if text is None:
            continue
        findings.extend(scan_text(str(path), text))
    return findings


#: git's constant hash for the empty tree, used to diff the very first commit,
#: which has no HEAD to compare against.
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def _staged_names(root):
    has_head = (
        subprocess.run(
            ["git", "rev-parse", "--verify", "-q", "HEAD"],
            cwd=root,
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )
    command = ["git", "diff", "--cached", "--name-only", "--diff-filter=ACM", "-z"]
    if not has_head:
        command.append(EMPTY_TREE)
    result = subprocess.run(command, cwd=root, capture_output=True, check=True)
    return [name for name in result.stdout.decode("utf-8").split("\0") if name]


def scan_staged(root="."):
    """Scan the content git would actually record, not the working tree."""
    names = _staged_names(root)
    findings = []
    for name in names:
        if not _readable(name):
            continue
        blob = subprocess.run(
            ["git", "show", f":{name}"], cwd=root, capture_output=True, check=False
        )
        if blob.returncode != 0:
            continue
        text = _decode(blob.stdout)
        if text is None:
            continue
        findings.extend(scan_text(name, text))
    return findings, len(names)


def scan_commit_message(path):
    """Scan a commit message.

    Comment lines (which git strips) are dropped; every other line is scanned
    exactly as file content is, except that an identity trailer is exempt from
    the address rule -- the address, not the line, so a trailer is not a place to
    smuggle anything else.
    """
    text = _decode(Path(path).read_bytes()) or ""
    lines = [line for line in text.splitlines() if not line.startswith("#")]
    return scan_text(str(path), "\n".join(lines), trailers=True)


# ---------------------------------------------------------------------------
# The pull request.
#
# The third surface, and the only one that is published before any check has
# looked at it. It is not in the checkout, so the tracked-file scan cannot reach
# it; it never passes under a hook, so --commit-msg cannot either. It is also the
# surface this project's own pipeline writes into: the document step pastes
# captured pytest output, which carries absolute paths on two different lines.
# The header's `rootdir:` line is the one everybody knows; the warnings summary
# is the other, printing the site-packages path of the interpreter that raised
# the warning. A capture run from a scratch directory neutralises the first and
# cannot touch the second, which is how this repository's own body came to leak
# one anyway -- and this scan is what caught it, before anything merged on top.
#
# The rules are the ones above, unchanged and unforked. What is different is the
# reporting: a public CI log must say WHERE the match is without repeating it,
# so `report_pull_request` prints the field, the line, the offset when it
# locates the match, and the rule -- never the excerpt.
# ---------------------------------------------------------------------------

#: The fields GitHub publishes on a pull request page, in the order they appear.
PULL_REQUEST_FIELDS = ("title", "body")


class PullRequestUnavailable(Exception):
    """The title and body could not be read, so no verdict can be supported."""


def scan_pull_request(fields):
    """Findings in a pull request's published fields, under the same rules.

    ``fields`` is one ``(name, text)`` pair per entry of ``PULL_REQUEST_FIELDS``,
    built once by the reader and shared with the report, so which fields a pull
    request has is written down in one place.

    ``markers=False`` because a pull request cannot carry a credible escape
    hatch; ``trailers=True`` because GitHub's squash box offers the body as the
    commit message and attribution is as routine there as it is in one. See
    ``line_exemptions``.
    """
    findings = []
    for field, text in fields:
        findings.extend(
            scan_text(f"pull request {field}", text or "", markers=False, trailers=True)
        )
    return findings


def _github_transport():
    """The GitHub reader ``commitcheck.py`` already owns.

    That script reads pull request bodies for a different reason -- release-please
    parses one as a commit message -- and its token resolution, slug resolution
    and error taxonomy are already the fail-closed ones this needs. A second copy
    here would be a second thing to keep right, and the two would drift.

    Imported at the point of use so the hooks, which never take this path, do not
    pay for it, and so an import that fails becomes a refusal rather than a
    traceback.
    """
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    try:
        import commitcheck
    except ImportError as exc:  # pragma: no cover - a broken checkout
        raise PullRequestUnavailable(f"cannot load the GitHub reader: {exc}") from exc
    return commitcheck


def fetch_pull_request(number, *, slug=None, root="."):
    """``(slug, fields)`` for one pull request, or ``PullRequestUnavailable``.

    ``fields`` is one ``(name, text)`` pair per entry of ``PULL_REQUEST_FIELDS``.
    Every failure -- including a failure to resolve the token or the repository,
    which shells out to ``git`` with no guard of its own -- is that exception.
    There is deliberately no path on which this returns empty text: a guard that
    cannot read the artefact must fail the check, because reporting "0 findings"
    for something it never saw is worse than not running -- it converts an
    unknown into an assurance.
    """
    github = _github_transport()
    try:
        token = github.github_token()
        slug = slug or github.repo_slug(root)
    except Exception as exc:
        raise PullRequestUnavailable(
            f"could not resolve a token or repository for pull request {number} ({exc})"
        ) from exc
    if not token:
        raise PullRequestUnavailable(
            "no GitHub token (set GITHUB_TOKEN or GH_TOKEN, or authenticate gh)"
        )
    if not slug:
        raise PullRequestUnavailable("no owner/name for this repository")
    try:
        data = github.pull_request(number, slug=slug, token=token)
    except Exception as exc:  # any failure to read the artefact is a refusal, not a pass
        raise PullRequestUnavailable(f"{slug}#{number} could not be read ({exc})") from exc
    if not isinstance(data, dict):
        raise PullRequestUnavailable(f"{slug}#{number} answered with no pull request")
    return slug, tuple((name, data.get(name) or "") for name in PULL_REQUEST_FIELDS)


def report_pull_request(findings, *, label, fields, stream=None):
    """Say what was found and where, without republishing any of it.

    A pull request check runs on a public log, so the excerpt the file report
    prints is exactly what must not appear here. The field, the line and the
    rule locate the match for the one person who can already see the text, and
    tell nobody else anything they did not have. The offset joins them only
    when the pass read the text as written: a finding from a decoded or joined
    view indexes a string that exists nowhere the reader can open.
    """
    stream = sys.stdout if stream is None else stream
    field_names = {f"pull request {name}": name for name, _ in fields}
    sizes = ", ".join(f"{field} {len(text)} chars" for field, text in fields)
    print(f"leakcheck: {label} ({sizes})", file=stream)
    if not findings:
        print(f"leakcheck: 0 findings in {len(fields)} pull request fields", file=stream)
        return
    print(f"leakcheck[{len(findings)}]{{field,line,offset,rule,pass}}:", file=stream)
    for finding in findings:
        field = field_names.get(finding.path, finding.path)
        offset = finding.column if finding.column is not None else "-"
        print(
            f"  {field},{finding.line_number},{offset},{finding.rule.name},{finding.pass_name}",
            file=stream,
        )
    print("rules:", file=stream)
    for name in sorted({finding.rule.name for finding in findings}):
        print(f"  {name}: {RULES_BY_NAME[name].message}", file=stream)
    print("help:", file=stream)
    print("  The matched text is deliberately NOT printed here: this log is public.", file=stream)
    print(
        "  Open the pull request, go to the line above, and replace the value with a", file=stream
    )
    print(
        "  synthetic one. An offset of `-` means the match was found in a decoded or", file=stream
    )
    print(
        "  joined view of the text, so only the line locates it. Captured tool output", file=stream
    )
    print("  is the usual source -- a pytest header carries a `rootdir:` line holding", file=stream)
    print("  an absolute path, and the warnings summary below it carries another:", file=stream)
    print("  the site-packages path of the interpreter that raised the warning, which", file=stream)
    print("  no choice of capture directory moves.", file=stream)
    print("  Editing the body re-runs this check; nothing else has to happen.", file=stream)
    print(
        f"  A line in a pull request cannot carry `{ALLOW_PREFIX}<rule>`, on purpose.", file=stream
    )


def check_pull_request(number, *, slug=None, root=".", stream=None):
    """Read one pull request and scan it. Any failure to read fails the check."""
    stream = sys.stdout if stream is None else stream
    if not RULES:
        print("leakcheck: no rules loaded; refusing to report a pull request clean", file=stream)
        return 1
    try:
        slug, fields = fetch_pull_request(number, slug=slug, root=root)
    except PullRequestUnavailable as exc:
        print(
            f"leakcheck: cannot read the pull request ({exc}).\n"
            "  A pull request title and body are published the moment they are written and\n"
            "  are in no checkout, so this is the only check that sees them. Refusing to\n"
            "  report a verdict it cannot support.",
            file=stream,
        )
        return 1
    findings = scan_pull_request(fields)
    report_pull_request(findings, label=f"{slug}#{number}", fields=fields, stream=stream)
    return 1 if findings else 0


# ---------------------------------------------------------------------------
# Private-word alarm for pull requests.
#
# Reads a newline-delimited list of plain words or phrases from the
# PRIVATE_WORDS environment variable (never from an argument) and scans every
# surface of a pull request: added/changed file contents and file names, commit
# messages, branch name, title, and body.
#
# Because this check runs on a public GitHub Actions log, its output is limited
# to match counts by place (for example "commit messages: 2"). No word, line,
# file name, position, or hash may appear in normal output, errors, or
# tracebacks.
# ---------------------------------------------------------------------------

PRIVATE_WORDS_ENV = "PRIVATE_WORDS"

PRIVATE_WORD_PLACES = (
    "file contents",
    "file names",
    "commit messages",
    "branch name",
    "title",
    "body",
)

FORK_SKIP_MESSAGE = "private word check skipped: pull request from a fork"


class _PrivateWordsError(Exception):
    """Static, leak-free failure reason for private-word mode."""


def _is_usable_private_entry(entry):
    """Whether ``entry`` can be matched as a private word or phrase.

    An entry must be non-empty, carry no control characters, and contain at
    least one letter or digit. Entries that begin or end with punctuation (such
    as ``/``, ``@``, or ``:``) are accepted; whole-word boundaries are applied
    only on sides where the entry itself begins or ends with a letter or digit.
    """
    if not entry:
        return False
    if any(
        ord(ch) < 0x20 or ord(ch) == 0x7F or unicodedata.category(ch).startswith("C")
        for ch in entry
    ):
        return False
    return any(ch.isalnum() for ch in entry)


def parse_private_words(raw):
    """Parse ``PRIVATE_WORDS`` text into ``(entries, unusable_count)``.

    One entry per line; blank lines and lines starting with ``#`` are ignored.
    Duplicate entries (case-insensitive) are collapsed while preserving order.
    """
    if raw is None:
        return (), 0
    raw = raw.lstrip("\ufeff")
    entries = []
    seen = set()
    unusable = 0
    for line in raw.splitlines():
        if line.startswith("#"):
            continue
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not _is_usable_private_entry(stripped):
            unusable += 1
            continue
        key = stripped.casefold()
        if key not in seen:
            seen.add(key)
            entries.append(stripped)
    return tuple(entries), unusable


def _private_word_pattern(entry):
    prefix = r"(?<![^\W_])" if entry[0].isalnum() else ""
    suffix = r"(?![^\W_])" if entry[-1].isalnum() else ""
    return f"{prefix}{re.escape(entry)}{suffix}"


def compile_private_words(entries):
    """Compile plain words or phrases into one case-insensitive regex.

    Word boundaries treat letters and digits as word characters and separators
    (including ``_``, ``-``, ``/``, and ``.``) as boundaries, and are required
    only on a side where the entry itself begins or ends with a letter or digit.
    """
    if not entries:
        return None
    ordered = sorted(entries, key=len, reverse=True)
    body = "|".join(_private_word_pattern(entry) for entry in ordered)
    return re.compile(f"(?:{body})", re.IGNORECASE)


def scan_private_words(
    pattern,
    *,
    file_contents=(),
    file_names=(),
    commit_messages=(),
    branch_name="",
    title="",
    body="",
):
    """Count whole-word matches of ``pattern`` in each pull request place."""
    if pattern is None:
        return dict.fromkeys(PRIVATE_WORD_PLACES, 0)

    def _count_all(texts):
        total = 0
        for text in texts:
            if text:
                total += sum(1 for _ in pattern.finditer(text))
        return total

    return {
        "file contents": _count_all(file_contents),
        "file names": _count_all(file_names),
        "commit messages": _count_all(commit_messages),
        "branch name": _count_all((branch_name,)),
        "title": _count_all((title,)),
        "body": _count_all((body,)),
    }


def report_private_words(counts, *, stream=None):
    """Print only match counts by place; never print words, lines, files, positions, or hashes."""
    stream = sys.stdout if stream is None else stream
    total = sum(counts.values())
    if total == 0:
        print("leakcheck: 0 private word matches", file=stream)
        return 0
    print("leakcheck: private word matches found", file=stream)
    for place in PRIVATE_WORD_PLACES:
        count = counts.get(place, 0)
        if count:
            print(f"  {place}: {count}", file=stream)
    return 1


def _is_fork_pull_request(data, *, slug):
    """Whether ``data`` describes a pull request opened from a fork repository."""
    head = data.get("head")
    base = data.get("base")
    head_repo = head.get("repo") if isinstance(head, dict) else None
    base_repo = base.get("repo") if isinstance(base, dict) else None
    base_full = (
        (base_repo.get("full_name") if isinstance(base_repo, dict) else None) or slug or ""
    ).strip()
    if not base_full:
        raise _PrivateWordsError("cannot determine pull request repository")
    head_full = (
        (head_repo.get("full_name") if isinstance(head_repo, dict) else None) or ""
    ).strip()
    return not head_full or head_full.casefold() != base_full.casefold()


def _github_paginated(github, path, *, token, max_pages=50):
    items = []
    sep = "&" if "?" in path else "?"
    for page in range(1, max_pages + 1):
        batch = github.github_json(f"{path}{sep}per_page=100&page={page}", token=token)
        if not isinstance(batch, list):
            raise _PrivateWordsError("cannot read pull request data from GitHub")
        items.extend(batch)
        if len(batch) < 100:
            break
    return items


def _fetch_pull_request_private_surfaces(github, number, *, data, slug, token):
    """Collect commit messages, added/changed file names and contents, branch, title, and body."""
    commits_data = _github_paginated(github, f"/repos/{slug}/pulls/{number}/commits", token=token)
    expected_commits = data.get("commits")
    if isinstance(expected_commits, int) and len(commits_data) < expected_commits:
        raise _PrivateWordsError("cannot read all pull request commits from GitHub")
    commit_messages = []
    for item in commits_data:
        if not isinstance(item, dict):
            raise _PrivateWordsError("cannot read pull request commits from GitHub")
        commit_obj = item.get("commit")
        if not isinstance(commit_obj, dict) or not isinstance(commit_obj.get("message"), str):
            raise _PrivateWordsError("cannot read pull request commits from GitHub")
        commit_messages.append(commit_obj["message"])

    files_data = _github_paginated(github, f"/repos/{slug}/pulls/{number}/files", token=token)
    expected_files = data.get("changed_files")
    if isinstance(expected_files, int) and len(files_data) < expected_files:
        raise _PrivateWordsError("cannot read all pull request files from GitHub")
    file_names = []
    file_contents = []
    for item in files_data:
        if not isinstance(item, dict):
            raise _PrivateWordsError("cannot read pull request files from GitHub")
        status = (item.get("status") or "").lower()
        if status == "removed":
            continue
        filename = item.get("filename")
        if not isinstance(filename, str) or not filename:
            raise _PrivateWordsError("cannot read pull request files from GitHub")
        file_names.append(filename)
        if not _readable(filename):
            continue
        blob_sha = item.get("sha")
        if not isinstance(blob_sha, str) or not blob_sha:
            raise _PrivateWordsError("cannot read pull request file contents from GitHub")
        blob = github.github_json(f"/repos/{slug}/git/blobs/{blob_sha}", token=token)
        if not isinstance(blob, dict):
            raise _PrivateWordsError("cannot read pull request file contents from GitHub")
        encoding = blob.get("encoding")
        raw_content = blob.get("content")
        if encoding == "base64" and isinstance(raw_content, str):
            text = _decode(base64.b64decode(raw_content))
            if text is not None:
                file_contents.append(text)
        elif encoding == "utf-8" and isinstance(raw_content, str):
            file_contents.append(raw_content)
        elif raw_content == "":
            file_contents.append("")
        else:
            raise _PrivateWordsError("cannot read pull request file contents from GitHub")

    head = data.get("head")
    branch_name = (head.get("ref") if isinstance(head, dict) else None) or ""
    title = data.get("title") or ""
    body = data.get("body") or ""
    return {
        "file_contents": file_contents,
        "file_names": file_names,
        "commit_messages": commit_messages,
        "branch_name": branch_name,
        "title": title,
        "body": body,
    }


def _check_pull_request_private_words(number, *, slug=None, root=".", stream=None):
    stream = sys.stdout if stream is None else stream
    pr_number = str(number).strip()
    if not pr_number.isdigit() or int(pr_number) <= 0:
        raise _PrivateWordsError("invalid pull request number")

    try:
        github = _github_transport()
        token = github.github_token()
        slug = slug or github.repo_slug(root)
    except Exception as exc:
        raise _PrivateWordsError("cannot resolve GitHub credentials or repository") from exc
    if not token:
        raise _PrivateWordsError("no GitHub token available to read the pull request")
    if not slug:
        raise _PrivateWordsError("no repository name available to read the pull request")

    try:
        data = github.pull_request(pr_number, slug=slug, token=token)
    except Exception as exc:
        raise _PrivateWordsError("cannot read pull request from GitHub") from exc
    if not isinstance(data, dict):
        raise _PrivateWordsError("cannot read pull request from GitHub")

    if _is_fork_pull_request(data, slug=slug):
        print(FORK_SKIP_MESSAGE, file=stream)
        return 0

    raw_words = os.environ.get(PRIVATE_WORDS_ENV)
    entries, unusable = parse_private_words(raw_words)
    if unusable:
        print(
            f"leakcheck: {unusable} unusable line(s) in {PRIVATE_WORDS_ENV} (ignored)",
            file=stream,
        )
    if not entries:
        print("leakcheck: private word list is not available", file=stream)
        return 1

    pattern = compile_private_words(entries)
    try:
        surfaces = _fetch_pull_request_private_surfaces(
            github, pr_number, data=data, slug=slug, token=token
        )
    except _PrivateWordsError:
        raise
    except Exception as exc:
        raise _PrivateWordsError("cannot read pull request data from GitHub") from exc

    counts = scan_private_words(pattern, **surfaces)
    return report_private_words(counts, stream=stream)


def check_pull_request_private_words(number, *, slug=None, root=".", stream=None):
    """Scan a pull request against PRIVATE_WORDS without leaking details.

    All exceptions are caught and turned into static messages so no word, line,
    file name, position, hash, or traceback can ever reach a public log.
    """
    stream = sys.stdout if stream is None else stream
    try:
        return _check_pull_request_private_words(number, slug=slug, root=root, stream=stream)
    except _PrivateWordsError as exc:
        print(f"leakcheck: {exc}", file=stream)
        return 1
    except Exception:
        print("leakcheck: private word check failed due to an internal error", file=stream)
        return 1


def _b64(payload):
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")


def synthetic_jwt():
    """Build a structurally valid, entirely fake JWT at run time.

    Encoding it here rather than writing the literal keeps the ``eyJ`` shape out
    of this file, so the scanner's own source stays clean under the condensed
    pass that this fixture exists to exercise.
    """
    return f"{_b64({'alg': 'HS256', 'typ': 'JWT'})}.{_b64({'sub': 'example'})}.c2lnbmF0dXJlaGVyZQ"


def dirty_fixture():
    """Synthetic dirty content, one file per rule, assembled at run time."""
    token = synthetic_jwt()
    head, payload, signature = token.split(".")
    return {
        "token.md": f"token: {token}\n",
        # The same token, split the way a careless paste or a source literal
        # splits one. Only the condensed pass sees this.
        "split.py": f'TOKEN = (\n    "{head}."\n    "{payload}."\n    "{signature}"\n)\n',
        "encoded.txt": f"u={urllib.parse.quote(token, safe='')}\n",
        "lan.txt": "host " + "192." + "168.1.42:8123\n",
        "cgnat.txt": "peer " + "100." + "101.102.103\n",
        "linklocal.txt": "addr " + "169." + "254.10.20\n",
        "ipv6.txt": "addr " + "fd12" + ":3456:789a::1\n",
        "remoteui.txt": "url https://" + "a1b2c3d4e5f6a7b8" + ".ui.nabu.casa\n",
        "mdns.txt": "url http://" + "homeassistant" + ".local:8123\n",
        "coords.txt": "latitude: " + "51.5" + "0736\n",
        "mac.txt": "mac " + "a4:c1" + ":38:9f:2b:7e\n",
        "run.sh": "source " + "/ho" + "me/" + "someone" + "/.env\n",
        "owner.txt": "contact " + "noreply" + "@" + "realcompany.co.uk\n",
        "curl.md": "curl -H 'Authorization: " + "Bearer " + "abcd1234efgh5678ijkl" + "'\n",
    }


def dirty_pasted_warnings(rootdir):
    """A block of pasted pytest output, rebuilt from fragments.

    The ``rootdir`` the capture ran from is a parameter because it is the knob
    reached for first: point it at a scratch directory and the header's
    ``rootdir:`` line reads harmless. The warnings summary under it still prints
    the absolute site-packages path of the interpreter that raised the warning
    -- a path no choice of capture directory moves, which is why the one leak
    this repository has had came through that line and not the header.
    """
    home = "/ho" + "me/" + "someone"
    site_packages = home + "/.local/lib/python3.12/site-packages"
    warning = site_packages + "/_pytest/config/__init__.py:1434"
    return (
        "```\n"
        "platform linux -- Python 3.12.0, pytest-8.0.0, pluggy-1.5.0\n"
        f"rootdir: {rootdir}\n"
        "collected 590 items\n"
        "\n"
        "========= warnings summary =========\n"
        f"{warning}\n"
        f"  {warning}: PytestConfigWarning: Unknown config option: cache_dir\n"
        "```\n"
    )


def dirty_pull_request():
    """The leak the pipeline's pasted evidence produces, rebuilt from fragments.

    One ``(field, text)`` pair per published field; the body's evidence block
    is ``dirty_pasted_warnings`` run from a home directory, the generic capture.
    """
    home = "/ho" + "me/" + "someone"
    return (
        ("title", "fix(ci): run the suite from " + home + "/checkout"),
        (
            "body",
            "## Evidence\n\n"
            "<details>\n<summary>pytest</summary>\n\n"
            + dirty_pasted_warnings(home + "/checkout")
            + "\n</details>\n",
        ),
    )


def clean_pull_request():
    """An ordinary pull request. A guard that fires on this gets switched off."""
    return (
        ("title", "fix(toon): keep decimal form inside the canonical range"),
        (
            "body",
            "## Intent\n\n"
            "`src/axi_toolkit/toon.py` formats through `Decimal(repr(value))` inside the range.\n\n"
            "```\n"
            "rootdir: /github/workspace\n"
            "collected 590 items\n"
            "```\n\n"
            "Verified against https://homeassistant.example.com with `light.example_lamp`.\n\n"
            "Co-authored-by: Someone <someone@example.org>\n",
        ),
    )


def run_demo():
    """Prove the scanner fails on dirty content without committing any.

    The findings are reported without their values, because this output is
    published: it runs in a public CI log as the first step of the pull request
    check, and the pipeline pastes it into bodies as evidence. The samples are
    leak-shaped by construction -- that is the proof -- so printing them makes
    the demo's own output fail the scan it precedes, which is exactly what the
    pull request that introduced that check did to itself. The exit code and
    the per-rule lines carry the demonstration; the values are the leak.
    """
    fixture = dirty_fixture()
    with tempfile.TemporaryDirectory() as directory:
        for name, content in fixture.items():
            (Path(directory) / name).write_text(content, encoding="utf-8")
        findings = scan_paths(sorted(fixture), root=directory)
    triggered = sorted({finding.rule.name for finding in findings})
    report(findings, scanned=len(fixture), label="synthetic dirty fixture", show_excerpt=False)
    missing = [rule.name for rule in RULES if rule.name not in triggered]
    if missing:
        print(f"error: the demo fixture did not trigger {', '.join(missing)}")
        return 1
    joined = [f for f in findings if f.pass_name == "joined"]
    if not joined:
        print("error: the condensed pass did not fire; a split token would go unnoticed")
        return 1
    # The pull request surface, proven the same way: a scanner that reaches a
    # file but not a pull request reads as a scanner with nothing to report.
    leaky = scan_pull_request(dirty_pull_request())
    fields = sorted({finding.path for finding in leaky})
    if len(fields) != len(PULL_REQUEST_FIELDS):
        print(
            f"error: the pull request scan missed a field; it saw {', '.join(fields) or 'nothing'}"
        )
        return 1
    if any(finding.column is None for finding in leaky):
        print("error: a pull request finding carried no offset to locate it by")
        return 1
    # The pasted-output leak is not only the header's rootdir line: a capture
    # run from a scratch directory reads harmless there, and the warnings
    # summary under it still prints the site-packages path of the interpreter
    # that raised the warning. That is the line that reached this repository's
    # own body, and the pull request fixture above cannot prove it -- its title
    # and its rootdir line satisfy both field checks while this line's shape
    # goes missed -- so it gets its own scan, with the header made harmless.
    incident = dirty_pasted_warnings("/scratch/capture")
    if not scan_pull_request((("body", incident),)):
        print(
            "error: the warnings-summary path in pasted pytest output was not "
            "caught; a scratch-directory capture leaves that line dirty"
        )
        return 1
    quiet = scan_pull_request(clean_pull_request())
    if quiet:
        print(
            "error: the pull request scan fired on an ordinary pull request: "
            + ", ".join(sorted({finding.rule.name for finding in quiet}))
        )
        return 1
    # Private-word mode, proven with made-up words across every place, ensuring
    # punctuation-edged entries work, longer words do not match, and no listed
    # word appears in the output.
    demo_entries, demo_unusable = parse_private_words(
        "# demo list\n\nquokka\namber lantern\n/banyan\n@fjord/\ncobalt:\n---\n"
    )
    if len(demo_entries) != 5 or demo_unusable != 1:
        print("error: private word parser did not separate usable entries from unusable lines")
        return 1
    demo_pattern = compile_private_words(demo_entries)
    demo_dirty = scan_private_words(
        demo_pattern,
        file_contents=("Spotted a QUOKKA at /BANYAN and user@fjord/repo.\n",),
        file_names=("docs/quokka_notes.md",),
        commit_messages=("feat: mention Amber Lantern and cobalt:8080\n",),
        branch_name="feat/quokka-demo",
        title="Add amber lantern note",
        body="See @FJORD/notes and /banyan/data.",
    )
    missed_places = [place for place in PRIVATE_WORD_PLACES if demo_dirty.get(place, 0) < 1]
    if missed_places:
        print(f"error: private word scan missed {', '.join(missed_places)}")
        return 1
    demo_clean = scan_private_words(
        demo_pattern,
        file_contents=("quokkas and prequokka and /banyans and precobalt:8080\n",),
        file_names=("docs/quokkas.md",),
        commit_messages=("feat: discuss quokkas and amber lanterns\n",),
        branch_name="feat/quokkas-demo",
        title="Discuss quokkas",
        body="No match in amber lanterns, /banyan2, or @fjords/.",
    )
    if sum(demo_clean.values()) != 0:
        print("error: private word scan matched inside a longer word")
        return 1
    demo_report = io.StringIO()
    demo_rc = report_private_words(demo_dirty, stream=demo_report)
    rendered = demo_report.getvalue()
    if demo_rc != 1:
        print("error: private word report did not return exit code 1 on matches")
        return 1
    if any(word.casefold() in rendered.casefold() for word in demo_entries):
        print("error: private word report printed a listed word")
        return 1
    print(f"demo: every rule fired ({', '.join(triggered)}); the scanner is working")
    print(
        f"demo: a pull request leaking an absolute path was caught in all "
        f"{len(PULL_REQUEST_FIELDS)} fields, the warnings-summary line of "
        f"pasted pytest output included, and an ordinary one was left alone"
    )
    print(
        f"demo: private word check matched all {len(PRIVATE_WORD_PLACES)} places, "
        "ignored longer words, and printed counts only"
    )
    return 0


def list_rules():
    print(f"rules[{len(RULES)}]{{rule,passes,detects}}:")
    for rule in RULES:
        passes = "line+joined" if rule.condensed else "line"
        print(f"  {rule.name},{passes},{rule.message}")
    print(f"allowances[{len(PATH_ALLOWANCES)}]{{path,rules}}:")
    for candidate, names in sorted(PATH_ALLOWANCES.items()):
        print(f"  {candidate},{'|'.join(sorted(names))}")
    print("surfaces[4]{surface,how}:")
    print("  tracked files,--staged (pre-commit hook) and the whole-tree scan")
    print("  commit message,--commit-msg (commit-msg hook)")
    print("  pull request title and body,--pull-request N (hygiene.yml, on edited too)")
    print(
        "  pull request private words,"
        "--pull-request N --private-words (reads PRIVATE_WORDS env; counts only)"
    )
    print("help:")
    print(f"  Exempt one line from one rule with `{ALLOW_PREFIX}<rule>`")
    print("  A file that cannot carry a marker is exempted per rule in PATH_ALLOWANCES")
    print("  Neither exemption applies to a pull request: it is editable after every check")
    return 0


def report(findings, *, scanned, label="tracked files", show_excerpt=True):
    """Print what was found, and where.

    ``show_excerpt=False`` keeps the location and the rule but not the value.
    A hook reading a private checkout wants the excerpt; the self-test does
    not, because its output is published -- a public CI log, and pull request
    bodies it gets pasted into as evidence -- and what it demonstrates with is
    leak-shaped by construction. The pull request reporter made the same
    move first, for the same reason.
    """
    if not findings:
        print(f"leakcheck: 0 findings in {scanned} {label}")
        return
    columns = "file,line,rule,pass,excerpt" if show_excerpt else "file,line,rule,pass"
    print(f"leakcheck[{len(findings)}]{{{columns}}}:")
    for finding in findings:
        line = f"  {finding.path},{finding.line_number},{finding.rule.name},{finding.pass_name}"
        if show_excerpt:
            line += f",{finding.excerpt!r}"
        print(line)
    print("rules:")
    for name in sorted({finding.rule.name for finding in findings}):
        print(f"  {name}: {RULES_BY_NAME[name].message}")
    print("help:")
    print("  Replace the value with a synthetic one: light.example_lamp, area 'Example Room',")
    print("  https://homeassistant.example.com, or read it from the environment instead.")
    print(f"  A line that must keep one shape can carry `{ALLOW_PREFIX}<rule>`.")
    print("  A `joined` finding was assembled across lines; the line shown is where it starts.")
    print("  A `decoded` finding matched a percent-decoded view of the line shown.")


def main(argv=None):
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if any(arg.startswith("--private-words=") for arg in raw_argv):
        print(
            "leakcheck: --private-words takes no value; pass entries through PRIVATE_WORDS",
            file=sys.stderr,
        )
        return 2

    parser = argparse.ArgumentParser(
        prog="leakcheck",
        description="Scan for installation-specific data that must not enter a public repository.",
    )
    parser.add_argument("paths", nargs="*", help="files or directories to scan")
    parser.add_argument("--staged", action="store_true", help="scan staged content instead")
    parser.add_argument("--commit-msg", metavar="PATH", help="scan a commit message file")
    parser.add_argument(
        "--pull-request",
        metavar="N",
        help="scan a pull request's title and body, read from GitHub",
    )
    parser.add_argument(
        "--private-words",
        action="store_true",
        help=(
            "scan a pull request against the PRIVATE_WORDS environment variable "
            "(counts only; one literal entry per line, # comments need their own line; "
            "requires --pull-request)"
        ),
    )
    parser.add_argument(
        "--no-excerpt",
        action="store_true",
        help="omit matched excerpts from file reports (for public logs)",
    )
    parser.add_argument(
        "--repo", metavar="OWNER/NAME", help="repository to ask about (default: origin)"
    )
    parser.add_argument("--demo", action="store_true", help="scan a synthetic dirty tree")
    parser.add_argument("--rules", action="store_true", help="list the rules and exit")
    parser.add_argument("--root", default=".", help="repository root (default: .)")
    args = parser.parse_args(raw_argv)

    if args.private_words:
        if args.pull_request is None:
            print("leakcheck: --private-words requires --pull-request N", file=sys.stderr)
            return 2
        if args.paths or args.staged or args.commit_msg or args.demo or args.rules:
            print(
                "leakcheck: --private-words accepts no paths or other scan modes",
                file=sys.stderr,
            )
            return 2
        return check_pull_request_private_words(args.pull_request, slug=args.repo, root=args.root)

    show_excerpt = not args.no_excerpt

    if args.rules:
        return list_rules()
    if args.demo:
        return run_demo()
    if args.pull_request is not None:
        return check_pull_request(args.pull_request, slug=args.repo, root=args.root)
    if args.commit_msg:
        findings = scan_commit_message(args.commit_msg)
        report(findings, scanned=1, label="commit message", show_excerpt=show_excerpt)
        return 1 if findings else 0
    if args.staged:
        findings, scanned = scan_staged(args.root)
        report(findings, scanned=scanned, label="staged files", show_excerpt=show_excerpt)
        return 1 if findings else 0

    if args.paths:
        collected = []
        for target in args.paths:
            base = Path(target)
            if not base.is_absolute():
                base = Path(args.root) / target
            for found in walk_files(base):
                try:
                    collected.append(str(found.relative_to(args.root)))
                except ValueError:
                    collected.append(str(found))
        paths = sorted(set(collected))
        label = "files"
    else:
        paths = tracked_files(args.root)
        label = "tracked files"
        if paths is None:
            paths = sorted({str(p) for p in walk_files(args.root)})

    findings = scan_paths(paths, root=args.root)
    report(findings, scanned=len(paths), label=label, show_excerpt=show_excerpt)
    return 1 if findings else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        if any(
            arg == "--private-words" or arg.startswith("--private-words=") for arg in sys.argv[1:]
        ):
            print("leakcheck: private word check failed due to an internal error")
            sys.exit(1)
        raise
