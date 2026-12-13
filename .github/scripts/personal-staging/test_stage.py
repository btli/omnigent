"""Offline tests for the personal-staging composer.

Every scenario runs against throwaway local git repos: a bare "upstream"
(with refs/pull/N/head refs standing in for GitHub PR refs), a bare "fork"
(push target), and a working clone. No network, no gh.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import stage as stage_mod

DATE = dt.date(2026, 8, 9)
STAMP = "20260809"


def git(cwd, *args, check=True):
    return subprocess.run(["git", *args], cwd=cwd, check=check, text=True, capture_output=True)


def commit_file(repo: Path, name: str, content: str, msg: str) -> str:
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(content)
    git(repo, "add", name)
    git(repo, "commit", "--no-verify", "-m", msg)
    return git(repo, "rev-parse", "HEAD").stdout.strip()


class Env:
    """upstream bare repo + fork bare repo + working clone with both remotes."""

    def __init__(self, tmp_path: Path):
        self.upstream = tmp_path / "upstream.git"
        self.fork = tmp_path / "fork.git"
        self.work = tmp_path / "work"
        self.seed = tmp_path / "seed"
        for bare in (self.upstream, self.fork):
            bare.mkdir()
            git(bare, "init", "--bare")
        self.seed.mkdir()
        git(self.seed, "init", "-b", "main")
        git(self.seed, "config", "user.name", "t")
        git(self.seed, "config", "user.email", "t@t")
        commit_file(
            self.seed, "pyproject.toml", '[project]\nname = "x"\nversion = "1.2.3.dev0"\n', "base"
        )
        git(self.seed, "push", str(self.fork), "main")
        self.initial_refs = git(self.seed, "ls-remote", str(self.fork)).stdout.strip()
        commit_file(self.seed, "a.txt", "base\n", "add a")
        git(self.seed, "push", str(self.upstream), "main")

        self.work.mkdir()
        git(self.work, "init", "-b", "main")
        git(self.work, "config", "user.name", "t")
        git(self.work, "config", "user.email", "t@t")
        git(self.work, "remote", "add", "upstream", str(self.upstream))
        git(self.work, "remote", "add", "origin", str(self.fork))

    def add_pr(self, number: int, filename: str, content: str) -> dict:
        """Branch off upstream main, one commit, exposed as refs/pull/N/head."""
        branch = f"pr-{number}"
        git(self.seed, "checkout", "-q", "main")
        git(self.seed, "checkout", "-q", "-b", branch)
        oid = commit_file(self.seed, filename, content, f"pr {number}")
        git(self.seed, "push", str(self.upstream), f"{branch}:refs/pull/{number}/head")
        return {"number": number, "headRefName": branch, "headRefOid": oid}

    def add_fork_branch(self, name: str, filename: str, content: str) -> str:
        """Branch off upstream main, one commit, pushed to the fork remote."""
        git(self.seed, "checkout", "-q", "main")
        git(self.seed, "checkout", "-q", "-b", name)
        oid = commit_file(self.seed, filename, content, f"fork branch {name}")
        git(self.seed, "push", str(self.fork), f"{name}:refs/heads/{name}")
        return oid

    def advance_fork_branch(self, name: str, filename: str, content: str) -> str:
        git(self.seed, "checkout", "-q", name)
        oid = commit_file(self.seed, filename, content, f"fork branch {name} update")
        git(self.seed, "push", str(self.fork), f"{name}:refs/heads/{name}")
        return oid

    def advance_pr(self, number: int, filename: str, content: str) -> dict:
        """New head on an existing PR branch, force-pushed to its pull ref."""
        branch = f"pr-{number}"
        git(self.seed, "checkout", "-q", branch)
        oid = commit_file(self.seed, filename, content, f"pr {number} update")
        git(self.seed, "push", "-f", str(self.upstream), f"{branch}:refs/pull/{number}/head")
        return {"number": number, "headRefName": branch, "headRefOid": oid}

    def advance_main(self, filename: str, content: str) -> str:
        git(self.seed, "checkout", "-q", "main")
        sha = commit_file(self.seed, filename, content, f"main: {filename}")
        git(self.seed, "push", str(self.upstream), "main")
        return sha

    def fork_ref(self, ref: str) -> str:
        out = git(self.work, "ls-remote", str(self.fork), ref).stdout.strip()
        return out.split("\t")[0] if out else ""

    def fork_log(self, ref: str) -> str:
        return git(self.fork, "log", "--format=%s", ref).stdout

    def run(self, prs, date=DATE, **kwargs) -> dict:
        return stage_mod.stage(self.work, prs, date, **kwargs)


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


@pytest.fixture
def pushes(monkeypatch):
    """Record the argv of every `git push` the composer issues (still running
    them), so tests can assert exactly which refs and leases were used."""
    recorded: list[tuple] = []
    real_git = stage_mod.git

    def spy(cwd, *args, **kwargs):
        if args and args[0] == "push":
            recorded.append(args)
        return real_git(cwd, *args, **kwargs)

    monkeypatch.setattr(stage_mod, "git", spy)
    return recorded


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch):
    """The extras fetch sleeps between retries in production; no test waits."""
    monkeypatch.setattr(stage_mod, "EXTRA_FETCH_BACKOFF_S", 0)


def _drop_merge_rr_lock_after_fetch(monkeypatch, ref_fragment: str):
    real_git = stage_mod.git
    dropped = False

    def lock_after_fetch(cwd, *args, **kwargs):
        nonlocal dropped
        lock = Path(cwd) / ".git" / "rr-cache" / "MERGE_RR.lock"
        result = real_git(cwd, *args, **kwargs)
        if not dropped and args[:1] == ("fetch",) and ref_fragment in args:
            lock.parent.mkdir(parents=True, exist_ok=True)
            lock.write_text("held by background maintenance\n")
            dropped = True
        if dropped and "merge" in args and result.returncode != 0:
            return subprocess.CompletedProcess(
                args,
                128,
                result.stdout,
                f"fatal: Unable to create '{lock}': File exists.\n",
            )
        return result

    monkeypatch.setattr(stage_mod, "git", lock_after_fetch)


def test_merges_prs_ascending_and_pushes_staging(env):
    pr9 = env.add_pr(9, "nine.txt", "9\n")
    pr4 = env.add_pr(4, "four.txt", "4\n")
    report = env.run([pr9, pr4])

    assert [p["pr"] for p in report["applied"]] == [4, 9]
    assert report["skipped"] == []
    assert env.fork_ref("refs/heads/staging") == report["staging_sha"]
    log = env.fork_log("staging")
    # ascending: #4 merged first, so #9's merge commit is newer
    assert log.index("merge PR #9") < log.index("merge PR #4")


def test_conflicting_pr_skipped_with_paths(env):
    good = env.add_pr(2, "b.txt", "ok\n")
    bad = env.add_pr(3, "a.txt", "conflicting\n")
    env.advance_main("a.txt", "moved on\n")

    report = env.run([good, bad])
    assert [p["pr"] for p in report["applied"]] == [2]
    assert report["skipped"] == [
        {"pr": 3, "branch": "pr-3", "conflict_paths": ["a.txt"], "source": "open"}
    ]
    # the good PR still landed on staging
    assert "merge PR #2" in env.fork_log("staging")


def test_conflicting_extra_skipped_with_paths(env):
    env.add_pr(3, "a.txt", "conflicting\n")
    env.advance_main("a.txt", "moved on\n")

    report = env.run(stage_mod.merge_stream([], [3]))

    assert report["applied"] == []
    assert report["skipped"] == [
        {"pr": 3, "branch": "pull/3/head", "conflict_paths": ["a.txt"], "source": "extra"}
    ]
    rendered = stage_mod.notes(report, signed=True)
    assert "## Skipped PRs (1)" in rendered
    assert "#3" in rendered and "merge conflict: `a.txt`" in rendered


@pytest.mark.parametrize("source", ["open", "extra"])
def test_merge_rr_lock_failure_is_loud_for_open_and_extra_pins(env, monkeypatch, source):
    first = env.add_pr(1, "a.txt", "first\n")
    second = env.add_pr(2, "a.txt", "second\n")
    prs = [first, second] if source == "open" else stage_mod.merge_stream([], [1, 2])
    _drop_merge_rr_lock_after_fetch(monkeypatch, "refs/pull/2/head")

    with pytest.raises(stage_mod.StageError, match=r"MERGE_RR\.lock"):
        env.run(prs)


@pytest.mark.parametrize(
    "stderr",
    [
        "fatal: unable to create '.git/rr-cache/merge_rr.LOCK': file exists",
        "fatal: Unable to create '.git/index.lock': File exists",
    ],
)
def test_git_lock_failure_signatures_are_case_insensitive(stderr):
    assert stage_mod._is_git_lock_failure(stderr)


def _rescuable_pr(env) -> dict:
    """A PR whose MERGE conflicts but whose REBASE succeeds.

    Commit A's patch later lands upstream verbatim and then evolves on the
    same lines, so merging the head three-ways conflicts on ``a.txt``;
    replaying commit by commit drops A by patch-id and applies B cleanly.
    """
    env.add_pr(5, "a.txt", "fixed\n")  # commit A: base -> fixed
    git(env.seed, "checkout", "-q", "pr-5")
    oid = commit_file(env.seed, "b5.txt", "5\n", "pr 5 b")  # commit B: new file
    git(env.seed, "push", "-f", str(env.upstream), "pr-5:refs/pull/5/head")
    git(env.seed, "push", str(env.fork), "pr-5:refs/heads/pr-5")
    env.advance_main("a.txt", "fixed\n")  # upstream lands A's content…
    env.advance_main("a.txt", "fixed more\n")  # …then evolves it
    return {"number": 5, "headRefName": "pr-5", "headRefOid": oid}


@pytest.mark.parametrize("base_metadata", [{}, {"baseRefName": None}], ids=["missing", "null"])
def test_conflicting_pr_rescued_by_rebase(env, base_metadata):
    pr = {**_rescuable_pr(env), **base_metadata}

    report = env.run([pr])
    [entry] = report["applied"]
    assert entry["pr"] == 5
    assert entry["rebased_from"] == pr["headRefOid"]
    assert entry["pushed_back"] is True
    assert report["skipped"] == []
    # the fork branch was refreshed to the rescued head this run composed
    assert env.fork_ref("refs/heads/pr-5") == entry["oid"]
    assert "merge PR #5" in env.fork_log("staging")


def test_conflicting_stacked_pr_skips_rebase_rescue(env, monkeypatch, pushes):
    pr = {
        **_rescuable_pr(env),
        "baseRefName": "stack/a|b`c",
        "isDraft": False,
        "author": {"login": "btli"},
    }
    real_run = subprocess.run

    def list_prs(args, **kwargs):
        if args[:3] == ["gh", "pr", "list"]:
            fields = args[args.index("--json") + 1].split(",")
            return subprocess.CompletedProcess(
                args, 0, json.dumps([{field: pr[field] for field in fields}]), ""
            )
        return real_run(args, **kwargs)

    monkeypatch.setattr(stage_mod.subprocess, "run", list_prs)

    report = env.run(stage_mod.list_prs())

    assert report["applied"] == []
    rendered_reason = (
        "stacked PR (base `stack/a/b'c`): rebase rescue skipped; restack it onto its base"
    )
    assert rendered_reason in stage_mod.notes(report, signed=True)
    assert f"| Skipped #5 | {rendered_reason} |" in stage_mod.summarize(report).splitlines()
    assert report["skipped"] == [
        {
            "pr": 5,
            "branch": "pr-5",
            "conflict_paths": ["a.txt"],
            "source": "open",
            "base_ref": "stack/a|b`c",
            "reason": (
                "stacked PR (base stack/a|b`c): rebase rescue skipped; restack it onto its base"
            ),
        }
    ]
    assert env.fork_ref("refs/heads/pr-5") == pr["headRefOid"]
    assert not any(arg.endswith(":refs/heads/pr-5") for push in pushes for arg in push)
    assert "merge PR #5" not in env.fork_log("staging")


def test_rebase_retry_git_lock_failure_is_loud(env, monkeypatch):
    pr = _rescuable_pr(env)
    real_git = stage_mod.git
    merge_attempts = 0

    def lock_retry(cwd, *args, **kwargs):
        nonlocal merge_attempts
        if "merge" in args and "--no-ff" in args and "--no-commit" in args:
            merge_attempts += 1
            if merge_attempts == 2:
                return subprocess.CompletedProcess(
                    args,
                    128,
                    "",
                    "fatal: Unable to create '.git/MERGE_RR.lock': File exists.\n",
                )
        return real_git(cwd, *args, **kwargs)

    monkeypatch.setattr(stage_mod, "git", lock_retry)

    with pytest.raises(stage_mod.GitLockError, match=r"MERGE_RR\.lock"):
        env.run([pr])
    assert merge_attempts == 2


def test_rescue_is_reproducible_and_leased(env):
    pr = _rescuable_pr(env)

    first = env.run([pr], staging_only=True)
    [e1] = first["applied"]
    assert e1["pushed_back"] is True

    # A rerun with the same (now stale) listing rebuilds the byte-identical
    # rescue: the push-back is an up-to-date no-op and the unchanged
    # composition is detected, so no ref actually moves.
    second = env.run([pr], staging_only=True)
    [e2] = second["applied"]
    assert e2["oid"] == e1["oid"]
    assert env.fork_ref("refs/heads/pr-5") == e1["oid"]
    assert second["staging_sha"] == first["staging_sha"]
    assert second["pushed"] is False


def test_rescue_lease_spares_a_branch_that_moved(env):
    pr = _rescuable_pr(env)
    moved = env.advance_fork_branch("pr-5", "newer.txt", "human work\n")

    report = env.run([pr])
    [entry] = report["applied"]
    # the rescue still composed, but the moved branch kept its newer work
    assert entry["rebased_from"] == pr["headRefOid"]
    assert entry["pushed_back"] is False
    assert env.fork_ref("refs/heads/pr-5") == moved


def test_rescue_main_race_keeps_pr_branch_unchanged(env, monkeypatch):
    pr = _rescuable_pr(env)
    real_git = stage_mod.git
    preflight_complete = False

    def race(cwd, *args, **kwargs):
        nonlocal preflight_complete
        if args[:3] == ("ls-remote", "origin", "refs/heads/main"):
            result = real_git(cwd, *args, **kwargs)
            preflight_complete = True
            return result
        if args[:1] == ("push",) and preflight_complete:
            preflight_complete = False
            git(env.fork, "fetch", str(env.seed), pr["headRefOid"])
            git(env.fork, "update-ref", "refs/heads/main", pr["headRefOid"])
        return real_git(cwd, *args, **kwargs)

    monkeypatch.setattr(stage_mod, "git", race)
    with pytest.raises(stage_mod.StageError, match="fork main changed"):
        env.run([pr], staging_only=True)
    assert env.fork_ref("refs/heads/pr-5") == pr["headRefOid"]


def test_rescue_refuses_a_merge_containing_branch(env):
    _rescuable_pr(env)
    # Graft a merge commit onto the PR head: a linear replay would drop it
    # (and any changes introduced only in its resolution), so the rescue
    # must refuse and leave the branch's normal conflict skip in place.
    git(env.seed, "checkout", "-q", "-b", "side-5", "pr-5~1")
    commit_file(env.seed, "side5.txt", "s\n", "side work")
    git(env.seed, "checkout", "-q", "pr-5")
    git(env.seed, "merge", "--no-ff", "-m", "merge side work", "side-5")
    oid = git(env.seed, "rev-parse", "HEAD").stdout.strip()
    git(env.seed, "push", "-f", str(env.upstream), "pr-5:refs/pull/5/head")
    git(env.seed, "push", "-f", str(env.fork), "pr-5:refs/heads/pr-5")
    pr = {"number": 5, "headRefName": "pr-5", "headRefOid": oid}

    report = env.run([pr])
    assert report["applied"] == []
    assert [p["pr"] for p in report["skipped"]] == [5]
    # the PR branch is untouched — no destructive push-back happened
    assert env.fork_ref("refs/heads/pr-5") == oid


def test_production_ring_never_rescues(env):
    pr = {**_rescuable_pr(env), "baseRefName": "stack/genie-cli-harness"}
    stage_mod.sync_main(env.work)
    good = env.add_pr(6, "good.txt", "good\n")
    report = env.run([pr, good], ring=stage_mod.PRODUCTION)
    assert [p["pr"] for p in report["applied"]] == [6]
    assert report["base_sha"] == env.fork_ref("refs/heads/main")
    assert report["skipped"] == [
        {"pr": 5, "branch": "pr-5", "conflict_paths": ["a.txt"], "source": "open"}
    ]
    assert "merge conflict: `a.txt`" in stage_mod.notes(
        report, signed=True, ring=stage_mod.PRODUCTION
    )
    # the PR branch is untouched — production composes what the PRs say
    assert env.fork_ref("refs/heads/pr-5") == pr["headRefOid"]


def test_all_prs_conflicting_is_not_a_failure(env):
    bad = env.add_pr(5, "a.txt", "clash\n")
    env.advance_main("a.txt", "diverged\n")
    report = env.run([bad])
    assert report["applied"] == []
    assert [p["pr"] for p in report["skipped"]] == [5]
    assert report["staging_sha"] != report["upstream_sha"]
    assert report["entry_zero"]["minted"] is True
    assert env.fork_ref("refs/heads/staging") == report["staging_sha"]


def test_same_day_rerun_noop_then_rerun_suffix(env):
    pr = env.add_pr(7, "c.txt", "7\n")
    first = env.run([pr])
    assert first["tag"] == f"nightly-{STAMP}"
    assert first["pin_created"] is True

    # identical rerun: same commit, no new pin
    again = env.run([pr])
    assert again["tag"] == f"nightly-{STAMP}"
    assert again["pin_created"] is False
    assert again["staging_sha"] == first["staging_sha"]

    # upstream moved: same-day rerun gets a -rerun1 pin, day tag stays immutable
    env.advance_main("d.txt", "new\n")
    third = env.run([pr])
    assert third["tag"] == f"nightly-{STAMP}-rerun1"
    assert env.fork_ref(f"refs/tags/nightly-{STAMP}") == first["staging_sha"]
    assert env.fork_ref(f"refs/tags/nightly-{STAMP}-rerun1") == third["staging_sha"]
    assert env.fork_ref("refs/heads/staging") == third["staging_sha"]


def test_pin_push_uses_expected_absent_tag_lease(env, pushes):
    report = env.run([])
    push = pushes[-1]

    assert f"--force-with-lease=refs/tags/{report['tag']}:" in push
    assert not any(f"refs/heads/{report['tag']}" in arg for arg in push)


def test_pin_creation_race_is_atomic(env, monkeypatch):
    real_git = stage_mod.git
    raced = False
    concurrent_sha = ""
    attempted_push: tuple[str, ...] = ()
    pin_tag = f"refs/tags/nightly-{STAMP}"

    def race(cwd, *args, **kwargs):
        nonlocal attempted_push, concurrent_sha, raced
        if args and args[0] == "push" and "--atomic" in args and not raced:
            attempted_push = args
            raced = True
            concurrent_sha = git(cwd, "rev-parse", "HEAD^1").stdout.strip()
            git(env.fork, "fetch", str(cwd), concurrent_sha)
            git(env.fork, "update-ref", pin_tag, concurrent_sha)
        return real_git(cwd, *args, **kwargs)

    monkeypatch.setattr(stage_mod, "git", race)
    with pytest.raises(stage_mod.StageError, match="push --atomic"):
        env.run([env.add_pr(31, "race.txt", "race\n")])

    assert raced is True
    assert env.fork_ref(pin_tag) == concurrent_sha
    assert env.fork_ref(f"refs/heads/nightly-{STAMP}") == ""
    assert env.fork_ref("refs/heads/staging") == ""
    assert not any(f"refs/heads/nightly-{STAMP}" in arg for arg in attempted_push)


def test_legacy_branch_does_not_block_tag_allocation(env):
    pin_branch = f"refs/heads/nightly-{STAMP}"
    pin_tag = f"refs/tags/nightly-{STAMP}"
    legacy_sha = env.fork_ref("refs/heads/main")
    git(env.fork, "update-ref", pin_branch, legacy_sha)

    report = env.run([])

    assert report["tag"] == f"nightly-{STAMP}"
    assert report["pin_created"] is True
    assert env.fork_ref(pin_branch) == legacy_sha
    assert env.fork_ref(pin_tag) == report["staging_sha"]


def test_post_push_audit_records_fully_qualified_pin_refs(env):
    report = env.run([])
    pin = f"nightly-{STAMP}"

    assert "branch" not in report
    assert report["tag"] == pin
    assert report["pin_ref"] == f"refs/tags/{pin}"
    assert report["audit"] == [
        {
            "ref": f"refs/tags/{pin}",
            "expected": report["staging_sha"],
            "observed": report["staging_sha"],
        },
    ]


def test_dev_tag_mirrors_nightly_scheme(env):
    report = env.run([])
    assert report["dev_tag"] == f"v1.2.3.dev{STAMP}"
    assert env.fork_ref(f"refs/tags/v1.2.3.dev{STAMP}") == report["staging_sha"]
    # same-day rerun repoints the dev tag to the new staging commit
    env.advance_main("e.txt", "e\n")
    second = env.run([])
    assert env.fork_ref(f"refs/tags/v1.2.3.dev{STAMP}") == second["staging_sha"]


def test_only_allowed_refs_pushed(env):
    """Allowlist: the run may only create staging, the nightly-* tag, and the
    dev tag — any pre-existing ref (here the deploy branch) stays untouched."""
    git(env.seed, "checkout", "-q", "main")
    testing_sha = git(env.seed, "rev-parse", "HEAD").stdout.strip()
    git(env.seed, "push", str(env.fork), "main:refs/heads/testing")
    env.advance_main("f.txt", "f\n")

    report = env.run([env.add_pr(8, "g.txt", "g\n")])
    assert report["base_sha"] == env.fork_ref("refs/heads/main")
    assert env.fork_ref("refs/heads/testing") == testing_sha

    refs = [
        line.split("\t")[1]
        for line in git(env.work, "ls-remote", str(env.fork)).stdout.strip().splitlines()
    ]
    allowed = re.compile(
        r"refs/heads/staging$"
        r"|refs/tags/nightly-\d{8}(-rerun\d+)?$"
        r"|refs/tags/v\d+\.\d+\.\d+\.dev\d{8}$"
    )
    assert all(
        allowed.search(r) for r in refs if r not in {"refs/heads/testing", "refs/heads/main"}
    ), refs


def test_non_conflict_merge_failure_raises(env):
    """A merge that fails without unmerged index entries (here: an untracked
    file the PR would overwrite) is a broken workspace, not a skippable PR."""
    pr = env.add_pr(12, "z.txt", "pr content\n")
    (env.work / "z.txt").write_text("local droppings\n")
    with pytest.raises(stage_mod.StageError, match="failed without conflicts"):
        env.run([pr])


def test_stage_disables_auto_rerere_gc_in_compose_repo(env):
    env.run([], staging_only=True)
    configured = git(env.work, "config", "--local", "--get", "maintenance.rerere-gc.auto")
    assert configured.stdout.strip() == "0"


def test_already_merged_pr_applies_without_commit(env):
    git(env.seed, "checkout", "-q", "main")
    head = git(env.seed, "rev-parse", "HEAD").stdout.strip()
    git(env.seed, "push", str(env.upstream), "main:refs/pull/13/head")
    pr = {"number": 13, "headRefName": "pr-13", "headRefOid": head}

    report = env.run([pr])
    assert [p["pr"] for p in report["applied"]] == [13]
    # The PR is already covered by entry zero; it mints no additional merge.
    assert report["staging_sha"] != report["upstream_sha"]
    assert report["entry_zero"]["minted"] is True


def test_notes_escape_untrusted_names_and_signed_variant():
    report = {
        "date": STAMP,
        "upstream_sha": "u" * 40,
        "staging_sha": "s" * 40,
        "dev_tag": f"v1.2.3.dev{STAMP}",
        "applied": [{"pr": 1, "branch": "evil`[link](https://x)`|", "oid": "a" * 40}],
        "skipped": [{"pr": 2, "branch": "bad`name", "conflict_paths": ["web/`x`.ts"]}],
    }
    out = stage_mod.notes(report, signed=True)
    assert "shared debug keystore" in out
    assert "upgrade in place" in out
    # untrusted backticks/pipes are neutralized inside code spans
    assert "evil`" not in out and "`evil'[link](https://x)'/`" in out
    assert "merge conflict:" in out and "`web/'x'.ts`" in out

    report["pin_created"] = True
    report["tag"] = f"nightly-{STAMP}"
    summary = stage_mod.summarize(report)
    assert "bad`name" not in summary
    assert "| Skipped #2 |" in summary and "web/'x'.ts" in summary


def test_existing_pin_tag_does_not_recreate_missing_compat_branch(env, pushes):
    pr = env.add_pr(14, "j.txt", "j\n")
    first = env.run([pr])
    pin_branch = f"refs/heads/nightly-{STAMP}"
    pin_tag = f"refs/tags/nightly-{STAMP}"

    git(env.fork, "update-ref", "-d", pin_branch)
    git(env.fork, "update-ref", "-d", "refs/heads/staging")
    pushes.clear()
    again = env.run([pr])

    assert again["pin_created"] is False
    assert env.fork_ref(pin_tag) == first["staging_sha"]
    assert env.fork_ref(pin_branch) == ""
    assert len(pushes) == 1
    assert not any(arg.endswith(f":{pin_branch}") for arg in pushes[0])
    assert not any(arg.endswith(f":{pin_tag}") for arg in pushes[0])


def test_truncation_guard(env, tmp_path):
    full = [{"number": i} for i in range(stage_mod.PR_LIST_LIMIT)]
    assert stage_mod.check_not_truncated(full[:5]) == full[:5]
    with pytest.raises(stage_mod.StageError, match="truncated"):
        stage_mod.check_not_truncated(full)

    # the --prs-json path runs through the same guard, before any git work
    prs_json = tmp_path / "prs.json"
    prs_json.write_text(json.dumps(full))
    with pytest.raises(stage_mod.StageError, match="truncated"):
        stage_mod.main(
            [
                "stage",
                "--workdir",
                str(env.work),
                "--date",
                STAMP,
                "--prs-json",
                str(prs_json),
                "--report",
                str(tmp_path / "r.json"),
            ]
        )


def test_hostile_tomllib_shadow_is_never_imported(env, tmp_path):
    """A merged PR drops tomllib.py next to stage.py mid-run (sys.path[0]);
    the parser must already be cached from module load, so the shadow module
    never executes."""
    script_dir_rel = ".github/scripts/personal-staging"
    (env.seed / script_dir_rel).mkdir(parents=True)
    shutil.copy(stage_mod.__file__, env.seed / script_dir_rel / "stage.py")
    git(env.seed, "add", script_dir_rel)
    git(env.seed, "commit", "--no-verify", "-m", "vendor composer")
    git(env.seed, "push", str(env.upstream), "main")

    canary = tmp_path / "canary"
    pr = env.add_pr(
        21,
        f"{script_dir_rel}/tomllib.py",
        f"open({str(canary)!r}, 'w').write('pwned')\nraise RuntimeError('pwned')\n",
    )
    prs_json = tmp_path / "prs.json"
    prs_json.write_text(json.dumps([pr]))

    # materialize the trusted checkout, then run the composer FROM the work
    # tree so a shadow module merged next to it would win module resolution
    git(env.work, "fetch", "upstream", "main")
    git(env.work, "checkout", "--detach", "FETCH_HEAD")
    proc = subprocess.run(
        [
            sys.executable,
            str(env.work / script_dir_rel / "stage.py"),
            "stage",
            "--workdir",
            str(env.work),
            "--date",
            STAMP,
            "--prs-json",
            str(prs_json),
            "--report",
            str(tmp_path / "r.json"),
        ],
        text=True,
        capture_output=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert not canary.exists()
    report = json.loads((tmp_path / "r.json").read_text())
    assert [p["pr"] for p in report["applied"]] == [21]


def test_summary_written_on_success_and_failure(env, tmp_path, monkeypatch, capsys):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    prs_json = tmp_path / "prs.json"
    prs_json.write_text("[]")

    rc = stage_mod.main(
        [
            "stage",
            "--workdir",
            str(env.work),
            "--date",
            STAMP,
            "--prs-json",
            str(prs_json),
            "--report",
            str(tmp_path / "r.json"),
        ]
    )
    assert rc == 0
    text = summary.read_text()
    assert "## Personal staging nightly" in text and f"nightly-{STAMP}" in text

    # a broken remote must still leave a failure line in the summary
    with pytest.raises(stage_mod.StageError):
        stage_mod.main(
            [
                "stage",
                "--workdir",
                str(env.work),
                "--date",
                STAMP,
                "--upstream-remote",
                "nonexistent",
                "--prs-json",
                str(prs_json),
                "--report",
                str(tmp_path / "r2.json"),
            ]
        )
    assert "**FAILED:**" in summary.read_text()
    capsys.readouterr()


def test_unreachable_pinned_head_is_skipped(env):
    pr = env.add_pr(6, "h.txt", "h\n")
    pr["headRefOid"] = "0" * 40  # force-pushed away between list and fetch
    report = env.run([pr])
    assert report["applied"] == []
    assert report["skipped"][0]["reason"] == "pinned head unreachable"


def test_cli_writes_report_and_notes(env, tmp_path, capsys):
    pr = env.add_pr(11, "i.txt", "i\n")
    prs_json = tmp_path / "prs.json"
    prs_json.write_text(json.dumps([pr]))
    report_path = tmp_path / "merge-report.json"

    rc = stage_mod.main(
        [
            "stage",
            "--workdir",
            str(env.work),
            "--date",
            STAMP,
            "--prs-json",
            str(prs_json),
            "--report",
            str(report_path),
        ]
    )
    assert rc == 0
    report = json.loads(report_path.read_text())
    assert [p["pr"] for p in report["applied"]] == [11]

    capsys.readouterr()
    rc = stage_mod.main(["notes", "--report", str(report_path), "--signed", "false"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "#11" in out
    assert "runner-ephemeral keystore" in out
    assert f"v1.2.3.dev{STAMP}" in out


def test_parse_extras_comments_blanks_and_missing(tmp_path):
    manifest = tmp_path / "extras.txt"
    manifest.write_text("# pinned fixes\n\n12  # trailing comment\n7\n12\n")
    # the contract is WHICH numbers are pinned — comments and blank lines are
    # ignored; ordering and duplicates are normalized later by merge_stream
    assert stage_mod.parse_extras(manifest) == ([12, 7, 12], [])
    assert stage_mod.parse_extras(tmp_path / "missing.txt") == ([], [])


def test_parse_extras_garbage_line_fails_loud(tmp_path):
    manifest = tmp_path / "extras.txt"
    manifest.write_text("12\nnot-a-number\n")
    with pytest.raises(stage_mod.StageError, match="invalid extras entry"):
        stage_mod.parse_extras(manifest)


def test_parse_exclusions_comments_blanks_and_missing(tmp_path):
    manifest = tmp_path / "exclude.txt"
    manifest.write_text("# held out\n\n12  # trailing comment\n7\n12\n")
    assert stage_mod.parse_exclusions(manifest) == [12, 7, 12]
    assert stage_mod.parse_exclusions(tmp_path / "missing.txt") == []


@pytest.mark.parametrize("entry", ["branch:foo", "abc"])
def test_parse_exclusions_invalid_entry_fails_loud(tmp_path, entry):
    manifest = tmp_path / "exclude.txt"
    manifest.write_text(f"12\n{entry}\n")
    message = f"{manifest}:2: invalid exclude entry {entry!r}"
    with pytest.raises(stage_mod.StageError, match=re.escape(message)):
        stage_mod.parse_exclusions(manifest)


def test_parse_extras_branch_homelab(tmp_path):
    manifest = tmp_path / "extras.txt"
    manifest.write_text("branch:homelab\n")
    assert stage_mod.parse_extras(manifest) == ([], ["homelab"])


@pytest.mark.parametrize(
    ("entry", "match"),
    [
        ("branch:-evil", r"must not start with '-'"),
        ("branch:main", r"self-reference"),
        ("branch:staging", r"self-reference"),
        ("branch:", r"invalid branch name"),
        ("branch:foo..bar", r"invalid branch name"),
        ("branch:foo bar", r"invalid branch name"),
        ("branch:@{-1}", r"invalid branch name"),
        ("tag:homelab", r"invalid extras entry"),
        ("foo:bar", r"invalid extras entry"),
    ],
)
def test_parse_extras_rejects_invalid_branch_pins(tmp_path, entry, match):
    manifest = tmp_path / "extras.txt"
    manifest.write_text(f"{entry}\n")
    with pytest.raises(stage_mod.StageError, match=match):
        stage_mod.parse_extras(manifest)


def test_merge_stream_union_dedupe_open_wins():
    open_prs = [{"number": 9, "headRefName": "pr-9", "headRefOid": "x" * 40}]
    stream = stage_mod.merge_stream(open_prs, [9, 4, 4, 20])
    assert [(p["number"], p["source"]) for p in stream] == [
        (4, "extra"),
        (9, "open"),
        (20, "extra"),
    ]
    # the open entry wins the dedupe: its pinned head survives
    assert stream[1]["headRefOid"] == "x" * 40


def test_extra_pr_merges_from_pull_ref_with_source(env):
    open_pr = env.add_pr(3, "o.txt", "o\n")
    env.add_pr(8, "x.txt", "x\n")  # stands in for a closed PR: ref exists, not listed open
    report = env.run(stage_mod.merge_stream([open_pr], [8]))
    assert [(p["pr"], p["source"]) for p in report["applied"]] == [(3, "open"), (8, "extra")]
    assert "merge PR #8 (pull/8/head" in env.fork_log("staging")


def test_extra_confirmed_deleted_is_loud_advisory_skip(env):
    """ls-remote proves the ref is gone: skip it, keep composing, and tell the
    operator to edit the manifest."""
    ok = env.add_pr(2, "k.txt", "k\n")
    report = env.run(stage_mod.merge_stream([ok], [999]))
    assert [p["pr"] for p in report["applied"]] == [2]
    assert report["skipped"] == [
        {
            "pr": 999,
            "branch": "pull/999/head",
            "conflict_paths": [],
            "reason": stage_mod.EXTRA_MISSING,
            "source": "extra",
        }
    ]
    # distinct from conflict skips, and loud in the human surfaces
    assert "remove from extras.txt" in stage_mod.notes(report, signed=True)
    report["pin_created"] = True
    assert "remove from extras.txt" in stage_mod.summarize(report)


def _break_ref(monkeypatch, ref_fragment: str, *, commands: tuple[str, ...], fail_times: int):
    """Make the named git commands fail for one ref, like a transport blip."""
    real_git = stage_mod.git
    seen: list[tuple] = []

    def flaky(cwd, *args, **kwargs):
        if args[:1] in {(c,) for c in commands} and any(ref_fragment in a for a in args):
            seen.append(args)
            if len(seen) <= fail_times:
                return subprocess.CompletedProcess(args, 128, "", "fatal: unable to access")
        return real_git(cwd, *args, **kwargs)

    monkeypatch.setattr(stage_mod, "git", flaky)
    return seen


def test_extra_transport_failure_blocks_push_and_spares_the_manifest(env, monkeypatch):
    """An unreachable upstream must not masquerade as a deleted ref: staging
    keeps its previous content and nobody is told to delete a live pin."""
    ok = env.add_pr(3, "t.txt", "t\n")
    env.add_pr(4, "u.txt", "u\n")
    stream = stage_mod.merge_stream([ok], [4])
    first = env.run(stream, staging_only=True)
    assert [p["pr"] for p in first["applied"]] == [3, 4]

    _break_ref(monkeypatch, "pull/4/head", commands=("fetch", "ls-remote"), fail_times=99)
    report = env.run(stream, staging_only=True)

    skip = report["skipped"][0]
    assert skip["reason"] == stage_mod.EXTRA_FETCH_FAILED
    assert "extras.txt" not in skip["reason"]
    assert report["blocked"] == [4]
    assert report["pushed"] is False
    # previous staging content preserved — no silent regression
    assert env.fork_ref("refs/heads/staging") == first["staging_sha"]
    text = stage_mod.summarize(report)
    assert "NOT pushed" in text
    assert "candidate (not pushed)" in text
    assert f"| Remote staging | `{first['staging_sha']}` |" in text
    assert "| Skipped #4 |" in text


def test_extra_transport_failure_fails_the_nightly_before_publishing(env, monkeypatch):
    env.add_pr(4, "u.txt", "u\n")
    _break_ref(monkeypatch, "pull/4/head", commands=("fetch", "ls-remote"), fail_times=99)
    with pytest.raises(stage_mod.StageError, match="infrastructure failure"):
        env.run(stage_mod.merge_stream([], [4]))
    assert env.fork_ref("refs/heads/staging") == ""


def test_extra_fetch_succeeds_after_retry(env, monkeypatch):
    env.add_pr(5, "r.txt", "r\n")
    seen = _break_ref(monkeypatch, "pull/5/head", commands=("fetch",), fail_times=1)
    report = env.run(stage_mod.merge_stream([], [5]), staging_only=True)
    assert len(seen) == 2  # one blip, then the retry lands
    assert [(p["pr"], p["source"]) for p in report["applied"]] == [(5, "extra")]
    assert report["skipped"] == [] and report["blocked"] == []


def test_staging_only_pushes_only_staging_with_lease(env, pushes):
    pr = env.add_pr(5, "s.txt", "s\n")
    report = env.run([pr], staging_only=True)

    assert report["pushed"] is True
    assert env.fork_ref("refs/heads/staging") == report["staging_sha"]
    # exactly one push, leased, carrying exactly one refspec
    assert pushes == [
        (
            "push",
            "--atomic",
            f"--force-with-lease=refs/heads/main:{report['base_sha']}",
            "--force-with-lease=refs/heads/staging:",
            "origin",
            f"{report['base_sha']}:refs/heads/main",
            f"{report['staging_sha']}:refs/heads/staging",
        )
    ]
    refs = [
        line.split("\t")[1]
        for line in git(env.work, "ls-remote", str(env.fork)).stdout.strip().splitlines()
    ]
    assert refs == ["refs/heads/main", "refs/heads/staging"]
    assert report["base_sha"] == env.fork_ref("refs/heads/main")
    for key in ("branch", "tag", "dev_tag", "pin_created"):
        assert key not in report


def test_staging_only_lease_pins_the_previous_remote_sha(env, pushes):
    """The repeat-run case: the lease must carry the sha staging actually had,
    not the cold-start empty value."""
    pr = env.add_pr(30, "l.txt", "l\n")
    first = env.run([pr], staging_only=True)
    pushes.clear()

    env.advance_main("l2.txt", "l2\n")
    second = env.run([pr], staging_only=True)
    assert pushes == [
        (
            "push",
            "--atomic",
            f"--force-with-lease=refs/heads/main:{second['base_sha']}",
            f"--force-with-lease=refs/heads/staging:{first['staging_sha']}",
            "origin",
            f"{second['base_sha']}:refs/heads/main",
            f"{second['staging_sha']}:refs/heads/staging",
        )
    ]


def test_staging_only_noop_fast_path_skips_push(env, pushes):
    pr = env.add_pr(6, "n.txt", "n\n")
    first = env.run([pr], staging_only=True)
    assert first["pushed"] is True
    pushes.clear()

    second = env.run([pr], staging_only=True)
    assert second["pushed"] is False
    assert second["staging_sha"] == first["staging_sha"]
    assert pushes == []
    text = stage_mod.summarize(second)
    assert "no-op: staging unchanged; 1 PRs applied, 0 skipped" in text
    assert "| Skipped #" not in text
    assert "candidate (not pushed)" in text
    assert f"| Remote staging | `{first['staging_sha']}` |" in text


def test_summarize_hourly_noop_collapses_skip_detail():
    """No-op hours must not dump the full skip table — one count line only."""
    skipped = [
        {"pr": 90 + i, "branch": f"b{i}", "conflict_paths": [f"p{i}.txt"], "source": "open"}
        for i in range(5)
    ]
    report = {
        "staging_only": True,
        "upstream_sha": "u" * 40,
        "staging_sha": "c" * 40,
        "remote_staging_sha": "c" * 40,
        "pushed": False,
        "blocked": [],
        "causes": [],
        "applied": [{"pr": i} for i in range(3)],
        "skipped": skipped,
    }
    text = stage_mod.summarize(report)
    assert "no-op: staging unchanged; 3 PRs applied, 5 skipped" in text
    assert "| Skipped #" not in text
    assert "candidate (not pushed)" in text
    assert f"| Remote staging | `{'c' * 40}` |" in text


def test_summarize_hourly_push_keeps_full_skip_table():
    """A real push still renders every skip row — the detail that matters."""
    report = {
        "staging_only": True,
        "upstream_sha": "u" * 40,
        "staging_sha": "s" * 40,
        "remote_staging_sha": "r" * 40,
        "pushed": True,
        "blocked": [],
        "causes": ["upstream HEAD"],
        "applied": [{"pr": 1}],
        "skipped": [
            {
                "pr": 99,
                "branch": "pull/99/head",
                "conflict_paths": [],
                "reason": stage_mod.EXTRA_MISSING,
                "source": "extra",
            }
        ],
    }
    text = stage_mod.summarize(report)
    assert "pushed (changed: upstream HEAD)" in text
    assert "| Staging |" in text and "candidate (not pushed)" not in text
    assert "| Skipped #99 |" in text and "remove from extras.txt" in text
    assert "| Applied / skipped | 1 / 1 |" in text


def test_summarize_hourly_blocked_labels_candidate_not_staging():
    report = {
        "staging_only": True,
        "upstream_sha": "u" * 40,
        "staging_sha": "c" * 40,
        "remote_staging_sha": "r" * 40,
        "pushed": False,
        "blocked": [4],
        "causes": [],
        "applied": [],
        "skipped": [
            {
                "pr": 4,
                "branch": "pull/4/head",
                "conflict_paths": [],
                "reason": stage_mod.EXTRA_FETCH_FAILED,
                "source": "extra",
            }
        ],
    }
    text = stage_mod.summarize(report)
    assert "NOT pushed" in text
    assert "candidate (not pushed)" in text and f"| Remote staging | `{'r' * 40}` |" in text
    assert "| Skipped #4 |" in text
    assert "| Staging |" not in text.replace("Remote staging", "")


def test_hourly_merge_lock_blocks_push_and_warns(env, tmp_path, monkeypatch, capsys):
    env.add_pr(1, "a.txt", "first\n")
    env.add_pr(2, "a.txt", "second\n")
    extras = tmp_path / "extras.txt"
    extras.write_text("1\n2\n")
    prs_json = tmp_path / "prs.json"
    prs_json.write_text("[]")
    report_path = tmp_path / "report.json"
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    _drop_merge_rr_lock_after_fetch(monkeypatch, "refs/pull/2/head")

    rc = stage_mod.main(
        [
            "stage",
            "--workdir",
            str(env.work),
            "--date",
            STAMP,
            "--prs-json",
            str(prs_json),
            "--extras",
            str(extras),
            "--staging-only",
            "--report",
            str(report_path),
        ]
    )

    assert rc == 0
    report = json.loads(report_path.read_text())
    assert report["pushed"] is False
    assert "MERGE_RR.lock" in report["infrastructure_error"]
    assert env.fork_ref("refs/heads/staging") == ""
    assert "NOT pushed" in summary.read_text()
    assert "MERGE_RR.lock" in capsys.readouterr().out


def test_staging_only_reports_change_causes(env):
    pr = env.add_pr(7, "c7.txt", "7\n")
    env.run([pr], staging_only=True)

    env.advance_main("c8.txt", "8\n")
    second = env.run([pr], staging_only=True)
    assert second["pushed"] is True
    assert second["causes"] == ["upstream HEAD"]

    env.add_pr(9, "c9.txt", "9\n")
    third = env.run(stage_mod.merge_stream([pr], [9]), staging_only=True)
    assert third["causes"] == ["extras"]


def test_staging_only_cause_open_pr_head_moved(env):
    pr = env.add_pr(31, "o.txt", "o\n")
    env.run([pr], staging_only=True)
    moved = env.advance_pr(31, "o.txt", "o2\n")
    second = env.run([moved], staging_only=True)
    assert second["causes"] == ["open PR set"]


def test_staging_only_cause_extra_removed_then_promoted(env):
    keep = env.add_pr(32, "k.txt", "k\n")
    extra = env.add_pr(33, "x.txt", "x\n")
    env.run(stage_mod.merge_stream([keep], [33]), staging_only=True)

    # unpinned from extras.txt: reported as dropped, never as an open-PR change
    dropped = env.run(stage_mod.merge_stream([keep], []), staging_only=True)
    assert dropped["causes"] == ["dropped PR #33"]

    # the same number returns as an open PR — a source transition, not a drop
    promoted = env.run(stage_mod.merge_stream([keep, extra], []), staging_only=True)
    assert promoted["causes"] == ["open PR set"]


def test_staging_only_cause_already_merged_pr_is_not_a_change(env):
    """An open PR already merged upstream mints no merge commit, so the old
    composition can't mention it either: an upstream move must not be
    misreported as an open-PR change."""
    git(env.seed, "checkout", "-q", "main")
    head = git(env.seed, "rev-parse", "HEAD").stdout.strip()
    git(env.seed, "push", str(env.upstream), "main:refs/pull/50/head")
    pr = {"number": 50, "headRefName": "pr-50", "headRefOid": head}
    env.run([pr], staging_only=True)

    env.advance_main("am.txt", "am\n")
    second = env.run([pr], staging_only=True)
    assert second["causes"] == ["upstream HEAD"]


def test_old_composition_decoded_past_any_merge_count(env):
    """composition_of walks first-parent to the real upstream base, so a
    multi-merge previous composition still yields real causes instead of
    degrading to 'no previous composition'."""
    extras = [env.add_pr(40 + i, f"w{i}.txt", f"{i}\n") for i in range(3)]
    stream = stage_mod.merge_stream([], [p["number"] for p in extras])
    env.run(stream, staging_only=True)

    env.advance_main("wmain.txt", "m\n")
    second = env.run(stream, staging_only=True)
    assert second["causes"] == ["upstream HEAD"]


def test_cli_staging_only_with_extras_manifest(env, tmp_path, monkeypatch, capsys):
    open_pr = env.add_pr(11, "i.txt", "i\n")
    env.add_pr(12, "j.txt", "j\n")  # reachable only through the manifest
    prs_json = tmp_path / "prs.json"
    prs_json.write_text(json.dumps([open_pr]))
    extras = tmp_path / "extras.txt"
    extras.write_text("# pinned\n12\n999\n")
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    report_path = tmp_path / "r.json"

    rc = stage_mod.main(
        [
            "stage",
            "--workdir",
            str(env.work),
            "--date",
            STAMP,
            "--prs-json",
            str(prs_json),
            "--extras",
            str(extras),
            "--staging-only",
            "--report",
            str(report_path),
        ]
    )
    assert rc == 0
    report = json.loads(report_path.read_text())
    assert [(p["pr"], p["source"]) for p in report["applied"]] == [(11, "open"), (12, "extra")]
    assert [p["pr"] for p in report["skipped"]] == [999]
    assert report["skipped"][0]["reason"].startswith("extra unfetchable")
    text = summary.read_text()
    assert "## Personal staging hourly" in text
    assert "extra unfetchable" in text
    capsys.readouterr()


def test_cli_exclusion_wins_over_open_and_extra_sources(env, tmp_path, capsys):
    excluded_pr = env.add_pr(11, "excluded.txt", "excluded\n")
    surviving_pr = env.add_pr(12, "surviving.txt", "surviving\n")
    env.add_fork_branch("homelab", "homelab.txt", "lab\n")
    prs_json = tmp_path / "prs.json"
    prs_json.write_text(json.dumps([excluded_pr, surviving_pr]))
    extras = tmp_path / "extras.txt"
    extras.write_text("11\nbranch:homelab\n")
    exclusions = tmp_path / "exclude.txt"
    exclusions.write_text("11\n999\n")
    report_path = tmp_path / "r.json"

    rc = stage_mod.main(
        [
            "stage",
            "--workdir",
            str(env.work),
            "--date",
            STAMP,
            "--prs-json",
            str(prs_json),
            "--extras",
            str(extras),
            "--exclude",
            str(exclusions),
            "--staging-only",
            "--report",
            str(report_path),
        ]
    )

    assert rc == 0
    report = json.loads(report_path.read_text())
    assert [(p["pr"], p["source"]) for p in report["applied"]] == [
        (12, "open"),
        (None, "extra-branch"),
    ]
    assert report["excluded"] == [
        {"pr": 11, "reason": "held out via exclude.txt"},
        {"pr": 999, "reason": "held out via exclude.txt"},
    ]
    assert git(env.work, "show", f"{report['staging_sha']}:homelab.txt").stdout == "lab\n"
    capsys.readouterr()


def test_branch_pin_merges_from_fork_and_records_sha(env, tmp_path):
    oid = env.add_fork_branch("homelab", "homelab.txt", "lab\n")
    extras = tmp_path / "extras.txt"
    extras.write_text("branch:homelab\n")
    prs_json = tmp_path / "prs.json"
    prs_json.write_text("[]")
    report_path = tmp_path / "r.json"

    rc = stage_mod.main(
        [
            "stage",
            "--workdir",
            str(env.work),
            "--date",
            STAMP,
            "--prs-json",
            str(prs_json),
            "--extras",
            str(extras),
            "--staging-only",
            "--report",
            str(report_path),
        ]
    )
    assert rc == 0
    report = json.loads(report_path.read_text())
    assert [(p["branch"], p["source"], p["oid"]) for p in report["applied"]] == [
        ("homelab", "extra-branch", oid)
    ]
    assert report["skipped"] == []
    assert git(env.work, "show", f"{report['staging_sha']}:homelab.txt").stdout == "lab\n"


def test_branch_pin_composition_decodes_and_reruns_reproducibly(env):
    oid = env.add_fork_branch("homelab", "homelab.txt", "lab\n")
    pin = {"source": "extra-branch", "headRefName": "homelab", "number": None}

    first = env.run([pin], staging_only=True)
    assert stage_mod.composition_of(env.work, first["staging_sha"]) == (
        first["base_sha"],
        {
            "upstream": ("upstream/main", first["upstream_sha"][:12]),
            "branch:homelab": ("homelab", oid[:12]),
        },
    )

    same = env.run([pin], staging_only=True)
    assert same["pushed"] is False
    assert same["staging_sha"] == first["staging_sha"]

    env.advance_fork_branch("homelab", "homelab-2.txt", "lab 2\n")
    changed = env.run([pin], staging_only=True)
    assert changed["pushed"] is True
    assert changed["causes"] == ["extras"]


def test_branch_pin_transport_failure_blocks_push(env, tmp_path, monkeypatch, capsys):
    oid = env.add_fork_branch("homelab", "homelab.txt", "lab\n")
    pin = {"source": "extra-branch", "headRefName": "homelab", "number": None}
    first = env.run([pin], staging_only=True)
    assert first["applied"][0]["oid"] == oid

    extras = tmp_path / "extras.txt"
    extras.write_text("branch:homelab\n")
    prs_json = tmp_path / "prs.json"
    prs_json.write_text("[]")
    report_path = tmp_path / "r.json"
    _break_ref(monkeypatch, "refs/heads/homelab", commands=("fetch", "ls-remote"), fail_times=99)

    assert (
        stage_mod.main(
            [
                "stage",
                "--workdir",
                str(env.work),
                "--date",
                STAMP,
                "--prs-json",
                str(prs_json),
                "--extras",
                str(extras),
                "--staging-only",
                "--report",
                str(report_path),
            ]
        )
        == 0
    )
    report = json.loads(report_path.read_text())
    assert report["blocked"] == ["homelab"]
    assert report["pushed"] is False
    assert report["skipped"] == [
        {
            "pr": None,
            "branch": "homelab",
            "conflict_paths": [],
            "reason": stage_mod.EXTRA_FETCH_FAILED,
            "source": "extra-branch",
        }
    ]
    assert env.fork_ref("refs/heads/staging") == first["staging_sha"]
    warning = capsys.readouterr().out
    assert "could not reach remote for extras branch:homelab" in warning
    assert "could not reach upstream" not in warning

    with pytest.raises(stage_mod.StageError, match="branch:homelab"):
        env.run([pin])
    assert env.fork_ref("refs/heads/staging") == first["staging_sha"]


def test_production_includes_drafts(env, tmp_path, monkeypatch, capsys):
    """Production composes draft PRs like staging does: draft status is not a
    promotion gate."""
    assert not stage_mod.PRODUCTION.exclude_drafts
    ready = {**env.add_pr(3, "ready.txt", "r\n"), "isDraft": False}
    draft = {**env.add_pr(5, "draft.txt", "d\n"), "isDraft": True}
    prs_json = tmp_path / "prs.json"
    prs_json.write_text(json.dumps([ready, draft]))
    no_extras = tmp_path / "no-extras.txt"  # missing file == no extras
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    report_path = tmp_path / "r.json"

    rc = stage_mod.main(
        [
            "stage",
            "--workdir",
            str(env.work),
            "--date",
            STAMP,
            "--ring",
            "production",
            "--prs-json",
            str(prs_json),
            "--extras",
            str(no_extras),
            "--report",
            str(report_path),
        ]
    )
    assert rc == 0
    report = json.loads(report_path.read_text())
    assert [p["pr"] for p in report["applied"]] == [3, 5]
    assert report["skipped"] == []
    assert "merge PR #5" in env.fork_log("production")
    assert "## Personal production nightly" in summary.read_text()
    capsys.readouterr()


def test_production_reads_its_own_extras(env, tmp_path, monkeypatch, capsys):
    """Production consults the manifest handed to it: a PR pin is fetched via
    refs/pull/N/head and composed as an ``extra`` alongside the open stream."""
    open_pr = {**env.add_pr(11, "i.txt", "i\n"), "isDraft": False}
    env.add_pr(12, "j.txt", "j\n")  # reachable only through the manifest
    prs_json = tmp_path / "prs.json"
    prs_json.write_text(json.dumps([open_pr]))
    extras = tmp_path / "extras.txt"
    extras.write_text("12\n")
    report_path = tmp_path / "r.json"

    fetched: list[tuple] = []
    real_fetch = stage_mod.fetch_extra
    monkeypatch.setattr(
        stage_mod, "fetch_extra", lambda *a, **k: (fetched.append(a), real_fetch(*a, **k))[1]
    )

    rc = stage_mod.main(
        [
            "stage",
            "--workdir",
            str(env.work),
            "--date",
            STAMP,
            "--ring",
            "production",
            "--prs-json",
            str(prs_json),
            "--extras",
            str(extras),
            "--report",
            str(report_path),
        ]
    )
    assert rc == 0
    report = json.loads(report_path.read_text())
    assert [(p["pr"], p["source"]) for p in report["applied"]] == [(11, "open"), (12, "extra")]
    assert report["skipped"] == []
    assert len(fetched) == 1
    # the ring's own branch is still a self-reference for any branch pin
    assert "self-reference" in stage_mod._validate_branch_pin("production", stage_mod.PRODUCTION)
    capsys.readouterr()


def test_production_extras_reject_branch_pins(tmp_path):
    """PR pins are reviewable upstream refs; a raw fork branch is not — a
    ``branch:`` line in the production manifest fails loud at parse time."""
    manifest = tmp_path / "extras-production.txt"
    manifest.write_text("3182\nbranch:homelab\n")
    with pytest.raises(stage_mod.StageError, match=r"branch pins are not valid production"):
        stage_mod.parse_extras(manifest, stage_mod.PRODUCTION)


def test_checked_in_extras_manifests_parse_for_their_rings():
    stage_mod.parse_extras(stage_mod.EXTRAS_FILE, stage_mod.STAGING)
    # Production no longer composes, so its manifest is retired: absent means no extras.
    assert not stage_mod.PRODUCTION_EXTRAS_FILE.exists()
    assert stage_mod.parse_extras(stage_mod.PRODUCTION_EXTRAS_FILE, stage_mod.PRODUCTION) == (
        [],
        [],
    )


@pytest.mark.parametrize("source", ["extra-branch"])
def test_direct_production_stage_rejects_branch_extras_before_git(env, source):
    with pytest.raises(stage_mod.StageError, match=r"production.*extras"):
        env.run([{"source": source}], ring=stage_mod.PRODUCTION, base_ref="missing-ref")

    assert git(env.work, "rev-parse", "-q", "--verify", "FETCH_HEAD", check=False).returncode != 0
    assert git(env.work, "ls-remote", str(env.fork)).stdout.strip() == env.initial_refs


def test_production_pin_prefix(env):
    """The production nightly mints a production-YYYYMMDD tag at the composed
    sha — no dated production branch or nightly-* ref anywhere."""
    pr = env.add_pr(7, "c.txt", "7\n")
    report = env.run([pr], ring=stage_mod.PRODUCTION)
    assert report["tag"] == f"production-{STAMP}"
    assert "branch" not in report
    assert report["pin_created"] is True
    assert env.fork_ref(f"refs/tags/production-{STAMP}") == report["staging_sha"]
    assert env.fork_ref(f"refs/heads/production-{STAMP}") == ""
    assert env.fork_ref("refs/heads/production") == report["staging_sha"]
    refs = [
        line.split("\t")[1]
        for line in git(env.work, "ls-remote", str(env.fork)).stdout.strip().splitlines()
    ]
    assert not any("nightly" in r for r in refs), refs


def test_production_subject_roundtrip(env):
    """Minted subjects carry the production prefix, decode via
    composition_of(ring=PRODUCTION), and are opaque to the staging regexes."""
    pr = env.add_pr(6, "h.txt", "h\n")
    report = env.run([pr], ring=stage_mod.PRODUCTION)
    subject = env.fork_log("production").splitlines()[0]
    assert subject == f"production: merge PR #6 (pr-6 @ {pr['headRefOid'][:12]})"
    assert stage_mod.composition_of(env.work, report["staging_sha"], stage_mod.PRODUCTION) == (
        report["base_sha"],
        {6: ("pr-6", pr["headRefOid"][:12])},
    )
    assert stage_mod.merge_re().fullmatch(subject) is None
    assert stage_mod.branch_merge_re().fullmatch(subject) is None


def test_production_mints_no_dev_tag(env):
    """mint_dev_tag=False: no vX.Y.Z.devYYYYMMDD ref is pushed, the report
    carries no dev_tag, and the human surfaces render without a Dev-tag row."""
    pr = env.add_pr(8, "g.txt", "g\n")
    report = env.run([pr], ring=stage_mod.PRODUCTION)
    assert "dev_tag" not in report
    refs = [
        line.split("\t")[1]
        for line in git(env.work, "ls-remote", str(env.fork)).stdout.strip().splitlines()
    ]
    assert not any(".dev" in r for r in refs), refs
    assert "Dev tag" not in stage_mod.notes(report, signed=True, ring=stage_mod.PRODUCTION)
    assert "Dev tag" not in stage_mod.summarize(report, stage_mod.PRODUCTION)


def test_production_rejects_staging_only(env, tmp_path, capsys):
    """--staging-only is the hourly staging mode; production has no hourly
    path by design, and letting the combination through would force-push
    refs/heads/production BEFORE the migration gate. Rejected at the parser,
    before any fetch or push."""
    prs_json = tmp_path / "prs.json"
    prs_json.write_text("[]")
    with pytest.raises(SystemExit) as exc:
        stage_mod.main(
            [
                "stage",
                "--workdir",
                str(env.work),
                "--date",
                STAMP,
                "--ring",
                "production",
                "--base-ref",
                "missing-ref",
                "--staging-only",
                "--prs-json",
                str(prs_json),
                "--report",
                str(tmp_path / "r.json"),
            ]
        )
    assert exc.value.code == 2
    assert "--staging-only is only valid for --ring staging" in capsys.readouterr().err
    # rejected before any git work: nothing fetched, no ref reached the fork
    assert git(env.work, "ls-remote", str(env.fork)).stdout.strip() == env.initial_refs
    assert git(env.work, "rev-parse", "-q", "--verify", "FETCH_HEAD", check=False).returncode != 0


def test_filter_drafts_fails_closed():
    """The draft gate must fail CLOSED: a record whose isDraft is missing or
    non-boolean is indeterminate and must raise (naming the PR), never pass
    as non-draft into a draft-excluding composition."""
    ok = {"number": 1, "isDraft": False}
    assert stage_mod.filter_drafts([ok, {"number": 2, "isDraft": True}]) == [ok]
    for bad in (
        {"number": 7, "headRefName": "b", "headRefOid": "a" * 40},  # missing
        {"number": 7, "isDraft": None},
        {"number": 7, "isDraft": "false"},
    ):
        with pytest.raises(stage_mod.StageError, match=r"#7"):
            stage_mod.filter_drafts([ok, bad])


def test_production_ring_has_its_own_extras_manifest():
    """Production consults extras, but never staging's manifest: the two are
    separate files so a staging pin cannot reach production by accident."""
    assert stage_mod.PRODUCTION.use_extras
    assert stage_mod.PRODUCTION.extras_file.name == "extras-production.txt"
    assert stage_mod.STAGING.extras_file.name == "extras.txt"
    assert stage_mod.PRODUCTION.extras_file != stage_mod.STAGING.extras_file


def test_production_commit_identity(env):
    """Merge commits carry the ring's own identity — a production merge is
    authored omnigent-production, not the staging identity; staging's exact
    bytes are separately locked by the golden."""
    pr = {**env.add_pr(6, "h.txt", "h\n"), "isDraft": False}
    report = env.run([pr], ring=stage_mod.PRODUCTION)
    obj = git(env.work, "cat-file", "-p", report["staging_sha"]).stdout
    assert "author omnigent-production <production@invalid>" in obj
    assert "committer omnigent-production <production@invalid>" in obj
    assert "staging" not in obj

    staging = env.run([pr])
    obj = git(env.work, "cat-file", "-p", staging["staging_sha"]).stdout
    assert "author omnigent-staging <staging@invalid>" in obj
    assert "committer omnigent-staging <staging@invalid>" in obj


@pytest.mark.parametrize("tampering", ["subject", "identity", "first-parent"])
def test_production_identity_tampering_fails_before_push(env, monkeypatch, tampering):
    pr = env.add_pr(21, "identity.txt", "identity\n")
    real_merge_prs = stage_mod.merge_prs

    def tampered_merge_prs(
        cwd, prs, upstream, fork="origin", ring=stage_mod.STAGING, upstream_sha="", **kwargs
    ):
        applied, skipped = real_merge_prs(cwd, prs, upstream, fork, ring, upstream_sha, **kwargs)
        assert git(cwd, "rev-parse", "HEAD^1").stdout.strip() == env.fork_ref("refs/heads/main")
        subject = "production: merge PR #21 (pr-21 @ " + pr["headRefOid"][:12] + ")"
        if tampering == "first-parent":
            stage_mod.git(
                cwd,
                *stage_mod.commit_ident(ring),
                "commit",
                "--allow-empty",
                "--no-verify",
                "-m",
                subject,
            )
        else:
            if tampering == "subject":
                subject = "staging: merge PR #21 (pr-21 @ " + pr["headRefOid"][:12] + ")"
            ident = (
                ["-c", "user.name=wrong", "-c", "user.email=wrong@invalid"]
                if tampering == "identity"
                else stage_mod.commit_ident(ring)
            )
            stage_mod.git(
                cwd,
                *ident,
                "commit",
                "--amend",
                "--no-verify",
                "-m",
                subject,
                env={
                    "GIT_AUTHOR_NAME": "wrong"
                    if tampering == "identity"
                    else "omnigent-production",
                    "GIT_AUTHOR_EMAIL": (
                        "wrong@invalid" if tampering == "identity" else "production@invalid"
                    ),
                },
            )
        return applied, skipped

    monkeypatch.setattr(stage_mod, "merge_prs", tampered_merge_prs)
    with pytest.raises(stage_mod.StageError, match="production identity"):
        env.run([pr], ring=stage_mod.PRODUCTION)

    assert git(env.work, "ls-remote", str(env.fork)).stdout.strip() == env.initial_refs


def test_production_zero_merge_candidate_pins_main(env):
    report = env.run([], ring=stage_mod.PRODUCTION)
    assert report["staging_sha"] == report["base_sha"]
    assert report["applied"] == []
    assert env.fork_ref("refs/heads/production") == report["base_sha"]


def test_staging_contained_upstream_pins_main_without_entry_zero(env):
    stage_mod.sync_main(env.work)
    report = env.run([])
    assert report["staging_sha"] == report["base_sha"]
    assert report["entry_zero"]["minted"] is False
    assert env.fork_ref("refs/heads/staging") == report["base_sha"]


def test_notes_production_ring_has_apk_section(tmp_path, capsys):
    """Production ships a re-signed debug APK like staging, so its notes
    carry the APK-signing section in both variants — and the notes CLI
    routes there via --ring (default stays staging, golden-locked)."""
    report = {
        "date": STAMP,
        "upstream_sha": "u" * 40,
        "staging_sha": "s" * 40,
        "applied": [],
        "skipped": [],
    }
    out = stage_mod.notes(report, signed=True, ring=stage_mod.PRODUCTION)
    assert "production ring" in out
    assert "## APK signing" in out and "shared debug keystore" in out
    out = stage_mod.notes(report, signed=False, ring=stage_mod.PRODUCTION)
    assert "## APK signing" in out and "runner-ephemeral keystore" in out

    report_path = tmp_path / "r.json"
    report_path.write_text(json.dumps(report))
    rc = stage_mod.main(
        ["notes", "--report", str(report_path), "--ring", "production", "--signed", "false"]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "production ring" in out and "## APK signing" in out

    rc = stage_mod.main(["notes", "--report", str(report_path), "--signed", "false"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "staging ring" in out and "## APK signing" in out


MIGRATIONS_DIR = "omnigent/db/migrations/versions"


def test_migration_touched_on_add(env):
    """A composition whose upstream..candidate diff adds a migration file is
    schema-changing — caught even with no previous pin to compare against."""
    (env.seed / MIGRATIONS_DIR).mkdir(parents=True)
    pr = env.add_pr(
        3, f"{MIGRATIONS_DIR}/0001_add.py", "revision = 'first'\ndown_revision = None\n"
    )
    report = env.run([pr], ring=stage_mod.PRODUCTION)
    assert (
        stage_mod.migration_touched(env.work, report["staging_sha"], report["base_sha"], None)
        is True
    )


def test_migration_touched_on_removal(env):
    """A candidate that DROPS a migration present in the previous pin is
    schema-changing even though upstream..candidate is clean — the second
    diff leg exists precisely for this."""
    (env.seed / MIGRATIONS_DIR).mkdir(parents=True)
    mig = env.add_pr(
        4, f"{MIGRATIONS_DIR}/0002_drop.py", "revision = 'first'\ndown_revision = None\n"
    )
    prev = env.run([mig], ring=stage_mod.PRODUCTION)

    other = env.add_pr(5, "plain.txt", "p\n")
    env.advance_main("bump.txt", "b\n")
    cur = env.run([other], ring=stage_mod.PRODUCTION)
    # the upstream leg alone is clean...
    assert (
        stage_mod.migration_touched(env.work, cur["staging_sha"], cur["base_sha"], None) is False
    )
    # ...but prev_pin..candidate shows the dropped migration
    assert (
        stage_mod.migration_touched(
            env.work, cur["staging_sha"], cur["base_sha"], prev["staging_sha"]
        )
        is True
    )


def test_no_migration_change(env):
    """Code-only candidates auto-promote: neither diff leg touches the
    migrations path."""
    pr = env.add_pr(6, "feat.txt", "f\n")
    prev = env.run([pr], ring=stage_mod.PRODUCTION)
    env.advance_main("more.txt", "m\n")
    cur = env.run([pr], ring=stage_mod.PRODUCTION)
    assert (
        stage_mod.migration_touched(
            env.work, cur["staging_sha"], cur["base_sha"], prev["staging_sha"]
        )
        is False
    )
    # the watched path prefix is a parameter, not a baked-in constant
    assert (
        stage_mod.migration_touched(
            env.work, cur["staging_sha"], cur["base_sha"], None, prefix="feat.txt"
        )
        is True
    )


def test_production_migration_gate_blocks_push(env):
    """A schema-changing composition must not auto-publish (decision 11): the
    nightly stops before its atomic push, so NOTHING lands on the fork, and
    the report says exactly which sha to approve."""
    (env.seed / MIGRATIONS_DIR).mkdir(parents=True)
    pr = env.add_pr(
        3, f"{MIGRATIONS_DIR}/0001_add.py", "revision = 'first'\ndown_revision = None\n"
    )
    report = env.run([pr], ring=stage_mod.PRODUCTION)

    assert report["pushed"] is False
    assert report["base_sha"] == env.fork_ref("refs/heads/main")
    gate = report["migration_gate"]
    assert gate["blocked"] is True
    assert gate["candidate"] == report["staging_sha"]
    assert gate["prev_pin"] is None  # bootstrap: gated on the upstream leg only
    assert f"approve_migration={report['staging_sha']}" in gate["approval_hint"]
    # nothing was pinned, so the report carries no pin fields at all
    assert "tag" not in report and "pin_created" not in report
    # the fork fixture remote received no refs whatsoever
    assert git(env.work, "ls-remote", str(env.fork)).stdout.strip() == env.initial_refs
    text = stage_mod.summarize(report, stage_mod.PRODUCTION)
    assert "BLOCKED" in text and report["staging_sha"] in text


def test_production_migration_gate_approval_publishes(env):
    """The operator re-dispatch carries the exact candidate sha; composition
    is byte-reproducible, so the approved rerun mints that sha and pushes."""
    (env.seed / MIGRATIONS_DIR).mkdir(parents=True)
    pr = env.add_pr(
        4, f"{MIGRATIONS_DIR}/0002_add.py", "revision = 'first'\ndown_revision = None\n"
    )
    blocked = env.run([pr], ring=stage_mod.PRODUCTION)
    assert blocked["migration_gate"]["blocked"] is True

    report = env.run([pr], ring=stage_mod.PRODUCTION, migration_approval=blocked["staging_sha"])
    assert report["staging_sha"] == blocked["staging_sha"]
    assert report["migration_gate"]["blocked"] is False
    assert report["tag"] == f"production-{STAMP}"
    assert env.fork_ref("refs/heads/production") == report["staging_sha"]
    assert env.fork_ref(f"refs/tags/production-{STAMP}") == report["staging_sha"]


def test_production_migration_gate_clean_composes(env):
    """Code-only candidates auto-promote: the gate reports blocked=False and
    the push happens exactly as before the gate existed. The second night
    diffs against the previous production pin (latest tag wins)."""
    pr = env.add_pr(5, "code.txt", "c\n")
    report = env.run([pr], ring=stage_mod.PRODUCTION)
    assert report["migration_gate"] == {
        "blocked": False,
        "candidate": report["staging_sha"],
        "prev_pin": None,
    }
    assert report["tag"] == f"production-{STAMP}"
    assert env.fork_ref("refs/heads/production") == report["staging_sha"]

    env.advance_main("more.txt", "m\n")
    stage_mod.sync_main(env.work)
    second = env.run([pr], ring=stage_mod.PRODUCTION)
    assert second["migration_gate"]["blocked"] is False
    assert second["migration_gate"]["prev_pin"] == report["staging_sha"]
    assert second["tag"] == f"production-{STAMP}-rerun1"
    assert env.fork_ref("refs/heads/production") == second["staging_sha"]


@pytest.mark.parametrize("remove", [False, True])
def test_published_migration_cannot_be_rewritten_even_with_approval(env, remove):
    path = f"{MIGRATIONS_DIR}/merge.py"
    (env.seed / MIGRATIONS_DIR).mkdir(parents=True)
    old = "revision = 'merge'\ndown_revision = None\n# gg\n"
    pr = env.add_pr(4, path, old)
    blocked = env.run([pr], ring=stage_mod.PRODUCTION)
    published = env.run([pr], ring=stage_mod.PRODUCTION, migration_approval=blocked["staging_sha"])
    refs = git(env.work, "ls-remote", str(env.fork)).stdout

    if remove:
        prs = []
    else:
        prs = [env.advance_pr(4, path, old.replace("# gg", "# gh"))]
    with pytest.raises(stage_mod.StageError, match="published migration history changed"):
        env.run(prs, ring=stage_mod.PRODUCTION)
    candidate = git(env.work, "rev-parse", "HEAD").stdout.strip()
    # Even an exact candidate approval cannot make rewritten ancestry safe.
    with pytest.raises(stage_mod.StageError, match="published migration history changed"):
        env.run(prs, ring=stage_mod.PRODUCTION, migration_approval=candidate)
    assert env.fork_ref("refs/heads/production") == published["staging_sha"]
    current = git(env.work, "ls-remote", str(env.fork)).stdout
    assert current == refs


def test_published_merge_can_be_extended_with_a_new_revision(env):
    (env.seed / MIGRATIONS_DIR).mkdir(parents=True)
    pr = env.add_pr(4, f"{MIGRATIONS_DIR}/merge.py", "revision = 'merge'\n")
    blocked = env.run([pr], ring=stage_mod.PRODUCTION)
    env.run([pr], ring=stage_mod.PRODUCTION, migration_approval=blocked["staging_sha"])
    pr = env.advance_pr(
        4,
        f"{MIGRATIONS_DIR}/new_merge.py",
        "revision = 'new_merge'\ndown_revision = 'merge'\n",
    )
    blocked = env.run([pr], ring=stage_mod.PRODUCTION)
    assert blocked["migration_gate"]["blocked"] is True
    result = env.run([pr], ring=stage_mod.PRODUCTION, migration_approval=blocked["staging_sha"])
    assert result["migration_gate"]["blocked"] is False


def test_staging_report_has_no_migration_gate_key(env):
    """The gate is production-only surface: staging reports (nightly and
    hourly) carry no migration_gate key — the golden enforces the bytes."""
    pr = env.add_pr(6, "s.txt", "s\n")
    nightly = env.run([pr])
    assert "migration_gate" not in nightly and "pushed" not in nightly
    hourly = env.run([pr], staging_only=True)
    assert "migration_gate" not in hourly


def test_branch_pin_missing_is_loud_advisory_skip(env, tmp_path):
    extras = tmp_path / "extras.txt"
    extras.write_text("branch:no-such-branch\n")
    prs_json = tmp_path / "prs.json"
    prs_json.write_text("[]")
    report_path = tmp_path / "r.json"

    rc = stage_mod.main(
        [
            "stage",
            "--workdir",
            str(env.work),
            "--date",
            STAMP,
            "--prs-json",
            str(prs_json),
            "--extras",
            str(extras),
            "--staging-only",
            "--report",
            str(report_path),
        ]
    )
    assert rc == 0
    report = json.loads(report_path.read_text())
    assert report["applied"] == []
    assert report["skipped"] == [
        {
            "pr": None,
            "branch": "no-such-branch",
            "conflict_paths": [],
            "reason": stage_mod.EXTRA_MISSING,
            "source": "extra-branch",
        }
    ]


def _record_seed(tmp_path: Path, env: Env, pr: dict, resolutions: dict[str, str]) -> Path:
    """Merge *pr* onto current upstream main in a throwaway clone, resolve the
    conflicts with *resolutions* ({path: content}), and return an rr-cache
    seed directory holding the recorded entries."""
    clone = tmp_path / f"seedgen-{pr['number']}"
    # -b: the bare upstream's HEAD may name a branch that was never pushed
    # (init.defaultBranch vs the harness's "main"), which some git versions
    # clone as an unborn checkout — the merge below would silently no-op.
    git(tmp_path, "clone", "-b", "main", str(env.upstream), str(clone))
    git(clone, "config", "user.name", "t")
    git(clone, "config", "user.email", "t@t")
    git(clone, "config", "rerere.enabled", "true")
    git(clone, "fetch", "origin", f"refs/pull/{pr['number']}/head")
    git(clone, "merge", "--no-ff", "--no-commit", pr["headRefOid"], check=False)
    for path, content in resolutions.items():
        (clone / path).write_text(content)
        git(clone, "add", path)
    git(clone, "commit", "--no-verify", "-m", "record resolution")
    seed = tmp_path / f"rr-seed-{pr['number']}"
    shutil.copytree(clone / ".git" / "rr-cache", seed)
    assert any(seed.iterdir()), "seed recording produced no rr-cache entries"
    return seed


def test_rr_cache_seed_resolves_conflicting_pr(env, tmp_path):
    pr = env.add_pr(3, "a.txt", "pr side\n")
    env.advance_main("a.txt", "main side\n")
    seed = _record_seed(tmp_path, env, pr, {"a.txt": "reconciled\n"})

    report = env.run([pr], rr_cache_dir=seed)

    assert report["skipped"] == []
    (applied,) = report["applied"]
    assert applied["pr"] == 3
    assert applied["rerere_paths"] == ["a.txt"]
    assert git(env.fork, "show", "staging:a.txt").stdout == "reconciled\n"
    # The resolution is a composition input: a rerun reproduces the same sha.
    rerun = env.run([pr], rr_cache_dir=seed)
    assert rerun["staging_sha"] == report["staging_sha"]
    # Notes call out which paths the committed resolution covered.
    assert "resolved from rr-cache: `a.txt`" in stage_mod.notes(report, signed=True)


def test_rr_cache_partial_coverage_still_skips(env, tmp_path):
    branch = "pr-3"
    git(env.seed, "checkout", "-q", "main")
    git(env.seed, "checkout", "-q", "-b", branch)
    commit_file(env.seed, "a.txt", "pr alpha\n", "pr 3 a")
    oid = commit_file(env.seed, "b.txt", "pr beta\n", "pr 3 b")
    git(env.seed, "push", str(env.upstream), f"{branch}:refs/pull/3/head")
    pr = {"number": 3, "headRefName": branch, "headRefOid": oid}
    env.advance_main("a.txt", "main alpha\n")
    env.advance_main("b.txt", "main beta\n")
    seed = _record_seed(tmp_path, env, pr, {"a.txt": "res a\n", "b.txt": "res b\n"})
    # Drop the b.txt entry so the seed covers only half the merge.
    for entry in list(seed.iterdir()):
        if "beta" in (entry / "preimage").read_text():
            shutil.rmtree(entry)

    report = env.run([pr], rr_cache_dir=seed)

    assert report["applied"] == []
    (skipped,) = report["skipped"]
    assert skipped["conflict_paths"] == ["a.txt", "b.txt"]


def test_delete_modify_conflict_never_auto_resolves(env, tmp_path):
    pr = env.add_pr(3, "a.txt", "pr side\n")
    git(env.seed, "checkout", "-q", "main")
    git(env.seed, "rm", "-q", "a.txt")
    git(env.seed, "commit", "--no-verify", "-m", "main: drop a.txt")
    git(env.seed, "push", str(env.upstream), "main")
    seed = tmp_path / "rr-seed"
    seed.mkdir()

    report = env.run([pr], rr_cache_dir=seed)

    assert report["applied"] == []
    (skipped,) = report["skipped"]
    assert skipped["conflict_paths"] == ["a.txt"]


def test_seed_rerere_rejects_malformed_entries(env, tmp_path):
    missing = tmp_path / "no-such-dir"
    assert stage_mod.seed_rerere(env.work, missing) == 0
    assert stage_mod.seed_rerere(env.work, None) == 0

    bad_name = tmp_path / "seed-bad-name"
    (bad_name / "not-a-hash").mkdir(parents=True)
    with pytest.raises(stage_mod.StageError, match="not a conflict-hash"):
        stage_mod.seed_rerere(env.work, bad_name)

    half = tmp_path / "seed-half"
    entry = half / ("ab" * 20)
    entry.mkdir(parents=True)
    (entry / "preimage").write_text("x")
    with pytest.raises(stage_mod.StageError, match="preimage/postimage"):
        stage_mod.seed_rerere(env.work, half)


def test_cli_rr_cache_flag_is_plumbed(env, tmp_path, capsys):
    pr = env.add_pr(3, "a.txt", "pr side\n")
    env.advance_main("a.txt", "main side\n")
    seed = _record_seed(tmp_path, env, pr, {"a.txt": "reconciled\n"})
    prs_json = tmp_path / "prs.json"
    prs_json.write_text(json.dumps([pr]))
    report_path = tmp_path / "merge-report.json"

    rc = stage_mod.main(
        [
            "stage",
            "--workdir",
            str(env.work),
            "--date",
            STAMP,
            "--prs-json",
            str(prs_json),
            "--report",
            str(report_path),
            "--rr-cache",
            str(seed),
        ]
    )
    assert rc == 0
    capsys.readouterr()
    report = json.loads(report_path.read_text())
    assert report["applied"][0]["rerere_paths"] == ["a.txt"]


def test_own_prs_filters_on_the_records_author():
    """An ignored --author flag (observed: gh's search-backed filter coming
    back as a plain unfiltered listing) must never compose someone else's PR."""
    mine = {"number": 7, "headRefName": "b7", "author": {"login": "btli"}}
    upper = {"number": 8, "headRefName": "b8", "author": {"login": "BTLI"}}
    foreign = {"number": 9, "headRefName": "b9", "author": {"login": "mallory"}}

    kept = stage_mod.own_prs([mine, upper, foreign])

    assert [p["number"] for p in kept] == [7, 8]
    assert all("author" not in p for p in kept)


