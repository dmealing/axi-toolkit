"""Tests for scripts/leakcheck.py: private-word PR scanning and public-log safety.

All entries used here are synthetic made-up words (and home-path / hostname
shapes are assembled from fragments at run time) so this file stays clean under
the scanner it tests.
"""

from __future__ import annotations

import base64
import importlib.util
import io
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
LEAKCHECK = ROOT / "scripts" / "leakcheck.py"


def _load_leakcheck():
    spec = importlib.util.spec_from_file_location("leakcheck", LEAKCHECK)
    module = importlib.util.module_from_spec(spec)
    sys.modules["leakcheck"] = module
    spec.loader.exec_module(module)
    return module


leakcheck = _load_leakcheck()


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _fake_github(
    *,
    pr_data: dict,
    commits: list[dict] | None = None,
    files: list[dict] | None = None,
    blobs: dict[str, dict] | None = None,
    token: str | None = "synthetic-token",
    slug: str | None = "example/axi-toolkit",
    on_json=None,
):
    """Build an in-memory stub matching the commitcheck GitHub transport surface."""
    commits = list(commits or [])
    files = list(files or [])
    blobs = dict(blobs or {})
    calls: list[str] = []

    def github_token():
        return token

    def repo_slug(_root="."):
        return slug

    def pull_request(number, *, slug, token, api_url=None):
        calls.append(f"/repos/{slug}/pulls/{number}")
        return pr_data

    def github_json(path, *, token, api_url=None):
        calls.append(path)
        if on_json is not None:
            return on_json(path)
        if "/commits?" in path:
            page = int(path.split("page=")[-1])
            start = (page - 1) * 100
            return commits[start : start + 100]
        if "/files?" in path:
            page = int(path.split("page=")[-1])
            start = (page - 1) * 100
            return files[start : start + 100]
        if "/git/blobs/" in path:
            sha = path.rsplit("/", 1)[-1]
            return blobs[sha]
        raise AssertionError(f"unexpected GitHub path: {path}")

    stub = types.SimpleNamespace(
        github_token=github_token,
        repo_slug=repo_slug,
        pull_request=pull_request,
        github_json=github_json,
        calls=calls,
    )
    return stub


def _same_repo_pr(
    *,
    title: str = "chore: routine cleanup",
    body: str = "No private words here.",
    branch: str = "feat/routine-cleanup",
    commits: int = 1,
    changed_files: int = 1,
) -> dict:
    return {
        "title": title,
        "body": body,
        "commits": commits,
        "changed_files": changed_files,
        "head": {"ref": branch, "repo": {"full_name": "example/axi-toolkit", "fork": False}},
        "base": {"ref": "main", "repo": {"full_name": "example/axi-toolkit", "fork": False}},
    }


# ---------------------------------------------------------------------------
# Entry parsing and whole-word matching
# ---------------------------------------------------------------------------


def test_parse_private_words_ignores_blanks_comments_and_duplicates():
    raw = (
        "\n"
        "  \n"
        "# leading comment\n"
        "   # indented comment\n"
        "quokka\n"
        "Amber Lantern\n"
        "QUOKKA\n"
        "  box-01  \n"
        "O'Brien\n"
    )
    entries, unusable = leakcheck.parse_private_words(raw)
    assert entries == ("quokka", "Amber Lantern", "box-01", "O'Brien")
    assert unusable == 0


def test_parse_private_words_counts_unusable_lines():
    raw = "quokka\n---\n///\n@/\n:::\nbad\x00nul\nbad\ttab\namber lantern\n"
    entries, unusable = leakcheck.parse_private_words(raw)
    assert entries == ("quokka", "amber lantern")
    assert unusable == 6


def test_parse_private_words_accepts_punctuation_edged_entries_and_leading_bom():
    raw = "\ufeff/banyan\n@fjord/\ncobalt:\nMaple St.\n.quokka.home\n@quokka_user\nbanyan-dir/\n_quokka_host\n"
    entries, unusable = leakcheck.parse_private_words(raw)
    assert entries == (
        "/banyan",
        "@fjord/",
        "cobalt:",
        "Maple St.",
        ".quokka.home",
        "@quokka_user",
        "banyan-dir/",
        "_quokka_host",
    )
    assert unusable == 0


