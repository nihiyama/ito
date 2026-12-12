import asyncio
import ipaddress
import json
import os
import re
import signal
import socket
import stat
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx

from core.schemas.worker import ModelFailure

GIT_BYTES = 100 * 1024 * 1024
TEXT_BYTES = 1024 * 1024
READ_BYTES = 2 * 1024 * 1024


def citation_links(url, location):
    """Link verified ledger locations to immutable GitHub blobs; other hosts keep their origin."""
    parts = urlsplit(url)
    if parts.hostname != "github.com":
        return url
    root = "https://github.com" + parts.path.rstrip("/").removesuffix(".git")
    path = quote(location["path"], safe="/")

    def blob(sha, start, count):
        link = f"{root}/blob/{sha}/{path}"
        if not location.get("page"):
            first = max(1, int(start))
            link += f"?plain=1#L{first}-L{first + max(1, int(count)) - 1}"
        return link

    if location.get("base"):
        links = []
        for label, sha, index in [("旧版", location["base"], 0), ("新版", location["sha"], 2)]:
            hunk = next((h for h in location["hunks"] if int(h[index + 1] or 1) > 0), None)
            links.append(
                label + "（先頭の差分）: " + blob(sha, hunk[index], hunk[index + 1] or 1)
                if hunk
                else label + ": 該当行なし"
            )
        return "\n".join(links)
    return blob(location["sha"], location["start"], location["end"] - location["start"] + 1)


def safe_path(value):
    if (
        not isinstance(value, str)
        or value.startswith(("/", "-"))
        or any(p in {"..", ".git"} for p in value.split("/"))
        or any(ord(c) < 32 for c in value)
        or "\\" in value
    ):
        raise ModelFailure("source_path")
    return value.rstrip("/")


def safe_ref(value):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/@+-]{0,199}", value) or any(
        token in value for token in ("..", "@{", "//")
    ):
        raise ModelFailure("source_ref")
    return value


@dataclass(frozen=True)
class Repository:
    alias: str
    url: str
    paths: tuple[str, ...] = ("",)
    credential_file: str = ""
    ca_file: str = ""
    fixture: bool = False

    def accepts(self, path):
        path = safe_path(path)
        return any(not p or path == p or path.startswith(p + "/") for p in self.paths)