def test_own_prs_fails_loud_on_missing_author():
    for record in ({"number": 7}, {"number": 7, "author": {}}, {"number": 7, "author": "btli"}):
        with pytest.raises(stage_mod.StageError, match="no author login"):
            stage_mod.own_prs([record])


@pytest.mark.parametrize("staging_only", [False, True])
def test_fork_base_and_entry_zero_order(env, staging_only):
    base = env.add_fork_branch("fork-main", "fork.txt", "fork only\n")
    git(env.seed, "push", str(env.fork), "fork-main:main")
    upstream = env.advance_main("fresh.txt", "upstream only\n")
    pr9 = env.add_pr(9, "nine.txt", "nine\n")
    pr4 = env.add_pr(4, "four.txt", "four\n")
    overlay = env.add_fork_branch("homelab", "overlay.txt", "overlay\n")
    prs = [pr9, {"number": None, "source": "extra-branch", "headRefName": "homelab"}, pr4]
    report = env.run(prs, staging_only=staging_only)
    assert report["base_sha"] == base == env.fork_ref("refs/heads/main")
    assert report["upstream_sha"] == upstream
    assert report["entry_zero"] == {
        "pr": 0,
        "branch": "upstream/main",
        "oid": upstream,
        "source": "upstream",
        "minted": True,
    }
    subjects = git(
        env.work, "log", "--first-parent", "--reverse", "--format=%s", f"{base}..HEAD"
    ).stdout.splitlines()
    assert subjects == [
        f"staging: merge upstream {upstream[:12]}",
        f"staging: merge PR #4 (pr-4 @ {pr4['headRefOid'][:12]})",
        f"staging: merge PR #9 (pr-9 @ {pr9['headRefOid'][:12]})",
        f"staging: merge branch homelab (homelab @ {overlay[:12]})",
    ]
    assert (
        git(env.work, "rev-list", "--left-right", "--count", f"{base}...HEAD").stdout.split()[0]
        == "0"
    )
    decoded = stage_mod.composition_of(env.work, report["staging_sha"])
    assert decoded[0] == base
    assert decoded[1]["upstream"] == ("upstream/main", upstream[:12])
    assert env.run(prs, staging_only=staging_only)["staging_sha"] == report["staging_sha"]
    assert base in stage_mod.notes(report, signed=True)
    assert base in stage_mod.summarize(report)