def test_punctuation_edged_entries_apply_word_boundaries_only_on_alnum_sides():
    entries, unusable = leakcheck.parse_private_words(
        "\ufeff/banyan\n@fjord/\ncobalt:\nMaple St.\n.quokka.home\n@quokka_user\nbanyan-dir/\n_quokka_host\n"
    )
    assert unusable == 0
    pattern = leakcheck.compile_private_words(entries)

    # Leading slash (with BOM on line 1): no left boundary, right boundary required.
    for text in ("/banyan", "root/banyan/file.txt", "prefix/BANYAN", "path/banyan_dir"):
        assert leakcheck.scan_private_words(pattern, body=text)["body"] == 1, text
    for text in ("/banyans", "root/banyan2", "banyan"):
        assert leakcheck.scan_private_words(pattern, body=text)["body"] == 0, text

    # Trailing slash: left boundary required, no right boundary.
    for text in ("banyan-dir/", "path/banyan-dir/file.txt", "BANYAN-DIR/sub"):
        assert leakcheck.scan_private_words(pattern, body=text)["body"] == 1, text
    for text in ("mybanyan-dir/file.txt", "2banyan-dir/sub", "banyan-dir"):
        assert leakcheck.scan_private_words(pattern, body=text)["body"] == 0, text

    # Leading @ with trailing slash: neither side requires a word boundary.
    for text in ("@fjord/", "user@fjord/repo", "git@FJORD/project.git", "x@fjord/y"):
        assert leakcheck.scan_private_words(pattern, body=text)["body"] == 1, text
    for text in ("@fjords/", "fjord/", "@fjord"):
        assert leakcheck.scan_private_words(pattern, body=text)["body"] == 0, text

    # Leading @: no left boundary, right boundary required.
    for text in ("@quokka_user", "ping @QUOKKA_USER!", "foo@quokka_user.example"):
        assert leakcheck.scan_private_words(pattern, body=text)["body"] == 1, text
    for text in ("@quokka_users", "@quokka_user2", "quokka_user"):
        assert leakcheck.scan_private_words(pattern, body=text)["body"] == 0, text

    # Trailing colon: left boundary required, no right boundary.
    for text in ("cobalt:", "cobalt:8080", "COBALT:path", "host_cobalt:443", "at cobalt:1"):
        assert leakcheck.scan_private_words(pattern, body=text)["body"] == 1, text
    for text in ("precobalt:8080", "mycobalt:path", "2cobalt:80", "cobalt"):
        assert leakcheck.scan_private_words(pattern, body=text)["body"] == 0, text

    # Trailing period: left boundary required, no right boundary, dot is literal.
    for text in ("123 Maple St.", "MAPLE ST. apt 4", "Maple St.foo"):
        assert leakcheck.scan_private_words(pattern, body=text)["body"] == 1, text
    for text in ("aMaple St.", "123 Maple StX", "123 Maple St"):
        assert leakcheck.scan_private_words(pattern, body=text)["body"] == 0, text

    # Leading dot: no left boundary, right boundary required, dots are literal.
    for text in ("box.quokka.home", ".QUOKKA.HOME", "https://api.quokka.home/v1"):
        assert leakcheck.scan_private_words(pattern, body=text)["body"] == 1, text
    for text in ("box.quokka.homes", "boxXquokkaXhome", "quokka.home"):
        assert leakcheck.scan_private_words(pattern, body=text)["body"] == 0, text

    # Leading underscore: no left boundary, right boundary required.
    for text in ("_quokka_host", "my_quokka_host", "x_QUOKKA_HOST=1"):
        assert leakcheck.scan_private_words(pattern, body=text)["body"] == 1, text
    for text in ("_quokka_hosts", "my_quokka_host2", "quokka_host"):
        assert leakcheck.scan_private_words(pattern, body=text)["body"] == 0, text


