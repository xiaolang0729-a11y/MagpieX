"""Local quick start. Demo is the default. Live credentials stay on this host."""

import argparse
import getpass
import hashlib
import http.client
import json
import os
import re
import stat
import subprocess
import sys
import warnings
from pathlib import Path

from setup_env import cloud_target, production_settings, write_config

ROOT = Path(__file__).resolve().parent
DEMO = "http://127.0.0.1:3001/"
COMPOSE = ["docker", "compose"]


class SetupError(Exception):
    pass


def docker_env():
    # Never select another project's env file, credentials, session or volumes.
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("COMPOSE_", "CODEX_"))
        and key
        not in {
            "DATA_KEY",
            "ADMIN_KEY",
            "MAGPIEX_AV_PAIR",
            "MAGPIEX_OWNER_TURNS",
            "MAGPIEX_HOST_PORT",
            "PUBLIC_URL",
        }
    }


def inspect_docker(command, hint):
    try:
        result = subprocess.run(command, capture_output=True, env=docker_env(), timeout=15, check=True)
    except (OSError, subprocess.SubprocessError):
        raise SetupError(hint) from None
    # Docker diagnostics may include user settings and remote addresses.
    return result.stdout.decode("utf-8", "replace").strip()


def check_docker():
    hint = "请安装 Docker 和 Docker Compose v2.20 或更新版，运行 docker compose version 验证。"
    endpoint = inspect_docker(
        ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], hint
    )
    if not endpoint.startswith(("unix://", "npipe://")):
        raise SetupError("请切换到本机 Docker 上下文。远程引擎无法安全验证本机管理页。")
    version = inspect_docker([*COMPOSE, "--env-file", os.devnull, "version", "--short"], hint)
    parts = re.match(r"^v?(\d+)\.(\d+)(?:\.|$)", version)
    if not parts or tuple(map(int, parts.groups())) < (2, 20):
        raise SetupError(hint)
    engine = inspect_docker(
        ["docker", "version", "--format", "{{.Server.Os}}/{{.Server.Arch}}"],
        "请先启动本机 Docker 并检查当前用户的访问权限。",
    )
    if not engine.startswith("linux/"):
        raise SetupError("请将 Docker 切换到 Linux 容器模式。")
    return engine


def check_private_file(path):
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)
        or info.st_uid != os.geteuid()
    ):
        raise SetupError("请检查 .env 的所有者和权限。使用本人独占、权限为 0600 或 0400 的普通文件。")


def check_host(live):
    if live and sys.platform != "linux":
        raise SetupError("正式服务请在可信 Linux amd64 主机运行。体验演示请用 python3 start.py demo。")
    engine = check_docker()
    if live and engine != "linux/amd64":
        raise SetupError("正式镜像需要 Linux amd64 引擎。体验演示请用 python3 start.py demo。")
    print("✓ Docker 引擎可用，Compose 版本符合要求。")
    if live:
        try:
            check_private_file(Path(".env"))
        except FileNotFoundError:
            # Compose normalizes the folder, then appends "-gateway" to name
            # the image. Check new installs only. Never rename a volume.
            project = re.sub(r"[^a-z0-9_-]", "", ROOT.name.lower()).lstrip("_-")
            image = project + "-gateway"
            if not project or not re.fullmatch(r"[a-z0-9]+(?:(?:_{1,2}|-+)[a-z0-9]+)*", image):
                raise SetupError(
                    "目录名无法生成有效的 Docker 镜像名。首次安装请将源码解压到独立的 MagpieX 目录，"
                    "不要重命名已有部署或移动数据卷。"
                )
            print("· 首次连接会在本目录创建私有 .env。若要恢复旧服务，请先还原原配置和数据卷。")
        else:
            print("✓ 已有 .env 文件权限符合要求。")


def host_port(value):
    if not re.fullmatch(r"[1-9][0-9]{3,4}", value) or not 1024 <= int(value) <= 65535:
        raise SetupError("本机端口须为 1024 至 65535 之间的十进制整数。")
    return int(value)


def local_origin(port):
    return f"http://127.0.0.1:{port}"


def check_port(live, *, port=None, required=False):
    """Probe only the local health route, with no proxies, credentials or redirects."""
    port = port or (3000 if live else 3001)
    expected = "live" if live else "demo"
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        client.request("GET", "/health")
        response = client.getresponse()
        body = response.read(513) if response.status == 200 else b""
        if body and len(body) <= 512:
            data = json.loads(body)
            if isinstance(data, dict) and data.get("ok") is True and data.get("mode") == expected:
                print(f"✓ 本机端口 {port} 网关健康检查通过（{expected}）。")
                return
    except ConnectionRefusedError:
        if not required:
            print(f"✓ 本机端口 {port} 尚未监听。")
            return
    except (OSError, ValueError, http.client.HTTPException):
        pass
    finally:
        client.close()
    hint = ""
    if live and not required and not Path(".env").exists():
        hint = "首次接入可换用空闲端口，例如 python3 start.py connect --port 3100。"
    raise SetupError(
        f"本机端口 {port} 未返回预期的网关状态。检查端口占用和 Docker 容器健康状态，"
        "保留配置与数据卷，切勿向未经核实的服务输入密钥。" + hint
    )


