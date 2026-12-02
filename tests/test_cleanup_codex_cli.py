from __future__ import annotations

import fcntl
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

import cleanup_codex_cli as cleanup  # noqa: E402


def release(root: Path, version: str, target: str = "aarch64-test") -> Path:
    path = root / f"{version}-{target}"
    (path / "bin").mkdir(parents=True)
    (path / "bin" / "codex").write_bytes(b"synthetic binary")
    return path


@pytest.fixture
def installation(tmp_path: Path) -> Path:
    standalone = tmp_path / "packages" / "standalone"
    root = standalone / "releases"
    latest = release(root, "0.160.0")
    (standalone / "current").symlink_to(latest)
    return standalone


def test_deletes_only_superseded_unused_versions(installation: Path) -> None:
    root = installation / "releases"
    unused = release(root, "0.9.0")
    active = release(root, "0.150.0")
    other_target = release(root, "0.120.0", "x86_64-test")
    unknown = root / "development-build"
    unknown.mkdir()
    incomplete = root / "0.170.0-aarch64-test"
    incomplete.mkdir()
    with patch.object(cleanup, "active_releases", autospec=True) as inspect:
        inspect.return_value = {active}
        assert cleanup.cleanup(installation, apply=True) == 0
    assert not unused.exists()
    for kept in [active, other_target, unknown, incomplete]:
        assert kept.is_dir()
    assert (installation / "current").resolve().is_dir()


def test_dry_run_and_current_version_are_preserved(installation: Path) -> None:
    root = installation / "releases"
    old = release(root, "0.150.0")
    (installation / "current").unlink()
    (installation / "current").symlink_to(old)
    stale = release(root, "0.140.0")
    with patch.object(cleanup, "active_releases", autospec=True) as inspect:
        inspect.return_value = set()
        cleanup.cleanup(installation, apply=False)
        assert stale.exists()
        cleanup.cleanup(installation, apply=True)
    assert not stale.exists()
    assert old.exists()
    assert (root / "0.160.0-aarch64-test").exists()


def test_release_becoming_active_is_preserved(installation: Path) -> None:
    stale = release(installation / "releases", "0.150.0")
    with patch.object(cleanup, "active_releases", autospec=True) as inspect:
        inspect.side_effect = [set(), {stale}]
        cleanup.cleanup(installation, apply=True)
    assert stale.exists()


def test_activity_failure_prevents_deletion(installation: Path) -> None:
    stale = release(installation / "releases", "0.150.0")
    with patch.object(cleanup, "active_releases", autospec=True) as inspect:
        inspect.side_effect = RuntimeError("Cannot inspect")
        assert (
            cleanup.main(
                ["--codex-home", str(installation.parents[1]), "--apply"]
            )
            == 1
        )
    assert stale.exists()


