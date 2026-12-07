"""[INPUT]: macOS 网络服务顺序、物理接口和 DHCP 信息。
[OUTPUT]: 独立连接使用的物理接口和真实 DNS；拒绝使用 TUN/Fake-IP。
[POS]: 只读网络发现，不改变系统路由、代理或 DNS。
[PROTOCOL]: 变更时更新此头部，然后检查 AGENTS.md
"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
import subprocess
import sys

from soota.errors import SourceError


def command(argv: list[str]) -> str:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=5, check=False).stdout
    except (OSError, subprocess.TimeoutExpired):
        raise SourceError("无法读取物理网络配置；未回退到 VPN/TUN。") from None


def physical_network() -> tuple[str, str]:
    if sys.platform != "darwin":
        raise SourceError("独立读取本机代理节点当前仅支持 macOS。")
    override = os.environ.get("SOOTA_PROXY_INTERFACE")
    candidates = (
        [override]
        if override
        else re.findall(r"Device: (en\d+)\)", command(["/usr/sbin/networksetup", "-listnetworkserviceorder"]))
    )
    interface = ""
    for name in dict.fromkeys(candidates):
        if not isinstance(name, str) or not re.fullmatch(r"en\d+", name):
            continue
        if name in {n for _, n in socket.if_nameindex()} and command(["/usr/sbin/ipconfig", "getifaddr", name]).strip():
            interface = name
            break
    if not interface:
        raise SourceError("未找到可用的物理网卡；未回退到 VPN/TUN。", details={"reason": "physical_interface_missing"})
    dns = os.environ.get("SOOTA_PROXY_DNS", "")
    if not dns:
        packet = command(["/usr/sbin/ipconfig", "getpacket", interface])
        match = re.search(r"domain_name_server[^\n]*\{([^}]+)\}", packet)
        dns = match[1].split(",")[0].strip() if match else ""
    try:
        address = ipaddress.ip_address(dns)
        if (
            address.is_loopback
            or address.is_unspecified
            or address.version != 4
            or address in ipaddress.ip_network("198.18.0.0/15")
        ):
            raise ValueError("not physical DNS")
    except ValueError:
        raise SourceError("未取得物理网络 DNS；可通过 SOOTA_PROXY_DNS 指定真实 IPv4 DNS，未使用 Fake-IP。") from None
    return interface, dns
