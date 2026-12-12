import base64
import functools
import http.server
import json
import os
import ssl
import subprocess
import threading
from contextlib import contextmanager


def command(*args, cwd=None):
    env = os.environ | {
        "GIT_AUTHOR_DATE": "2026-11-15T00:00:00Z",
        "GIT_COMMITTER_DATE": "2026-11-15T00:00:00Z",
    }
    return (
        subprocess.run(args, cwd=cwd, env=env, check=True, capture_output=True)
        .stdout.decode()
        .strip()
    )


@contextmanager
def git_fixture(root, *, private=False, host="localhost", listen="127.0.0.1", testing=True):
    from tests.support.documents import text_pdf

    root.mkdir(parents=True, exist_ok=True)
    work = root / "work"
    command("git", "init", "-b", "main", str(work))
    (work / "design.md").write_text("# Design\nRetry limit: 3. Timeout: 30 seconds.\n")
    (work / "plan.pdf").write_bytes(text_pdf())
    (work / "large.bin").write_bytes(b"\0binary")
    (work / "lfs.txt").write_text("version https://git-lfs.github.com/spec/v1\noid sha256:abc\n")
    (work / "linked").symlink_to("/etc/passwd")
    command("git", "add", ".", cwd=work)
    commit_args = ("git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid")
    command(*commit_args, "commit", "-m", "synthetic base", cwd=work)
    base = command("git", "rev-parse", "HEAD", cwd=work)
    (work / "design.md").write_text("# Design\nRetry limit: 5. Timeout: 30 seconds.\n")
    command("git", "add", ".", cwd=work)
    command(*commit_args, "commit", "-m", "synthetic update", cwd=work)
    head = command("git", "rev-parse", "HEAD", cwd=work)
    bare = root / "repo.git"
    command("git", "clone", "--bare", str(work), str(bare))
    command("git", f"--git-dir={bare}", "update-server-info")
    # An external diff from a target must never be invoked.
    command("git", f"--git-dir={bare}", "config", "diff.external", "/invalid/must-not-run")
    cert, key = root / "cert.pem", root / "key.pem"
    command(
        "openssl",
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-days",
        "2",
        "-subj",
        "/CN=" + host,
        "-addext",
        "subjectAltName=DNS:" + host,
        "-keyout",
        str(key),
        "-out",
        str(cert),
    )

    class Handler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            expected = "Basic " + base64.b64encode(b"fixture:synthetic-only").decode()
            if private and self.headers.get("Authorization") != expected:
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="fixture"')
                self.end_headers()
                return
            super().do_GET()

    server = http.server.ThreadingHTTPServer(
        (listen, 0), functools.partial(Handler, directory=str(root))
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    credential = root / "credential.json"
    credential.write_text(json.dumps({"username": "fixture", "password": "synthetic-only"}))
    credential.chmod(0o600)
    configuration = root / "repositories.json"
    url = f"https://{host}:{server.server_port}/repo.git"
    configuration.write_text(
        json.dumps(
            [
                {
                    "alias": "fixture",
                    "url": url,
                    "ca_file": str(cert),
                    "fixture": testing,
                    "credential_file": str(credential) if private else "",
                }
            ]
        )
    )
    try:
        yield {"config": configuration, "url": url, "base": base, "sha": head, "bare": bare}
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
