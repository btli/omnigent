#!/usr/bin/env python3
"""Compose the personal staging ring on the fork.

Builds branch ``staging`` = fork main + fresh upstream main + every open btli PR plus the
``extras.txt`` pins, merged sequentially (ascending PR number; conflicting
PRs are skipped and reported — but a main-based open PR whose merge conflicts
gets one rebase rescue onto upstream main first, and a clean rescue is pushed
back to the PR's fork branch so the PR stays current). The nightly mode
then pins an immutable ``nightly-YYYYMMDD`` tag and a PEP 440
``vX.Y.Z.devYYYYMMDD`` tag at the same commit; same-name compatibility
branches were removed in v0.15.0.
``--staging-only`` (the hourly mode) pushes only
``staging`` and skips the push entirely when the composition is unchanged.
The refs ever pushed are ``staging``, the ``nightly-*`` pin, the dev tag,
and (rescues only) the rescued PR's own fork branch. ``--ring production``
composes the production ring instead: every open PR (drafts included) plus
the ``extras-production.txt`` pins (retired with the production compose, so
none), branch ``production`` + immutable ``production-YYYYMMDD`` pins, no dev
tag, and no hourly mode (``--staging-only`` is rejected for it). CI no longer
composes production (personal-promote.yml promotes a soaked nightly and
names its pin through ``pin_name``). A production composition
that touches DB migrations is BLOCKED before any ref moves unless
``--migration-approval`` names the exact candidate sha.

Stdlib + git subprocess only; the gh CLI is used solely to list PRs and can
be bypassed with --prs-json (how the tests stay offline).
"""

from __future__ import annotations

import argparse
import ast
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

# Resolved and cached at module load, while sys.path[0] (this script's dir)
# still holds only trusted files — a merged PR dropping a tomllib.py shadow
# next to us mid-run must never be importable. Only the stage command needs
# it; the notes entry point tolerates python < 3.11.
try:
    import tomllib
except ImportError:
    tomllib = None

UPSTREAM_REPO = "omnigent-ai/omnigent"
PR_AUTHOR = "btli"
PR_LIST_LIMIT = 300
EXTRAS_FILE = Path(__file__).resolve().parent / "extras.txt"
PRODUCTION_EXTRAS_FILE = Path(__file__).resolve().parent / "extras-production.txt"
EXCLUDE_FILE = Path(__file__).resolve().parent / "exclude.txt"
# Two different answers about a pinned extra: only a ref confirmed absent
# invites editing the manifest, and only a failure to reach the remote blocks
# the push (dropping a required pin would silently regress staging).
EXTRA_MISSING = "extra unfetchable (likely deleted; remove from extras.txt)"
EXTRA_FETCH_FAILED = "extra fetch failed (cannot reach remote; pin kept, staging not advanced)"
EXTRA_FETCH_ATTEMPTS = 3
EXTRA_FETCH_BACKOFF_S = 2
# Committed conflict resolutions in git's own rr-cache layout (one <40-hex>/
# directory holding preimage+postimage per recorded conflict). Seeded into the
# compose workspace so a PR whose conflicts are fully covered merges instead of
# being skipped. The seed is a composition input like extras.txt: identical
# seeds + identical heads reproduce identical staging bytes.
RR_CACHE_DIR = Path(__file__).resolve().parent / "rr-cache"


@dataclass(frozen=True)
class Ring:
    """A promotion ring the composer can build. Every branch-name, pin-tag
    prefix, and merge-subject string the composer mints or decodes is derived
    from here, so a second ring (e.g. production) reuses the same code path
    with different identity. ``use_extras``/``exclude_drafts``/``mint_dev_tag``
    are composition switches consumed by the CLI."""

    name: str
    branch: str
    merge_subject_prefix: str
    pin_prefix: str
    use_extras: bool
    exclude_drafts: bool
    mint_dev_tag: bool
    # Whether a conflicting open PR gets a rebase rescue onto upstream main
    # (and its fork branch force-with-lease pushed to the rescued head).
    # Rewriting PR branches is a staging-ring convenience only; production
    # composes what the PRs actually say.
    rebase_rescue: bool = False
    # The ring's extras manifest (consulted only when use_extras is set);
    # per-ring so a production pin never drags staging's pins along.
    extras_file: Path = EXTRAS_FILE
    # Whether ``branch:<name>`` pins are legal in the manifest. PR pins are
    # reviewable upstream refs; a raw fork branch is not, so production
    # refuses them.
    branch_extras: bool = True


# The staging ring — the composer's only ring today; every function defaults to
# it so existing callers (and main()) are unchanged.
STAGING = Ring(
    name="staging",
    branch="staging",
    merge_subject_prefix="staging",
    pin_prefix="nightly-",
    use_extras=True,
    exclude_drafts=False,
    mint_dev_tag=True,
    rebase_rescue=True,
)


# The production ring: fork main + every open PR, drafts included (same stream
# as staging), plus the extras-production.txt pins (its own manifest; retired,
# and a missing manifest means no extras). No dev tag, immutable
# production-YYYYMMDD pins. Promotion still names its pins through pin_name.
PRODUCTION = Ring(
    name="production",
    branch="production",
    merge_subject_prefix="production",
    pin_prefix="production-",
    use_extras=True,
    exclude_drafts=False,
    mint_dev_tag=False,
    extras_file=PRODUCTION_EXTRAS_FILE,
    branch_extras=False,
)

RINGS = {r.name: r for r in (STAGING, PRODUCTION)}


# Subject line minted for every merge commit; also decoded to diff two
# compositions (what changed between the old and new tip). Built from the ring
# so the prefix follows the ring's identity.
def merge_re(ring: Ring = STAGING) -> re.Pattern[str]:
    return re.compile(
        re.escape(ring.merge_subject_prefix) + r": merge PR #(\d+) \((.+) @ ([0-9a-f]{12})\)"
    )


def branch_merge_re(ring: Ring = STAGING) -> re.Pattern[str]:
    return re.compile(
        re.escape(ring.merge_subject_prefix) + r": merge branch (.+) \((.+) @ ([0-9a-f]{12})\)"
    )


def auto_join_re(ring: Ring = STAGING) -> re.Pattern[str]:
    return re.compile(
        re.escape(ring.merge_subject_prefix)
        + r": (?:auto-join alembic heads [0-9a-f]{12}|preserve auto-joined alembic heads)"
    )


# Fixed per-ring identity, no gpg signature: the merge commit must be
# byte-reproducible so an unchanged same-day rerun lands on the identical sha
# (no-op detection). Staging's exact values are locked by the golden.
def commit_ident(ring: Ring = STAGING) -> list[str]:
    return [
        "-c",
        f"user.name=omnigent-{ring.name}",
        "-c",
        f"user.email={ring.name}@invalid",
        "-c",
        "commit.gpgsign=false",
    ]


class StageError(RuntimeError):
    pass


class PublicationDriftError(StageError):
    def __init__(self, message: str, report: dict):
        super().__init__(message)
        self.report = report


class GitLockError(StageError):
    pass


def _is_git_lock_failure(stderr: str) -> bool:
    error = stderr.casefold()
    return "merge_rr.lock" in error or ("unable to create" in error and "file exists" in error)


# Soft-failable ``git push --porcelain`` rejection reasons for refs/heads/main.
# Distinct from ``[remote rejected]`` (hooks/auth policy), which must stay loud.
_STALE_REF_REASONS = frozenset({"non-fast-forward", "fetch first", "stale info"})


def is_stale_ref_push_rejection(porcelain: str, *, ref: str = "refs/heads/main") -> bool:
    """True iff ``git push --porcelain`` shows a confirmed stale-ref race on ``ref``.

    Classifies from porcelain status lines only — never from free-form stderr
    prose — so a pre-receive hook that prints ``fetch first`` while emitting
    ``[remote rejected]`` cannot soft-fail. Soft-fail only when the target
    ref's line is flag ``!`` with summary ``[rejected]`` (not
    ``[remote rejected]``) and a non-fast-forward / fetch-first / stale-info
    reason. No matching status line (auth, transport, empty output) is a
    hard failure.
    """
    for line in porcelain.splitlines():
        if "\t" not in line:
            continue
        # Status lines are ``<flag>\\t<from>:<to>\\t<summary>``; ignore To/Done
        # and any hook noise that lacks this shape.
        flag, *fields = line.split("\t")
        if len(flag) != 1 or len(fields) < 2 or ":" not in fields[0]:
            continue
        dst = fields[0].rsplit(":", 1)[-1]
        if dst != ref:
            continue
        summary = fields[1]
        # Soft-fail ONLY canonical local rejection — never [remote rejected].
        if flag != "!" or not summary.startswith("[rejected]"):
            return False
        m = re.fullmatch(r"\[rejected\] \((.+)\)", summary)
        return bool(m and m.group(1) in _STALE_REF_REASONS)
    return False


def git(
    cwd: str | Path, *args: str, check: bool = True, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=False,
        text=True,
        capture_output=True,
        env={**os.environ, **env} if env else None,
    )
    if check and proc.returncode != 0:
        raise StageError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc


def md_code(text: object) -> str:
    """Render untrusted text (branch names, paths) as an inert code span so a
    crafted PR branch name can't inject markdown into notes or summaries."""
    clean = str(text).replace("`", "'").replace("|", "/").replace("\n", " ")
    return f"`{clean}`"


