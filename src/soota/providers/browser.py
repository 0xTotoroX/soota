"""[INPUT]: 已选 OpenCLI 上下文、目标播放页、只读脚本与官方字幕地址。
[OUTPUT]: 自有会话的 JSON 回执、有界字幕正文及单文件 VOD 字幕清单展开。
[POS]: 百度与视频站字幕 Provider 共用的浏览器/HTTP 传输，不解析站点正文。
[PROTOCOL]: 变更时更新此头部，然后检查 AGENTS.md
"""

from __future__ import annotations

import json
import shutil
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

import httpx

from soota.config import SootaSettings
from soota.errors import AuthBudgetError, ContractError, SourceError
from soota.models import RequestRecord, SourceRef
from soota.providers.opencli_context import preflight
from soota.providers.opencli_errors import failure, process_failure
from soota.providers.opencli_runtime import OpenCLIRuntime, RuntimeUnavailable
from soota.providers.process import ProcessResult, run_process


def read_opencli(
    settings: SootaSettings,
    source: SourceRef,
    script: str,
    *,
    profile: str,
    operation: str,
    session_prefix: str = "soota-captions",
    runtime: OpenCLIRuntime | None = None,
    runner: Callable[..., ProcessResult] | None = None,
) -> Any:
    runner = runner or run_process
    runtime = runtime or OpenCLIRuntime(settings)
    session = session_prefix + "-" + uuid4().hex[:16]
    with runtime.lock():
        binary, _ = runtime.resolve()
        probe = runner([binary, "--version"], timeout=15, max_bytes=65536)
        if probe.returncode:
            raise RuntimeUnavailable("OpenCLI 版本检查失败。")
        preflight(probe.stdout.strip(), profile)
        help_result = runner([binary, "browser", "--help"], timeout=15, max_bytes=65536)
        if help_result.returncode:
            raise RuntimeUnavailable("OpenCLI 浏览器命令不可用。")
        positional = "<session>" in help_result.stdout.partition("\n")[0]
        prefix = [binary, "--profile", profile, "browser"]
        prefix += [session] if positional else ["--session", session]

        def command(args: list[str]) -> Any:
            try:
                result = runner(
                    prefix + args, timeout=settings.opencli.timeout_seconds, max_bytes=settings.opencli.max_output_bytes
                )
            except SourceError as exc:
                raise process_failure(exc, read_only=True) from exc
            if result.returncode:
                raise failure(result, operation=operation, read_only=True)
            try:
                return json.loads(result.stdout)
            except ValueError:
                raise ContractError("OpenCLI 浏览器返回的结果不是 JSON。") from None

        try:
            command(["open", source.canonical_url])
            return command(["eval", script])
        finally:
            try:
                result = runner(prefix + ["close"], timeout=15, max_bytes=65536)
                if result.returncode:
                    warnings.warn("字幕读取结束，但临时浏览器会话清理失败。", RuntimeWarning, stacklevel=2)
            except SourceError:
                warnings.warn("字幕读取结束，但临时浏览器会话清理超时。", RuntimeWarning, stacklevel=2)


def read_muted_opencli(
    settings: SootaSettings,
    source: SourceRef,
    script: str,
    *,
    profile: str,
    navigation_url: str | None = None,
    capture_pattern: str | None = None,
) -> Any:
    runtime = OpenCLIRuntime(settings)
    with runtime.lock():
        binary, _ = runtime.resolve()
        probe = run_process([binary, "--version"], timeout=15, max_bytes=65536)
        if probe.returncode:
            raise RuntimeUnavailable("OpenCLI 版本检查失败。")
        preflight(probe.stdout.strip(), profile)
        sdk = Path(binary).resolve().parent / "browser"
        if not (sdk / "page.js").is_file() or not (sdk / "daemon-client.js").is_file():
            raise RuntimeUnavailable("当前 OpenCLI 未提供所需浏览器接口，未打开视频。")
        node = shutil.which("node")
        if not node:
            raise RuntimeUnavailable("未找到 OpenCLI 所需的 Node，未打开视频。")
        request = {
            "page_module": (sdk / "page.js").as_uri(),
            "client_module": (sdk / "daemon-client.js").as_uri(),
            "profile": profile,
            "session": "soota-captions-" + uuid4().hex[:16],
            "url": navigation_url or source.canonical_url,
            "script": script,
            "max_bytes": settings.opencli.max_output_bytes,
            "capture_pattern": capture_pattern,
        }
        result = run_process(
            [node, str(Path(__file__).with_name("browser_muted.js"))],
            timeout=settings.opencli.timeout_seconds,
            max_bytes=settings.opencli.max_output_bytes,
            input_bytes=json.dumps(request).encode(),
        )
        try:
            value = json.loads(result.stdout)
        except ValueError:
            raise SourceError("静音浏览器读取未完成，未记录原始响应。") from None
        if not isinstance(value, dict):
            raise ContractError("静音浏览器返回的结果不是对象。")
        if result.returncode or value.get("browser_muted") is not True:
            raise SourceError("未能完成静音浏览器读取。", details=value.get("error"))
        return value.get("value")