class GitReader:
    def __init__(self, config=None, *, allow_fixture=False):
        self.repositories = {}
        if config is None:
            return
        try:
            for item in json.loads(Path(config).read_text()):
                repo = Repository(**(item | {"paths": tuple(item.get("paths", [""]))}))
                parts = urlsplit(repo.url)
                if (
                    not re.fullmatch(r"[a-z][a-z0-9_-]{0,49}", repo.alias)
                    or parts.scheme != "https"
                    or not parts.hostname
                    or parts.username
                    or parts.password
                    or parts.query
                    or parts.fragment
                    or not re.fullmatch(r"/[A-Za-z0-9/_.~-]+", parts.path)
                    or (repo.fixture and not allow_fixture)
                    or repo.alias in self.repositories
                ):
                    raise ValueError
                for path in repo.paths:
                    safe_path(path)
                if repo.credential_file:
                    secret = Path(repo.credential_file)
                    if secret.is_symlink() or stat.S_IMODE(secret.stat().st_mode) & 0o077:
                        raise ValueError
                    credential = json.loads(secret.read_text())
                    if set(credential) != {"username", "password"} or any(
                        not isinstance(v, str) or not v or "\n" in v or "\r" in v
                        for v in credential.values()
                    ):
                        raise ValueError
                self.repositories[repo.alias] = repo
        except (OSError, ValueError, TypeError, KeyError):
            raise ModelFailure("source_git_config") from None

    def select(self, identifier):
        found = [r for r in self.repositories.values() if identifier in {r.alias, r.url}]
        if len(found) != 1:
            raise ModelFailure("source_repository")
        return found[0]

    async def network(self, repo):
        parts = urlsplit(repo.url)
        try:
            addresses = await asyncio.get_running_loop().getaddrinfo(
                parts.hostname, parts.port or 443, type=socket.SOCK_STREAM
            )
        except OSError:
            raise ModelFailure("source_git_unavailable") from None
        if not addresses or any(
            (
                ipaddress.ip_address(a[4][0]).is_loopback
                or ipaddress.ip_address(a[4][0]).is_link_local
                or ipaddress.ip_address(a[4][0]).is_unspecified
                or ipaddress.ip_address(a[4][0]).is_multicast
            )
            and not repo.fixture
            for a in addresses
        ):
            raise ModelFailure("source_repository")

    def environment(self, repo=None):
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_LFS_SKIP_SMUDGE": "1",
        }
        if repo and repo.ca_file:
            env["GIT_SSL_CAINFO"] = repo.ca_file
        if repo and repo.credential_file:
            env["ITO_GIT_CREDENTIAL_FILE"] = repo.credential_file
            env["GIT_ASKPASS"] = str(Path(__file__).with_name("git_askpass.py"))
        return env

    async def command(self, arguments, *, repo=None, watch=None, output_limit=READ_BYTES):
        options = [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "credential.helper=",
            "-c",
            "protocol.allow=never",
            "-c",
            "protocol.https.allow=always",
            "-c",
            "http.followRedirects=false",
            "-c",
            "http.sslVerify=true",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "maintenance.auto=false",
            "-c",
            "gc.auto=0",
            "-c",
            "fetch.recurseSubmodules=false",
        ]
        process = await asyncio.create_subprocess_exec(
            *options,
            *arguments,
            env=self.environment(repo),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )

        def directory_size():
            size = 0
            for path in watch.rglob("*"):
                try:
                    entry = path.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(entry.st_mode):
                    size += entry.st_size
            return size

        async def monitor():
            while process.returncode is None:
                if watch:
                    size = await asyncio.to_thread(directory_size)
                    if size > GIT_BYTES:
                        raise ModelFailure("source_size")
                await asyncio.sleep(0.05)

        guard = asyncio.create_task(monitor())

        async def read_output():
            chunks, size = [], 0
            while chunk := await process.stdout.read(min(65536, output_limit + 1 - size)):
                chunks.append(chunk)
                size += len(chunk)
                if size > output_limit:
                    break
            return b"".join(chunks)

        reading = asyncio.create_task(read_output())
        try:
            async with asyncio.timeout(60):
                done, _ = await asyncio.wait([guard, reading], return_when=asyncio.FIRST_COMPLETED)
                if guard in done:
                    await guard
                output = await reading
                if len(output) > output_limit:
                    raise ModelFailure("source_size")
                await process.wait()
                if guard.done():
                    await guard
                if process.returncode:
                    raise ModelFailure("source_git_unavailable")
                return output
        finally:
            for task in (guard, reading):
                task.cancel()
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await asyncio.gather(guard, reading, return_exceptions=True)
            await process.wait()

    async def acquire(self, repo, destination, ref="HEAD", base=None, path=""):
        path = safe_path(path)
        if path and not repo.accepts(path):
            raise ModelFailure("source_path")
        await self.network(repo)
        await self.command(["init", "--bare", str(destination)])
        shas = []
        for selected in [ref, *([base] if base else [])]:
            await self.command(
                [
                    f"--git-dir={destination}",
                    "fetch",
                    "--no-tags",
                    "--no-recurse-submodules",
                    repo.url,
                    safe_ref(selected),
                ],
                repo=repo,
                watch=destination,
            )
            raw = await self.command(
                [
                    f"--git-dir={destination}",
                    "rev-parse",
                    "--verify",
                    "--end-of-options",
                    "FETCH_HEAD^{commit}",
                ]
            )
            sha = raw.decode().strip()
            if not re.fullmatch(r"[0-9a-f]{40,64}", sha):
                raise ModelFailure("source_ref")
            shas.append(sha)
        if sum(p.stat().st_size for p in destination.rglob("*") if p.is_file()) > GIT_BYTES:
            raise ModelFailure("source_size")
        return {
            "sha": shas[0],
            "base": shas[1] if base else None,
            "path": path,
            "repo": repo.alias,
            "url": repo.url,
            "allowed_paths": list(repo.paths),
        }

    async def permitted(self, repo):
        await self.network(repo)
        auth = None
        if repo.credential_file:
            credential = json.loads(await asyncio.to_thread(Path(repo.credential_file).read_text))
            auth = (credential["username"], credential["password"])
        import ssl

        context = ssl.create_default_context(cafile=repo.ca_file or None)
        try:
            async with httpx.AsyncClient(
                verify=context, trust_env=False, follow_redirects=False, timeout=10
            ) as client:
                async with client.stream(
                    "GET", repo.url + "/info/refs", params={"service": "git-upload-pack"}, auth=auth
                ) as response:
                    if response.status_code in {401, 403, 404}:
                        raise ModelFailure("source_git_revoked")
                    if response.status_code != 200:
                        raise ModelFailure("source_git_unavailable")
        except httpx.HTTPError:
            raise ModelFailure("source_git_unavailable") from None
        await self.command(["ls-remote", "--exit-code", repo.url, "HEAD"], repo=repo)

    async def entries(self, directory, repo, sha, prefix=""):
        if not re.fullmatch(r"[0-9a-f]{40,64}", sha):
            raise ModelFailure("source_ref")
        output = await self.command(
            [f"--git-dir={directory}", "ls-tree", "-r", "-z", "-l", sha, "--", safe_path(prefix)]
            if prefix
            else [f"--git-dir={directory}", "ls-tree", "-r", "-z", "-l", sha]
        )
        entries = []
        for line in output.split(b"\0"):
            if not line:
                continue
            try:
                info, name = line.split(b"\t", 1)
                mode, kind, oid, size = info.decode().split()
                path = name.decode("utf-8")
                if repo.accepts(path):
                    entries.append(
                        {
                            "path": path,
                            "mode": mode,
                            "type": kind,
                            "oid": oid,
                            "size": int(size) if size != "-" else 0,
                        }
                    )
            except (UnicodeError, ValueError):
                raise ModelFailure("source_path") from None
        return entries

    async def blob(self, directory, entry):
        if entry["mode"] not in {"100644", "100755"} or entry["type"] != "blob":
            raise ModelFailure("source_unread")
        limit = 10 * TEXT_BYTES if entry["path"].lower().endswith(".pdf") else TEXT_BYTES
        if entry["size"] > limit:
            raise ModelFailure("source_size")
        output = await self.command(
            [f"--git-dir={directory}", "cat-file", "blob", entry["oid"]], output_limit=limit
        )
        if output.startswith(b"version https://git-lfs.github.com/spec/v1"):
            raise ModelFailure("source_unread")
        if not entry["path"].lower().endswith(".pdf"):
            try:
                if b"\0" in output:
                    raise UnicodeError
                output.decode("utf-8")
            except UnicodeError:
                raise ModelFailure("source_unread") from None
        return output

    async def diff(self, directory, metadata, path):
        if not metadata.get("base"):
            raise ModelFailure("source_comparison")
        return await self.command(
            [
                f"--git-dir={directory}",
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--unified=3",
                metadata["base"],
                metadata["sha"],
                "--",
                safe_path(path),
            ]
        )
