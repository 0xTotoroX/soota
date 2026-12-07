"""[INPUT]: 来源地址、本地文件、Provider 和原生获取结果。
[OUTPUT]: 一份保留实际格式的来源文件及获取元数据，不解析正文或生成 context。
[POS]: Soota 文件采集边界；内容提取与审阅交给 LoreLab。
[PROTOCOL]: 变更时更新此头部，然后检查 AGENTS.md
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from soota.artifacts.bundle import artifact_path, load_bundle, verify_artifacts
from soota.billing import provider_enabled, selected_provider
from soota.errors import CaptionUnavailable, InputError, SourceError
from soota.media.download import http_response, response_chunks
from soota.models import CaptionAcquisition, CaptionPayload, MediaItem, TranscriptMode, TranscriptStatus
from soota.providers.priority import ordered_names
from soota.providers.router import remaining_budget, validate_policy
from soota.storage.ledger import CostLedger
from soota.tasks.inputs import source_for, subtitle_format


@dataclass
class SourceFile:
    item: MediaItem
    content: bytes
    format: str
    filename: str
    attributes: dict[str, Any] = field(default_factory=dict)


def _body(item: MediaItem, payload: CaptionPayload, **attributes: Any) -> SourceFile:
    if not payload.body or isinstance(payload.body, str) and not payload.body.strip():
        raise SourceError("来源文件为空，未将其作为可提取来源。")
    structured = not isinstance(payload.body, (str, bytes))
    content = (
        json.dumps(payload.body, ensure_ascii=False, indent=2).encode() + b"\n"
        if structured
        else payload.body.encode("utf-8")
        if isinstance(payload.body, str)
        else payload.body
    )
    extension = "json" if structured else {"text": "txt", "markdown": "md"}.get(payload.format, payload.format)
    if not extension.isascii() or not extension.replace("-", "").isalnum():
        extension = "txt"
    return SourceFile(item, content, payload.format, f"source.{extension}", attributes)


def _captions(settings, spec, seed) -> SourceFile:
    # 复用现有 Provider、排序、费用门禁和账本；获取到实际载荷后即停止，不调用字幕解析器。
    from soota.pipeline import _provider
    from soota.providers import router
    from soota.providers.opencli_runtime import RuntimeUnavailable
    from soota.storage.cache import CacheStore

    if spec.transcript_mode in {TranscriptMode.ASR, TranscriptMode.NONE}:
        raise InputError("source 获取已有字幕；音频/视频文件请明确选择 audio/video，内容提取由 LoreLab 完成。")
    source = source_for(seed)
    validate_policy(spec.provider, spec.fallback, spec.max_cost)
    records: list[Any] = []
    factories = {
        "yt-dlp": (router.ytdlp_capabilities, router.YtDlpProvider),
        "opencli": (router.opencli_capabilities, router.OpenCLIProvider),
        "opencli-mcp": (router.mcp_capabilities, router.OpenCLIMCPProvider),
        "baidu": (router.baidu_capabilities, router.BaiduProvider),
        "streaming": (router.streaming_capabilities, router.StreamingProvider),
        "monid": (
            router.tikhub_capabilities,
            lambda st: router.MonidProvider(st, remaining_budget(spec.max_cost, records)),
        ),
        "treg": (
            router.tikhub_capabilities,
            lambda st: router.TregProvider(st, remaining_budget(spec.max_cost, records)),
        ),
        "tikhub": (
            router.tikhub_capabilities,
            lambda st: _provider(st, CacheStore(st.cache_dir), max_cost=remaining_budget(spec.max_cost, records)),
        ),
    }
    available = [
        name for name, (cap, _) in factories.items() if cap(source).captions and provider_enabled(settings, name)
    ]
    ranking = (
        ordered_names(settings, source, "captions", available, max_cost=spec.max_cost)
        if spec.provider == "auto"
        else [spec.provider]
    )
    if spec.fallback == "tikhub" and "tikhub" not in ranking:
        ranking.append("tikhub")
    for name in ranking:
        if name not in available:
            if spec.provider != "auto":
                raise SourceError("指定 Provider 不支持此来源的字幕文件采集。")
            continue
        selected_provider(settings, name)
        if spec.strict_language and name in {"opencli", "opencli-mcp"}:
            if spec.provider != "auto":
                raise SourceError("所选 Provider 无法核验指定字幕语言。")
            continue
        client = factories[name][1](settings)
        try:
            item = client.inspect(source)
            item.provenance.setdefault("provider", name)
            acquired = client.get_captions(item)
            # 历史 Provider/缓存的片段响应仍按其实际结构保存，不重新序列化成多套字幕格式。
            if not isinstance(acquired, CaptionAcquisition):
                acquired = CaptionAcquisition.model_validate(acquired.model_dump(mode="json"))
            if acquired.status == TranscriptStatus.MISSING:
                raise SourceError("已确认没有可采集的字幕轨道；未下载音频或自动转写。")
            if acquired.status == TranscriptStatus.PENDING:
                raise SourceError("字幕来源尚未完成；保留原请求，不另行派发。")
            if acquired.status == TranscriptStatus.READY and acquired.payload is not None:
                if spec.strict_language and (
                    not acquired.language
                    or acquired.language.split("-")[0].lower() != spec.language.split("-")[0].lower()
                ):
                    raise SourceError("所获字幕的实际语言不满足本次要求。")
                return _body(
                    item,
                    acquired.payload,
                    source_type="captions",
                    language=acquired.language,
                    transcript_source=acquired.source.value if acquired.source else "unknown",
                )
        except (RuntimeUnavailable, CaptionUnavailable):
            if spec.provider != "auto" and not spec.fallback:
                raise
        finally:
            records.extend(client.records)
            CostLedger(settings.ledger_path).append(source.id, client.records)
    raise SourceError("未取得可用来源文件；空响应和获取失败不代表原视频没有字幕。")


def collect_source(settings, spec, seed, *, operation=None) -> SourceFile:
    if spec.prefer_youtube or spec.exclude_promotions or spec.exclude_ranges:
        raise InputError("source 保留原来源；跨平台选择和文本过滤请在 LoreLab 提取阶段审阅。")
    source = source_for(seed)
    item = MediaItem(source=source)
    if seed.kind == "bundle":
        folder = Path(seed.value)
        bundle = load_bundle(folder)
        if verify_artifacts(folder, bundle):
            raise InputError("来源包文件缺失或已变化，未复用。")
        item = MediaItem(
            source=bundle.source, title=bundle.metadata.get("title"), provenance=bundle.metadata.get("provenance", {})
        )
        for kind in ("source", "transcript", "body"):
            known = next((a for a in bundle.artifacts if a.kind == kind), None)
            if known:
                path = artifact_path(folder, bundle, known.path)
                return SourceFile(
                    item,
                    path.read_bytes(),
                    known.attributes.get("source_format", known.format),
                    path.name,
                    known.attributes,
                )
        raise SourceError("来源包没有可复用的来源文件。")
    if seed.kind == "file":
        path = Path(seed.value)
        media_suffixes = {
            ".mp4", ".webm", ".mkv", ".mov", ".avi", ".m4v", ".ts",
            ".m4a", ".mp3", ".wav", ".ogg", ".flac", ".aac", ".opus", ".wma", ".mka",
        }
        if path.suffix.lower() in media_suffixes:
            raise InputError(
                "本地音视频文件请明确选择 audio/video，"
                "source 仅采集文本、HTML 或字幕原件。"
            )
        if path.stat().st_size > spec.max_bytes:
            raise SourceError("来源文件超过大小上限。")
        data = path.read_bytes()
        if not data:
            raise SourceError("来源文件为空。")
        format = subtitle_format(path, spec.input_format) or path.suffix.lower().lstrip(".") or "bin"
        item.title, item.provenance = path.stem, {"provider": "local"}
        return SourceFile(item, data, format, "source" + path.suffix.lower(), {"source_type": "file"})
    if operation is not None:
        item.provenance = {"provider": operation.provider, "operation": operation.operation}
        return _body(item, CaptionPayload(format="native-json", body=operation.raw), source_type="native")
    if source.kind in {"video", "shortlink"}:
        return _captions(settings, spec, seed)
    if source.platform == "wechat_mp":
        selected_provider(settings, "http")
        if spec.provider not in {"auto", "http"}:
            raise InputError("公众号来源文件采集当前使用匿名 HTTP。")
        from soota.providers.wechat import fetch

        item.provenance = {"provider": "http"}
        return _body(
            item, CaptionPayload(format="wechat-html", body=fetch(source.canonical_url)), source_type="article"
        )
    if spec.provider not in {"auto", "http"}:
        raise SourceError("此地址的来源文件请使用 HTTP，或明确提供原生采集操作。")
    selected_provider(settings, "http")
    deadline = time.monotonic() + settings.local.timeout_seconds
    with http_response(seed.value, headers={}, timeout=settings.local.timeout_seconds, anonymous=True) as (response, _):
        data = b"".join(response_chunks(response, max_bytes=spec.max_bytes, deadline=deadline))
        content_type = response.headers.get("content-type", "").lower()
    if not data:
        raise SourceError("来源文件为空。")
    suffix = Path(source.canonical_url.split("?", 1)[0]).suffix.lower().lstrip(".")
    format = "html" if "html" in content_type else suffix or "txt"
    item.provenance = {"provider": "http"}
    return SourceFile(item, data, format, f"source.{format}", {"source_type": "article", "content_type": content_type})