def test_production_uses_fork_base_without_entry_zero(env):
    pr = env.add_pr(5, "pr.txt", "reviewed\n")
    base = env.add_fork_branch("fork-main", "fork.txt", "fork only\n")
    git(env.seed, "push", str(env.fork), "fork-main:main")
    upstream = env.advance_main("fresh.txt", "upstream only\n")
    report = env.run([pr], ring=stage_mod.PRODUCTION)
    assert report["base_sha"] == base
    assert report["upstream_sha"] == upstream
    assert "entry_zero" not in report
    assert (env.work / "fork.txt").read_text() == "fork only\n"
    assert not (env.work / "fresh.txt").exists()
    assert (
        git(env.work, "rev-list", "--first-parent", "--count", f"{base}..HEAD").stdout.strip()
        == "1"
    )
    stage_mod.assert_production_identity(env.work, report["staging_sha"], base, report["applied"])


@pytest.mark.parametrize(
    "ring,staging_only",
    [(stage_mod.STAGING, False), (stage_mod.STAGING, True), (stage_mod.PRODUCTION, False)],
)
def test_main_race_blocks_all_publication(env, monkeypatch, pushes, ring, staging_only):
    pr = env.add_pr(1, "one.txt", "one\n")
    real_merge = stage_mod.merge_prs

    def race(*args, **kwargs):
        result = real_merge(*args, **kwargs)
        if args[1] == [pr]:
            git(env.seed, "push", str(env.fork), "main")
        return result

    monkeypatch.setattr(stage_mod, "merge_prs", race)
    with pytest.raises(stage_mod.StageError, match="fork main changed"):
        env.run([pr], ring=ring, staging_only=staging_only)
    assert pushes == []


