"""[INPUT]: 用户授权的本机节点归档，或显式测试/导出归档路径。
[OUTPUT]: 内存节点记录；不执行归档类，不返回或保存完整认证。
[POS]: macOS 节点来源适配器，只读原应用数据。
[PROTOCOL]: 变更时更新此头部，然后检查 AGENTS.md
"""

from __future__ import annotations

import os
import plistlib
import sqlite3
import sys
import uuid
from pathlib import Path
from typing import Any

from soota.errors import InputError, StorageError

_INFO_PREFIXES = ("traffic:", "expire:", "remaining:", "套餐到期", "剩余流量")
_DB_PROTOCOLS = {
    "trojan": "Trojan",
    "ss": "Shadowsocks",
    "shadowsocks": "Shadowsocks",
    "hysteria2": "Hysteria2",
    "vless": "VLESS",
    "tuic": "TUIC",
}


def archive_path() -> Path:
    override = os.environ.get("SOOTA_SHADOWROCKET_ARCHIVE")
    if override:
        return Path(override).expanduser()
    if sys.platform != "darwin":
        raise InputError("读取本机代理软件节点当前仅支持 macOS。")
    return Path.home() / "Library/Group Containers/group.com.liguangming.Shadowrocket" / "ServerManager"


def databases_dir() -> Path | None:
    override = os.environ.get("SOOTA_SHADOWROCKET_DATABASES_DIR")
    if override:
        return Path(override).expanduser()
    if "SOOTA_SHADOWROCKET_ARCHIVE" in os.environ or sys.platform != "darwin":
        return None
    return Path.home() / "Library/Containers/com.liguangming.Shadowrocket/Data/Documents/Databases"


def decode_archive(raw: bytes) -> list[dict[str, Any]]:
    try:
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError("size")
        archive = plistlib.loads(raw)
        if archive.get("$archiver") != "NSKeyedArchiver":
            raise ValueError("format")
        objects = archive["$objects"]
        if not isinstance(objects, list) or len(objects) > 100000:
            raise ValueError("objects")

        remaining = 200000

        def decode(value: Any, depth: int = 0) -> Any:
            nonlocal remaining
            remaining -= 1
            if depth > 40 or remaining < 0:
                raise ValueError("depth")
            if isinstance(value, plistlib.UID):
                return None if value.data == 0 else decode(objects[value.data], depth + 1)
            if isinstance(value, list):
                return [decode(item, depth + 1) for item in value]
            if isinstance(value, dict):
                if "NS.string" in value:
                    return decode(value["NS.string"], depth + 1)
                if "NS.keys" in value:
                    return dict(
                        zip(decode(value["NS.keys"], depth + 1), decode(value["NS.objects"], depth + 1), strict=True)
                    )
                if "NS.objects" in value:
                    return decode(value["NS.objects"], depth + 1)
                return {key: decode(item, depth + 1) for key, item in value.items() if key != "$class"}
            return value

        nodes = decode(archive["$top"]["root"])
        if not isinstance(nodes, list) or len(nodes) > 10000 or any(not isinstance(n, dict) for n in nodes):
            raise ValueError("nodes")
        subscriptions = {
            str(n.get("host") or n.get("data")): str(n["title"])
            for n in nodes
            if n.get("type") == "Subscribe" and (n.get("host") or n.get("data")) and n.get("title")
        }
        result, seen = [], set()
        for node in nodes:
            if node.get("type") == "Subscribe":
                continue
            identity = str(uuid.UUID(node["uuid"]))
            if identity in seen:
                raise ValueError("duplicate identity")
            seen.add(identity)
            entry = {**node, "uuid": identity}
            data_key = str(node.get("data") or "")
            if data_key in subscriptions and "group" not in entry:
                entry["group"] = subscriptions[data_key]
            result.append(entry)
        return result
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError, plistlib.InvalidFileException):
        raise StorageError("本机节点归档格式不受支持或已损坏；未显示认证、未更改原应用。") from None


def _parse_db_proxy(group: str, name: str, raw_value: str) -> dict[str, Any] | None:
    title = name.strip()
    if not title or title.lower().startswith(_INFO_PREFIXES):
        return None
    parts = [p.strip() for p in raw_value.split(",")]
    if len(parts) < 3:
        return None
    proto_raw, host, port = parts[0].lower(), parts[1], parts[2]
    protocol = _DB_PROTOCOLS.get(proto_raw)
    if not protocol or not host or not port:
        return None
    kv = dict(p.split("=", 1) for p in parts[3:] if "=" in p)
    kv = {k.strip().lower(): v.strip() for k, v in kv.items()}
    identity = str(uuid.uuid5(uuid.NAMESPACE_URL, f"shadowrocket-db:{group}:{title}"))
    return {
        "uuid": identity,
        "title": title,
        "group": group,
        "type": protocol,
        "host": host,
        "port": port,
        "password": kv.get("password") or kv.get("uuid") or "",
        "method": kv.get("encrypt-method") or kv.get("cipher") or "",
        "peer": kv.get("sni") or kv.get("peer") or "",
        "allowInsecure": 1 if kv.get("skip-cert-verify") in {"1", "true"} else 0,
        "udp": 1 if kv.get("udp-relay") in {"1", "true"} else 0,
        "obfs": kv.get("obfs") or "",
        "obfsParam": kv.get("obfs-host") or "",
    }


def read_config_databases(directory: Path | None = None) -> list[dict[str, Any]]:
    root = directory if directory is not None else databases_dir()
    if root is None or not root.is_dir():
        return []
    records: list[dict[str, Any]] = []
    for db_file in sorted(root.glob("*.db")):
        try:
            with sqlite3.connect(f"file:{db_file}?mode=ro", uri=True) as conn:
                rows = conn.execute("SELECT name, value FROM config WHERE lower(section) = 'proxy'").fetchall()
        except sqlite3.Error:
            continue
        group = db_file.stem
        for name, value in rows:
            if isinstance(name, str) and isinstance(value, str):
                parsed = _parse_db_proxy(group, name, value)
                if parsed is not None:
                    records.append(parsed)
    return records


def read_nodes() -> list[dict[str, Any]]:
    path = archive_path()
    try:
        if path.stat().st_size > 8 * 1024 * 1024:
            raise OSError("size")
        nodes = decode_archive(path.read_bytes())
    except OSError:
        raise StorageError("无法读取本机代理软件节点，请检查应用是否已配置节点及文件读取权限。") from None
    seen_ids = {n["uuid"] for n in nodes}
    seen_group_titles = {(str(n.get("group") or "").lower(), str(n.get("title") or "")) for n in nodes}
    for db_node in read_config_databases():
        key = (str(db_node.get("group") or "").lower(), str(db_node.get("title") or ""))
        if db_node["uuid"] not in seen_ids and key not in seen_group_titles:
            seen_ids.add(db_node["uuid"])
            seen_group_titles.add(key)
            nodes.append(db_node)
    return nodes