def test_private_words_pr_scan_with_punctuation_edged_entries_counts_only(monkeypatch):
    stub = _fake_github(
        pr_data=_same_repo_pr(
            title="chore: reference cobalt:8080",
            body="cloned from git@fjord/repo and /banyan/data",
            branch="feat/clean-branch",
            commits=1,
            changed_files=1,
        ),
        commits=[{"commit": {"message": "fix: touch root/banyan"}}],
        files=[{"filename": "docs/notes.md", "status": "added", "sha": "aaa111"}],
        blobs={
            "aaa111": {
                "encoding": "base64",
                "content": _b64("user@FJORD/notes and COBALT:443\n"),
            }
        },
    )
    monkeypatch.setattr(leakcheck, "_github_transport", lambda: stub)
    monkeypatch.setenv("PRIVATE_WORDS", "/banyan\n@fjord/\ncobalt:\n")

    buf = io.StringIO()
    rc = leakcheck.check_pull_request_private_words(42, stream=buf)
    output = buf.getvalue()
    assert rc == 1
    assert "unusable" not in output.casefold()
    assert "  file contents: 2\n" in output
    assert "  commit messages: 1\n" in output
    assert "  title: 1\n" in output
    assert "  body: 2\n" in output
    for forbidden in ("/banyan", "banyan", "@fjord/", "fjord", "cobalt:", "cobalt", "aaa111"):
        assert forbidden not in output.casefold()


def test_whole_word_case_insensitive_and_literal_matching():
    entries, unusable = leakcheck.parse_private_words("quokka\namber lantern\nbox.01\na+b\n")
    assert unusable == 0
    pattern = leakcheck.compile_private_words(entries)

    # Positive matches: case-insensitive, phrases, separator boundaries, literals.
    for text in (
        "quokka",
        "QUOKKA",
        "Found a Quokka yesterday.",
        "docs/quokka_notes.md",
        "feat/quokka-fix",
        "walk down Amber Lantern now",
        "host is box.01 here",
        "formula a+b works",
    ):
        counts = leakcheck.scan_private_words(pattern, body=text)
        assert counts["body"] == 1, f"expected match in {text!r}"

    # Negative matches: inside longer words, or regex metacharacter expansion.
    for text in (
        "quokkas",
        "prequokka",
        "quokka2",
        "2quokka",
        "amber lanterns",
        "chamber lantern",
        "host is boxX01 here",
        "formula aaab works",
    ):
        counts = leakcheck.scan_private_words(pattern, body=text)
        assert counts["body"] == 0, f"unexpected match in {text!r}"


# ---------------------------------------------------------------------------
# Pull request scanning: every place, counts only, no leaks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("place", "pr_overrides", "commits", "files", "blobs", "expected_count"),
    [
        (
            "file contents",
            {"commits": 1, "changed_files": 2},
            [{"commit": {"message": "chore: add files"}}],
            [
                {"filename": "docs/notes.md", "status": "added", "sha": "aaa111"},
                {"filename": "docs/old.md", "status": "removed", "sha": "bbb222"},
            ],
            {"aaa111": {"encoding": "base64", "content": _b64("Quokka and amber lantern\n")}},
            2,
        ),
        (
            "file names",
            {"commits": 1, "changed_files": 2},
            [{"commit": {"message": "chore: add assets"}}],
            [
                {"filename": "docs/quokka_guide.md", "status": "added", "sha": "aaa111"},
                {"filename": "img/quokka.png", "status": "added", "sha": "ccc333"},
            ],
            {"aaa111": {"encoding": "base64", "content": _b64("clean content\n")}},
            2,
        ),
        (
            "commit messages",
            {"commits": 2, "changed_files": 0},
            [
                {"commit": {"message": "fix: mention quokka"}},
                {"commit": {"message": "docs: note\n\nRefers to AMBER LANTERN."}},
            ],
            [],
            {},
            2,
        ),
        (
            "branch name",
            {"branch": "feat/quokka-experiment", "commits": 1, "changed_files": 0},
            [{"commit": {"message": "chore: clean"}}],
            [],
            {},
            1,
        ),
        (
            "title",
            {"title": "feat: add Amber Lantern config", "commits": 1, "changed_files": 0},
            [{"commit": {"message": "chore: clean"}}],
            [],
            {},
            1,
        ),
        (
            "body",
            {"body": "Tested against QUOKKA twice: quokka.", "commits": 1, "changed_files": 0},
            [{"commit": {"message": "chore: clean"}}],
            [],
            {},
            2,
        ),
    ],
)
def test_private_words_matches_every_place_and_prints_counts_only(
    monkeypatch, place, pr_overrides, commits, files, blobs, expected_count
):
    stub = _fake_github(
        pr_data=_same_repo_pr(**pr_overrides),
        commits=commits,
        files=files,
        blobs=blobs,
    )
    monkeypatch.setattr(leakcheck, "_github_transport", lambda: stub)
    monkeypatch.setenv("PRIVATE_WORDS", "quokka\namber lantern\n")

    buf = io.StringIO()
    rc = leakcheck.check_pull_request_private_words(42, stream=buf)
    output = buf.getvalue()

    assert rc == 1
    assert f"  {place}: {expected_count}\n" in output
    # Only the matching place should appear as a count line.
    for other in leakcheck.PRIVATE_WORD_PLACES:
        if other != place:
            assert f"  {other}:" not in output
    # Never leak words, file names, branch names, or hashes.
    lower = output.casefold()
    for forbidden in (
        "quokka",
        "amber lantern",
        "docs/notes.md",
        "docs/quokka_guide.md",
        "img/quokka.png",
        "aaa111",
        "bbb222",
        "ccc333",
        "feat/quokka-experiment",
    ):
        assert forbidden not in lower


