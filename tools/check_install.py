"""Exercise a new Docker install and recreate it with the same temporary volume.

Run from the checkout root with python3 -m tools.check_install on a local
Linux amd64 Docker host. No live account, routing token or user .env is used.
"""

import hashlib
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

import setup_env
import start


def verify_install(folder):
    files = (
        ".dockerignore",
        "Dockerfile.production",
        "compose.production.yaml",
        "requirements.txt",
        "requirements-media.txt",
        "setup_env.py",
        "start.py",
    )
    for name in files:
        shutil.copyfile(start.ROOT / name, folder / name)
    for name in ("gateway", "tools"):
        shutil.copytree(
            start.ROOT / name,
            folder / name,
            ignore=shutil.ignore_patterns("__pycache__", ".*", "*.key", "*.pem", "*.db*"),
        )

    def run(*command):
        # Never log a Compose dump or an environment file.
        result = subprocess.run(command, cwd=folder, env=start.docker_env(), check=False)
        if result.returncode:
            raise RuntimeError("Check the preceding step and Docker's available space.")

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    origin = start.local_origin(port)
    thread = str(uuid4())
    target = hashlib.sha256(thread.encode()).hexdigest()[:8]
    settings = setup_env.production_settings(thread)
    settings["MAGPIEX_HOST_PORT"] = str(port)
    # This private file and all volumes belong only to this random project.
    previous = Path.cwd()
    try:
        os.chdir(folder)
        start.check_docker()
        setup_env.write_config(origin, settings)
    finally:
        os.chdir(previous)
    env_path = folder / ".env"
    original = env_path.read_bytes()
    private = dict(line.split("=", 1) for line in original.decode().splitlines())
    key = private["ADMIN_KEY"]

    def get(path, status=200, *, admin=True, page=origin):
        client = http.client.HTTPConnection("127.0.0.1", port, timeout=6)
        try:
            headers = {"Origin": page, "Authorization": "Bearer " + key} if admin else {}
            client.request("GET", path, headers=headers)
            response = client.getresponse()
            body = response.read()
            if response.status != status:
                raise RuntimeError(f"Unexpected HTTP status {response.status} for {path}")
            if any(value.encode() in body for value in (key, thread, private["DATA_KEY"])):
                raise RuntimeError("Private configuration echoed in an HTTP response")
            if status == 200 and response.getheader("Cache-Control") != "no-store":
                raise RuntimeError("Expected non-cacheable responses")
            return json.loads(body)
        finally:
            client.close()

    cli = [sys.executable, "start.py"]
    compose = ["docker", "compose", "--env-file", ".env", "-f", "compose.production.yaml"]
    run(*cli, "doctor", "--port", str(port))
    try:
        for attempt in range(2):
            run(*cli, "connect")
            if get("/health", admin=False) != {"ok": True, "mode": "live"}:
                raise RuntimeError("Unexpected service mode")
            get("/api/status", 401, admin=False)
            get("/api/status", 403, page="https://other.invalid")
            state = get("/api/status")
            cloud = state["cloud"]
            if (
                not cloud["production"]
                or not cloud["natural"]
                or cloud["direct_tasks"]
                or state["bound"]
                or cloud["target"] != target
                or get("/api/cloud/login")["state"] != "signed_out"
                or env_path.read_bytes() != original
            ):
                raise RuntimeError("Unexpected login, binding, target or configuration")
            print(f"Isolated install pass {attempt + 1} OK", flush=True)
            run(*cli, "connect", "--stop")
            if not attempt:
                run(*compose, "rm", "-f", "gateway")
    finally:
        run(*compose, "down", "--volumes", "--rmi", "local")


def main():
    if not sys.platform.startswith("linux"):
        raise SystemExit("This smoke check requires Linux amd64.")
    # A random tempfile suffix can end in "_". Compose appends "-gateway",
    # which would make the generated image name invalid. Use a hex-only ID.
    with tempfile.TemporaryDirectory() as parent:
        folder = Path(parent) / ("magpiex" + uuid4().hex)
        folder.mkdir(mode=0o700)
        verify_install(folder)


if __name__ == "__main__":
    main()