@pytest.mark.parametrize(
    "ring,staging_only,publication_ref",
    [
        (stage_mod.STAGING, True, "refs/heads/staging"),
        (stage_mod.STAGING, False, "refs/heads/staging"),
        (stage_mod.PRODUCTION, False, "refs/heads/production"),
    ],
)
def test_main_race_at_push_is_atomic(env, monkeypatch, ring, staging_only, publication_ref):
    pr = env.add_pr(2, "two.txt", "two\n")
    real_git = stage_mod.git
    preflight_complete = False

    def race(cwd, *args, **kwargs):
        nonlocal preflight_complete
        if args[:3] == ("ls-remote", "origin", "refs/heads/main"):
            result = real_git(cwd, *args, **kwargs)
            preflight_complete = True
            return result
        if args[:1] == ("push",) and preflight_complete:
            preflight_complete = False
            git(env.fork, "fetch", str(env.seed), pr["headRefOid"])
            git(env.fork, "update-ref", "refs/heads/main", pr["headRefOid"])
        return real_git(cwd, *args, **kwargs)

    monkeypatch.setattr(stage_mod, "git", race)
    with pytest.raises(stage_mod.StageError, match=r"git push .* failed"):
        env.run([pr], ring=ring, staging_only=staging_only)
    assert env.fork_ref(publication_ref) == ""
    assert env.fork_ref(f"refs/tags/{ring.pin_prefix}{STAMP}") == ""


