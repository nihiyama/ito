import asyncio
import json

import pytest

from core.infra.git import GitReader, citation_links, safe_path, safe_ref
from core.schemas.worker import ModelFailure
from tests.support.git import git_fixture


def test_github_citations_open_fixed_lines_and_each_side_of_a_diff():
    url = "https://github.com/anthropics/claude-agent-sdk-python.git"
    location = {"sha": "a" * 40, "path": "docs/a b#c.md", "start": 3, "end": 8}
    link = citation_links(url, location)
    assert (
        link
        == "https://github.com/anthropics/claude-agent-sdk-python/blob/"
        + "a" * 40
        + "/docs/a%20b%23c.md?plain=1#L3-L8"
    )
    difference = citation_links(
        url, location | {"base": "b" * 40, "hunks": [["56", "9", "56", "11"]]}
    )
    assert "b" * 40 + "/docs/a%20b%23c.md?plain=1#L56-L64" in difference
    assert "a" * 40 + "/docs/a%20b%23c.md?plain=1#L56-L66" in difference
    added = citation_links(url, location | {"base": "b" * 40, "hunks": [["0", "0", "1", "2"]]})
    assert added.startswith("旧版: 該当行なし") and "b" * 40 not in added
    assert "#L" not in citation_links(url, location | {"page": 2})
    assert citation_links("https://git.example/r.git", location) == "https://git.example/r.git"


@pytest.mark.parametrize("private", [False, True])
def test_https_git_inspection_is_pinned_and_does_not_execute_target(private, tmp_path):
    with git_fixture(tmp_path / "remote", private=private) as fixture:

        async def scenario():
            reader = GitReader(fixture["config"], allow_fixture=True)
            repo = reader.select(fixture["url"])
            target = tmp_path / "snapshot.git"
            metadata = await reader.acquire(repo, target, "main", fixture["base"])
            assert metadata["sha"] == fixture["sha"]
            assert metadata["base"] == fixture["base"]
            assert metadata["url"] == fixture["url"] and metadata["allowed_paths"] == [""]
            entries = await reader.entries(target, repo, metadata["sha"])
            assert b"Retry limit: 5" in await reader.blob(
                target, next(e for e in entries if e["path"] == "design.md")
            )
            difference = await reader.diff(target, metadata, "design.md")
            assert b"-Retry limit: 3" in difference and b"+Retry limit: 5" in difference
            for name in ["linked", "large.bin", "lfs.txt"]:
                with pytest.raises(ModelFailure, match="source_unread"):
                    await reader.blob(target, next(e for e in entries if e["path"] == name))
            await reader.permitted(repo)
            assert not (target / "design.md").exists()  # No checkout.

        asyncio.run(scenario())


def test_git_registration_paths_and_refs_cannot_expand_scope(tmp_path):
    for value in ["/etc/passwd", "../escape", "a/../../b", "a\x00b", "-option", ".git/config"]:
        with pytest.raises(ModelFailure):
            safe_path(value)
    for value in ["--upload-pack=evil", "a..b", "HEAD^{commit}", "a b"]:
        with pytest.raises(ModelFailure):
            safe_ref(value)
    configuration = tmp_path / "config.json"
    for url in ["http://example.invalid/r.git", "https://user:secret@example.invalid/r.git"]:
        configuration.write_text(json.dumps([{"alias": "test", "url": url}]))
        with pytest.raises(ModelFailure, match="source_git_config"):
            GitReader(configuration)
    with pytest.raises(ModelFailure, match="source_repository"):
        GitReader().select("unregistered")


def test_git_acquisition_cap_and_target_configuration_are_enforced(tmp_path, monkeypatch):
    import core.infra.git as module
    from tests.support.git import command

    with git_fixture(tmp_path / "remote") as fixture:

        async def scenario():
            reader = GitReader(fixture["config"], allow_fixture=True)
            repo = reader.select("fixture")
            target = tmp_path / "snapshot.git"
            meta = await reader.acquire(repo, target, "main", fixture["base"])
            command("git", f"--git-dir={target}", "config", "diff.external", "/must-not-execute")
            assert b"Retry" in await reader.diff(target, meta, "design.md")
            assert reader.environment()["GIT_NO_LAZY_FETCH"] == "1"
            monkeypatch.setattr(module, "GIT_BYTES", 1)
            with pytest.raises(ModelFailure, match="source_size"):
                await reader.acquire(repo, tmp_path / "too-large.git", "main")

        asyncio.run(scenario())


