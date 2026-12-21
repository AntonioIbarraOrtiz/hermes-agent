"""`hermes curator archive` refuses pinned skills (with an `unpin` hint) and never archives them."""

from __future__ import annotations

from types import SimpleNamespace

import pytest


def _ns(**kwargs):
    return SimpleNamespace(**kwargs)


# ─── archive ────────────────────────────────────────────────────────────────


def test_archive_refuses_pinned(monkeypatch, capsys):
    import hermes_cli.curator as curator_cli
    from tools import skill_usage

    monkeypatch.setattr(skill_usage, "get_record", lambda name: {"pinned": True})
    called = []
    monkeypatch.setattr(
        skill_usage, "archive_skill",
        lambda name: called.append(name) or (True, "should not get here"),
    )

    rc = curator_cli._cmd_archive(_ns(skill="pinned-skill"))
    assert rc == 1
    assert called == []
    out = capsys.readouterr().out
    assert "pinned" in out.lower()
    assert "hermes curator unpin" in out


# ─── purge ──────────────────────────────────────────────────────────────────


def test_purge_ages_an_archive_from_when_it_was_archived(tmp_path, monkeypatch):
    """The TTL counts from archival, not from the skill's last edit: a long-idle skill the
    curator archives today must survive `purge --days 30`."""
    import os
    import time

    import hermes_cli.curator as curator_cli
    from tools import skill_usage

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    skill_dir = tmp_path / "skills" / "old-helper"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: old-helper\ndescription: x\n---\n# body\n", encoding="utf-8")
    long_ago = time.time() - 100 * 86400
    for path in (skill_dir / "SKILL.md", skill_dir):
        os.utime(path, (long_ago, long_ago))
    skill_usage.record_created("old-helper", agent_created=True)
    ok, msg = skill_usage.archive_skill("old-helper")
    assert ok, msg
    # A stale archived_at (left by a manual un-archive + re-archive) must not beat the fresh mtime.
    usage = skill_usage.load_usage()
    usage["old-helper"]["archived_at"] = "2000-01-01T00:00:00+00:00"
    assert skill_usage.save_usage(usage)

    assert curator_cli._cmd_purge(_ns(days=30, dry_run=False, yes=True)) == 0
    assert (tmp_path / "skills" / ".archive" / "old-helper" / "SKILL.md").is_file()


def test_purge_prefers_recorded_archived_at_over_a_stale_dir_mtime(tmp_path, monkeypatch):
    """An archive made before the mtime stamp keeps an old dir mtime; its usage record's
    archived_at (today) is what the TTL counts from."""
    import os
    import time

    import hermes_cli.curator as curator_cli
    from tools import skill_usage

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    skill_dir = tmp_path / "skills" / "legacy"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: legacy\ndescription: x\n---\n# body\n", encoding="utf-8")
    skill_usage.record_created("legacy", agent_created=True)
    ok, msg = skill_usage.archive_skill("legacy")
    assert ok, msg
    archived = tmp_path / "skills" / ".archive" / "legacy"
    long_ago = time.time() - 100 * 86400
    os.utime(archived, (long_ago, long_ago))
    # A legacy archive flattened under its folder name: the record is keyed by the
    # SKILL.md frontmatter name, so that is where its archived_at must be read from.
    flattened = tmp_path / "skills" / ".archive" / "accelerate"
    flattened.mkdir()
    (flattened / "SKILL.md").write_text(
        "---\nname: huggingface-accelerate\ndescription: x\n---\n# body\n", encoding="utf-8")
    os.utime(flattened, (long_ago, long_ago))
    usage = skill_usage.load_usage()
    usage["huggingface-accelerate"] = {
        "state": skill_usage.STATE_ARCHIVED, "archived_at": usage["legacy"]["archived_at"]}
    assert skill_usage.save_usage(usage)

    assert curator_cli._cmd_purge(_ns(days=30, dry_run=False, yes=True)) == 0
    assert (archived / "SKILL.md").is_file()
    assert (flattened / "SKILL.md").is_file()


# ─── prune ──────────────────────────────────────────────────────────────────


# ─── argparse wiring ────────────────────────────────────────────────────────