@pytest.mark.parametrize(
    "ring,staging_only",
    [
        (stage_mod.STAGING, True),
        (stage_mod.STAGING, False),
        (stage_mod.PRODUCTION, False),
    ],
)
def test_main_move_after_publication_is_reported(env, monkeypatch, ring, staging_only):
    first_pr = env.add_pr(2, "two.txt", "two\n")
    published = env.run([first_pr], ring=ring, staging_only=staging_only)
    unchanged = env.run([first_pr], ring=ring, staging_only=staging_only)
    before = env.fork_ref(f"refs/heads/{ring.branch}")
    second_pr = env.add_pr(3, "three.txt", "three\n")
    real_remote_ref = stage_mod.remote_ref
    main_reads = 0

    def moving_main(cwd, remote, ref):
        nonlocal main_reads
        result = real_remote_ref(cwd, remote, ref)
        if ref == "refs/heads/main":
            main_reads += 1
            if main_reads == 2:
                return second_pr["headRefOid"]
        return result

    monkeypatch.setattr(stage_mod, "remote_ref", moving_main)
    with pytest.raises(
        stage_mod.StageError,
        match=r"main moved after publication.*next compose reconciles",
    ):
        env.run([first_pr, second_pr], ring=ring, staging_only=staging_only)

    assert published["base_matches_remote_main"] is True
    assert unchanged["base_matches_remote_main"] is True
    assert env.fork_ref(f"refs/heads/{ring.branch}") != before