def append_summary(text: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as f:
            f.write(text)


def list_prs() -> list[dict]:
    out = subprocess.run(
        [
            "gh",
            "pr",
            "list",
            "--repo",
            UPSTREAM_REPO,
            "--author",
            PR_AUTHOR,
            "--state",
            "open",
            "--limit",
            str(PR_LIST_LIMIT),
            "--json",
            "number,headRefName,headRefOid,baseRefName,isDraft,author",
        ],
        check=True,
        text=True,
        capture_output=True,
    ).stdout
    return own_prs(check_not_truncated(json.loads(out)))


def own_prs(prs: list[dict]) -> list[dict]:
    """Keep only records actually authored by ``PR_AUTHOR``, dropping the
    author field from the survivors.

    gh delegates ``--author`` to GitHub's search API; observed to come back
    UNFILTERED (a plain listing of every open PR), which below the truncation
    guard would silently compose other people's PRs into the ring. Filter
    locally on the record's own author instead of trusting the flag; a record
    with no author login is indeterminate and fails loud rather than passing
    as ours."""
    mine: list[dict] = []
    for p in prs:
        author = p.get("author")
        login = author.get("login") if isinstance(author, dict) else None
        if not isinstance(login, str) or not login:
            raise StageError(
                f"PR #{p.get('number')} carries no author login; "
                "refusing to guess whose PR this is"
            )
        if login.lower() != PR_AUTHOR.lower():
            continue
        mine.append({k: v for k, v in p.items() if k != "author"})
    return mine


def filter_drafts(prs: list[dict]) -> list[dict]:
    """Drop draft PRs for a ring with ``exclude_drafts`` set. The gate fails
    CLOSED: a record whose isDraft is missing or non-boolean is indeterminate
    and raises rather than passing as ready."""
    for p in prs:
        if not isinstance(p.get("isDraft"), bool):
            raise StageError(
                f"PR #{p.get('number')} carries no boolean isDraft field; "
                "refusing to guess draft state for a production composition"
            )
    return [p for p in prs if p["isDraft"] is False]


def check_not_truncated(prs: list[dict]) -> list[dict]:
    if len(prs) >= PR_LIST_LIMIT:
        raise StageError(
            f"PR list has {len(prs)} entries (limit {PR_LIST_LIMIT}); "
            "results may be truncated — raise the limit"
        )
    return prs


def _validate_branch_pin(name: str, ring: Ring = STAGING) -> str | None:
    """Return a fail-loud reason, or None if ``name`` is a legal fork-branch pin.

    Reject ``-`` prefixes before any git argv so a crafted name cannot be
    parsed as an option; then ``git check-ref-format --branch`` (name is now
    a positional value, not a flag). ``main`` and the ring's own branch are the
    composition's own refs — pinning them would self-merge."""
    if not name:
        return "invalid branch name"
    if name.startswith("-"):
        return "branch name must not start with '-'"
    if name in {"main", ring.branch}:
        return f"branch {name!r} is a composition self-reference"
    # name is a single argv after --branch and does not start with '-'.
    proc = subprocess.run(
        ["git", "check-ref-format", "--branch", name],
        check=False,
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0 or proc.stdout.strip() != name:
        return f"invalid branch name {name!r}"
    return None


def parse_extras(path: Path, ring: Ring = STAGING) -> tuple[list[int], list[str]]:
    """PR numbers and ``branch:<name>`` pins from the extras manifest: one
    per line, blank lines and ``#``-to-end-of-line comments allowed; a
    missing file means no extras. Anything else is a config error — fail
    loud, don't drop a pin."""
    try:
        text = path.read_text()
    except FileNotFoundError:
        return [], []
    numbers: list[int] = []
    branches: list[str] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        entry = raw.split("#", 1)[0].strip()
        if not entry:
            continue
        if entry.isdigit():
            numbers.append(int(entry))
            continue
        if entry.startswith("branch:"):
            if not ring.branch_extras:
                raise StageError(
                    f"{path}:{lineno}: branch pins are not valid {ring.name} extras {entry!r}"
                )
            name = entry[len("branch:") :]
            reason = _validate_branch_pin(name, ring)
            if reason:
                raise StageError(f"{path}:{lineno}: {reason} {entry!r}")
            branches.append(name)
            continue
        raise StageError(f"{path}:{lineno}: invalid extras entry {entry!r}")
    return numbers, branches


def parse_exclusions(path: Path) -> list[int]:
    """PR numbers from the exclusion manifest, one per line."""
    try:
        text = path.read_text()
    except FileNotFoundError:
        return []
    numbers: list[int] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        entry = raw.split("#", 1)[0].strip()
        if not entry:
            continue
        if entry.isdigit():
            numbers.append(int(entry))
            continue
        raise StageError(f"{path}:{lineno}: invalid exclude entry {entry!r}")
    return numbers


def fetch_extra(cwd: str | Path, remote: str, ref: str) -> tuple[str, str]:
    """Resolve a pinned extra ref to a commit oid, returning ``(oid, "")``
    on success and ``("", reason)`` otherwise. A deleted ref and an
    unreachable remote are different answers: only ls-remote reporting the
    ref absent proves deletion, so only that outcome invites editing the
    manifest. Refs are passed after ``--`` so a crafted name cannot be
    parsed as a git option."""
    for attempt in range(EXTRA_FETCH_ATTEMPTS):
        if git(cwd, "fetch", remote, "--", ref, check=False).returncode == 0:
            head = git(cwd, "rev-parse", "-q", "--verify", "FETCH_HEAD^{commit}", check=False)
            if head.returncode == 0:
                return head.stdout.strip(), ""
        if attempt + 1 < EXTRA_FETCH_ATTEMPTS:
            time.sleep(EXTRA_FETCH_BACKOFF_S)
    probe = git(cwd, "ls-remote", remote, "--", ref, check=False)
    if probe.returncode == 0 and not probe.stdout.strip():
        return "", EXTRA_MISSING
    return "", EXTRA_FETCH_FAILED


def merge_stream(open_prs: list[dict], extras: list[int]) -> list[dict]:
    """Union of open PRs and extras, deduped by PR number (the open entry
    wins), ascending — the same ordering rule the composition always used."""
    open_nums = {p["number"] for p in open_prs}
    stream = [{**p, "source": "open"} for p in open_prs]
    stream += [{"number": n, "source": "extra"} for n in sorted(set(extras) - open_nums)]
    return sorted(stream, key=lambda p: p["number"])


def apply_exclusions(prs: list[dict], exclusions: list[int]) -> tuple[list[dict], list[dict]]:
    numbers = list(dict.fromkeys(exclusions))
    excluded_numbers = set(numbers)
    stream = [p for p in prs if p["number"] not in excluded_numbers]
    excluded = [{"pr": number, "reason": "held out via exclude.txt"} for number in numbers]
    return stream, excluded


def remote_ref(cwd: str | Path, remote: str, ref: str) -> str:
    out = git(cwd, "ls-remote", remote, ref).stdout.strip()
    return out.split("\t")[0] if out else ""


def sync_main(cwd: str | Path, upstream: str = "upstream", fork: str = "origin") -> str:
    """Merge upstream into published main; retry only a stale lease, once."""
    for attempt in range(2):
        git(cwd, "fetch", fork, "main")
        base_sha = git(cwd, "rev-parse", "FETCH_HEAD").stdout.strip()
        git(cwd, "checkout", "--detach", base_sha)
        git(cwd, "fetch", upstream, "main")
        upstream_sha = git(cwd, "rev-parse", "FETCH_HEAD").stdout.strip()
        merge = git(
            cwd,
            "merge",
            "--no-ff",
            "-m",
            "Merge upstream main [skip ci]",
            "FETCH_HEAD",
            check=False,
        )
        if merge.returncode:
            paths = conflict_paths(cwd)
            git(cwd, "merge", "--abort", check=False)
            raise StageError(
                f"sync-main: merge failed: fork main {base_sha}, upstream main {upstream_sha}\n"
                f"Conflicted paths: {', '.join(paths) or '(none)'}\n"
                f"{merge.stdout.strip()}\n{merge.stderr.strip()}"
            )
        candidate = git(cwd, "rev-parse", "HEAD").stdout.strip()
        if candidate == base_sha:
            return candidate
        # Keep fork main at a single Alembic head whenever upstream introduces
        # a new migration alongside the fork's published ring head, so neither
        # test-composer nor staging composition fails on multiple heads.
        joined = auto_join_migration_heads(
            cwd,
            subject_prefix="chore(rings)",
            subject_suffix=" [skip ci]",
            ident_args=commit_ident(STAGING),
        )
        if joined:
            candidate = git(cwd, "rev-parse", "HEAD").stdout.strip()
        # The explicit lease guards the race; ancestry forbids rewriting main.
        assert_descendant(cwd, base_sha, candidate)
        push = git(
            cwd,
            "push",
            "--porcelain",
            f"--force-with-lease=refs/heads/main:{base_sha}",
            fork,
            f"{candidate}:refs/heads/main",
            check=False,
        )
        if push.returncode == 0:
            return candidate
        if attempt or not is_stale_ref_push_rejection(push.stdout):
            raise StageError(f"sync-main: push failed: {push.stdout}\n{push.stderr}")
    raise AssertionError("unreachable")


def assert_descendant(cwd: str | Path, base_sha: str, candidate_sha: str) -> None:
    if git(cwd, "merge-base", "--is-ancestor", base_sha, candidate_sha, check=False).returncode:
        raise StageError("base must be an ancestor of the candidate")


def _main_lease(base_sha: str) -> tuple[str, str]:
    return (
        f"--force-with-lease=refs/heads/main:{base_sha}",
        f"{base_sha}:refs/heads/main",
    )


def assert_publish_base(cwd: str | Path, fork: str, base_sha: str, candidate_sha: str) -> None:
    assert_descendant(cwd, base_sha, candidate_sha)
    if remote_ref(cwd, fork, "refs/heads/main") != base_sha:
        raise StageError("fork main changed since composition; refusing to publish a stale base")


def audit_published_base(cwd: str | Path, fork: str, report: dict) -> dict:
    matches = remote_ref(cwd, fork, "refs/heads/main") == report["base_sha"]
    report["base_matches_remote_main"] = matches
    if not matches:
        raise PublicationDriftError(
            "fork main moved after publication; refs may already have moved; "
            "the next compose reconciles",
            report,
        )
    return report


def conflict_paths(cwd: str | Path) -> list[str]:
    out = git(cwd, "diff", "--name-only", "--diff-filter=U").stdout
    return sorted(p for p in out.splitlines() if p)


def seed_rerere(cwd: str | Path, seed_dir: Path | None) -> int:
    """Copy committed conflict resolutions into the workspace's rr-cache.

    Returns the count of seeded entries. Run before detaching: seeds and
    extras belong to the trusted checkout, not a composed input ref. A malformed entry
    fails loud — silently dropping one would turn a resolved PR back into a
    skip."""
    if seed_dir is None:
        return 0
    try:
        entries = sorted(p for p in seed_dir.iterdir() if p.is_dir())
    except (FileNotFoundError, NotADirectoryError):
        return 0
    git_dir = Path(git(cwd, "rev-parse", "--absolute-git-dir").stdout.strip())
    count = 0
    for entry in entries:
        if not re.fullmatch(r"[0-9a-f]{40}", entry.name):
            raise StageError(f"rr-cache seed {entry.name!r} is not a conflict-hash directory")
        if not (entry / "preimage").is_file() or not (entry / "postimage").is_file():
            raise StageError(f"rr-cache seed {entry.name} lacks a preimage/postimage pair")
        dest = git_dir / "rr-cache" / entry.name
        dest.mkdir(parents=True, exist_ok=True)
        for name in ("preimage", "postimage"):
            shutil.copyfile(entry / name, dest / name)
        count += 1
    return count


_CONFLICT_MARKER_RE = re.compile(r"^(<{7}( |$)|={7}$|>{7}( |$))", re.M)


def _rerere_resolved_paths(cwd: str | Path, paths: list[str]) -> list[str] | None:
    """*paths* iff rerere auto-resolved every conflict in the merge, else None.

    Trust is positive and layered: rerere itself must report nothing left
    (``rerere remaining``); every unmerged path must be a two-sided content
    conflict (rerere never handles delete/rename conflicts, and it stays
    SILENT about them — an empty ``remaining`` alone proves nothing); and the
    worktree copy must carry no conflict markers."""
    if git(cwd, "-c", "rerere.enabled=true", "rerere", "remaining").stdout.strip():
        return None
    stages: dict[str, set[int]] = {}
    for line in git(cwd, "ls-files", "-u", "-z").stdout.split("\0"):
        if not line:
            continue
        meta, _, path = line.partition("\t")
        stages.setdefault(path, set()).add(int(meta.split()[2]))
    if not stages or any(not {2, 3} <= present for present in stages.values()):
        return None
    for path in paths:
        try:
            text = (Path(cwd) / path).read_text(errors="replace")
        except OSError:
            return None
        if _CONFLICT_MARKER_RE.search(text):
            return None
    return paths


def dev_version(cwd: str | Path, upstream_sha: str, datestamp: str) -> str:
    """Mirror nightly-release.yml's scheme, but read the version from the
    UPSTREAM commit — a merged PR must not control the tag we mint."""
    if tomllib is None:
        raise StageError("the stage command requires python >= 3.11 (tomllib)")
    text = git(cwd, "show", f"{upstream_sha}:pyproject.toml").stdout
    version = tomllib.loads(text).get("project", {}).get("version", "")
    m = re.fullmatch(r"(\d+\.\d+\.\d+)\.dev0", version)
    if not m:
        raise StageError(
            f"upstream pyproject.toml version is {version!r}, expected X.Y.Z.dev0; "
            "refusing to derive a dev tag"
        )
    return f"v{m.group(1)}.dev{datestamp}"


def _pin_label(p: dict) -> str:
    if p.get("source") == "upstream":
        return "upstream"
    if p.get("source") == "extra-branch":
        return f"branch:{p['branch']}"
    return f"#{p['pr']}"


def rebase_rescue(cwd: str | Path, oid: str, upstream_sha: str, ring: Ring = STAGING) -> str:
    """Replay a conflicting PR head onto upstream main, commit by commit.

    A merge applies the branch's TOTAL diff against the merge base, so a PR
    partially landed upstream (merged in evolved form, cherry-picked, …)
    conflicts even though replaying its commits one by one succeeds — the
    rebase drops already-upstreamed patches by patch-id and ``--empty=drop``
    discards ones that replay to nothing. Runs in a throwaway worktree so the
    composition's detached HEAD never moves. ``--committer-date-is-author-date``
    plus the ring's fixed identity keeps the rewritten oids byte-reproducible:
    a same-day rerun (or a run after a failed push-back) rebuilds the
    identical head, so no-op detection still works.

    :returns: The rescued head oid, or ``""`` when the head contains merge
        commits (a linear replay would silently drop them), the rebase
        conflicts, or the head would not move (already based on upstream —
        the conflict is with the stack, and re-basing cannot help).
    """
    # A linear replay silently drops merge commits — their messages, DCO
    # trailers, and any changes introduced only in the merge resolution —
    # and the rescued head would replace the contributor's branch. Refuse
    # instead: a merge-containing head keeps its normal conflict skip.
    merges = git(cwd, "rev-list", "--merges", f"{upstream_sha}..{oid}", check=False)
    if merges.returncode != 0 or merges.stdout.strip():
        return ""
    scratch = Path(tempfile.mkdtemp(prefix="rebase-rescue-"))
    worktree = scratch / "wt"
    try:
        git(cwd, "worktree", "add", "--detach", str(worktree), oid)
        rebase = git(
            worktree,
            *commit_ident(ring),
            "rebase",
            "--empty=drop",
            "--committer-date-is-author-date",
            upstream_sha,
            check=False,
        )
        if rebase.returncode != 0:
            git(worktree, "rebase", "--abort", check=False)
            return ""
        new_oid = git(worktree, "rev-parse", "HEAD").stdout.strip()
        # No head movement means the conflict was with the stack; landing ON
        # upstream_sha means every commit already landed (blanking the PR
        # branch with upstream's own sha helps nobody) — neither is a rescue.
        return "" if new_oid in (oid, upstream_sha) else new_oid
    finally:
        git(cwd, "worktree", "remove", "--force", str(worktree), check=False)
        shutil.rmtree(scratch, ignore_errors=True)


def merge_prs(
    cwd: str | Path,
    prs: list[dict],
    upstream: str,
    fork: str = "origin",
    ring: Ring = STAGING,
    upstream_sha: str = "",
    base_sha: str = "",
) -> tuple[list[dict], list[dict]]:
    applied: list[dict] = []
    skipped: list[dict] = []
    for pr in sorted(prs, key=lambda p: (p["number"] is None, p["number"])):
        num, source = pr.get("number"), pr.get("source", "open")
        if source == "upstream":
            branch, oid = "upstream/main", upstream_sha
        elif source == "extra-branch":
            branch = pr["headRefName"]
            oid, reason = fetch_extra(cwd, fork, f"refs/heads/{branch}")
            if not oid:
                skipped.append(
                    {
                        "pr": None,
                        "branch": branch,
                        "conflict_paths": [],
                        "reason": reason,
                        "source": source,
                    }
                )
                continue
        elif source == "extra":
            # No pinned head for an extra: its refs/pull/N/head is frozen by
            # GitHub after close, so the ref itself is the only pin.
            branch = f"pull/{num}/head"
            oid, reason = fetch_extra(cwd, upstream, f"refs/pull/{num}/head")
            if not oid:
                skipped.append(
                    {
                        "pr": num,
                        "branch": branch,
                        "conflict_paths": [],
                        "reason": reason,
                        "source": source,
                    }
                )
                continue
        else:
            branch, oid = pr["headRefName"], pr["headRefOid"]
            git(cwd, "fetch", upstream, "--", f"refs/pull/{num}/head")
            # The listed head may have been force-pushed away between list and fetch.
            if git(cwd, "cat-file", "-e", f"{oid}^{{commit}}", check=False).returncode != 0:
                skipped.append(
                    {
                        "pr": num,
                        "branch": branch,
                        "conflict_paths": [],
                        "reason": "pinned head unreachable",
                        "source": source,
                    }
                )
                continue
        rebased_from = ""
        merge = git(
            cwd,
            "-c",
            "rerere.enabled=true",
            "merge",
            "--no-ff",
            "--no-commit",
            "--",
            oid,
            check=False,
        )
        rerere_paths: list[str] = []
        if merge.returncode != 0:
            what = f"branch {branch}" if source == "extra-branch" else f"PR #{num}"
            if _is_git_lock_failure(merge.stderr):
                raise GitLockError(f"merge of {what} failed on a Git lock: {merge.stderr.strip()}")
            # Only a genuine content conflict (unmerged index entries) is
            # skippable; anything else is a broken workspace — fail loud.
            if not git(cwd, "ls-files", "-u").stdout.strip():
                raise StageError(
                    f"merge of {what} failed without conflicts: {merge.stderr.strip()}"
                )
            paths = conflict_paths(cwd)
            # A seeded rr-cache resolution (seed_rerere) may cover the whole
            # merge; anything short of full, verified coverage falls through
            # to the rebase rescue.
            resolved = _rerere_resolved_paths(cwd, paths)
            if resolved is not None:
                git(cwd, "add", "--", *resolved)
                rerere_paths = resolved
            else:
                git(cwd, "merge", "--abort")
                if source == "upstream":
                    raise StageError("staging entry zero conflicts: " + ", ".join(paths))
                base_ref = pr.get("baseRefName") or "main"
                if source == "open" and upstream_sha and ring.rebase_rescue and base_ref != "main":
                    skipped.append(
                        {
                            "pr": num,
                            "branch": branch,
                            "conflict_paths": paths,
                            "source": source,
                            "base_ref": base_ref,
                            "reason": (
                                f"stacked PR (base {base_ref}): "
                                "rebase rescue skipped; restack it onto its base"
                            ),
                        }
                    )
                    continue
                # One rescue per conflicting open PR: rebase its head onto
                # upstream main and retry the merge with the rescued head.
                # Extras stay verbatim — their refs are frozen pins.
                rescued = (
                    rebase_rescue(cwd, oid, upstream_sha, ring)
                    if source == "open" and upstream_sha and ring.rebase_rescue
                    else ""
                )
                retried = False
                if rescued:
                    retry = git(
                        cwd,
                        "-c",
                        "rerere.enabled=true",
                        "merge",
                        "--no-ff",
                        "--no-commit",
                        "--",
                        rescued,
                        check=False,
                    )
                    if _is_git_lock_failure(retry.stderr):
                        raise GitLockError(
                            f"merge of {what} failed on a Git lock: {retry.stderr.strip()}"
                        )
                    if retry.returncode == 0:
                        retried = True
                    elif git(cwd, "ls-files", "-u").stdout.strip():
                        retry_paths = conflict_paths(cwd)
                        retry_resolved = _rerere_resolved_paths(cwd, retry_paths)
                        if retry_resolved is not None:
                            git(cwd, "add", "--", *retry_resolved)
                            rerere_paths = retry_resolved
                            retried = True
                if not retried:
                    if rescued and git(cwd, "ls-files", "-u").stdout.strip():
                        git(cwd, "merge", "--abort")
                    skipped.append(
                        {"pr": num, "branch": branch, "conflict_paths": paths, "source": source}
                    )
                    continue
                rebased_from, oid = oid, rescued
        # --no-commit leaves MERGE_HEAD behind on a real merge; an
        # already-merged PR returns 0 with nothing to commit.
        minted = False
        if git(cwd, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False).returncode == 0:
            # Stamp the merge with the PR head's committer date: identical
            # inputs reproduce the exact staging sha, so a same-day rerun with
            # nothing new is detected as a no-op instead of minting -rerunN.
            when = git(cwd, "show", "-s", "--format=%cI", oid).stdout.strip()
            subject = (
                f"staging: merge upstream {oid[:12]}"
                if source == "upstream"
                else f"{ring.merge_subject_prefix}: merge branch {branch} ({branch} @ {oid[:12]})"
                if source == "extra-branch"
                else f"{ring.merge_subject_prefix}: merge PR #{num} ({branch} @ {oid[:12]})"
            )
            git(
                cwd,
                *commit_ident(ring),
                "commit",
                "--no-verify",
                "-m",
                subject,
                env={"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when},
            )
            minted = True
        entry = {"pr": num, "branch": branch, "oid": oid, "source": source, "minted": minted}
        if rerere_paths:
            entry["rerere_paths"] = rerere_paths
        if rebased_from:
            # Refresh the PR with its rescued head so the next run composes it
            # on the normal path. The lease pins the pre-rescue head: a branch
            # that moved meanwhile keeps its newer work (this run still ships
            # the rescue, and the next run rescues from the newer head).
            if base_sha:
                assert_publish_base(
                    cwd, fork, base_sha, git(cwd, "rev-parse", "HEAD").stdout.strip()
                )
            push_args = [f"--force-with-lease=refs/heads/{branch}:{rebased_from}"]
            refspecs = [f"{oid}:refs/heads/{branch}"]
            if base_sha:
                main_lease, main_refspec = _main_lease(base_sha)
                push_args[:0] = ["--atomic", main_lease]
                refspecs.insert(0, main_refspec)
            push = git(cwd, "push", *push_args, fork, *refspecs, check=False)
            entry["rebased_from"] = rebased_from
            entry["pushed_back"] = push.returncode == 0
        applied.append(entry)
    return applied, skipped


def composition_of(
    cwd: str | Path, sha: str, ring: Ring = STAGING
) -> tuple[str, dict[int | str, tuple[str, str]]] | None:
    """Decode a pushed ring-tip commit into (fork base sha, {pr: (branch,
    head12)}) from its first-parent merge subjects, walking to the real base —
    the merge count is unbounded. None when the sha isn't readable."""
    if not sha or git(cwd, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode != 0:
        return None
    pr_re = merge_re(ring)
    br_re = branch_merge_re(ring)
    aj_re = auto_join_re(ring)
    merges: dict[int | str, tuple[str, str]] = {}
    out = git(cwd, "log", "--first-parent", "--format=%H%x09%s", sha).stdout
    for line in out.splitlines():
        commit, _, subject = line.partition("\t")
        if aj_re.fullmatch(subject):
            continue
        if ring == STAGING and re.fullmatch(r"staging: merge upstream [0-9a-f]{12}", subject):
            merges["upstream"] = ("upstream/main", subject.rsplit(" ", 1)[1])
            continue
        m = pr_re.fullmatch(subject)
        if m:
            merges[int(m.group(1))] = (m.group(2), m.group(3))
            continue
        b = br_re.fullmatch(subject)
        if b:
            merges[f"branch:{b.group(1)}"] = (b.group(2), b.group(3))
            continue
        return commit, merges
    return None


def _blocked_label(n: object) -> str:
    if isinstance(n, int):
        return f"#{n}"
    s = str(n)
    return s if s.startswith("branch:") else f"branch:{s}"


def push_causes(
    old: tuple[str, dict[int | str, tuple[str, str]]] | None,
    base_sha: str,
    upstream_sha: str,
    applied: list[dict],
) -> list[str]:
    """One-line answer to "why did staging move": which composition inputs
    differ from the one the remote branch already carried."""
    if old is None:
        return ["no previous composition to compare"]
    old_base, old_merges = old
    # Only minted merges are comparable: the decoded old composition knows
    # merge subjects, and an already-merged PR mints none.
    new = {
        (
            "upstream"
            if p.get("source") == "upstream"
            else f"branch:{p['branch']}"
            if p.get("source") == "extra-branch"
            else p["pr"]
        ): (
            p["branch"],
            str(p["oid"])[:12],
            p["source"],
        )
        for p in applied
        if p.get("minted", True)
    }
    label = {
        "open": "open PR set",
        "extra": "extras",
        "extra-branch": "extras",
        "upstream": "upstream HEAD",
    }
    causes: list[str] = []
    if old_base != base_sha:
        causes.append("fork main")
    dropped: list[str] = []
    # ints (PR numbers) sort before str keys (branch: pins)
    for num in sorted(old_merges.keys() | new.keys(), key=lambda k: (isinstance(k, str), k)):
        entry = new.get(num)
        if entry is None:
            if num == "upstream":
                if old_merges[num][1] != upstream_sha[:12]:
                    causes.append("upstream HEAD")
                continue
            # No longer composed at all (unpinned extra, closed PR, skip) —
            # say so rather than guessing which input it used to come from.
            dropped.append(_blocked_label(num))
        elif old_merges.get(num) != entry[:2] and label[entry[2]] not in causes:
            causes.append(label[entry[2]])
    if dropped:
        causes.append("dropped PR " + ", ".join(dropped))
    return causes or ["composition changed (cause unknown)"]


def pin_name(
    cwd: str | Path, fork: str, datestamp: str, sha: str, ring: Ring = STAGING
) -> tuple[str, bool]:
    """Allocate an immutable dated tag name."""
    n = 0
    while True:
        cand = f"{ring.pin_prefix}{datestamp}" + (f"-rerun{n}" if n else "")
        tag_sha = remote_ref(cwd, fork, f"refs/tags/{cand}")
        if not tag_sha:
            return cand, True
        if tag_sha == sha:
            return cand, False
        n += 1


def assert_production_identity(
    cwd: str | Path, candidate_sha: str, base_sha: str, applied: list[dict]
) -> None:
    """Fail closed unless a production candidate is the expected merge chain."""
    assert_descendant(cwd, base_sha, candidate_sha)

    if any(p.get("source") == "extra-branch" for p in applied):
        raise StageError("production identity: branch extras are not valid production inputs")
    expected = [
        p for p in applied if p.get("source") in {"open", "extra"} and p.get("minted") is True
    ]
    commits = git(
        cwd,
        "rev-list",
        "--first-parent",
        "--reverse",
        f"{base_sha}..{candidate_sha}",
    ).stdout.splitlines()
    if len(commits) != len(expected):
        raise StageError(
            "production identity: first-parent merges do not match minted open PR entries"
        )

    expected_ident = "omnigent-production <production@invalid>"
    for commit, entry in zip(commits, expected, strict=True):
        fields = (
            git(
                cwd,
                "show",
                "-s",
                "--format=%P%x00%s%x00%an <%ae>%x00%cn <%ce>",
                commit,
            )
            .stdout.rstrip("\n")
            .split("\0")
        )
        parents, subject, author, committer = fields
        parent_shas = parents.split()
        if len(parent_shas) != 2:
            raise StageError(f"production identity: {commit} is not a two-parent merge")
        expected_subject = (
            f"production: merge PR #{entry['pr']} ({entry['branch']} @ {str(entry['oid'])[:12]})"
        )
        if subject != expected_subject or merge_re(PRODUCTION).fullmatch(subject) is None:
            raise StageError(f"production identity: nonconforming merge subject {subject!r}")
        if parent_shas[1] != entry["oid"]:
            raise StageError(
                f"production identity: {commit} does not merge applied PR #{entry['pr']}"
            )
        if author != expected_ident or committer != expected_ident:
            raise StageError(
                f"production identity: {commit} has author {author!r} and committer {committer!r}"
            )


# Alembic migrations live here; a composition that touches (or drops) a file
# under this prefix must not auto-promote to production (locked decision 11).
MIGRATIONS_PATH_PREFIX = "omnigent/db/migrations/versions/"
AUTO_JOIN_FILENAME_SUFFIX = "_auto_join_ring_heads.py"

# A composed-but-unverified candidate parks here while a job that holds no
# secrets builds it. Outside refs/heads and refs/tags so nothing consumes it
# as a release and no workflow triggers on it.
CANDIDATE_REF_PREFIX = "refs/personal-staging/candidates/"


def _parse_migration_metadata(
    source: str, path: str
) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """Parse revision, down_revision, and depends_on from literal AST only."""
    values: dict[str, object] = {}
    try:
        tree = ast.parse(source)
        for node in tree.body:
            targets = (
                node.targets
                if isinstance(node, ast.Assign)
                else [node.target]
                if isinstance(node, ast.AnnAssign)
                else []
            )
            for target in targets:
                if isinstance(target, ast.Name) and target.id in {
                    "revision",
                    "down_revision",
                    "depends_on",
                }:
                    values[target.id] = ast.literal_eval(node.value)
        revision = values["revision"]
        if not isinstance(revision, str) or not revision:
            raise ValueError("revision must be a nonempty string")
        parsed: dict[str, tuple[str, ...]] = {}
        for field in ("down_revision", "depends_on"):
            value = values.get(field)
            refs = () if value is None else (value,) if isinstance(value, str) else value
            if not isinstance(refs, (tuple, list)) or any(
                not isinstance(ref, str) or not ref for ref in refs
            ):
                raise ValueError(f"invalid {field}")
            parsed[field] = tuple(refs)
    except (SyntaxError, ValueError, TypeError, KeyError) as error:
        raise StageError(f"invalid migration revision metadata in {path}: {error}") from error
    return revision, parsed["down_revision"], parsed["depends_on"]


def _inspect_migration_graph(
    cwd: str | Path, candidate_sha: str
) -> tuple[dict[str, tuple[str, ...]], list[str], list[str]]:
    """Validate structural DAG invariants and return ``(graph, roots, heads)``."""
    paths = git(cwd, "ls-tree", "-r", "--name-only", candidate_sha, MIGRATIONS_PATH_PREFIX)
    graph: dict[str, tuple[str, ...]] = {}
    parents: set[str] = set()
    roots: list[str] = []
    for path in paths.stdout.splitlines():
        if not path.endswith(".py") or path.endswith("/__init__.py"):
            continue
        source = git(cwd, "show", f"{candidate_sha}:{path}").stdout
        revision, down_refs, depends_refs = _parse_migration_metadata(source, path)
        if revision in graph:
            raise StageError(f"duplicate migration revision: {revision}")
        if not down_refs:
            roots.append(revision)
        parents.update(down_refs)
        graph[revision] = (*down_refs, *depends_refs)
    if not graph:
        return graph, [], []
    missing = {parent for links in graph.values() for parent in links} - graph.keys()
    if missing:
        raise StageError(f"migration graph has missing parents: {', '.join(sorted(missing))}")
    visited: set[str] = set()
    visiting: set[str] = set()

    def visit(revision: str) -> None:
        if revision in visiting:
            raise StageError(f"migration graph has a cycle at {revision}")
        if revision in visited:
            return
        visiting.add(revision)
        for parent in graph[revision]:
            visit(parent)
        visiting.remove(revision)
        visited.add(revision)

    for revision in graph:
        visit(revision)
    heads = sorted(graph.keys() - parents)
    return graph, sorted(roots), heads


def _deterministic_merge_revision_id(heads: list[str], existing: set[str]) -> str:
    """Return a collision-free 12-hex Alembic revision ID for *heads*."""
    seed = "ring-auto-join:" + ",".join(sorted(heads))
    attempt = 0
    while True:
        payload = seed if attempt == 0 else f"{seed}:{attempt}"
        candidate = hashlib.sha256(payload.encode()).hexdigest()[:12]
        if candidate not in existing:
            return candidate
        attempt += 1


def _render_auto_join_migration(revision: str, heads: list[str]) -> str:
    """Render a deterministic no-op Alembic merge migration file."""
    ordered = sorted(heads)
    revises = ", ".join(ordered)
    parents_tuple = ", ".join(f'"{rev}"' for rev in ordered)
    return (
        f'"""Auto-join diverging ring migration heads.\n'
        f"\n"
        f"Revision ID: {revision}\n"
        f"Revises: {revises}\n"
        f'"""\n'
        f"\n"
        f"from __future__ import annotations\n"
        f"\n"
        f"from collections.abc import Sequence\n"
        f"\n"
        f'revision: str = "{revision}"\n'
        f"down_revision: str | Sequence[str] | None = ({parents_tuple})\n"
        f"branch_labels: str | Sequence[str] | None = None\n"
        f"depends_on: str | Sequence[str] | None = None\n"
        f"\n"
        f"\n"
        f"def upgrade() -> None:\n"
        f'    """Join the migration branches without additional DDL."""\n'
        f"\n"
        f"\n"
        f"def downgrade() -> None:\n"
        f'    """Split the migration branches without additional DDL."""\n'
    )


def _preserve_prior_auto_joins(
    cwd: str | Path, prev_pin_sha: str | None, existing_revisions: set[str]
) -> list[str]:
    """Carry forward previously-published auto-join files whose parents exist.

    Keeps staging's migration history strictly append-only across compositions
    even when a prior auto-join lived only on ``staging`` and not yet on
    ``main``.
    """
    if not prev_pin_sha:
        return []
    prev_paths = git(cwd, "ls-tree", "-r", "--name-only", prev_pin_sha, MIGRATIONS_PATH_PREFIX)
    candidates: list[tuple[str, str, tuple[str, ...], str]] = []
    for path in sorted(prev_paths.stdout.splitlines()):
        if not path.endswith(AUTO_JOIN_FILENAME_SUFFIX):
            continue
        if (Path(cwd) / path).exists():
            continue
        source = git(cwd, "show", f"{prev_pin_sha}:{path}").stdout
        rev, down_refs, _ = _parse_migration_metadata(source, path)
        candidates.append((path, rev, down_refs, source))
    if not candidates:
        return []
    known = set(existing_revisions)
    restored: list[str] = []
    progressed = True
    while progressed:
        progressed = False
        remaining = []
        for item in candidates:
            path, rev, down_refs, source = item
            if rev in known:
                continue
            if down_refs and all(parent in known for parent in down_refs):
                dest = Path(cwd) / path
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(source)
                git(cwd, "add", "--", path)
                known.add(rev)
                restored.append(path)
                progressed = True
            else:
                remaining.append(item)
        candidates = remaining
    return restored


def auto_join_migration_heads(
    cwd: str | Path,
    *,
    subject_prefix: str,
    ident_args: list[str],
    prev_pin_sha: str | None = None,
    subject_suffix: str = "",
) -> dict | None:
    """Synthesize a deterministic Alembic merge revision when valid branches diverge.

    Never joins disconnected roots (``len(roots) > 1``) or repairs missing
    parents, duplicates, or cycles — those still fail loud in
    :func:`assert_migration_graph`.
    """
    head_sha = git(cwd, "rev-parse", "HEAD").stdout.strip()
    graph, _, _ = _inspect_migration_graph(cwd, head_sha)
    if not graph:
        return None
    preserved = _preserve_prior_auto_joins(cwd, prev_pin_sha, set(graph.keys()))
    if preserved:
        # Re-read the graph including restored auto-join files from the index
        # by writing a temporary tree object without mutating HEAD yet.
        tree_sha = git(cwd, "write-tree").stdout.strip()
        graph, roots, heads = _inspect_migration_graph(cwd, tree_sha)
    else:
        _, roots, heads = _inspect_migration_graph(cwd, head_sha)

    if len(roots) != 1:
        # Orphan migration with down_revision=None: let assert_migration_graph fail loud.
        if preserved:
            git(cwd, "reset", "--hard", head_sha)
        return None

    created_rev: str | None = None
    created_path: str | None = None
    created_parents: list[str] = []
    if len(heads) > 1:
        created_rev = _deterministic_merge_revision_id(heads, set(graph.keys()))
        created_parents = sorted(heads)
        created_path = f"{MIGRATIONS_PATH_PREFIX}{created_rev}{AUTO_JOIN_FILENAME_SUFFIX}"
        dest = Path(cwd) / created_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(_render_auto_join_migration(created_rev, created_parents))
        git(cwd, "add", "--", created_path)

    if not preserved and created_rev is None:
        return None

    when = git(cwd, "show", "-s", "--format=%cI", head_sha).stdout.strip()
    env = {**os.environ, "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
    final_head = created_rev if created_rev is not None else heads[0]
    subject = f"{subject_prefix}: auto-join alembic heads {final_head}{subject_suffix}"
    git(cwd, *ident_args, "commit", "--no-verify", "-m", subject, env=env)
    return {
        **(
            {"revision": created_rev, "parents": created_parents, "path": created_path}
            if created_rev
            else {}
        ),
        **({"preserved": preserved} if preserved else {}),
    }


def assert_migration_graph(cwd: str | Path, candidate_sha: str) -> None:
    """Check literal Alembic metadata without importing untrusted candidate code."""
    graph, _, heads = _inspect_migration_graph(cwd, candidate_sha)
    if not graph:
        return
    if len(heads) != 1:
        raise StageError(f"migration graph must have one head; found heads: {heads}")


def assert_migration_history(
    cwd: str | Path, candidate_sha: str, prev_pin_sha: str | None
) -> None:
    """Published migrations are append-only, including no-op merge revisions."""
    if not prev_pin_sha:
        return
    changes = git(
        cwd,
        "diff",
        "--name-status",
        "--no-renames",
        "--diff-filter=DMRTUXB",
        prev_pin_sha,
        candidate_sha,
        "--",
        MIGRATIONS_PATH_PREFIX,
    ).stdout.strip()
    if changes:
        raise StageError(
            "published migration history changed; migration approval cannot override this. "
            "Restore shipped files and add a new revision (including a new merge revision "
            "when joining heads):\n" + changes
        )


def migration_touched(
    cwd: str | Path,
    candidate_sha: str,
    base_sha: str,
    prev_pin_sha: str | None,
    prefix: str = MIGRATIONS_PATH_PREFIX,
) -> bool:
    """True when the candidate composition carries a schema change: either
    ``base..candidate`` touches the migrations path (a composed PR adds, edits,
    or deletes one) or ``prev_pin..candidate`` does (including a migration
    added to main or removed between compositions)."""
    for base in (base_sha, prev_pin_sha):
        if not base:
            continue
        out = git(cwd, "diff", "--name-only", f"{base}..{candidate_sha}").stdout
        if any(line.startswith(prefix) for line in out.splitlines()):
            return True
    return False


def latest_pin_sha(cwd: str | Path, fork: str, ring: Ring) -> str | None:
    """Commit of the newest ``<prefix>YYYYMMDD[-rerunN]`` pin tag on the fork
    — the previous composition the migration gate diffs against. None when
    the ring has never pinned: a bootstrap compose is gated on the upstream
    leg only. Pins are lightweight tags (pushed as commit-sha refspecs), so
    the ls-remote sha IS the commit; a peeled ``^{}`` line never fullmatches."""
    pin_re = re.compile(re.escape(ring.pin_prefix) + r"(\d{8})(?:-rerun(\d+))?")
    latest: tuple[tuple[str, int], str] | None = None
    for line in git(cwd, "ls-remote", "--tags", fork).stdout.splitlines():
        sha, _, ref = line.partition("\t")
        m = pin_re.fullmatch(ref.removeprefix("refs/tags/"))
        if not m:
            continue
        key = (m.group(1), int(m.group(2) or 0))
        if latest is None or key > latest[0]:
            latest = (key, sha)
    return latest[1] if latest else None


def publish_pin(
    cwd: str | Path,
    fork: str,
    ring: Ring,
    *,
    datestamp: str,
    staging_sha: str,
    base_sha: str,
    upstream_sha: str,
    applied: list[dict],
    skipped: list[dict],
    base_fields: dict,
    gate: dict | None = None,
) -> dict:
    """Move the ring branch and mint the pin for an already-composed candidate.

    Split out of ``stage`` so a candidate can be published from a later job:
    a pin must not exist until something has verified the tree it names.
    """
    dev_tag = dev_version(cwd, upstream_sha, datestamp) if ring.mint_dev_tag else None
    name, created = pin_name(cwd, fork, datestamp, staging_sha, ring)
    pin_tag_ref = f"refs/tags/{name}"

    # One atomic push for every ref: a partial failure can't leave the fork
    # with mixed staging/pin/dev-tag state. Leases pin the values we just
    # observed so a concurrent push loses loudly instead of being clobbered.
    refspecs: list[str] = []
    leases: list[str] = []
    expected_staging = remote_ref(cwd, fork, f"refs/heads/{ring.branch}")
    if expected_staging != staging_sha:
        refspecs.append(f"{staging_sha}:refs/heads/{ring.branch}")
        leases.append(f"--force-with-lease=refs/heads/{ring.branch}:{expected_staging}")
    # Same-name compatibility branches were removed in v0.15.0.
    if created:
        refspecs.append(f"{staging_sha}:{pin_tag_ref}")
        leases.append(f"--force-with-lease={pin_tag_ref}:")
    # The dev tag floats within the day: a rerun repoints it (fork-local tag,
    # nothing downstream pins to it mid-day). Rings without one push nothing.
    if dev_tag:
        expected_dev = remote_ref(cwd, fork, f"refs/tags/{dev_tag}")
        if expected_dev != staging_sha:
            refspecs.append(f"{staging_sha}:refs/tags/{dev_tag}")
            leases.append(f"--force-with-lease=refs/tags/{dev_tag}:{expected_dev}")
    if refspecs:
        assert_publish_base(cwd, fork, base_sha, staging_sha)
        main_lease, main_refspec = _main_lease(base_sha)
        git(cwd, "push", "--atomic", main_lease, *leases, fork, main_refspec, *refspecs)

    report = {
        "date": datestamp,
        **base_fields,
        "staging_sha": staging_sha,
        "tag": name,
        "pin_ref": pin_tag_ref,
        "audit": [
            {
                "ref": ref,
                "expected": staging_sha,
                "observed": remote_ref(cwd, fork, ref),
            }
            for ref in [pin_tag_ref]
        ],
        **({"dev_tag": dev_tag} if dev_tag else {}),
        "pin_created": created,
        **({"migration_gate": gate} if gate else {}),
        "applied": applied,
        "skipped": skipped,
    }
    return audit_published_base(cwd, fork, report)


def publish_candidate(
    cwd: str | Path,
    report: dict,
    fork: str = "origin",
    ring: Ring = PRODUCTION,
) -> dict:
    """Publish the candidate a ``--no-publish`` compose recorded.

    Phase two of the two-phase nightly. The candidate is named by sha, so the
    tree cannot drift between the verifying job and this push; fork main can,
    which ``publish_pin`` still rechecks before any ref moves.
    """
    if not report.get("publish_pending"):
        raise StageError("report holds no pending candidate; nothing to publish")
    gate = report.get("migration_gate") or None
    if gate and gate.get("blocked"):
        raise StageError("migration gate blocked this candidate; refusing to publish")
    staging_sha = report["staging_sha"]
    candidate_ref = report.get("candidate_ref") or f"{CANDIDATE_REF_PREFIX}{ring.branch}"
    local = f"refs/candidates/{ring.branch}"
    git(cwd, "fetch", fork, f"+{candidate_ref}:{local}")
    observed = git(cwd, "rev-parse", "--verify", f"{local}^{{commit}}").stdout.strip()
    if observed != staging_sha:
        raise StageError(
            f"{candidate_ref} holds {observed}, not the verified candidate {staging_sha}; "
            "refusing to publish"
        )
    assert_migration_graph(cwd, staging_sha)
    base_fields = {
        key: report[key]
        for key in ("base_sha", "upstream_sha", "entry_zero", "auto_joined_migrations")
        if key in report
    }
    return publish_pin(
        cwd,
        fork,
        ring,
        datestamp=report["date"],
        staging_sha=staging_sha,
        base_sha=report["base_sha"],
        upstream_sha=report["upstream_sha"],
        applied=report["applied"],
        skipped=report["skipped"],
        base_fields=base_fields,
        gate=gate,
    )


def stage(
    cwd: str | Path,
    prs: list[dict],
    date: dt.date,
    upstream: str = "upstream",
    fork: str = "origin",
    staging_only: bool = False,
    ring: Ring = STAGING,
    migration_approval: str = "",
    rr_cache_dir: Path | None = None,
    base_ref: str | None = None,
    publish: bool = True,
) -> dict:
    datestamp = date.strftime("%Y%m%d")

    if ring == PRODUCTION and any(p.get("source") == "extra-branch" for p in prs):
        raise StageError("production compositions do not accept branch extras")

    # Read seeds from the trusted checkout before detaching at the base.
    seed_rerere(cwd, rr_cache_dir)
    # Git 2.54+ uses this task key to prevent background rerere-gc races.
    # The lock stderr classifier remains the backstop if maintenance changes.
    git(cwd, "config", "maintenance.rerere-gc.auto", "0")
    git(cwd, "fetch", upstream, "main")
    upstream_sha = git(cwd, "rev-parse", "FETCH_HEAD").stdout.strip()
    git(cwd, "fetch", fork, "main")
    published_base_sha = git(cwd, "rev-parse", "FETCH_HEAD").stdout.strip()
    base_sha = git(
        cwd, "rev-parse", "--verify", f"{base_ref or 'FETCH_HEAD'}^{{commit}}"
    ).stdout.strip()
    if base_sha != published_base_sha:
        raise StageError(f"base ref {base_ref} is not published fork main")
    git(cwd, "checkout", "--detach", base_sha)

    infrastructure_error = None
    entry_zero = None
    try:
        if ring == STAGING:
            entries, _ = merge_prs(
                cwd, [{"number": 0, "source": "upstream"}], upstream, fork, ring, upstream_sha
            )
            entry_zero = entries[0]
        applied, skipped = merge_prs(
            cwd, prs, upstream, fork, ring, upstream_sha, base_sha=base_sha
        )
    except GitLockError as error:
        if not staging_only:
            raise
        applied, skipped = [], []
        infrastructure_error = str(error)
    staging_sha = git(cwd, "rev-parse", "HEAD").stdout.strip()
    base_fields: dict = {"base_sha": base_sha, "upstream_sha": upstream_sha}
    if ring == STAGING:
        base_fields["entry_zero"] = entry_zero

    # An extra we could not even reach is an infrastructure failure, not a
    # composition: publishing without it would silently regress staging.
    blocked = [
        p["branch"] if p.get("source") == "extra-branch" else p["pr"]
        for p in skipped
        if p.get("reason") == EXTRA_FETCH_FAILED
    ]

    if ring == PRODUCTION:
        assert_production_identity(cwd, staging_sha, base_sha, applied)

    prev_pin_sha = (
        latest_pin_sha(cwd, fork, ring)
        if ring == PRODUCTION
        else remote_ref(cwd, fork, f"refs/heads/{ring.branch}") or None
    )
    if prev_pin_sha:
        git(cwd, "fetch", fork, prev_pin_sha)
    auto_joined: dict | None = None
    if ring == STAGING and not blocked and not infrastructure_error:
        auto_joined = auto_join_migration_heads(
            cwd,
            subject_prefix=ring.merge_subject_prefix,
            ident_args=commit_ident(ring),
            prev_pin_sha=prev_pin_sha,
        )
        if auto_joined:
            staging_sha = git(cwd, "rev-parse", "HEAD").stdout.strip()
            base_fields["auto_joined_migrations"] = auto_joined
    assert_migration_history(cwd, staging_sha, prev_pin_sha)
    assert_migration_graph(cwd, staging_sha)

    if staging_only:
        # Hourly mode: only refs/heads/staging moves — no pins, no tags.
        # Composition is byte-reproducible, so an identical remote sha means
        # nothing changed and the push is skipped outright.
        expected_staging = remote_ref(cwd, fork, f"refs/heads/{ring.branch}")
        report = {
            "date": datestamp,
            **base_fields,
            "staging_sha": staging_sha,
            # Pre-push remote tip: distinct from the local candidate when the
            # push is blocked or a no-op, so the summary never labels an
            # unpublished composition as "Staging".
            "remote_staging_sha": expected_staging,
            "staging_only": True,
            "blocked": blocked,
            **({"infrastructure_error": infrastructure_error} if infrastructure_error else {}),
            "pushed": not blocked and not infrastructure_error and expected_staging != staging_sha,
            "causes": [],
            "applied": applied,
            "skipped": skipped,
        }
        if not report["pushed"]:
            return audit_published_base(cwd, fork, report)
        git(cwd, "fetch", fork, f"refs/heads/{ring.branch}", check=False)
        report["causes"] = push_causes(
            composition_of(cwd, expected_staging, ring),
            base_sha,
            upstream_sha,
            ([entry_zero] if entry_zero else []) + applied,
        )
        assert_publish_base(cwd, fork, base_sha, staging_sha)
        main_lease, main_refspec = _main_lease(base_sha)
        git(
            cwd,
            "push",
            "--atomic",
            main_lease,
            f"--force-with-lease=refs/heads/{ring.branch}:{expected_staging}",
            fork,
            main_refspec,
            f"{staging_sha}:refs/heads/{ring.branch}",
        )
        return audit_published_base(cwd, fork, report)

    # The nightly publishes releases from this composition, and its downstream
    # jobs consume the report's sha/tag — so refuse loudly before any ref moves
    # rather than shipping artifacts that quietly omit a required pin.
    if blocked:
        raise StageError(
            "extras unreachable due to infrastructure failure (not deleted): "
            + ", ".join(_blocked_label(n) for n in blocked)
            + "; refusing to publish a composition without them"
        )

    # Migration gate — production pins only (locked decision 11): a candidate
    # touching the migrations path must not auto-publish. Checked BEFORE any
    # ref moves — the atomic push below is the only publish, so returning here
    # leaves the fork untouched. Approval is the exact candidate sha, minted
    # by an operator re-dispatch after the CNPG backup checkpoint; a drifted
    # composition mints a different sha and blocks again.
    gate: dict | None = None
    if ring.pin_prefix == "production-":
        gate = {
            "blocked": False,
            "candidate": staging_sha,
            "prev_pin": prev_pin_sha,
        }
        if (
            migration_touched(cwd, staging_sha, base_sha, prev_pin_sha)
            and migration_approval != staging_sha
        ):
            gate["blocked"] = True
            gate["approval_hint"] = f"re-dispatch with approve_migration={staging_sha}"
            return audit_published_base(
                cwd,
                fork,
                {
                    "date": datestamp,
                    **base_fields,
                    "staging_sha": staging_sha,
                    "pushed": False,
                    "migration_gate": gate,
                    "applied": applied,
                    "skipped": skipped,
                },
            )

    if not publish:
        # Two-phase mode: park the candidate and leave every published ref
        # alone. A job that holds no secrets builds this sha, and
        # ``publish-candidate`` mints the pin only when that build passed.
        candidate_ref = f"{CANDIDATE_REF_PREFIX}{ring.branch}"
        git(cwd, "push", "--force", fork, f"{staging_sha}:{candidate_ref}")
        return audit_published_base(
            cwd,
            fork,
            {
                "date": datestamp,
                **base_fields,
                "staging_sha": staging_sha,
                "pushed": False,
                "publish_pending": True,
                "candidate_ref": candidate_ref,
                **({"migration_gate": gate} if gate else {}),
                "applied": applied,
                "skipped": skipped,
            },
        )

    return publish_pin(
        cwd,
        fork,
        ring,
        datestamp=datestamp,
        staging_sha=staging_sha,
        base_sha=base_sha,
        upstream_sha=upstream_sha,
        applied=applied,
        skipped=skipped,
        base_fields=base_fields,
        gate=gate,
    )


def _skip_reason(p: dict) -> str:
    if p.get("base_ref"):
        return (
            f"stacked PR (base {md_code(p['base_ref'])}): "
            "rebase rescue skipped; restack it onto its base"
        )
    if p.get("reason"):
        return str(p["reason"])
    paths = ", ".join(md_code(c) for c in p["conflict_paths"])
    return f"merge conflict: {paths or 'unknown paths'}"


def _summary_base_rows(report: dict) -> list[str]:
    rows = [f"| Upstream main | `{report['upstream_sha']}` |"]
    if report.get("base_sha"):
        rows.append(f"| Fork main base | `{report['base_sha']}` |")
    if report.get("entry_zero"):
        rows.append(f"| Entry zero | `{report['entry_zero']['oid']}` |")
    joined = report.get("auto_joined_migrations")
    if joined and joined.get("revision"):
        parents = ", ".join(f"`{p}`" for p in joined.get("parents", []))
        rows.append(f"| Auto-joined Alembic head | `{joined['revision']}` (from {parents}) |")
    return rows


def notes(report: dict, signed: bool, ring: Ring = STAGING) -> str:
    joined = report.get("auto_joined_migrations")
    joined_line = (
        [
            f"- Auto-joined Alembic head: `{joined['revision']}` "
            f"(from {', '.join(f'`{p}`' for p in joined.get('parents', []))})"
        ]
        if joined and joined.get("revision")
        else []
    )
    lines = [
        f"Nightly personal {ring.name} ring for {report['date']} (UTC).",
        "",
        f"- Upstream main: `{report['upstream_sha']}`",
        *([f"- Fork main base: `{report['base_sha']}`"] if report.get("base_sha") else []),
        *([f"- Entry zero: `{report['entry_zero']['oid']}`"] if report.get("entry_zero") else []),
        *joined_line,
        f"- {ring.name.capitalize()} commit: `{report['staging_sha']}`",
        *([f"- Dev tag: `{report['dev_tag']}`"] if report.get("dev_tag") else []),
        "",
        f"## Applied PRs ({len(report['applied'])})",
    ]
    lines += [
        f"- {_pin_label(p)} {md_code(p['branch'])} @ `{str(p['oid'])[:12]}`"
        + (
            f" — rebased onto upstream from `{str(p['rebased_from'])[:12]}`"
            + ("" if p.get("pushed_back") else " (branch push-back FAILED; will re-rescue)")
            if p.get("rebased_from")
            else (
                " — conflicts resolved from rr-cache: "
                + ", ".join(md_code(x) for x in p["rerere_paths"])
                if p.get("rerere_paths")
                else ""
            )
        )
        for p in report["applied"]
    ] or ["- none"]
    lines += ["", f"## Skipped PRs ({len(report['skipped'])})"]
    lines += [
        f"- {_pin_label(p)} {md_code(p['branch'])} — {_skip_reason(p)}" for p in report["skipped"]
    ] or ["- none"]
    # Every ring ships a re-signed debug APK on its release, so the signing
    # section renders for all of them.
    lines += ["", "## APK signing"]
    if signed:
        lines.append(
            "Debug APK signed with the shared debug keystore — installs upgrade in place."
        )
    else:
        lines.append(
            "Debug APK signed with a runner-ephemeral keystore — "
            "in-place upgrade across nightlies will FAIL (uninstall first). "
            "Set the OMNIGENT_DEBUG_KEYSTORE_B64 secret to fix this."
        )
    return "\n".join(lines) + "\n"


def summarize(report: dict, ring: Ring = STAGING) -> str:
    tier = ring.name.capitalize()
    if report.get("staging_only"):
        # A no-op hour produces the same ~19-row skip table every time; collapse
        # it to a one-line count so the few lines that matter stay visible.
        # Runs that push (or that block on unreachable extras) keep full detail.
        infrastructure_error = report.get("infrastructure_error")
        noop = not report["pushed"] and not report["blocked"] and not infrastructure_error
        if infrastructure_error:
            result = (
                "**NOT pushed** — composition infrastructure failure: "
                + md_code(infrastructure_error)
                + " (staging left at its previous commit)"
            )
        elif report["blocked"]:
            result = (
                "**NOT pushed** — extras unreachable: "
                + ", ".join(_blocked_label(n) for n in report["blocked"])
                + " (staging left at its previous commit)"
            )
        elif report["pushed"]:
            result = f"pushed (changed: {', '.join(report['causes'])})"
        else:
            result = (
                f"no-op: staging unchanged; {len(report['applied'])} PRs applied, "
                f"{len(report['skipped'])} skipped"
            )
        if report["pushed"]:
            sha_rows = [f"| {tier} | `{report['staging_sha']}` |"]
        else:
            remote = report.get("remote_staging_sha") or "(none)"
            sha_rows = [
                f"| candidate (not pushed) | `{report['staging_sha']}` |",
                f"| Remote {ring.name} | `{remote}` |",
            ]
        rows = [
            f"## Personal {ring.name} hourly",
            "",
            "| | |",
            "| --- | --- |",
            *_summary_base_rows(report),
            *sha_rows,
            f"| Result | {result} |",
        ]
        if noop or infrastructure_error:
            return "\n".join(rows) + "\n"
        rows += [
            f"| Applied / skipped | {len(report['applied'])} / {len(report['skipped'])} |",
        ]
        rows += [f"| Skipped {_pin_label(p)} | {_skip_reason(p)} |" for p in report["skipped"]]
        return "\n".join(rows) + "\n"

    # A migration-gated production run publishes nothing: no pin row, a loud
    # BLOCKED result carrying the exact approval instruction.
    gate = report.get("migration_gate") or {}
    if gate.get("blocked"):
        rows = [
            f"## Personal {ring.name} nightly",
            "",
            "| | |",
            "| --- | --- |",
            *_summary_base_rows(report),
            f"| candidate (not pushed) | `{report['staging_sha']}` |",
            f"| Previous pin | `{gate.get('prev_pin') or '(none)'}` |",
            (
                "| Result | **BLOCKED — migration gate**: the composition touches "
                f"`{MIGRATIONS_PATH_PREFIX}`; no refs were pushed. "
                f"{gate['approval_hint']} |"
            ),
            f"| Applied / skipped | {len(report['applied'])} / {len(report['skipped'])} |",
        ]
        rows += [f"| Skipped {_pin_label(p)} | {_skip_reason(p)} |" for p in report["skipped"]]
        return "\n".join(rows) + "\n"

    # Phase one of a two-phase nightly: composed, parked, nothing published.
    if report.get("publish_pending"):
        rows = [
            f"## Personal {ring.name} nightly",
            "",
            "| | |",
            "| --- | --- |",
            *_summary_base_rows(report),
            f"| candidate (awaiting verification) | `{report['staging_sha']}` |",
            "| Result | composed; no refs pushed — the pin is minted only after the "
            "verification job builds this sha |",
            f"| Applied / skipped | {len(report['applied'])} / {len(report['skipped'])} |",
        ]
        rows += [f"| Skipped {_pin_label(p)} | {_skip_reason(p)} |" for p in report["skipped"]]
        return "\n".join(rows) + "\n"

    pin_note = "" if report["pin_created"] else " (already pinned — rerun no-op)"
    rows = [
        f"## Personal {ring.name} nightly",
        "",
        "| | |",
        "| --- | --- |",
        *_summary_base_rows(report),
        f"| {tier} | `{report['staging_sha']}` |",
        f"| Pin | `{report['tag']}`{pin_note} |",
        *([f"| Dev tag | `{report['dev_tag']}` |"] if report.get("dev_tag") else []),
        f"| Applied / skipped | {len(report['applied'])} / {len(report['skipped'])} |",
    ]
    rows += [f"| Skipped {_pin_label(p)} | {_skip_reason(p)} |" for p in report["skipped"]]
    return "\n".join(rows) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_stage = sub.add_parser("stage", help="build and push a promotion ring")
    p_stage.add_argument("--workdir", default=".")
    p_stage.add_argument(
        "--ring",
        choices=list(RINGS),
        default=STAGING.name,
        help="which ring to compose (default: staging)",
    )
    p_stage.add_argument("--upstream-remote", default="upstream")
    p_stage.add_argument("--fork-remote", default="origin")
    p_stage.add_argument(
        "--base-ref", help="composition base (default: freshly fetched fork main)"
    )
    p_stage.add_argument("--date", help="UTC datestamp YYYYMMDD (default: today)")
    p_stage.add_argument("--prs-json", help="read PRs from this JSON file instead of gh")
    p_stage.add_argument("--report", default="merge-report.json")
    p_stage.add_argument(
        "--staging-only",
        action="store_true",
        help="push only refs/heads/staging; mint no nightly pins or dev tags",
    )
    p_stage.add_argument(
        "--extras",
        default=None,
        help="extras manifest path (default: the ring's own manifest; missing file == no extras)",
    )
    p_stage.add_argument(
        "--exclude",
        default=str(EXCLUDE_FILE),
        help="exclusion manifest path (missing file == no exclusions)",
    )
    p_stage.add_argument(
        "--rr-cache",
        default=str(RR_CACHE_DIR),
        help="committed rr-cache seed directory (missing dir == no resolutions)",
    )
    p_stage.add_argument(
        "--no-publish",
        action="store_true",
        help="compose and park the candidate without moving any published ref; "
        "publish it later with the publish-candidate subcommand",
    )
    p_stage.add_argument(
        "--migration-approval",
        default="",
        metavar="SHA",
        help="full candidate sha approving a migration-touching production "
        "composition (only meaningful with --ring production)",
    )

    p_publish = sub.add_parser(
        "publish-candidate",
        help="publish a candidate parked by a --no-publish compose",
    )
    p_publish.add_argument("--workdir", default=".")
    p_publish.add_argument(
        "--ring",
        choices=list(RINGS),
        default=PRODUCTION.name,
        help="ring whose candidate to publish (default: production)",
    )
    p_publish.add_argument("--fork-remote", default="origin")
    p_publish.add_argument(
        "--report",
        default="merge-report.json",
        help="pending report to publish from; rewritten with the published report",
    )

    p_notes = sub.add_parser("notes", help="render release notes from a merge report")
    p_notes.add_argument("--report", default="merge-report.json")
    p_notes.add_argument("--signed", choices=["true", "false"], required=True)
    p_notes.add_argument(
        "--ring",
        choices=list(RINGS),
        default=STAGING.name,
        help="ring whose notes variant to render (default: staging)",
    )

    p_stale = sub.add_parser(
        "is-stale-ref-rejection",
        help="exit 0 iff stdin is git-push --porcelain for a main stale-ref race",
    )
    p_stale.add_argument(
        "--ref",
        default="refs/heads/main",
        help="destination ref to classify (default: refs/heads/main)",
    )

    p_sync = sub.add_parser("sync-main", help="merge upstream into fork main without rewriting it")
    p_sync.add_argument("--workdir", default=".")
    p_sync.add_argument("--upstream-remote", default="upstream")
    p_sync.add_argument("--fork-remote", default="origin")

    args = parser.parse_args(argv)

    if args.cmd == "sync-main":
        try:
            sha = sync_main(args.workdir, args.upstream_remote, args.fork_remote)
        except StageError as error:
            append_summary(f"## sync-main FAILED\n\n{error}\n")
            raise
        print(sha)
        return 0

    if args.cmd == "is-stale-ref-rejection":
        return 0 if is_stale_ref_push_rejection(sys.stdin.read(), ref=args.ref) else 1

    if args.cmd == "publish-candidate":
        ring = RINGS[args.ring]
        pending = json.loads(Path(args.report).read_text())
        title = f"Personal {ring.name} publish"
        try:
            report = publish_candidate(args.workdir, pending, fork=args.fork_remote, ring=ring)
        except Exception as e:
            if isinstance(e, PublicationDriftError):
                Path(args.report).write_text(json.dumps(e.report, indent=2) + "\n")
            append_summary(f"## {title}\n\n**FAILED:** {e}\n")
            raise
        if "excluded" in pending:
            report["excluded"] = pending["excluded"]
        Path(args.report).write_text(json.dumps(report, indent=2) + "\n")
        append_summary(summarize(report, ring))
        print(json.dumps(report, indent=2))
        return 0

    if args.cmd == "notes":
        report = json.loads(Path(args.report).read_text())
        sys.stdout.write(notes(report, signed=args.signed == "true", ring=RINGS[args.ring]))
        return 0

    if args.date:
        date = dt.date(int(args.date[:4]), int(args.date[4:6]), int(args.date[6:8]))
    else:
        date = dt.datetime.now(dt.UTC).date()
    ring = RINGS[args.ring]
    # The hourly mode force-pushes the ring branch with none of the nightly's
    # gates (production's migration gate above all) — it exists for staging
    # only. Rejected here, before any fetch or push can move a ref.
    if args.staging_only and ring is not STAGING:
        parser.error("--staging-only is only valid for --ring staging")
    if args.no_publish and args.staging_only:
        parser.error("--no-publish is not valid with --staging-only")
    title = f"Personal {ring.name} " + ("hourly" if args.staging_only else "nightly")
    try:
        # Fail the stage path before any fetch/merge if the parser is absent.
        if tomllib is None:
            raise StageError("the stage command requires python >= 3.11 (tomllib)")
        prs = (
            check_not_truncated(json.loads(Path(args.prs_json).read_text()))
            if args.prs_json
            else list_prs()
        )
        if ring.exclude_drafts:
            prs = filter_drafts(prs)
        exclusions = parse_exclusions(Path(args.exclude))
        # Extras are read here, before any merge touches the worktree, so the
        # manifest always comes from the trusted checkout. A ring without
        # extras never opens the manifest at all.
        extras_path = Path(args.extras) if args.extras else ring.extras_file
        pr_extras, branch_extras = parse_extras(extras_path, ring) if ring.use_extras else ([], [])
        prs = merge_stream(prs, pr_extras)
        for name in dict.fromkeys(branch_extras):
            prs.append({"source": "extra-branch", "headRefName": name, "number": None})
        prs, excluded = apply_exclusions(prs, exclusions)
        report = stage(
            args.workdir,
            prs,
            date,
            upstream=args.upstream_remote,
            fork=args.fork_remote,
            staging_only=args.staging_only,
            ring=ring,
            migration_approval=args.migration_approval,
            rr_cache_dir=Path(args.rr_cache),
            base_ref=args.base_ref,
            publish=not args.no_publish,
        )
        report["excluded"] = excluded
    except Exception as e:
        if isinstance(e, PublicationDriftError):
            Path(args.report).write_text(json.dumps(e.report, indent=2) + "\n")
        # The step summary is the failure surface — never exit without one.
        append_summary(f"## {title}\n\n**FAILED:** {e}\n")
        raise
    Path(args.report).write_text(json.dumps(report, indent=2) + "\n")
    append_summary(summarize(report, ring))
    if report.get("infrastructure_error"):
        error = str(report["infrastructure_error"]).replace("\n", " ")
        print(f"::warning::{error} — staging left unchanged")
    elif report.get("blocked"):
        print(
            "::warning::could not reach remote for extras "
            + ", ".join(_blocked_label(n) for n in report["blocked"])
            + " — staging left unchanged; this is an infrastructure failure, not a deleted ref"
        )
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