def official_url(value: str, domains: tuple[str, ...]) -> str:
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        if (
            parsed.scheme not in {"http", "https"}
            or parsed.username
            or parsed.password
            or parsed.port not in {None, 80, 443}
            or not any(host == d or host.endswith("." + d) for d in domains)
        ):
            raise ValueError
    except ValueError:
        raise ContractError("字幕地址不属于已支持的官方域名，未发送下载请求。") from None
    return value


def download_caption(
    settings: SootaSettings,
    url: str,
    *,
    domains: tuple[str, ...],
    referer: str,
    records: list[RequestRecord],
    endpoint: str,
) -> str:
    return _download_caption_resource(
        settings, url, domains=domains, referer=referer, records=records, endpoint=endpoint
    )[0]


def _download_caption_resource(
    settings: SootaSettings,
    url: str,
    *,
    domains: tuple[str, ...],
    referer: str,
    records: list[RequestRecord],
    endpoint: str,
) -> tuple[str, str]:
    try:
        with httpx.Client(timeout=settings.opencli.timeout_seconds, follow_redirects=False) as client:
            for _ in range(4):
                with client.stream("GET", official_url(url, domains), headers={"Referer": referer}) as response:
                    records.append(RequestRecord(endpoint=endpoint, billed=False, estimated_cost_usd=0))
                    if response.is_redirect and response.headers.get("location"):
                        url = str(response.url.join(response.headers["location"]))
                        continue
                    if response.status_code in {401, 403, 429}:
                        raise AuthBudgetError("字幕下载被拒绝或受限；未重试或生成字幕。")
                    if response.status_code != 200:
                        raise SourceError("字幕正文下载失败。")
                    body = bytearray()
                    for part in response.iter_bytes():
                        body.extend(part)
                        if len(body) > settings.opencli.max_output_bytes:
                            raise SourceError("字幕正文超过大小上限。")
                    try:
                        return body.decode("utf-8-sig"), str(response.url)
                    except UnicodeError:
                        raise ContractError("字幕正文不是有效 UTF-8。") from None
    except httpx.HTTPError:
        raise SourceError("字幕正文传输失败，未记录签名地址。") from None
    raise SourceError("字幕重定向次数超过上限。")


def download_vod_caption(
    settings: SootaSettings,
    url: str,
    *,
    domains: tuple[str, ...],
    referer: str,
    records: list[RequestRecord],
    endpoint: str,
) -> str:
    """只展开已结束、包含一份完整 VTT 的点播清单，不下载媒体。"""
    body, final_url = _download_caption_resource(
        settings, url, domains=domains, referer=referer, records=records, endpoint=endpoint
    )
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    unsupported = ("#EXT-X-KEY:", "#EXT-X-MAP:", "#EXT-X-BYTERANGE:",
                   "#EXT-X-STREAM-INF:", "#EXT-X-DISCONTINUITY", "#EXT-X-GAP")
    paths = [line for line in lines if not line.startswith("#")]
    if (
        not lines or lines[0] != "#EXTM3U" or lines[-1] != "#EXT-X-ENDLIST"
        or len(paths) != 1 or sum(line.startswith("#EXTINF:") for line in lines) != 1
        or any(line.startswith(unsupported) for line in lines)
    ):
        raise ContractError("仅支持包含一份完整 VTT 的点播字幕清单；分片、加密或未结束清单尚未支持。")
    target = official_url(urljoin(final_url, paths[0]), domains)
    if not urlsplit(target).path.lower().endswith(".vtt"):
        raise ContractError("字幕清单未指向 VTT 文件，未下载视频或音频。")
    text = download_caption(settings, target, domains=domains, referer=referer, records=records, endpoint=endpoint)
    if not text.startswith("WEBVTT") or "X-TIMESTAMP-MAP" in text:
        raise ContractError("字幕清单正文不是已核实的完整 VTT 时间轴。")
    return text