def test_branch_advance_requires_explicit_new_snapshot(tmp_path):
    from tests.support.git import command

    with git_fixture(tmp_path / "remote", private=True) as fixture:

        async def scenario():
            reader = GitReader(fixture["config"], allow_fixture=True)
            repo = reader.select("fixture")
            fixed = tmp_path / "fixed.git"
            first = await reader.acquire(repo, fixed, "main")
            work = fixture["bare"].parent / "work"
            (work / "design.md").write_text("# Design\nRetry limit: 9\n")
            command("git", "add", ".", cwd=work)
            command(
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-m",
                "synthetic advance",
                cwd=work,
            )
            command(
                "git", f"--git-dir={fixture['bare']}", "fetch", str(work), "main:refs/heads/main"
            )
            command("git", f"--git-dir={fixture['bare']}", "update-server-info")
            before = command("git", f"--git-dir={fixture['bare']}", "show-ref")
            entries = await reader.entries(fixed, repo, first["sha"])
            data = await reader.blob(fixed, next(e for e in entries if e["path"] == "design.md"))
            assert b"Retry limit: 5" in data
            newer = await reader.acquire(repo, tmp_path / "new.git", "main")
            assert newer["sha"] != first["sha"]
            assert command("git", f"--git-dir={fixture['bare']}", "show-ref") == before
            assert (work / "design.md").read_text() == "# Design\nRetry limit: 9\n"

        asyncio.run(scenario())


def test_canceling_git_stops_its_helper_processes(tmp_path, monkeypatch):
    import sys
    from pathlib import Path

    executable = tmp_path / "git"
    marker = tmp_path / "helper.pid"
    executable.write_text(
        "#!" + sys.executable + "\nimport os,time\nfrom pathlib import Path\n"
        "if os.fork() == 0:\n"
        f"    marker = Path({str(marker)!r})\n"
        "    pending = marker.with_suffix('.tmp')\n"
        "    pending.write_text(str(os.getpid()))\n"
        "    pending.replace(marker)\n"
        "    time.sleep(60)\nelse:\n    time.sleep(60)\n"
    )
    executable.chmod(0o700)
    reader = GitReader()
    monkeypatch.setattr(reader, "environment", lambda repo=None: {"PATH": str(tmp_path)})

    async def scenario():
        task = asyncio.create_task(reader.command(["version"]))
        for _ in range(100):
            if marker.exists():
                break
            await asyncio.sleep(0.01)
        assert marker.exists()
        pid = int(marker.read_text())
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        status = Path(f"/proc/{pid}/stat")

        def terminated():
            try:
                return status.read_text().split()[2] == "Z"
            except FileNotFoundError:
                return True

        for _ in range(100):
            if await asyncio.to_thread(terminated):
                return
            await asyncio.sleep(0.01)
        raise AssertionError("git_helper_still_running")

    asyncio.run(scenario())


def test_git_reads_complete_one_mib_blob_and_rejects_one_byte_over(tmp_path):
    from tests.support.git import command

    with git_fixture(tmp_path / "remote") as fixture:
        work = fixture["bare"].parent / "work"
        expected = b"x" * (1024 * 1024)
        (work / "max.md").write_bytes(expected)
        (work / "over.md").write_bytes(expected + b"x")
        command("git", "add", ".", cwd=work)
        command(
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-m",
            "synthetic size boundary",
            cwd=work,
        )
        command("git", f"--git-dir={fixture['bare']}", "fetch", str(work), "main:refs/heads/main")
        command("git", f"--git-dir={fixture['bare']}", "update-server-info")

        async def scenario():
            reader = GitReader(fixture["config"], allow_fixture=True)
            repo = reader.select("fixture")
            target = tmp_path / "snapshot.git"
            metadata = await reader.acquire(repo, target, "main")
            entries = await reader.entries(target, repo, metadata["sha"])
            data = await asyncio.wait_for(
                reader.blob(target, next(e for e in entries if e["path"] == "max.md")), 5
            )
            assert data == expected
            with pytest.raises(ModelFailure, match="source_size"):
                await reader.blob(target, next(e for e in entries if e["path"] == "over.md"))

        asyncio.run(scenario())