def test_purge_only_removes_archives_with_retained_undo(tmp_path, monkeypatch):
    import os

    from hermes_cli import curator
    from tools import skill_ledger

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    # Force maintenance to keep only the most recent entry in this batch.
    (tmp_path / "config.yaml").write_text("skills:\n  ledger_max_bytes: 1\n", encoding="utf-8")
    archive = tmp_path / "skills" / ".archive"
    for name in ("alpha", "bravo"):
        folder = archive / name
        (folder / "scripts").mkdir(parents=True)
        (folder / "SKILL.md").write_bytes(name.encode())
        (folder / "scripts" / "run").write_bytes(b"\x00\xff")
        os.utime(folder, (1, 1))

    assert curator.cli_main(["purge", "--yes", "--days", "30"]) == 1
    assert (archive / "alpha" / "SKILL.md").read_bytes() == b"alpha"
    assert not (archive / "bravo").exists()
    row, = skill_ledger.list_entries()
    assert curator.cli_main(["rollback", row["id"], "--yes"]) == 0
    assert (archive / "bravo" / "scripts" / "run").read_bytes() == b"\x00\xff"


def test_purge_skips_unreadable_subtree_and_link_without_checkpointing_them(tmp_path, monkeypatch):
    import os
    from hermes_cli import curator
    from tools import skill_ledger

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    archive = tmp_path / "skills" / ".archive"
    blocked = archive / "blocked" / "scripts"
    outside = tmp_path / "outside"
    for folder in (blocked.parent, archive / "good", outside):
        (folder / "scripts").mkdir(parents=True)
        (folder / "SKILL.md").write_bytes(b"guide")
        (folder / "scripts" / "run").write_bytes(b"keep")
        os.utime(folder, (1, 1))
    try:
        (archive / "linked").symlink_to(outside, target_is_directory=True)
    except OSError:
        pass  # Still exercise a failed nested scan on hosts without symlinks.
    scan = os.scandir

    def checked(path):
        if path == blocked:
            raise PermissionError("cannot read scripts")
        return scan(path)

    with monkeypatch.context() as mp:
        mp.setattr(os, "scandir", checked)
        assert curator.cli_main(["purge", "--yes", "--days", "30"]) == 1
    assert (blocked / "run").read_bytes() == (outside / "scripts" / "run").read_bytes() == b"keep"
    assert not (archive / "good").exists()
    assert [row["skill"] for row in skill_ledger.list_entries()] == ["good"]


@pytest.mark.parametrize("late", [False, True])
def test_unavailable_purge_lock_keeps_archive(tmp_path, monkeypatch, capsys, late):
    import os
    from hermes_cli import curator

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    root = tmp_path / "skills"
    archive = root / ".archive" / "alpha"
    archive.mkdir(parents=True)
    (archive / "SKILL.md").write_bytes(b"keep")
    os.utime(archive, (1, 1))
    lock = root / ".locks" / "ledger.lock"
    if late:
        plan = curator._purge_checkpoints

        def block_after_capture(*args):
            rows = plan(*args)
            assert rows
            lock.unlink()
            lock.mkdir()
            return rows

        monkeypatch.setattr(curator, "_purge_checkpoints", block_after_capture)
    else:
        lock.mkdir(parents=True)
    assert curator.cli_main(["purge", "--yes", "--days", "30"]) == 1
    assert (archive / "SKILL.md").read_bytes() == b"keep"
    assert "purged 0" in capsys.readouterr().out


@pytest.mark.platforms("posix")
def test_purge_holds_ledger_lock_through_removal(tmp_path, monkeypatch):
    import os
    import shutil
    from hermes_cli import curator

    fcntl = pytest.importorskip("fcntl")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    root = tmp_path / "skills"
    archive = root / ".archive" / "alpha"
    archive.mkdir(parents=True)
    (archive / "SKILL.md").write_bytes(b"guide")
    os.utime(archive, (1, 1))
    remove = shutil.rmtree

    def check_lock(path):
        with (root / ".locks" / "ledger.lock").open("a+") as writer:
            with pytest.raises(BlockingIOError):
                fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        remove(path)

    with monkeypatch.context() as mp:
        mp.setattr(shutil, "rmtree", check_lock)
        assert curator.cli_main(["purge", "--yes", "--days", "30"]) == 0
    assert not archive.exists()


def test_empty_purge_undo_cannot_restore_backup_into_live_skill(tmp_path, monkeypatch):
    from agent import curator_backup
    from hermes_cli import curator
    from tools import skill_ledger

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    live = tmp_path / "skills" / "alpha" / "SKILL.md"
    live.parent.mkdir(parents=True)
    live.write_bytes(b"old")
    assert curator_backup.snapshot_skills()
    live.write_bytes(b"current")
    entry = skill_ledger.append_entry("purge", "alpha", before=[], after=[])
    assert entry
    assert curator.cli_main(["rollback", entry, "--yes"]) == 1
    assert live.read_bytes() == b"current"
