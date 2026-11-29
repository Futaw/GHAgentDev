import asyncio
import os
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from backend.scripts.phase3_spike.snapshot import Limits, SnapshotError, checked_path, git, snapshot


def fixture_git(root: Path, *args):
    result = subprocess.run(
        [
            "/usr/bin/git",
            "-C",
            str(root),
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            *args,
        ],
        env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"},
        check=True,
        capture_output=True,
    )
    return result.stdout


@pytest.fixture
def repository(tmp_path):
    root = tmp_path / "repository"
    root.mkdir()
    fixture_git(root, "init")
    (root / "source.py").write_bytes("日本語\r\nreturn 42\n".encode())
    (root / "run.sh").write_text("echo fixture\n")
    (root / "run.sh").chmod(0o755)
    (root / "link").symlink_to("/etc/passwd")
    (root / "binary").write_bytes(b"a\0b")
    (root / "invalid").write_bytes(b"\xff")
    (root / "lfs").write_text("version https://git-lfs.github.com/spec/v1\n")
    fixture_git(root, "add", ".")
    fixture_git(root, "commit", "-m", "old")
    sha = fixture_git(root, "rev-parse", "HEAD").decode().strip()
    fixture_git(root, "update-index", "--add", "--cacheinfo", f"160000,{sha},module")
    fixture_git(root, "commit", "-m", "gitlink")
    sha = fixture_git(root, "rev-parse", "HEAD").decode().strip()
    (root / "source.py").write_text("new working tree\n")
    fixture_git(root, "add", "source.py")
    fixture_git(root, "commit", "-m", "new")
    return root, sha


async def test_fixed_commit_bytes_exclusions_integrity_cleanup(repository, tmp_path):
    root, sha = repository
    before = fixture_git(root, "status", "--porcelain"), fixture_git(root, "rev-parse", "HEAD")
    async with snapshot(root, sha, tmp_path) as (path, manifest):
        saved = path
        assert (path / "source.py").read_bytes() == "日本語\r\nreturn 42\n".encode()
        assert (path / "source.py").read_bytes() == fixture_git(root, "show", f"{sha}:source.py")
        assert not ((path / "run.sh").stat().st_mode & 0o111)
        assert set(manifest["excluded"]) == {"link", "module", "binary", "invalid", "lfs"}
        assert not (path / ".git").exists()
        assert not any(p.is_symlink() for p in path.rglob("*"))
    assert not saved.exists()
    assert before == (
        fixture_git(root, "status", "--porcelain"),
        fixture_git(root, "rev-parse", "HEAD"),
    )
    assert (root / "source.py").read_text() == "new working tree\n"


@pytest.mark.parametrize(
    "path", ["../x", "/x", "a//b", "a/./b", "a\\b", ".GIT/x", "a\nx", "a\x00x", "a\u200bx"]
)
def test_dangerous_paths(path):
    with pytest.raises(SnapshotError, match="unsafe_path"):
        checked_path(path)


@pytest.mark.parametrize(
    "changes,code",
    [
        ({"files": 1}, "file_limit"),
        ({"total": 1}, "total_limit"),
        ({"tree": 8}, "git_output_limit"),
        ({"seconds": 0.000001}, None),
    ],
)
async def test_limits_failure_cleanup(repository, tmp_path, changes, code):
    root, sha = repository
    with pytest.raises((SnapshotError, TimeoutError), match=code):
        async with snapshot(root, sha, tmp_path, replace(Limits(), **changes)):
            pytest.fail("partial snapshot yielded")
    assert not list(tmp_path.glob("qa-snapshot-*"))


async def test_large_blob_excluded_and_caller_failure_cleanup(repository, tmp_path):
    root, sha = repository
    with pytest.raises(RuntimeError, match="caller"):
        async with snapshot(root, sha, tmp_path, replace(Limits(), blob=1)) as (path, manifest):
            saved = path
            assert not manifest["files"]
            assert manifest["excluded"]["source.py"] == "blob_limit"
            raise RuntimeError("caller")
    assert not saved.exists()


@pytest.mark.parametrize("names", [("Foo/a", "foo/b"), ("é/a", "e\u0301/b")])
async def test_collision_tree_without_checkout(repository, tmp_path, names):
    root, sha = repository
    # Git objects support names which the host filesystem cannot distinguish.
    oid = fixture_git(root, "rev-parse", f"{sha}:source.py").decode().strip()
    env = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}

    def object_command(args, data):
        return (
            subprocess.run(
                ["/usr/bin/git", "-C", str(root), *args],
                input=data,
                env=env,
                check=True,
                capture_output=True,
            )
            .stdout.strip()
            .decode()
        )

    subtrees = []
    for name in names:
        directory, file = name.split("/")
        tree = object_command(["mktree"], f"100644 blob {oid}\t{file}\n".encode())
        subtrees.append(f"040000 tree {tree}\t{directory}\n")
    tree = object_command(["mktree"], "".join(subtrees).encode())
    # commit-tree needs an identity; use existing fixture helper with stdin-free -m.
    commit = fixture_git(root, "commit-tree", tree, "-m", "collision").decode().strip()
    with pytest.raises(SnapshotError, match="path_collision"):
        async with snapshot(root, commit, tmp_path):
            pytest.fail("collision accepted")
    assert not list(tmp_path.glob("qa-snapshot-*"))


async def test_cancel_git_process_cleanup(tmp_path, monkeypatch):
    import backend.scripts.phase3_spike.snapshot as module

    original = asyncio.create_subprocess_exec
    pids = []

    async def slow(*args, **kwargs):
        process = await original("/bin/sleep", "30", **kwargs)
        pids.append(process.pid)
        return process

    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", slow)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await git(tmp_path, [], 100)
    assert pids
    for pid in pids:
        with pytest.raises(ProcessLookupError):
            os.killpg(pid, 0)


async def test_cleanup_waits_for_process_confirmation(repository, tmp_path):
    import shutil

    root, sha = repository
    async with snapshot(root, sha, tmp_path, cleanup_allowed=lambda: False) as (path, _):
        saved = path
    assert saved.is_dir()
    shutil.rmtree(saved)  # Fake unconfirmed process; no process was actually started.


@pytest.mark.parametrize("raw_path", [b"../escape", b".git/config", b"a\\b", b"bad\npath", b"\xff"])
async def test_unsafe_git_tree_fails_before_yield(repository, tmp_path, raw_path):
    root, sha = repository
    oid = fixture_git(root, "rev-parse", f"{sha}:source.py").strip()
    data = b"100644 " + raw_path + b"\0" + bytes.fromhex(oid.decode())
    result = await asyncio.to_thread(
        subprocess.run,
        [
            "/usr/bin/git",
            "-C",
            str(root),
            "hash-object",
            "--literally",
            "-w",
            "-t",
            "tree",
            "--stdin",
        ],
        input=data,
        capture_output=True,
        check=True,
        env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"},
    )
    tree = result.stdout.decode().strip()
    commit = fixture_git(root, "commit-tree", tree, "-m", "unsafe fixture").decode().strip()
    with pytest.raises((SnapshotError, UnicodeDecodeError)):
        async with snapshot(root, commit, tmp_path):
            pytest.fail("unsafe tree yielded")
    assert not list(tmp_path.glob("qa-snapshot-*"))
