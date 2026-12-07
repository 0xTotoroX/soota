"""[INPUT]: 已授权的本机节点目录。
[OUTPUT]: 脱敏目录和稳定来源引用，不复制凭据到 Soota 设置。
[POS]: GUI/CLI 共用节点来源接口，运行连接由独立内核处理。
[PROTOCOL]: 变更时更新此头部，然后检查 AGENTS.md
"""

from __future__ import annotations

from typing import Any

from soota.errors import InputError
from soota.proxy_sources.formats import outbounds
from soota.proxy_sources.shadowrocket import read_nodes
from soota.proxy_sources.singbox import binary


def catalog() -> dict[str, Any]:
    nodes = read_nodes()
    rows = []
    for node in nodes:
        reason = ""
        try:
            outbounds(node["uuid"], nodes, "en0")
        except (ValueError, TypeError, KeyError):
            reason = "协议、传输参数或前置链暂不受支持"
        row: dict[str, Any] = {
            "id": node["uuid"],
            "label": str(node.get("title") or node["type"]),
            "protocol": str(node["type"]),
            "supported": not reason,
            "reason": reason,
        }
        if node.get("group"):
            row["group"] = str(node["group"])
        rows.append(row)
    return {"source": "shadowrocket", "runtime_available": binary() is not None, "nodes": rows}


def reference(identity: str) -> dict[str, Any]:
    row = next((n for n in catalog()["nodes"] if n["id"] == identity), None)
    if row is None or not row["supported"]:
        raise InputError("本机节点不存在或参数暂不受支持；请重新读取节点列表。")
    return {
        "name": "sr-" + identity,
        "source": "shadowrocket",
        "source_id": identity,
        "label": row["label"],
        "enabled": True,
    }
