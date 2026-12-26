"""Generate a private Compose .env in the current directory using only the stdlib."""

import argparse
import base64
import os
import re
import secrets
import struct
from pathlib import Path
from uuid import UUID

LOCAL = "http://127.0.0.1:3000"
LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"


def static_linux_binary(path: Path) -> bool:
    """Reject wrappers and ELF binaries requiring a host loader. Never execute the file."""
    with path.open("rb") as stream:
        header = stream.read(64)
        if len(header) != 64 or not header.startswith(b"\x7fELF\x02\x01\x01"):
            return False
        kind, machine = struct.unpack_from("<HH", header, 16)
        if kind not in (2, 3) or machine not in (62, 183):  # x86-64 or AArch64 executable / PIE
            return False
        offset = struct.unpack_from("<Q", header, 32)[0]
        size, count = struct.unpack_from("<HH", header, 54)
        if size != 56 or not 1 <= count <= 512 or offset + size * count > os.fstat(stream.fileno()).st_size:
            return False
        stream.seek(offset)
        headers = stream.read(size * count)
        if len(headers) != size * count:
            return False
        types = {struct.unpack_from("<I", headers, i * size)[0] for i in range(count)}
        return 1 in types and 3 not in types  # PT_LOAD with no PT_INTERP


def cloud_target(thread: str) -> str:
    try:
        target = str(UUID(thread))
    except ValueError:
        target = ""
    if not target or target != thread.lower():
        raise ValueError("请提供带连字符的云端会话 UUID。")
    return target


def cloud_config(thread: str, binary: str) -> dict:
    if not thread or not binary:
        raise ValueError("请同时提供 --cloud-thread 和 --codex-bin。")
    target = cloud_target(thread)
    path = Path(binary)
    if not path.is_absolute():
        raise ValueError("--codex-bin 需要本机绝对路径。")
    try:
        path = path.resolve(strict=True)
        if not path.is_file() or not os.access(path, os.X_OK) or not static_linux_binary(path):
            raise ValueError("请提供可信、可执行的静态 Linux Codex 二进制文件，不能使用脚本或包装器。")
    except (OSError, RuntimeError):
        raise ValueError("无法读取 Codex 二进制文件，请检查路径和权限。") from None
    source = str(path)
    if not source.isprintable() or any(c in source for c in "'\\$"):
        raise ValueError("Codex 文件路径含不支持的字符。")
    return {
        "AGENTS": "codex",
        "CODEX_HOST_BIN": f"'{source}'",
        "CODEX_CLOUD_THREAD_ID": target,
        "CODEX_CLOUD_MODE": "review",
    }


def validated_origin(value: str) -> str:
    """Allow only a bare HTTPS DNS origin, with an optional TCP port."""
    match = re.fullmatch(
        rf"https://((?:{LABEL}\.)+[a-z][a-z0-9-]{{0,61}}[a-z0-9])(?::([0-9]{{1,5}}))?/?",
        value.lower(),
    )
    if not match or len(match[1]) > 253:
        raise ValueError("请提供 HTTPS 域名，不含路径、账号、查询参数或片段。")
    port = int(match[2] or 443)
    if not 1 <= port <= 65535:
        raise ValueError("端口须在 1 到 65535 之间。")
    return "https://" + match[1] + (f":{port}" if port != 443 else "")


def production_settings(target):
    return {
        "AGENTS": "codex",
        "CODEX_CLOUD_THREAD_ID": target,
        "CODEX_CLOUD_MODE": "auto",
        "CODEX_CLOUD_NATURAL": "1",
        "STATE_DIR": "/var/data/gateway",
    }


def write_config(origin, cloud, *, demo=False):
    config = {
        "GATEWAY_MODE": "demo" if demo else "live",
        "PUBLIC_URL": origin,
        "ADMIN_KEY": secrets.token_urlsafe(32),
        "DATA_KEY": base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii"),
        "AGENTS": "codex,research",
        "STATE_DIR": "/app/state",
        "CALLBACK_HOSTS": "chatgpt.com,*.chatgpt.com,openai.com,*.openai.com",
        **cloud,
    }
    fd = os.open(".env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        for name, value in config.items():
            stream.write(f"{name}={value}\n")


def main():
    parser = argparse.ArgumentParser(description="首次部署时创建 .env，已有文件会保留。")
    parser.add_argument("url", nargs="?", help="正式环境的 HTTPS 根地址")
    parser.add_argument("--demo", action="store_true", help="使用演示模式，默认仅本机访问")
    parser.add_argument("--cloud-thread", help="仅本机使用的现有 Codex 云端会话 UUID")
    parser.add_argument("--production-thread", help="独立正式版镜像使用的现有 Codex 云端会话 UUID")
    parser.add_argument("--codex-bin", help="可信的静态 Linux Codex 二进制文件绝对路径")
    args = parser.parse_args()
    cloud = {}
    if args.production_thread is not None:
        if args.demo or any(arg is not None for arg in (args.url, args.cloud_thread, args.codex_bin)):
            parser.error("--production-thread 需单独使用。")
        try:
            target = cloud_target(args.production_thread)
        except ValueError as error:
            parser.error(str(error))
        origin = LOCAL
        cloud = production_settings(target)
    elif args.cloud_thread is not None or args.codex_bin is not None:
        if args.demo or args.url is not None:
            parser.error("云端会话桥接仅允许本机访问，请勿同时指定 --demo 或网址。")
        try:
            cloud = cloud_config(args.cloud_thread, args.codex_bin)
        except ValueError as error:
            parser.error(str(error))
        origin = LOCAL
    elif args.demo and args.url in (None, LOCAL, LOCAL + "/"):
        origin = LOCAL
    elif args.url:
        try:
            origin = validated_origin(args.url)
        except ValueError as error:
            parser.error(str(error))
    else:
        parser.error("请指定 HTTPS 地址，或用 --demo 在本机演示。")

    try:
        write_config(origin, cloud, demo=args.demo)
    except FileExistsError:
        parser.error(".env 已存在，未覆盖。请保留原有 DATA_KEY，避免已存数据无法解密。")
    except OSError:
        parser.error("写入 .env 失败，请检查文件权限和可用空间。")
    print("已生成 .env。请妥善保管和备份，勿将管理员密钥和数据密钥发到聊天中。")


if __name__ == "__main__":
    main()
