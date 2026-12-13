"""Validate candidate migration metadata without executing candidate Python."""

import pytest
import stage as stage_mod
from test_stage import MIGRATIONS_DIR, Env, git


@pytest.mark.parametrize("ring", [stage_mod.STAGING, stage_mod.PRODUCTION])
@pytest.mark.parametrize("hourly", [False, True])
def test_missing_parent_never_publishes(tmp_path, ring, hourly):
    env = Env(tmp_path)
    (env.seed / MIGRATIONS_DIR).mkdir(parents=True)
    pr = env.add_pr(
        1, f"{MIGRATIONS_DIR}/merge.py", "revision = 'merge'\ndown_revision = 'missing'\n"
    )
    before = git(env.work, "ls-remote", str(env.fork)).stdout
    with pytest.raises(stage_mod.StageError, match=r"missing.*missing"):
        env.run([pr], ring=ring, staging_only=hourly)
    assert git(env.work, "ls-remote", str(env.fork)).stdout == before


@pytest.mark.parametrize(
    ("source", "error"),
    [
        ("revision = 'b'\ndown_revision = None\n", "heads"),
        ("revision = 'a'\ndown_revision = None\n", "duplicate"),
        ("revision = 'b'\ndown_revision = 'b'\n", "cycle"),
        ("revision = 'b'\ndown_revision = 'a'\ndepends_on = 'gone'\n", "missing"),
        ("raise RuntimeError('do not execute')\n", "revision"),
    ],
)
def test_invalid_graph_rejected(tmp_path, source, error):
    env = Env(tmp_path)
    (env.seed / MIGRATIONS_DIR).mkdir(parents=True)
    base = env.add_pr(1, f"{MIGRATIONS_DIR}/a.py", "revision = 'a'\ndown_revision = None\n")
    other = env.add_pr(2, f"{MIGRATIONS_DIR}/b.py", source)
    with pytest.raises(stage_mod.StageError, match=error):
        env.run([base, other])


def test_staging_cannot_drop_published_migration(tmp_path):
    env = Env(tmp_path)
    (env.seed / MIGRATIONS_DIR).mkdir(parents=True)
    pr = env.add_pr(1, f"{MIGRATIONS_DIR}/a.py", "revision = 'a'\ndown_revision = None\n")
    published = env.run([pr], staging_only=True)
    with pytest.raises(stage_mod.StageError, match="published migration history changed"):
        env.run([], staging_only=True)
    assert env.fork_ref("refs/heads/staging") == published["staging_sha"]


def test_staging_auto_joins_diverging_heads_deterministically(tmp_path):
    env = Env(tmp_path)
    env.advance_main(
        f"{MIGRATIONS_DIR}/root.py", "revision = 'root00000001'\ndown_revision = None\n"
    )
    pr1 = env.add_pr(
        1, f"{MIGRATIONS_DIR}/b1.py", "revision = 'br0000000001'\ndown_revision = 'root00000001'\n"
    )
    pr2 = env.add_pr(
        2, f"{MIGRATIONS_DIR}/b2.py", "revision = 'br0000000002'\ndown_revision = 'root00000001'\n"
    )
    first = env.run([pr1, pr2], staging_only=True)
    assert first["pushed"] is True
    joined = first["auto_joined_migrations"]
    assert joined["parents"] == ["br0000000001", "br0000000002"]
    assert len(joined["revision"]) == 12
    # Identical inputs reproduce the exact same commit sha (no-op on rerun).
    second = env.run([pr1, pr2], staging_only=True)
    assert second["pushed"] is False
    assert second["staging_sha"] == first["staging_sha"]
    # composition_of still walks past the auto-join commit to the real base.
    decoded = stage_mod.composition_of(env.work, first["staging_sha"], stage_mod.STAGING)
    assert decoded is not None
    assert 1 in decoded[1] and 2 in decoded[1]


def test_staging_auto_join_preserves_prior_auto_joins_append_only(tmp_path):
    env = Env(tmp_path)
    env.advance_main(
        f"{MIGRATIONS_DIR}/root.py", "revision = 'root00000001'\ndown_revision = None\n"
    )
    pr1 = env.add_pr(
        1, f"{MIGRATIONS_DIR}/b1.py", "revision = 'br0000000001'\ndown_revision = 'root00000001'\n"
    )
    pr2 = env.add_pr(
        2, f"{MIGRATIONS_DIR}/b2.py", "revision = 'br0000000002'\ndown_revision = 'root00000001'\n"
    )
    day1 = env.run([pr1, pr2], staging_only=True)
    day1_rev = day1["auto_joined_migrations"]["revision"]
    # Next day upstream adds a new migration branching off root.
    env.advance_main(
        f"{MIGRATIONS_DIR}/up2.py", "revision = 'up0000000002'\ndown_revision = 'root00000001'\n"
    )
    day2 = env.run([pr1, pr2], staging_only=True)
    assert day2["pushed"] is True
    day2_joined = day2["auto_joined_migrations"]
    assert day2_joined["preserved"] == [day1["auto_joined_migrations"]["path"]]
    assert day2_joined["parents"] == sorted([day1_rev, "up0000000002"])
    # Both day1 and day2 merge files exist and graph has exactly one head.
    stage_mod.assert_migration_history(env.work, day2["staging_sha"], day1["staging_sha"])
    stage_mod.assert_migration_graph(env.work, day2["staging_sha"])


def test_sync_main_auto_joins_diverging_heads_from_upstream(tmp_path):
    env = Env(tmp_path)
    root_sha = env.advance_main(
        f"{MIGRATIONS_DIR}/root.py", "revision = 'root00000001'\ndown_revision = None\n"
    )
    # Seed fork main with a fork-side migration branching off root.
    git(env.seed, "checkout", "-q", "-B", "fork-main", root_sha)
    from test_stage import commit_file

    commit_file(
        env.seed,
        f"{MIGRATIONS_DIR}/fork1.py",
        "revision = 'fk0000000001'\ndown_revision = 'root00000001'\n",
        "fork migration",
    )
    git(env.seed, "push", "--force", str(env.fork), "fork-main:main")
    # Upstream adds a diverging migration off root.
    env.advance_main(
        f"{MIGRATIONS_DIR}/up2.py", "revision = 'up0000000002'\ndown_revision = 'root00000001'\n"
    )
    synced = stage_mod.sync_main(env.work)
    assert env.fork_ref("refs/heads/main") == synced
    stage_mod.assert_migration_graph(env.work, synced)


def test_production_ring_still_rejects_multiple_heads(tmp_path):
    env = Env(tmp_path)
    env.advance_main(
        f"{MIGRATIONS_DIR}/root.py", "revision = 'root00000001'\ndown_revision = None\n"
    )
    pr1 = env.add_pr(
        1, f"{MIGRATIONS_DIR}/b1.py", "revision = 'br0000000001'\ndown_revision = 'root00000001'\n"
    )
    pr2 = env.add_pr(
        2, f"{MIGRATIONS_DIR}/b2.py", "revision = 'br0000000002'\ndown_revision = 'root00000001'\n"
    )
    with pytest.raises(stage_mod.StageError, match="heads"):
        env.run([pr1, pr2], ring=stage_mod.PRODUCTION)