def test_private_words_clean_pr_with_longer_words_passes(monkeypatch):
    stub = _fake_github(
        pr_data=_same_repo_pr(
            title="chore: mention quokkas",
            body="Only prequokka and amber lanterns appear here.",
            branch="feat/quokkas-update",
            commits=1,
            changed_files=2,
        ),
        commits=[{"commit": {"message": "chore: update quokkas"}}],
        files=[
            {"filename": "docs/quokkas.md", "status": "modified", "sha": "abc123"},
            {"filename": "data/raw.bin", "status": "added", "sha": "def456"},
        ],
        blobs={
            "abc123": {"encoding": "base64", "content": _b64("No whole word in quokkas.\n")},
            "def456": {"encoding": "base64", "content": base64.b64encode(b"\xff\xfe\x00").decode()},
        },
    )
    monkeypatch.setattr(leakcheck, "_github_transport", lambda: stub)
    monkeypatch.setenv("PRIVATE_WORDS", "# list\n\nquokka\namber lantern\n")

    buf = io.StringIO()
    rc = leakcheck.check_pull_request_private_words(42, stream=buf)
    assert rc == 0
    assert buf.getvalue().strip() == "leakcheck: 0 private word matches"


def test_private_words_unusable_lines_reported_as_count_only(monkeypatch):
    stub = _fake_github(
        pr_data=_same_repo_pr(commits=1, changed_files=0),
        commits=[{"commit": {"message": "chore: clean"}}],
    )
    monkeypatch.setattr(leakcheck, "_github_transport", lambda: stub)
    monkeypatch.setenv("PRIVATE_WORDS", "quokka\n---\nbad\tsecret\n")

    buf = io.StringIO()
    rc = leakcheck.check_pull_request_private_words(42, stream=buf)
    output = buf.getvalue()
    assert rc == 0
    assert "2 unusable line(s)" in output
    assert "bad" not in output
    assert "secret" not in output
    assert "---" not in output
    assert "quokka" not in output


def test_private_words_paginates_commits_and_files(monkeypatch):
    commits = [{"commit": {"message": f"chore: commit {i}"}} for i in range(105)]
    commits[104] = {"commit": {"message": "fix: trailing quokka"}}
    files = [{"filename": f"f{i}.txt", "status": "added", "sha": f"sha{i}"} for i in range(105)]
    blobs = {f"sha{i}": {"encoding": "base64", "content": _b64("clean\n")} for i in range(105)}
    blobs["sha104"] = {"encoding": "base64", "content": _b64("hidden quokka\n")}

    stub = _fake_github(
        pr_data=_same_repo_pr(commits=105, changed_files=105),
        commits=commits,
        files=files,
        blobs=blobs,
    )
    monkeypatch.setattr(leakcheck, "_github_transport", lambda: stub)
    monkeypatch.setenv("PRIVATE_WORDS", "quokka\n")

    buf = io.StringIO()
    rc = leakcheck.check_pull_request_private_words(9, stream=buf)
    output = buf.getvalue()
    assert rc == 1
    assert "  file contents: 1\n" in output
    assert "  commit messages: 1\n" in output
    assert "quokka" not in output.casefold()
    assert "sha104" not in output
    assert "f104.txt" not in output


