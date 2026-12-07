"""[INPUT]: 内存出站配置、物理网络和已安装的 sing-box。
[OUTPUT]: 本次调用专用的认证回环代理，结束后停止内核。
[POS]: 独立代理生命周期；不设置系统代理，不创建 TUN，不落盘远端认证。
[PROTOCOL]: 变更时更新此头部，然后检查 AGENTS.md
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from soota.errors import InputError, SourceError
from soota.proxy_sources.formats import outbounds
from soota.proxy_sources.network import physical_network
from soota.proxy_sources.shadowrocket import read_nodes


def binary() -> str | None:
    override = os.environ.get("SOOTA_SING_BOX_BINARY")
    if override:
        return shutil.which(override)
    found = shutil.which("sing-box")
    if found:
        return found
    return next(
        (
            str(path)
            for path in (Path("/opt/homebrew/bin/sing-box"), Path("/usr/local/bin/sing-box"))
            if path.is_file() and os.access(path, os.X_OK)
        ),
        None,
    )


@contextmanager
def endpoint(identity: str) -> Iterator[str]:
    executable = binary()
    if not executable:
        raise InputError("独立节点需要已安装的 sing-box；可通过 SOOTA_SING_BOX_BINARY 指定，未改用共享入口。")
    interface, dns = physical_network()
    nodes = read_nodes()
    try:
        routes = outbounds(identity, nodes, interface)
    except (ValueError, TypeError, KeyError):
        raise SourceError("节点参数或前置链暂不受支持，未忽略参数或回退到当前全局节点。") from None
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    password = secrets.token_urlsafe(24)
    config = {
        "log": {"disabled": True},
        "dns": {"servers": [{"type": "udp", "tag": "physical", "server": dns, "bind_interface": interface}]},
        "inbounds": [
            {
                "type": "mixed",
                "tag": "soota",
                "listen": "127.0.0.1",
                "listen_port": port,
                "users": [{"username": "soota", "password": password}],
                "set_system_proxy": False,
            }
        ],
        "outbounds": routes,
        "route": {"final": identity},
    }
    payload = json.dumps(config).encode()
    try:
        check = subprocess.run([executable, "check", "-c", "stdin"], input=payload, capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        raise SourceError("独立代理内核校验失败，未启动采集或显示配置。") from None
    if check.returncode:
        raise SourceError("当前 sing-box 不接受该节点配置；未显示认证或忽略参数。")
    process = None
    try:
        process = subprocess.Popen(
            [executable, "run", "-c", "stdin"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        assert process.stdin is not None
        process.stdin.write(payload)
        process.stdin.close()
        deadline = time.monotonic() + 6
        ready = False
        while process.poll() is None and time.monotonic() < deadline:
            with socket.socket() as client:
                client.settimeout(0.1)
                if client.connect_ex(("127.0.0.1", port)) == 0:
                    ready = True
                    break
            time.sleep(0.05)
        if not ready:
            from soota.proxy import ProxyFailure

            raise ProxyFailure("proxy_unavailable")
        yield f"http://soota:{password}@127.0.0.1:{port}"
    except OSError:
        raise SourceError("独立代理进程不可用，未显示认证或改动系统代理。") from None
    finally:
        if process is not None:
            if process.stdin is not None and not process.stdin.closed:
                with suppress(OSError):
                    process.stdin.close()
            if process.poll() is None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()
