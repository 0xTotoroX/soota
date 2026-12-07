"""[INPUT]: 只读节点参数及归档内的前置节点引用。
[OUTPUT]: sing-box 出站配置或明确的不支持原因。
[POS]: 协议转换边界，保留 TLS/前置链，不修改来源数据。
[PROTOCOL]: 变更时更新此头部，然后检查 AGENTS.md
"""

from __future__ import annotations

import ipaddress
import uuid
from typing import Any


def text(node: dict[str, Any], key: str, *, required: bool = False) -> str:
    value = node.get(key) or ""
    if not isinstance(value, str) or any(ord(c) < 32 for c in value) or required and not value:
        raise ValueError("节点参数不完整或含不支持的值")
    return value


def tls(node: dict[str, Any]) -> dict[str, Any]:
    value: dict[str, Any] = {"enabled": True, "insecure": node.get("allowInsecure") in (True, 1)}
    if text(node, "peer"):
        value["server_name"] = node["peer"]
    if text(node, "alpn"):
        value["alpn"] = [s.strip() for s in node["alpn"].split(",") if s.strip()]
    fingerprint = text(node, "tlsProfile").lower()
    if fingerprint and fingerprint != "none":
        value["utls"] = {"enabled": True, "fingerprint": fingerprint}
    return value


def convert(node: dict[str, Any]) -> dict[str, Any]:
    protocol = text(node, "type", required=True)
    server = text(node, "host", required=True)
    port = node.get("port")
    if isinstance(port, str) and port.isdecimal():
        port = int(port)
    if type(port) is not int or not 1 <= port <= 65535 or any(c in server for c in "/@?# "):
        raise ValueError("节点主机或端口无效")
    try:
        address = ipaddress.ip_address(server)
        if address in ipaddress.ip_network("198.18.0.0/15"):
            raise ValueError("节点使用 Fake-IP，不能作为独立入口")
    except ValueError:
        if server.startswith(("198.18.", "198.19.")):
            raise ValueError("节点使用 Fake-IP，不能作为独立入口") from None
    value: dict[str, Any] = {"server": server, "server_port": port}
    obfs = text(node, "obfs").lower()
    plugin = text(node, "plugin").lower()
    if node.get("h2") or node.get("mux") or plugin not in {"", "none"}:
        raise ValueError("暂未支持此节点的 H2、复用或外部插件参数")
    secret = text(node, "password", required=True)
    if protocol == "Trojan":
        if obfs not in {"", "none"}:
            raise ValueError("暂未支持此 Trojan 传输")
        value.update(type="trojan", password=secret, tls=tls(node))
    elif protocol == "Hysteria2":
        if obfs not in {"", "none", "salamander"}:
            raise ValueError("暂未支持此 Hysteria2 混淆")
        value.update(type="hysteria2", password=secret, tls=tls(node))
        if obfs == "salamander":
            value["obfs"] = {"type": "salamander", "password": text(node, "obfsParam", required=True)}
    elif protocol == "Shadowsocks":
        value.update(type="shadowsocks", method=text(node, "method", required=True), password=secret)
        if obfs in {"http", "tls"}:
            host = text(node, "obfsParam", required=True)
            if ";" in host or "=" in host:
                raise ValueError("混淆主机格式不受支持")
            value.update(plugin="obfs-local", plugin_opts=f"obfs={obfs};obfs-host={host}")
        elif obfs not in {"", "none"}:
            raise ValueError("暂未支持此 Shadowsocks 混淆")
    elif protocol == "VLESS":
        if obfs not in {"", "none"} or node.get("xtls", 0) not in (0, 2):
            raise ValueError("暂未支持此 VLESS 传输或 flow")
        value.update(type="vless", uuid=str(uuid.UUID(secret)))
        if node.get("tls") or text(node, "publicKey"):
            value["tls"] = tls(node)
        if node.get("xtls") == 2:
            value["flow"] = "xtls-rprx-vision"
        if text(node, "publicKey"):
            value["tls"]["reality"] = {
                "enabled": True,
                "public_key": node["publicKey"],
                "short_id": text(node, "shortId"),
            }
    elif protocol == "TUIC":
        value.update(
            type="tuic",
            uuid=str(uuid.UUID(text(node, "user", required=True))),
            password=secret,
            tls=tls(node),
            congestion_control=text(node, "proto") or "cubic",
        )
    else:
        raise ValueError("暂未支持此节点协议或传输")
    return value


def outbounds(identity: str, nodes: list[dict[str, Any]], interface: str) -> list[dict[str, Any]]:
    known = {n["uuid"]: n for n in nodes}
    result: dict[str, dict[str, Any]] = {}

    def visit(key: str, ancestors: set[str]) -> str:
        if key in ancestors or len(ancestors) >= 8 or key not in known:
            raise ValueError("前置节点缺失、循环或链路过长")
        if key in result:
            return key
        node = known[key]
        outbound = {**convert(node), "tag": key}
        chain = text(node, "chain")
        if chain:
            matches = [n for n in nodes if n["uuid"].lower() == chain.lower()]
            if not matches:
                matches = [n for n in nodes if n.get("title") == chain and n.get("data") == node.get("data")]
            if len(matches) != 1:
                raise ValueError("无法唯一核实前置节点，未猜测或忽略链路")
            outbound["detour"] = visit(matches[0]["uuid"], ancestors | {key})
        else:
            outbound.update(bind_interface=interface, domain_resolver={"server": "physical", "strategy": "ipv4_only"})
        result[key] = outbound
        return key

    visit(identity, set())
    return list(result.values())