# ---------------------------------------------------------------------------
# Fork PR and missing secret behavior
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "head_repo",
    [
        {"full_name": "contributor/axi-toolkit", "fork": True},
        None,
    ],
)
def test_fork_pull_request_skips_cleanly_without_secret(monkeypatch, head_repo):
    pr_data = {
        "title": "feat: community contribution",
        "body": "Body text.",
        "head": {"ref": "patch-1", "repo": head_repo},
        "base": {"ref": "main", "repo": {"full_name": "example/axi-toolkit", "fork": False}},
    }
    stub = _fake_github(pr_data=pr_data)
    monkeypatch.setattr(leakcheck, "_github_transport", lambda: stub)
    monkeypatch.delenv("PRIVATE_WORDS", raising=False)

    buf = io.StringIO()
    rc = leakcheck.check_pull_request_private_words(17, stream=buf)
    assert rc == 0
    assert buf.getvalue().strip() == "private word check skipped: pull request from a fork"
    # Never fetches commits, files, or blobs for a fork PR.
    assert stub.calls == ["/repos/example/axi-toolkit/pulls/17"]


@pytest.mark.parametrize(
    "env_value",
    [
        None,
        "",
        "   \n\n",
        "# comment only\n\n",
        "---\n///\n",
    ],
)
def test_missing_or_empty_secret_fails_closed_on_same_repo_pr(monkeypatch, env_value):
    stub = _fake_github(pr_data=_same_repo_pr())
    monkeypatch.setattr(leakcheck, "_github_transport", lambda: stub)
    if env_value is None:
        monkeypatch.delenv("PRIVATE_WORDS", raising=False)
    else:
        monkeypatch.setenv("PRIVATE_WORDS", env_value)

    buf = io.StringIO()
    rc = leakcheck.check_pull_request_private_words(42, stream=buf)
    output = buf.getvalue()
    assert rc == 1
    assert "not available" in output.casefold()
    assert "///" not in output
    assert "---" not in output


# ---------------------------------------------------------------------------
# Forced failures and CLI argument safety: nothing of the list leaks
# ---------------------------------------------------------------------------


def test_forced_failure_during_fetch_leaks_nothing(monkeypatch):
    secret_word = "zephyrwolf"
    fake_hash = "deadbeefcafebabe1234567890abcdef12345678"
    fake_file = "secret_zephyrwolf_notes.py"

    def explode(_path):
        raise RuntimeError(f"boom {secret_word} in {fake_file} at {fake_hash} line 42")

    stub = _fake_github(pr_data=_same_repo_pr(), on_json=explode)
    monkeypatch.setattr(leakcheck, "_github_transport", lambda: stub)
    monkeypatch.setenv("PRIVATE_WORDS", f"{secret_word}\n")

    buf = io.StringIO()
    rc = leakcheck.check_pull_request_private_words(42, stream=buf)
    output = buf.getvalue()
    assert rc == 1
    assert "Traceback" not in output
    for forbidden in (secret_word, fake_hash, fake_file, "line 42"):
        assert forbidden not in output


