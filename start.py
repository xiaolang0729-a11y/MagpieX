"""Local quick start. Demo is the default. Live credentials stay on this host."""

import argparse
import getpass
import hashlib
import os
import stat
import subprocess
import sys
from pathlib import Path

from setup_env import LOCAL, cloud_target, production_settings, write_config

ROOT = Path(__file__).resolve().parent
DEMO = "http://127.0.0.1:3001/"
COMPOSE = ["docker", "compose"]


class SetupError(Exception):
    pass


def check_docker():
    for command, hint in (
        ([*COMPOSE, "version"], "请安装 Docker 和 Docker Compose v2.20 或更新版。"),
        (["docker", "info"], "请先启动本机 Docker 并检查当前用户的访问权限。"),
    ):
        try:
            subprocess.run(command, capture_output=True, timeout=15, check=True)
        except (OSError, subprocess.SubprocessError):
            raise SetupError(hint) from None


def live_config():
    path = Path(".env")
    if not path.is_symlink() and not path.exists():
        if not sys.stdin.isatty():
            raise SetupError("首次接入需要在私人终端交互输入云端会话 UUID。")
        raw = getpass.getpass("输入已有 Codex 云端会话完整 UUID（输入时隐藏） ")
        target = cloud_target(raw.strip())
        write_config(LOCAL, production_settings(target))
        print("已创建独立的 .env，请私下备份此文件和数据卷。")
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_mode & 0o077
        or info.st_uid != os.geteuid()
    ):
        raise SetupError("请检查 .env 的所有者和权限。使用本人独占、权限为 0600 的普通文件。")
    settings = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep or key in settings or not key.isidentifier() or "$" in value:
            raise SetupError("请检查 .env，使用每行一项的 KEY=value 格式，避免重复或变量替换。")
        settings[key] = value
    if settings.get("GATEWAY_MODE") != "live" or not all(
        settings.get(name) for name in ("ADMIN_KEY", "DATA_KEY", "CODEX_CLOUD_THREAD_ID")
    ):
        raise SetupError("已有配置属于其他模式或配置不完整。保留原文件，使用独立目录接入。")
    target = cloud_target(settings["CODEX_CLOUD_THREAD_ID"])
    print("会话指纹", hashlib.sha256(target.encode()).hexdigest()[:8])
    return settings.get("PUBLIC_URL", LOCAL) != LOCAL


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", nargs="?", choices=["demo", "connect"], default="demo")
    parser.add_argument(
        "--stop", action="store_true", help="Stop the selected instance, preserving volumes"
    )
    args = parser.parse_args()
    os.chdir(ROOT)
    live = args.mode == "connect"
    if live and sys.platform != "linux":
        raise SetupError("正式服务请在可信 Linux amd64 主机运行。体验演示请用 python3 start.py demo。")
    check_docker()
    custom = False
    if live:
        if args.stop and not Path(".env").is_file():
            raise SetupError("此目录没有正式版配置。")
        custom = live_config()
    file = "compose.production.yaml" if live else "compose.demo.yaml"
    action = ["stop"] if args.stop else ["up", "--build", "-d", "--wait", "--wait-timeout", "120"]
    # A previous shell or another project must not select credentials or a different session.
    env = os.environ.copy()
    for name in (
        "DATA_KEY",
        "ADMIN_KEY",
        "CODEX_CLOUD_THREAD_ID",
        "MAGPIEX_AV_PAIR",
        "PUBLIC_URL",
        "CODEX_CLOUD_MODE",
        "COMPOSE_FILE",
        "COMPOSE_ENV_FILES",
        "COMPOSE_PROJECT_NAME",
    ):
        env.pop(name, None)
    envfile = ".env" if live else os.devnull
    cmd = [*COMPOSE, "--env-file", envfile, "-f", file, *action]
    if subprocess.run(cmd, env=env, check=False).returncode:
        raise SetupError("启动或停止失败。检查 Docker、依赖下载和端口占用，保留已有的配置与数据卷。")
    if args.stop:
        print("已停止。数据卷保留。")
    elif live:
        print("打开自己的 HTTPS 管理页。" if custom else f"管理页 {LOCAL}/")
        print("从本机 .env 取 ADMIN_KEY 登录，核对指纹，先授权 Codex，再扫微信二维码。")
        print("私聊发送「只回复 5831」并核对两端。停止服务请用 python3 start.py connect --stop")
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