def test_cli_saves_report_when_main_moves_after_advertisement(env, tmp_path):
    pr = env.add_pr(4, "four.txt", "four\n")
    base = env.fork_ref("refs/heads/main")
    git(env.seed, "checkout", "-b", "human-racer", base)
    racer = commit_file(env.seed, "human.txt", "human\n", "human main advance")
    git(env.seed, "push", str(env.fork), "human-racer:refs/heads/race-ready")
    hook = env.work / ".git/hooks/pre-push"
    hook.write_text(
        "#!/bin/sh\nset -eu\n"
        f"git --git-dir={shlex.quote(str(env.fork))} update-ref "
        f"refs/heads/main {racer} {base}\n"
    )
    hook.chmod(0o755)
    prs_json = tmp_path / "prs.json"
    prs_json.write_text(json.dumps([pr]))
    report_path = tmp_path / "report.json"

    proc = subprocess.run(
        [
            sys.executable,
            stage_mod.__file__,
            "stage",
            "--workdir",
            str(env.work),
            "--date",
            STAMP,
            "--prs-json",
            str(prs_json),
            "--extras",
            str(tmp_path / "absent-extras"),
            "--exclude",
            str(tmp_path / "absent-exclude"),
            "--rr-cache",
            str(tmp_path / "absent-rr-cache"),
            "--report",
            str(report_path),
            "--staging-only",
        ],
        text=True,
        capture_output=True,
    )

    assert proc.returncode != 0
    report = json.loads(report_path.read_text())
    assert report["base_matches_remote_main"] is False
    assert env.fork_ref("refs/heads/staging") == report["staging_sha"]
    assert "refs may already have moved" in proc.stderr