def test_forced_failure_during_scan_leaks_nothing(monkeypatch):
    secret_word = "banyanridge"
    fake_hash = "0123456789abcdef0123456789abcdef01234567"

    stub = _fake_github(
        pr_data=_same_repo_pr(commits=1, changed_files=0),
        commits=[{"commit": {"message": "chore: clean"}}],
    )
    monkeypatch.setattr(leakcheck, "_github_transport", lambda: stub)
    monkeypatch.setenv("PRIVATE_WORDS", f"{secret_word}\n")

    def boom(*_args, **_kwargs):
        raise ValueError(f"internal error near {secret_word} commit {fake_hash}")

    monkeypatch.setattr(leakcheck, "scan_private_words", boom)

    buf = io.StringIO()
    rc = leakcheck.check_pull_request_private_words(42, stream=buf)
    output = buf.getvalue()
    assert rc == 1
    assert "Traceback" not in output
    assert secret_word not in output
    assert fake_hash not in output


def test_cli_never_accepts_private_words_from_argument_or_leaks_on_failure():
    secret_word = "cobaltfjord"

    # Passing a value with --private-words=WORD must be refused without echoing WORD.
    r1 = subprocess.run(
        [sys.executable, str(LEAKCHECK), "--pull-request", "1", f"--private-words={secret_word}"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r1.returncode == 2
    assert secret_word not in r1.stdout
    assert secret_word not in r1.stderr

    # Passing a positional argument alongside --private-words must be refused without echoing it.
    r2 = subprocess.run(
        [sys.executable, str(LEAKCHECK), "--pull-request", "1", "--private-words", secret_word],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r2.returncode == 2
    assert secret_word not in r2.stdout
    assert secret_word not in r2.stderr

    # --private-words without --pull-request is refused.
    r3 = subprocess.run(
        [sys.executable, str(LEAKCHECK), "--private-words"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r3.returncode == 2

    # Subprocess with PRIVATE_WORDS set and a forced failure (bad PR number / no network)
    # must never print the secret word or a traceback on stdout or stderr.
    env = {k: v for k, v in os.environ.items() if k not in ("GITHUB_TOKEN", "GH_TOKEN")}
    env["PRIVATE_WORDS"] = f"{secret_word}\n"
    r4 = subprocess.run(
        [sys.executable, str(LEAKCHECK), "--pull-request", "not-a-number", "--private-words"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert r4.returncode == 1
    assert "Traceback" not in r4.stdout
    assert "Traceback" not in r4.stderr
    assert secret_word not in r4.stdout
    assert secret_word not in r4.stderr


# ---------------------------------------------------------------------------
# Existing pull request scan and --no-excerpt never echo home paths or hostnames
# ---------------------------------------------------------------------------


def test_existing_pull_request_report_never_prints_home_path_or_machine_name():
    home_path = "/ho" + "me/" + "someone" + "/checkout"
    lan_host = "workstation" + ".local"
    fields = (
        ("title", f"fix: ran on {lan_host}"),
        ("body", f"rootdir: {home_path}\nhost: {lan_host}\n"),
    )
    findings = leakcheck.scan_pull_request(fields)
    assert {f.rule.name for f in findings} >= {"home-path", "lan-hostname"}

    buf = io.StringIO()
    leakcheck.report_pull_request(findings, label="example/repo#1", fields=fields, stream=buf)
    output = buf.getvalue()
    assert "home-path" in output
    assert "lan-hostname" in output
    assert home_path not in output
    assert lan_host not in output


def test_no_excerpt_flag_never_prints_home_path_or_machine_name(tmp_path):
    home_path = "/ho" + "me/" + "someone" + "/checkout"
    lan_host = "workstation" + ".local"
    sample = tmp_path / "sample.txt"
    sample.write_text(f"path={home_path}\nhost={lan_host}\n", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(LEAKCHECK), "--no-excerpt", str(sample)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "home-path" in result.stdout
    assert "lan-hostname" in result.stdout
    assert home_path not in result.stdout
    assert lan_host not in result.stdout
    assert home_path not in result.stderr
    assert lan_host not in result.stderr


# ---------------------------------------------------------------------------
# --demo self-test
# ---------------------------------------------------------------------------


def test_demo_covers_private_words_and_leaks_nothing():
    result = subprocess.run(
        [sys.executable, str(LEAKCHECK), "--demo"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "private word check matched all 6 places" in result.stdout
    for word in ("quokka", "amber lantern", "/banyan", "banyan", "@fjord/", "fjord", "cobalt:"):
        assert word not in result.stdout.casefold()
    assert result.stderr == ""