def live_config(requested_port=None, *, stopping=False):
    path = Path(".env")
    first_run = not path.is_symlink() and not path.exists()
    if first_run:
        if stopping:
            raise SetupError("此目录没有正式版配置。")
        port = requested_port or 3000
        check_port(True, port=port)
        if not sys.stdin.isatty():
            raise SetupError("首次接入需要在私人终端交互输入云端会话 UUID。")
        print("在目标 Codex 工作区的私有终端查看 CODEX_THREAD_ID，或从支持会话编号的客户端复制。")
        print("请勿使用聊天链接或八位指纹，也不要把完整编号发到聊天中。")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                raw = getpass.getpass("输入已有 Codex 云端会话完整 UUID（输入时隐藏） ")
            except getpass.GetPassWarning:
                raise SetupError("当前终端无法隐藏输入，请换用私人交互终端。") from None
        target = cloud_target(raw.strip())
        settings = production_settings(target)
        if port != 3000:
            settings["MAGPIEX_HOST_PORT"] = str(port)
        write_config(local_origin(port), settings)
        print("已创建独立的 .env，请私下备份此文件和数据卷。")
    check_private_file(path)
    settings = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if key.startswith(("COMPOSE_", "DOCKER_", "BUILDKIT_", "BUILDX_")):
            raise SetupError("请使用独立的正式版 .env。请勿将 Docker 或 Compose 设置写入网关配置。")
        if not sep or key in settings or not key.isidentifier() or "$" in value:
            raise SetupError("请检查 .env，使用每行一项的 KEY=value 格式，避免重复或变量替换。")
        settings[key] = value
    if (
        settings.get("GATEWAY_MODE") != "live"
        or "CODEX_HOST_BIN" in settings
        or not all(settings.get(name) for name in ("ADMIN_KEY", "DATA_KEY", "CODEX_CLOUD_THREAD_ID"))
    ):
        raise SetupError("已有配置属于其他模式或配置不完整。保留原文件，使用独立目录接入。")
    port = host_port(settings.get("MAGPIEX_HOST_PORT", "3000"))
    if requested_port is not None and requested_port != port:
        raise SetupError("此目录已有配置，不会更改原端口。请去掉 --port，或在独立目录首次接入。")
    origin = settings.get("PUBLIC_URL") or local_origin(3000)
    if origin != local_origin(port) and not origin.startswith("https://"):
        raise SetupError("请核对原配置，管理页地址必须与本机端口一致或使用自己的 HTTPS 域名。")
    target = cloud_target(settings["CODEX_CLOUD_THREAD_ID"])
    if not first_run and not stopping:
        check_port(True, port=port)
    print("会话指纹", hashlib.sha256(target.encode()).hexdigest()[:8])
    return port, origin != local_origin(port)


def main():
    parser = argparse.ArgumentParser(description="MagpieX 本机启动和环境检查。默认启动无账号演示。")
    parser.add_argument(
        "mode",
        nargs="?",
        choices=["demo", "connect", "doctor"],
        default="demo",
        help="demo 本机演示（默认） / connect 连接微信 / doctor 只读检查本机环境",
    )
    parser.add_argument("--stop", action="store_true", help="停止所选服务，保留配置和数据卷")
    parser.add_argument("--demo", action="store_true", help="仅用于 doctor，检查演示环境")
    parser.add_argument("--port", type=host_port, help="检查本机端口或在首次正式接入时选择端口，默认 3000")
    args = parser.parse_args()
    if args.mode == "doctor" and args.stop:
        parser.error("doctor 只读检查，不会停止服务。")
    if args.mode != "doctor" and args.demo:
        parser.error("--demo 仅用于 doctor。启动演示请用 python3 start.py demo。")
    os.chdir(ROOT)
    doctor = args.mode == "doctor"
    live = not args.demo if doctor else args.mode == "connect"
    if args.port and not live:
        parser.error("--port 仅用于正式接入检查或首次接入，演示使用 3001 端口。")
    check_host(live)
    if doctor:
        # Check the requested port without reading any contents of a private configuration.
        mode = "connect" if live else "demo"
        if live and Path(".env").exists():
            if not args.port:
                print("未读取 .env 内容。将检查默认端口 3000，若使用自定义端口，请加 --port 指定。")
        elif args.port:
            mode += f" --port {args.port}"
        check_port(live, port=args.port)
        print(f"本机检查通过，未验证账号或微信收发。启动请运行 python3 start.py {mode}")
        return
    if live:
        port, custom = live_config(args.port, stopping=args.stop)
    else:
        port = 3001
        if not args.stop:
            check_port(False, port=port)
    file = "compose.production.yaml" if live else "compose.demo.yaml"
    action = ["stop"] if args.stop else ["up", "--build", "-d", "--wait", "--wait-timeout", "120"]
    envfile = ".env" if live else os.devnull
    cmd = [*COMPOSE, "--env-file", envfile, "-f", file, *action]
    if subprocess.run(cmd, env=docker_env(), check=False).returncode:
        raise SetupError("启动或停止失败。检查 Docker、依赖下载和端口占用，保留已有的配置与数据卷。")
    if args.stop:
        print("已停止。数据卷保留。")
        return
    check_port(live, required=True, port=port)
    if live:
        print("打开自己的 HTTPS 管理页。" if custom else f"管理页 {local_origin(port)}/")
        print("1. 在本机私下打开 .env，用 ADMIN_KEY 等号后的值登录管理页，核对会话指纹。")
        print("2. 在管理页授权 Codex，再扫微信二维码。只让一个实例监听同一微信。")
        print("3. 私聊发送「只回复 5831」并核对两端。停止服务请用 python3 start.py connect --stop")
    else:
        print("演示页", DEMO, "在「路由模拟」点击「模拟发送」。不连接真实账号。")
        print("停止演示请用 python3 start.py demo --stop")


if __name__ == "__main__":
    try:
        main()
    except (SetupError, ValueError) as exc:
        sys.exit(
            str(exc) if isinstance(exc, SetupError) or type(exc) is ValueError else "配置文本格式有误。"
        )
    except (OSError, KeyboardInterrupt, EOFError):
        sys.exit("未完成启动。请检查当前目录的权限和配置。")