@pytest.mark.parametrize("ring", [stage_mod.STAGING, stage_mod.PRODUCTION])
def test_unrelated_candidate_blocks_publication(env, monkeypatch, pushes, ring):
    pr = env.add_pr(1, "one.txt", "one\n")
    real_merge = stage_mod.merge_prs

    def unrelated(*args, **kwargs):
        result = real_merge(*args, **kwargs)
        if args[1] == [pr]:
            tree = git(env.work, "rev-parse", "HEAD^{tree}").stdout.strip()
            orphan = git(env.work, "commit-tree", tree, "-m", "unrelated").stdout.strip()
            git(env.work, "checkout", "--detach", orphan)
        return result

    monkeypatch.setattr(stage_mod, "merge_prs", unrelated)
    with pytest.raises(stage_mod.StageError, match="base must be an ancestor"):
        env.run([pr], ring=ring)
    assert pushes == []


def test_entry_zero_conflict_fails_closed_and_accepts_seed(env, tmp_path, pushes):
    base = env.add_fork_branch("fork-main", "a.txt", "fork\n")
    git(env.seed, "push", str(env.fork), "fork-main:main")
    upstream = env.advance_main("a.txt", "upstream\n")
    with pytest.raises(stage_mod.StageError, match=r"entry zero conflicts: a.txt"):
        env.run([], staging_only=True)
    assert pushes == []
    assert git(env.work, "rev-parse", "HEAD").stdout.strip() == base
    shutil.rmtree(env.work / ".git/rr-cache")
    git(
        env.work,
        "-c",
        "rerere.enabled=true",
        "merge",
        "--no-ff",
        "--no-commit",
        upstream,
        check=False,
    )
    (env.work / "a.txt").write_text("resolved\n")
    git(env.work, "-c", "rerere.enabled=true", "rerere")
    seed = tmp_path / "entry-zero-seed"
    shutil.copytree(env.work / ".git/rr-cache", seed)
    git(env.work, "merge", "--abort")
    shutil.rmtree(env.work / ".git/rr-cache")
    report = env.run([], rr_cache_dir=seed)
    assert report["entry_zero"]["rerere_paths"] == ["a.txt"]
    assert (env.work / "a.txt").read_text() == "resolved\n"
    assert env.run([], rr_cache_dir=seed)["staging_sha"] == report["staging_sha"]


def test_base_ref_cli_fetches_fork_main(env, tmp_path):
    pr = env.add_pr(3, "three.txt", "three\n")
    base = env.fork_ref("refs/heads/main")
    prs_json = tmp_path / "prs.json"
    prs_json.write_text(json.dumps([pr]))
    report_path = tmp_path / "report.json"
    assert (
        stage_mod.main(
            [
                "stage",
                "--workdir",
                str(env.work),
                "--base-ref",
                "origin/main",
                "--prs-json",
                str(prs_json),
                "--extras",
                str(tmp_path / "absent"),
                "--report",
                str(report_path),
                "--staging-only",
            ]
        )
        == 0
    )
    assert json.loads(report_path.read_text())["base_sha"] == base
    assert env.fork_ref("refs/heads/main") == base


def test_base_ref_rejects_non_main_fork_ref_before_composition(env, pushes):
    env.add_fork_branch("other", "other.txt", "other\n")
    git(env.work, "fetch", "origin", "other:refs/remotes/origin/other")
    with pytest.raises(
        stage_mod.StageError, match="base ref origin/other is not published fork main"
    ):
        env.run([], base_ref="origin/other", staging_only=True)
    assert pushes == []


def test_rescue_keeps_upstream_target_with_fork_base(env, monkeypatch):
    pr = _rescuable_pr(env)
    base = env.add_fork_branch("fork-main", "fork.txt", "fork only\n")
    git(env.seed, "push", str(env.fork), "fork-main:main")
    real_rescue = stage_mod.rebase_rescue
    targets = []

    def rescue(cwd, oid, upstream_sha, ring):
        targets.append(upstream_sha)
        return real_rescue(cwd, oid, upstream_sha, ring)

    monkeypatch.setattr(stage_mod, "rebase_rescue", rescue)
    report = env.run([pr])
    assert report["base_sha"] == base != report["upstream_sha"]
    assert targets == [report["upstream_sha"]]
    rescued = report["applied"][0]["oid"]
    assert git(env.work, "merge-base", "--is-ancestor", base, rescued, check=False).returncode == 1


def test_migration_gate_checks_new_main_once_then_previous_pin(env, pushes):
    pr = env.add_pr(3, "three.txt", "three\n")
    previous = env.run([pr], ring=stage_mod.PRODUCTION)
    (env.seed / MIGRATIONS_DIR).mkdir(parents=True)
    base = env.add_fork_branch(
        "fork-main", f"{MIGRATIONS_DIR}/fork.py", "revision = 'fork'\ndown_revision = None\n"
    )
    git(env.seed, "push", str(env.fork), "fork-main:main")
    pushes.clear()
    blocked = env.run([], ring=stage_mod.PRODUCTION)
    assert blocked["base_sha"] == base != blocked["upstream_sha"]
    assert blocked["migration_gate"] == {
        "blocked": True,
        "candidate": base,
        "prev_pin": previous["staging_sha"],
        "approval_hint": f"re-dispatch with approve_migration={base}",
    }
    assert pushes == []
    approved = env.run([], ring=stage_mod.PRODUCTION, migration_approval=base)
    assert approved["migration_gate"]["blocked"] is False

    unrelated = env.add_pr(5, "plain.txt", "plain\n")
    later = env.run([unrelated], ring=stage_mod.PRODUCTION)
    assert later["migration_gate"]["blocked"] is False


def test_hourly_cause_drops_consumed_entry_zero_without_upstream_move(env):
    first = env.run([], staging_only=True)
    assert first["entry_zero"]["minted"] is True
    stage_mod.sync_main(env.work)
    second = env.run([], staging_only=True)
    assert second["entry_zero"]["minted"] is False
    assert second["causes"] == ["fork main"]


@pytest.mark.parametrize("race_count", [0, 1, 2])
def test_sync_main_lease_and_bounded_retry(env, monkeypatch, race_count):
    upstream = env.advance_main("fresh.txt", "upstream\n")
    real_git = stage_mod.git
    attempts = []

    def race(cwd, *args, **kwargs):
        if args[:1] == ("push",):
            expected = env.fork_ref("refs/heads/main")
            attempts.append(args)
            assert f"--force-with-lease=refs/heads/main:{expected}" in args
            assert "--force" not in args and "-f" not in args
            candidate = args[-1].split(":")[0]
            git(env.work, "merge-base", "--is-ancestor", expected, candidate)
            if len(attempts) <= race_count:
                if len(attempts) == 1:
                    git(env.seed, "checkout", "-b", "racer", expected)
                    commit_file(env.seed, "race.txt", "1\n", "racer")
                else:
                    env.advance_fork_branch("racer", "race.txt", "2\n")
                git(env.seed, "push", str(env.fork), "racer:main")
        return real_git(cwd, *args, **kwargs)

    monkeypatch.setattr(stage_mod, "git", race)
    if race_count == 2:
        with pytest.raises(stage_mod.StageError, match="sync-main: push failed"):
            stage_mod.sync_main(env.work)
    else:
        sha = stage_mod.sync_main(env.work)
        assert env.fork_ref("refs/heads/main") == sha
        git(env.work, "merge-base", "--is-ancestor", upstream, sha)
        if race_count:
            assert (env.work / "race.txt").read_text() == "1\n"
        assert stage_mod.sync_main(env.work) == sha
    assert len(attempts) == min(race_count + 1, 2)


@pytest.mark.parametrize("failure", ["conflict", "hook"])
def test_sync_main_failure_leaves_main_untouched(env, pushes, failure):
    base = env.add_fork_branch("fork-main", "a.txt", "fork\n")
    git(env.seed, "push", str(env.fork), "fork-main:main")
    env.advance_main("a.txt" if failure == "conflict" else "fresh.txt", "upstream\n")
    if failure == "hook":
        hook = env.fork / "hooks/pre-receive"
        hook.write_text("#!/bin/sh\necho 'fetch first' >&2\nexit 1\n")
        hook.chmod(0o755)
    with pytest.raises(stage_mod.StageError, match=r"sync-main: (merge|push) failed"):
        stage_mod.sync_main(env.work)
    assert env.fork_ref("refs/heads/main") == base
    assert len(pushes) == (0 if failure == "conflict" else 1)
    assert git(env.work, "ls-files", "-u").stdout == ""


def test_sync_main_conflict_reports_inputs_and_git_diagnostics(env):
    base = env.add_fork_branch("fork-main", "a.txt", "fork\n")
    git(env.seed, "push", str(env.fork), "fork-main:main")
    upstream = env.advance_main("a.txt", "upstream\n")

    with pytest.raises(stage_mod.StageError) as error:
        stage_mod.sync_main(env.work)

    message = str(error.value)
    assert "a.txt" in message
    assert "CONFLICT" in message
    assert base in message
    assert upstream in message
    assert env.fork_ref("refs/heads/main") == base
    assert git(env.work, "ls-files", "-u").stdout == ""


