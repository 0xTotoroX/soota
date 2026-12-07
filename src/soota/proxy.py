"""[INPUT]: 私有代理配置、平台标识和 yt-dlp 的安全失败分类。
[OUTPUT]: 节点选择、串行节流、持久冷却和有界故障切换。
[POS]: 仅管理本机 yt-dlp 出口，不改变浏览器、系统代理或付费 Provider。
[PROTOCOL]: 变更时更新此头部，然后检查 AGENTS.md
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shlex
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, SecretStr, model_validator

from soota.config import SootaSettings
from soota.errors import AuthBudgetError, InputError, SourceError, StorageError
from soota.storage.atomic import atomic_write
from soota.storage.locking import lock_file, unlock_file

_pause = time.sleep
RESERVED = {"system", "direct"}
PLATFORMS = {"default", "youtube", "bilibili", "other"}


def checked_proxy(value: str) -> str:
    try:
        parts = urlsplit(value)
        if (
            parts.scheme not in {"http", "https", "socks5", "socks5h"}
            or not parts.hostname
            or not parts.port
            or parts.path not in {"", "/"}
            or parts.query
            or parts.fragment
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)
        ):
            raise ValueError("invalid proxy")
    except (ValueError, TypeError):
        raise InputError("代理须为带端口的 HTTP、HTTPS 或 SOCKS5 地址；未显示凭据。") from None
    return value


class ProxyNode(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$")
    url: SecretStr | None = None
    enabled: bool = True
    source: Literal["manual", "shadowrocket"] = "manual"
    source_id: str | None = None
    label: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def validate_node(self) -> ProxyNode:
        if self.name in RESERVED:
            raise ValueError("保留节点名称")
        if self.source == "manual":
            if self.url is None or self.source_id is not None:
                raise ValueError("手动节点需要代理地址")
            checked_proxy(self.url.get_secret_value())
        elif self.url is not None or not self.source_id:
            raise ValueError("独立节点只能保存来源引用")
        else:
            self.source_id = str(uuid.UUID(self.source_id))
        return self


class ProxyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = 1
    generation: int = Field(default=0, ge=0)
    nodes: list[ProxyNode] = Field(default_factory=list)
    selected: dict[str, str] = Field(default_factory=lambda: {"default": "system"})
    auto_failover: bool = False
    round_robin: bool = False
    max_attempts: int = Field(default=3, ge=1, le=8)
    cooldown_seconds: FiniteFloat = Field(default=600, ge=1, le=86400)
    interval_seconds: FiniteFloat = Field(default=2, ge=0, le=60)

    @model_validator(mode="after")
    def validate_pool(self) -> ProxyConfig:
        names = [n.name for n in self.nodes]
        enabled = {n.name for n in self.nodes if n.enabled} | RESERVED
        if (
            self.version != 1
            or len(names) != len(set(names))
            or not set(self.selected) <= PLATFORMS
            or not set(self.selected.values()) <= enabled
        ):
            raise ValueError("代理名称或平台选择无效")
        urls = [n.url.get_secret_value() if n.url else "source:" + str(n.source_id) for n in self.nodes]
        if len(urls) != len(set(urls)):
            raise ValueError("不能重复登记相同代理地址")
        return self


def config_path(settings: SootaSettings) -> Path:
    return settings.config_dir / "credentials" / "proxies.json"


def parse_config(raw: bytes | str | None) -> ProxyConfig:
    try:
        return ProxyConfig.model_validate_json(raw) if raw is not None else ProxyConfig()
    except (OSError, ValueError, InputError):
        raise StorageError("代理配置无效，未重置配置或回退直连。") from None


def load_config(settings: SootaSettings) -> ProxyConfig:
    path = config_path(settings)
    try:
        raw = path.read_bytes() if path.exists() else None
    except OSError:
        raise StorageError("代理配置无法读取，未回退直连。") from None
    config = parse_config(raw)
    override = os.environ.get("SOOTA_PROXY_URL")
    if override is not None:
        checked_proxy(override)
        config = ProxyConfig(
            nodes=[ProxyNode(name="environment", url=SecretStr(override))],
            selected={"default": "environment"},
            auto_failover=False,
            interval_seconds=config.interval_seconds,
            cooldown_seconds=config.cooldown_seconds,
        )
    return config


def encode_config(config: ProxyConfig) -> str:
    config = ProxyConfig.model_validate(config.model_dump())
    data = config.model_dump(mode="json")
    data["generation"] += 1
    for node, raw in zip(config.nodes, data["nodes"], strict=True):
        raw["url"] = node.url.get_secret_value() if node.url else None
        if node.source == "manual":
            for key in ("source", "source_id", "label"):
                if key != "label" or raw[key] is None:
                    raw.pop(key)
    return json.dumps(data, ensure_ascii=False, indent=2)


def save_config(settings: SootaSettings, config: ProxyConfig) -> None:
    if "SOOTA_PROXY_URL" in os.environ:
        raise InputError("SOOTA_PROXY_URL 正在覆盖代理设置；移除覆盖后再修改节点。")
    atomic_write(config_path(settings), encode_config(config))


def configuration_lock(settings: SootaSettings) -> AbstractContextManager[None]:
    return _locked(settings, "config")


@contextmanager
def _locked(settings: SootaSettings, name: str) -> Iterator[None]:
    root = settings.data_dir / "proxy"
    root.mkdir(parents=True, exist_ok=True)
    with (root / f"{name}.lock").open("a+b") as handle:
        lock_file(handle)
        try:
            yield
        finally:
            unlock_file(handle)


def _state(settings: SootaSettings, platform: str) -> dict[str, Any]:
    path = settings.data_dir / "proxy" / f"{platform}.json"
    if not path.exists():
        return {"cooldowns": {}, "preferred": {}, "last_finished": 0}
    try:
        state = json.loads(path.read_text())
        if (
            not isinstance(state, dict)
            or not isinstance(state["cooldowns"], dict)
            or not isinstance(state["preferred"], dict)
            or not math.isfinite(float(state["last_finished"]))
            or any(not math.isfinite(float(v)) for v in state["cooldowns"].values())
            or any(not isinstance(v, str) for v in state["preferred"].values())
        ):
            raise ValueError("invalid state")
        state["last_finished"] = float(state["last_finished"])
        state["cooldowns"] = {k: float(v) for k, v in state["cooldowns"].items()}
        return state
    except (OSError, ValueError, TypeError, KeyError):
        raise StorageError("代理冷却状态无效，未清空状态或发送请求。") from None


def _save_state(settings: SootaSettings, platform: str, state: dict[str, Any]) -> None:
    atomic_write(settings.data_dir / "proxy" / f"{platform}.json", json.dumps(state))


class Route:
    def __init__(self, name: str, url: str | None, source_id: str | None = None) -> None:
        self.name = name
        self.url = SecretStr(url) if url is not None else None
        self.source_id = source_id
        identity = "source:" + source_id if source_id else name if url is None else url
        self.key = hashlib.sha256(identity.encode()).hexdigest()

    def private_config(self) -> bytes:
        if self.url is None:
            return b""
        return (shlex.join(["--proxy", self.url.get_secret_value()]) + "\n").encode()


def _routes(config: ProxyConfig, platform: str, state: dict[str, Any]) -> tuple[str, list[Route]]:
    nodes = {n.name: n for n in config.nodes if n.enabled}
    selected = config.selected.get(platform, config.selected.get("default", "system"))

    def route(name: str) -> Route:
        if name in RESERVED:
            return Route(name, None if name == "system" else "")
        node = nodes[name]
        return Route(name, node.url.get_secret_value() if node.url else None, node.source_id)

    primary = route(selected)
    candidates = [primary] + (
        [route(n) for n in nodes if n != selected and (not primary.source_id or nodes[n].source_id)]
        if config.auto_failover or config.round_robin
        else []
    )
    preference_key = f"{config.generation}:{primary.key}"
    preferred = state["preferred"].get(preference_key)
    if config.round_robin and len(candidates) > 1:
        keys = [r.key for r in candidates]
        if preferred in keys:
            idx = keys.index(preferred)
            candidates = candidates[idx:] + candidates[:idx]
    else:
        candidates.sort(key=lambda r: r.key != preferred)
    return preference_key, candidates


class ProxyFailure(AuthBudgetError):
    def __init__(self, reason: str) -> None:
        super().__init__("yt-dlp 遇到出口限流或代理连接失败。", details={"reason": reason})
        self.reason = reason


def check_result(returncode: int, stderr: str, platform: str, *, independent: bool = False) -> None:
    message = stderr.lower()
    if returncode:
        if "members-only" in message or "join this channel" in message:
            raise AuthBudgetError(
                "yt-dlp 遇到频道会员专属限制；未自动更换出口。", details={"reason": "members_only"}
            )
        if "private video" in message:
            raise AuthBudgetError(
                "yt-dlp 遇到私有视频限制；未自动更换出口。", details={"reason": "private_video"}
            )
        if any(
            s in message
            for s in (
                "sign in",
                "log in",
                "login required",
                "captcha",
                "cookies are no longer valid",
                "confirm you’re not a bot",
                "confirm you're not a bot",
            )
        ):
            raise AuthBudgetError(
                "yt-dlp 遇到登录、验证码或人机验证限制；未自动更换出口。",
                details={"reason": "authentication_or_permission"},
            )
    if (
        re.search(r"\bhttp(?: error)?[ :]+429\b", message)
        or "too many requests" in message
        or platform == "bilibili"
        and re.search(r"\bhttp(?: error)?[ :]+412\b|code[ :]+-(?:352|412)\b", message)
    ):
        raise ProxyFailure("rate_limit")
    if any(
        s in message
        for s in (
            "unable to connect to proxy",
            "cannot connect to proxy",
            "proxy connection failed",
            "proxyerror",
            "socks5 proxy",
            "tunnel connection failed",
        )
    ):
        raise ProxyFailure("proxy_unavailable")
    if not returncode:
        return
    if independent and any(
        s in message
        for s in (
            "connection reset",
            "connection refused",
            "connection aborted",
            "unexpected_eof",
            "remote end closed",
            "timed out",
        )
    ):
        raise ProxyFailure("proxy_unavailable")
    if re.search(r"\bhttp(?: error)?[ :]+(?:401|403)\b", message):
        raise AuthBudgetError("yt-dlp 访问被拒绝；未将普通 401/403 当成 IP 限流。", details={"reason": "access_denied"})
    raise SourceError("yt-dlp 采集失败，未自动重试或切换付费来源。", details={"exit_code": returncode})


def execute[T](
    settings: SootaSettings,
    platform: str,
    invoke: Callable[[Route], T],
    *,
    allow_failover: bool = True,
) -> T:
    platform = platform if platform in {"youtube", "bilibili"} else "other"
    # 同一平台在整个调用期间持锁，避免多进程/多 worker 同时压向同一出口。
    with _locked(settings, platform):
        config = load_config(settings)
        state = _state(settings, platform)
        primary, candidates = _routes(config, platform, state)
        attempts = []
        failure = None
        available = [r for r in candidates if state["cooldowns"].get(r.key, 0) <= time.time()]
        for route in available[: config.max_attempts if config.auto_failover and allow_failover else 1]:
            pause = max(0, state["last_finished"] + config.interval_seconds - time.time())
            if pause:
                _pause(min(pause, config.interval_seconds))
            attempts.append(route.name)
            try:
                if route.source_id:
                    from soota.proxy_sources.singbox import endpoint

                    with endpoint(route.source_id) as url:
                        result = invoke(Route(route.name, url, route.source_id))
                else:
                    result = invoke(route)
            except ProxyFailure as exc:
                state["cooldowns"][route.key] = time.time() + config.cooldown_seconds
                failure = exc
                if not config.auto_failover or not allow_failover:
                    break
            else:
                if not config.round_robin:
                    state["preferred"][primary] = route.key
                return result
            finally:
                if config.round_robin and candidates:
                    nxt = (candidates.index(route) + 1) % len(candidates)
                    state["preferred"][primary] = candidates[nxt].key
                state["last_finished"] = time.time()
                _save_state(settings, platform, state)
        retry_after = min((max(0, state["cooldowns"].get(r.key, 0) - time.time()) for r in candidates), default=0)
        raise AuthBudgetError(
            "当前出口受限或正在冷却；可手动选择其他节点，或稍后续跑原任务。",
            hint="用 soota proxy list 查看节点；用 soota proxy use NAME 切换。",
            details={
                "reason": failure.reason if failure else "proxy_cooldown",
                "proxy_attempts": attempts,
                "retry_after_seconds": math.ceil(retry_after),
            },
        ) from None


def inventory(settings: SootaSettings) -> dict[str, Any]:
    config = load_config(settings)
    # 地址、账号、密码均不进入命令输出；这里只展示用户自行命名的节点。
    data = config.model_dump(mode="json", exclude={"nodes"})
    data["nodes"] = [
        {
            "name": n.name,
            "enabled": n.enabled,
            "type": urlsplit(n.url.get_secret_value()).scheme if n.url else n.source,
            "label": n.label,
        }
        for n in config.nodes
    ]
    data["environment_override"] = "SOOTA_PROXY_URL" in os.environ
    data["platforms"] = {}
    for platform in ("youtube", "bilibili", "other"):
        state = _state(settings, platform)
        _, candidates = _routes(config, platform, state)
        data["platforms"][platform] = [
            {"name": r.name, "cooldown_seconds": math.ceil(max(0, state["cooldowns"].get(r.key, 0) - time.time()))}
            for r in candidates
        ]
    return data


def update_config(settings: SootaSettings, change: Callable[[ProxyConfig], None]) -> dict[str, Any]:
    with _locked(settings, "config"):
        config = load_config(settings)
        change(config)
        try:
            save_config(settings, config)
        except ValueError:
            raise InputError("节点或切换策略无效，原配置已保留。") from None
    return inventory(settings)