def test_busy_installation_lock_defers_cleanup(installation: Path) -> None:
    stale = release(installation / "releases", "0.150.0")
    with (installation / "install.lock").open("w+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert cleanup.cleanup(installation, apply=True) == 0
    assert stale.exists()


def test_symlinked_release_is_rejected(installation: Path) -> None:
    root = installation / "releases"
    external = installation.parent / "external"
    external.mkdir()
    (root / "0.150.0-aarch64-test").symlink_to(external)
    with pytest.raises(RuntimeError, match="real directory"):
        cleanup.cleanup(installation, apply=True)
    assert external.is_dir()


def test_broken_current_prevents_deletion(installation: Path) -> None:
    stale = release(installation / "releases", "0.150.0")
    (installation / "current").unlink()
    (installation / "current").symlink_to(installation / "missing")
    assert (
        cleanup.main(["--codex-home", str(installation.parents[1]), "--apply"])
        == 1
    )
    assert stale.exists()


def test_changed_candidate_is_rejected(installation: Path) -> None:
    root = installation / "releases"
    stale = release(root, "0.150.0")

    def inspect(_root: Path) -> set[Path]:
        (stale / "new-file").write_text("installation changed")
        return set()

    with (
        patch.object(
            cleanup, "active_releases", autospec=True, side_effect=inspect
        ),
        pytest.raises(RuntimeError, match="Release changed"),
    ):
        cleanup.cleanup(installation, apply=True)
    assert stale.exists()


@pytest.mark.parametrize("stderr", [b"", b"WARNING: unrelated mount\n"])
def test_lsof_matches_file_identities_within_records(
    tmp_path: Path, stderr: bytes
) -> None:
    root = tmp_path / "with spaces" / "releases"
    active = release(root, "0.150.0")
    idle = release(root, "0.149.0")
    helper = active / "bin" / "helper"
    helper.touch()
    opened = helper.stat()
    closed = (idle / "bin" / "codex").stat()
    stdout = (
        f"p42\0\nftxt\0D{opened.st_dev:#x}\0i{opened.st_ino}\0\n"
        f"f3\0D{closed.st_dev:#x}\0\nf4\0i{closed.st_ino}\0\n"
    ).encode()
    with patch.object(subprocess, "run", autospec=True) as run:
        run.return_value = subprocess.CompletedProcess([], 0, stdout, stderr)
        assert cleanup.active_releases(root) == {active}
        run.assert_called_once_with(
            ["lsof", "-nP", "-F0pfDi"], check=False, capture_output=True
        )


def test_lsof_scan_starts_after_release_walk(installation: Path) -> None:
    root = installation / "releases"
    stale = release(root, "0.150.0")
    original = cleanup.release_file_stats
    walked: set[Path] = set()

    def inventory(path: Path) -> Iterator[os.stat_result]:
        yield from original(path)
        walked.add(path)

    with patch.object(
        cleanup, "release_file_stats", autospec=True, side_effect=inventory
    ):

        def inspect(
            *_args: object, **_kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            assert walked == set(root.iterdir())
            identity = (stale / "bin" / "codex").stat()
            stdout = (
                f"p42\0\nftxt\0D{identity.st_dev:#x}\0i{identity.st_ino}\0\n"
            ).encode()
            return subprocess.CompletedProcess([], 0, stdout, b"")

        with patch.object(
            subprocess, "run", autospec=True, side_effect=inspect
        ):
            assert cleanup.active_releases(root) == {stale}


@pytest.mark.parametrize("stdout", [b"", b"p42\0\n"])
def test_unsuccessful_lsof_prevents_deletion(
    installation: Path, stdout: bytes, capsys: pytest.CaptureFixture[str]
) -> None:
    stale = release(installation / "releases", "0.150.0")
    failure = subprocess.CompletedProcess([], 1, stdout, b"")
    with (
        (stale / "bin" / "codex").open("rb"),
        patch.object(subprocess, "run", autospec=True, return_value=failure),
    ):
        assert (
            cleanup.main(
                ["--codex-home", str(installation.parents[1]), "--apply"]
            )
            == 1
        )
    assert stale.exists()
    assert "lsof exited with status 1" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("returncode", "stdout", "stderr", "message"),
    [
        (2, b"", b"stderr detail", "lsof exited with status 2: stderr detail"),
        (0, b"garbage", b"", "Unexpected lsof output"),
    ],
)
def test_unreliable_lsof_output_is_rejected(
    tmp_path: Path, returncode: int, stdout: bytes, stderr: bytes, message: str
) -> None:
    with patch.object(subprocess, "run", autospec=True) as run:
        run.return_value = subprocess.CompletedProcess(
            [], returncode, stdout, stderr
        )
        with pytest.raises(RuntimeError, match=message):
            cleanup.active_releases(tmp_path)


def test_real_lsof_protects_open_resource(installation: Path) -> None:
    if shutil.which("lsof") is None:
        pytest.skip("lsof not installed")
    stale = release(installation / "releases", "0.150.0")
    resource = stale / "resource"
    resource.write_text("synthetic resource")
    with resource.open("rb"):
        assert stale in cleanup.active_releases(installation / "releases")
        cleanup.cleanup(installation, apply=True)
    assert stale.exists()
    cleanup.cleanup(installation, apply=True)
    assert not stale.exists()


def test_release_with_unix_socket_is_preserved() -> None:
    if shutil.which("lsof") is None:
        pytest.skip("lsof not installed")
    # Keep the temporary address within the platform's Unix socket limit.
    with tempfile.TemporaryDirectory(prefix="cc-", dir="/tmp") as temporary:
        standalone = Path(temporary).resolve()
        latest = release(standalone / "releases", "0.160.0")
        stale = release(standalone / "releases", "0.150.0")
        (standalone / "current").symlink_to(latest)
        address = stale / "socket"
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(address))
            server.listen()
            assert cleanup.cleanup(standalone, apply=True) == 0
            with socket.socket(socket.AF_UNIX) as client:
                client.connect(str(address))
        assert cleanup.cleanup(standalone, apply=True) == 0
        assert stale.exists()
        address.unlink()
        assert cleanup.cleanup(standalone, apply=True) == 0
        assert not stale.exists()


@pytest.mark.parametrize(
    ("name", "argument"),
    [("CodexHome", "codexhome"), ("codex\nhome", "codex\nhome")],
)
def test_real_lsof_protects_open_release_under_alternate_path(
    tmp_path: Path, name: str, argument: str
) -> None:
    if shutil.which("lsof") is None:
        pytest.skip("lsof not installed")
    standalone = tmp_path / name / "packages" / "standalone"
    root = standalone / "releases"
    latest = release(root, "0.160.0")
    stale = release(root, "0.150.0")
    (standalone / "current").symlink_to(latest)
    requested = tmp_path / argument
    if not requested.is_dir():
        pytest.skip("case-insensitive filesystem required")

    args = ["--codex-home", str(requested), "--apply"]
    with (stale / "bin" / "codex").open("rb"):
        assert cleanup.main(args) == 0
        assert stale.exists()
    assert cleanup.main(args) == 0
    assert not stale.exists()


def test_real_lsof_protects_running_binary(installation: Path) -> None:
    compiler = shutil.which("cc")
    if compiler is None or shutil.which("lsof") is None:
        pytest.skip("cc and lsof required for native executable test")
    stale = release(installation / "releases", "0.150.0")
    binary = stale / "bin" / "codex"
    subprocess.run(
        [compiler, "-x", "c", "-o", str(binary), "-"],
        input=(
            b"#include <unistd.h>\nint main(void) { sleep(300); return 0; }\n"
        ),
        check=True,
        capture_output=True,
    )
    process = subprocess.Popen([str(binary)], start_new_session=True)
    process_group = process.pid
    try:
        assert stale in cleanup.active_releases(installation / "releases")
        cleanup.cleanup(installation, apply=True)
        assert stale.exists()
    finally:
        if process.poll() is None:
            os.killpg(process_group, signal.SIGTERM)
        process.wait()
    cleanup.cleanup(installation, apply=True)
    assert not stale.exists()