def test_sync_main_does_not_use_composition_rerere_seeds(env):
    base = env.add_fork_branch("fork-main", "a.txt", "fork\n")
    git(env.seed, "push", str(env.fork), "fork-main:main")
    upstream = env.advance_main("a.txt", "upstream\n")
    git(env.work, "fetch", "origin", "main")
    git(env.work, "checkout", "--detach", "FETCH_HEAD")
    git(env.work, "fetch", "upstream", "main")
    git(
        env.work,
        "-c",
        "rerere.enabled=true",
        "merge",
        "--no-ff",
        "--no-commit",
        upstream,
        check=False,
    )
    (env.work / "a.txt").write_text("resolved\n")
    git(env.work, "-c", "rerere.enabled=true", "rerere")
    git(env.work, "merge", "--abort")

    with pytest.raises(stage_mod.StageError, match="sync-main: merge failed"):
        stage_mod.sync_main(env.work)
    assert env.fork_ref("refs/heads/main") == base


def test_sync_main_cli(env, capsys):
    assert stage_mod.main(["sync-main", "--workdir", str(env.work)]) == 0
    assert capsys.readouterr().out.strip() == env.fork_ref("refs/heads/main")


def test_main_sync_owners():
    """The staging nightly is the only sync-main owner (non-fatal); hourly never
    syncs, and production has no compose left to sync from."""
    import yaml

    workflows = Path(__file__).resolve().parents[2] / "workflows"
    owners = [
        name
        for name in sorted(p.name for p in workflows.glob("*.yml"))
        if "stage.py sync-main" in (workflows / name).read_text()
    ]
    assert owners == ["personal-staging.yml"]
    for filename, job, group in (
        ("personal-staging-hourly.yml", "compose", "personal-staging-hourly-compose"),
        ("personal-staging.yml", "integrate", "personal-staging-nightly-compose"),
    ):
        text = (workflows / filename).read_text()
        workflow = yaml.safe_load(text)
        assert "sync-main" not in workflow["jobs"]
        assert workflow["concurrency"]["cancel-in-progress"] is False
        compose = workflow["jobs"][job]
        assert compose["needs"] == "test-composer"
        assert compose["environment"] == "staging-push"
        assert compose["concurrency"] == {
            "group": group,
            "cancel-in-progress": False,
        }
        scripts = "\n".join(step.get("run", "") for step in compose["steps"])
        assert not re.search(r"git push.*(?:main|refs/heads/main)", text)
        if filename == "personal-staging.yml":
            assert scripts.count("stage.py sync-main") == 1
            assert "if ! python3 .github/scripts/personal-staging/stage.py sync-main" in scripts
            assert scripts.index("stage.py sync-main") < scripts.index("stage.py stage")
        else:
            assert "stage.py sync-main" not in text
        if filename == "personal-staging-hourly.yml":
            cron = workflow[True]["schedule"][0]["cron"]
            assert cron == "17 0-9,11-23 * * *"


def test_failed_composition_uploads_saved_report():
    import yaml

    workflows = Path(__file__).resolve().parents[2] / "workflows"
    for filename, job in (
        ("personal-staging-hourly.yml", "compose"),
        ("personal-staging.yml", "integrate"),
    ):
        workflow = yaml.safe_load((workflows / filename).read_text())
        [upload] = [
            step
            for step in workflow["jobs"][job]["steps"]
            if step.get("name") == "Upload merge report"
        ]
        assert upload["if"] == "always() && hashFiles('merge-report.json') != ''"


def test_staging_regression_monitor_skips_when_issues_are_disabled():
    import yaml

    workflows = Path(__file__).resolve().parents[2] / "workflows"
    for filename in ("personal-staging-hourly.yml", "personal-staging.yml"):
        workflow = yaml.safe_load((workflows / filename).read_text())
        [update_issue] = [
            step
            for step in workflow["jobs"]["seed-staleness-monitor"]["steps"]
            if step.get("name") == "Update tracking issue"
        ]
        script = update_issue["with"]["script"]
        assert "github.rest.repos.get({ owner, repo })" in script
        assert "if (!repository.data.has_issues)" in script
        assert script.index("if (!repository.data.has_issues)") < script.index(
            "github.rest.issues.listForRepo"
        )


def test_android_build_requires_successful_integration():
    import yaml

    workflow_path = Path(__file__).resolve().parents[2] / "workflows/personal-staging.yml"
    workflow = yaml.safe_load(workflow_path.read_text())
    android_build = workflow["jobs"]["android-build"]
    assert android_build["needs"] == ["integrate", "verify"]
    assert "if" not in android_build
    verify = workflow["jobs"]["verify"]
    assert verify["needs"] == "integrate"
    assert verify["if"] == "needs.integrate.outputs.complete == 'true'"


def test_desktop_build_bundles_the_server_selector_page():
    """electron-builder runs directly, skipping the electron package's prebuild
    hook. The job runs that package's build:overlay itself; the web-only script
    omits the server selector, and MDM Macs then open a blank setup window."""
    import yaml

    workflow_path = Path(__file__).resolve().parents[2] / "workflows/personal-staging.yml"
    workflow = yaml.safe_load(workflow_path.read_text())
    [build] = [
        step
        for step in workflow["jobs"]["desktop-build"]["steps"]
        if step.get("name") == "Build macOS desktop app (ad-hoc signed, arm64)"
    ]
    script = build["run"]
    bundle_pages = "pnpm --dir web/electron run build:overlay"
    assert bundle_pages in script
    assert script.index(bundle_pages) < script.index("exec electron-builder")


# --- two-phase publish: compose, verify elsewhere, then pin ------------------


def test_no_publish_parks_the_candidate_without_moving_any_ref(env):
    """A pin names a tree nothing has built yet, so the nightly composes first
    and publishes later. Phase one must leave every published ref alone."""
    pr = env.add_pr(1, "one.txt", "one\n")
    report = env.run([pr], ring=stage_mod.PRODUCTION, publish=False)

    assert report["publish_pending"] is True
    assert report["pushed"] is False
    assert "tag" not in report and "pin_ref" not in report
    assert env.fork_ref("refs/heads/production") == ""
    assert env.fork_ref(f"refs/tags/production-{STAMP}") == ""
    # The candidate is reachable for the verifying and publishing jobs, in a
    # namespace no release consumes.
    assert report["candidate_ref"] == "refs/personal-staging/candidates/production"
    assert env.fork_ref(report["candidate_ref"]) == report["staging_sha"]


def test_publish_candidate_pins_the_parked_candidate(env):
    pr = env.add_pr(1, "one.txt", "one\n")
    pending = env.run([pr], ring=stage_mod.PRODUCTION, publish=False)

    published = stage_mod.publish_candidate(env.work, pending, ring=stage_mod.PRODUCTION)

    assert published["staging_sha"] == pending["staging_sha"]
    assert published["tag"] == f"production-{STAMP}"
    assert published["pin_created"] is True
    assert env.fork_ref("refs/heads/production") == pending["staging_sha"]
    assert env.fork_ref(f"refs/tags/production-{STAMP}") == pending["staging_sha"]
    # The composition record survives the handoff intact.
    assert published["applied"] == pending["applied"]
    assert published["base_sha"] == pending["base_sha"]


def test_publish_candidate_refuses_a_migration_blocked_candidate(env):
    """The gate runs before anything is parked, so a blocked run hands phase
    two nothing to publish — and a report that claims otherwise is refused on
    the recorded gate decision."""
    (env.seed / MIGRATIONS_DIR).mkdir(parents=True)
    pr = env.add_pr(
        1, f"{MIGRATIONS_DIR}/0001_add.py", "revision = 'first'\ndown_revision = None\n"
    )
    blocked = env.run([pr], ring=stage_mod.PRODUCTION, publish=False)
    assert blocked["migration_gate"]["blocked"] is True

    assert "publish_pending" not in blocked
    with pytest.raises(stage_mod.StageError, match="no pending candidate"):
        stage_mod.publish_candidate(env.work, blocked, ring=stage_mod.PRODUCTION)
    with pytest.raises(stage_mod.StageError, match="migration gate blocked this candidate"):
        stage_mod.publish_candidate(
            env.work, {**blocked, "publish_pending": True}, ring=stage_mod.PRODUCTION
        )
    assert env.fork_ref("refs/heads/production") == ""


def test_publish_candidate_refuses_a_report_with_no_candidate(env):
    pr = env.add_pr(1, "one.txt", "one\n")
    published = env.run([pr], ring=stage_mod.PRODUCTION)
    with pytest.raises(stage_mod.StageError, match="no pending candidate"):
        stage_mod.publish_candidate(env.work, published, ring=stage_mod.PRODUCTION)


def test_publish_candidate_refuses_when_the_candidate_ref_drifted(env):
    """The verified sha is the contract. If something else repointed the
    candidate ref, publishing would pin an unverified tree."""
    pr = env.add_pr(1, "one.txt", "one\n")
    pending = env.run([pr], ring=stage_mod.PRODUCTION, publish=False)
    other = env.add_pr(2, "two.txt", "two\n")
    git(env.seed, "push", "-f", str(env.fork), f"{other['headRefOid']}:{pending['candidate_ref']}")

    with pytest.raises(stage_mod.StageError, match="not the verified candidate"):
        stage_mod.publish_candidate(env.work, pending, ring=stage_mod.PRODUCTION)
    assert env.fork_ref("refs/heads/production") == ""


def test_publish_candidate_refuses_when_fork_main_moved(env):
    """Fork main can advance while the verifying job builds. Phase two keeps
    stage's base check, so a stale composition cannot be pinned."""
    pr = env.add_pr(1, "one.txt", "one\n")
    pending = env.run([pr], ring=stage_mod.PRODUCTION, publish=False)
    moved = env.add_pr(2, "two.txt", "two\n")
    git(env.seed, "push", "-f", str(env.fork), f"{moved['headRefOid']}:refs/heads/main")

    with pytest.raises(stage_mod.StageError):
        stage_mod.publish_candidate(env.work, pending, ring=stage_mod.PRODUCTION)
    assert env.fork_ref("refs/heads/production") == ""
    assert env.fork_ref(f"refs/tags/production-{STAMP}") == ""


def test_pending_summary_reports_no_pin(env):
    pr = env.add_pr(1, "one.txt", "one\n")
    pending = env.run([pr], ring=stage_mod.PRODUCTION, publish=False)
    summary = stage_mod.summarize(pending, stage_mod.PRODUCTION)
    assert "awaiting verification" in summary
    assert "no refs pushed" in summary
    assert "| Pin |" not in summary


def test_no_publish_rejects_the_hourly_mode(env, tmp_path, capsys):
    prs_json = tmp_path / "prs.json"
    prs_json.write_text("[]")
    with pytest.raises(SystemExit) as exc:
        stage_mod.main(
            [
                "stage",
                "--workdir",
                str(env.work),
                "--date",
                STAMP,
                "--staging-only",
                "--no-publish",
                "--prs-json",
                str(prs_json),
                "--report",
                str(tmp_path / "r.json"),
            ]
        )
    assert exc.value.code == 2
    assert "--no-publish is not valid with --staging-only" in capsys.readouterr().err
    assert git(env.work, "ls-remote", str(env.fork)).stdout.strip() == env.initial_refs


def test_production_workflow_is_a_retired_stub():
    """Production is promoted from a soaked nightly; its old workflow composes,
    builds and publishes nothing and fails any dispatch with a pointer."""
    import yaml

    path = Path(__file__).resolve().parents[2] / "workflows/personal-production.yml"
    text = path.read_text()
    workflow = yaml.safe_load(text)
    assert set(workflow[True]) == {"workflow_dispatch"}
    assert workflow[True]["workflow_dispatch"] is None
    assert workflow["permissions"] == {}
    [job] = workflow["jobs"].values()
    [step] = job["steps"]
    assert "production is promoted by personal-promote.yml (see the spec)" in step["run"]
    assert "exit 1" in step["run"]
    for retired in ("stage.py", "gh release", "extras-production", "secrets."):
        assert retired not in text


def test_rebase_rescue_uses_rr_cache_on_retry(env, tmp_path):
    """A PR needing both upstream rebase rescue and a seeded rr-cache merge succeeds."""
    # Seed a shared file with two non-overlapping regions on upstream main.
    env.advance_main("shared.txt", "top-base\n1\n2\n3\n4\n5\nbottom-base\n")
    # PR 2 branches before upstream moves bottom-base; it edits top-base AND adds a line.
    pr2 = env.add_pr(2, "shared.txt", "top-pr2\n1\n2\n3\n4\n5\nbottom-base\n")
    # Upstream modifies bottom-base AND adds an unrelated file; also PR 1 edits top-base.
    env.advance_main("shared.txt", "top-base\n1\n2\n3\n4\n5\nbottom-upstream\n")
    pr1 = env.add_pr(1, "shared.txt", "top-pr1\n1\n2\n3\n4\n5\nbottom-upstream\n")
    # Record a rr-cache seed for the rebased PR 2 colliding with PR 1 on top-base.
    seed_dir = tmp_path / "rr-cache"
    seed_dir.mkdir()
    scratch = tmp_path / "seed-work"
    git(tmp_path, "clone", str(env.upstream), str(scratch))
    git(scratch, "config", "user.name", "t")
    git(scratch, "config", "user.email", "t@t")
    git(scratch, "fetch", "origin", "main", "refs/pull/1/head:pr1", "refs/pull/2/head:pr2")
    git(scratch, "checkout", "pr2")
    git(scratch, "rebase", "origin/main")
    rebased_pr2 = git(scratch, "rev-parse", "HEAD").stdout.strip()
    git(scratch, "checkout", "pr1")
    git(
        scratch,
        "-c",
        "rerere.enabled=true",
        "merge",
        "--no-ff",
        "--no-commit",
        rebased_pr2,
        check=False,
    )
    (scratch / "shared.txt").write_text("top-both\n1\n2\n3\n4\n5\nbottom-upstream\n")
    git(scratch, "-c", "rerere.enabled=true", "rerere")
    for entry in (scratch / ".git/rr-cache").iterdir():
        shutil.copytree(entry, seed_dir / entry.name)

    report = env.run([pr1, pr2], rr_cache_dir=seed_dir)
    assert report["skipped"] == []
    applied_2 = next(p for p in report["applied"] if p["pr"] == 2)
    assert applied_2["rerere_paths"] == ["shared.txt"]
    assert (
        git(env.work, "show", f"{report['staging_sha']}:shared.txt").stdout
        == "top-both\n1\n2\n3\n4\n5\nbottom-upstream\n"
    )
