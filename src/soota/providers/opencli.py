from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

from soota.config import SootaSettings
from soota.errors import CaptionsAbsent, ContractError, InputError, SourceError
from soota.models import (
    CapabilitySet,
    CaptionAcquisition,
    CaptionPayload,
    CatalogPage,
    MediaItem,
    RequestRecord,
    SourceRef,
    TranscriptSource,
    TranscriptStatus,
)
from soota.providers.opencli_context import preflight, resolve_profile
from soota.providers.opencli_errors import failure, invalid_json, process_failure
from soota.providers.opencli_runtime import OpenCLIRuntime, RuntimeUnavailable
from soota.providers.process import run_process
from soota.storage.cache import CacheStore

CAPTION_COMMANDS = {("bilibili", "subtitle"), ("youtube", "transcript")}


def capabilities_for(source: SourceRef) -> CapabilitySet:
    if source.platform == "twitter" and source.kind == "user":
        return CapabilitySet(catalog=True)
    if source.kind == "video" and (
        source.platform == "youtube" or source.platform == "bilibili" and source.id.startswith("BV")
    ):
        return CapabilitySet(inspect=True, captions=True)
    return CapabilitySet()


class OpenCLIProvider:
    name = "opencli"

    def __init__(self, settings: SootaSettings) -> None:
        if "opencli" in settings.routing.disabled_providers:
            raise InputError("opencli 已在来源策略中停用。")
        self.settings = settings
        self.runtime = OpenCLIRuntime(settings)
        self.profile = resolve_profile(settings.opencli.profile)
        scope = hashlib.sha256(self.profile.encode()).hexdigest()[:16]
        self.cache = CacheStore(settings.cache_dir / "opencli" / scope)
        self.records: list[RequestRecord] = []
        self.version: str | None = None

    def _run(self, site: str, command: str, args: list[str]) -> list[dict[str, Any]]:
        with self.runtime.lock():
            binary, _ = self.runtime.resolve()
            version = run_process([binary, "--version"], timeout=15, max_bytes=65536)
            if version.returncode:
                raise RuntimeUnavailable("OpenCLI 无法启动。")
            self.version = version.stdout.strip()
            preflight(self.version, self.profile)
            argv = [binary]
            if self.profile:
                argv += ["--profile", self.profile]
            argv += [site, command, *args, "-f", "json"]
            try:
                result = run_process(
                    argv,
                    timeout=self.settings.opencli.timeout_seconds,
                    max_bytes=self.settings.opencli.max_output_bytes,
                )
            except FileNotFoundError as exc:
                raise RuntimeUnavailable("OpenCLI 程序已不可用。") from exc
            except SourceError as exc:
                raise process_failure(exc, read_only=True) from exc
        self.records.append(
            RequestRecord(
                endpoint=f"opencli:{site}/{command}", billed=False, estimated_cost_usd=0, note=f"version:{self.version}"
            )
        )
        if result.returncode:
            raise failure(result, operation=f"{site}/{command}", read_only=True)
        try:
            rows = json.loads(result.stdout)
        except ValueError as exc:
            raise invalid_json() from exc
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ContractError("OpenCLI JSON 必须是对象数组。")
        return rows

    def provenance(self) -> dict[str, Any]:
        return {
            "provider": self.name,
            "runtime_version": self.version,
            "profile": self.profile or "default",
            "captured_at": datetime.now(UTC).isoformat(),
        }

    def inspect(self, source: SourceRef) -> MediaItem:
        if not capabilities_for(source).inspect:
            raise SourceError("OpenCLI 尚未接入该来源的元数据命令。")
        cached = self.cache.get_json(source, "inspect")
        if cached and 0 <= time.time() - cached.get("timestamp", 0) < self.settings.opencli.metadata_cache_seconds:
            item = MediaItem.model_validate(cached["item"])
            if item.source.cache_identity != source.cache_identity:
                raise ContractError("OpenCLI 缓存来源不匹配。")
            self.records.append(
                RequestRecord(endpoint="opencli:cache:inspect", billed=False, cache_hit=True, estimated_cost_usd=0)
            )
            return item
        target = source.canonical_url if source.platform == "youtube" else source.id
        args = [target]
        if source.bilibili_part is not None:
            args += ["--page", str(source.bilibili_part)]
        rows = self._run(source.platform, "video", args)
        item = normalize_video(source, rows)
        item.provenance = self.provenance()
        if source.bilibili_part is not None:
            item.provenance.update(part=source.bilibili_part, cid=item.extras["cid"])
        self.cache.put_json(source, "inspect", {"timestamp": time.time(), "item": item.model_dump(mode="json")})
        return item

    def resolve_catalog_source(self, source: SourceRef) -> SourceRef:
        if not capabilities_for(source).catalog:
            raise SourceError("OpenCLI 目录只接入 X 最近帖子快照。")
        return source

    def get_captions(self, item: MediaItem) -> CaptionAcquisition:
        source = item.source
        if not capabilities_for(source).captions:
            raise SourceError("该来源尚未接入 OpenCLI 字幕。")
        language = self.settings.default_language
        artifact = "captions-" + hashlib.sha256(language.encode()).hexdigest()[:12]
        cached = self.cache.get_json(source, artifact)
        if cached and 0 <= time.time() - cached.get("timestamp", 0) < self.settings.opencli.metadata_cache_seconds:
            result = CaptionAcquisition.model_validate(cached["result"])
            if result.status == TranscriptStatus.READY and result.payload is not None:
                self.records.append(
                    RequestRecord(endpoint="opencli:cache:captions", billed=False, cache_hit=True, estimated_cost_usd=0)
                )
                return result.model_copy(update={"cache_hit": True})
        command = "subtitle" if source.platform == "bilibili" else "transcript"
        target = source.canonical_url if source.platform == "youtube" else source.id
        args = [target, "--lang", language]
        if source.platform == "youtube":
            args += ["--mode", "raw"]
        elif source.bilibili_part is not None:
            args += ["--page", str(source.bilibili_part)]
        try:
            rows = self._run(source.platform, command, args)
        except CaptionsAbsent:
            return CaptionAcquisition(status=TranscriptStatus.MISSING, reason="empty_track_list")
        result = CaptionAcquisition(
            status=TranscriptStatus.READY if rows else TranscriptStatus.UNKNOWN,
            source=TranscriptSource.UNKNOWN if rows else None,
            payload=CaptionPayload(format=f"opencli-{source.platform}", body=rows) if rows else None,
            reason=None if rows else "empty_response",
        )
        return result

    def cache_captions(self, item: MediaItem, result: CaptionAcquisition) -> None:
        language = self.settings.default_language
        artifact = "captions-" + hashlib.sha256(language.encode()).hexdigest()[:12]
        self.cache.put_json(
            item.source,
            artifact,
            {
                "timestamp": time.time(),
                "provenance": self.provenance(),
                "requested_language": language,
                "result": result.model_dump(mode="json"),
            },
            redact=False,
        )

    def list_items(self, source: SourceRef, cursor: str | None = None, *, page_size: int = 100) -> CatalogPage:
        self.resolve_catalog_source(source)
        if cursor is not None or not 1 <= page_size <= 200:
            raise ContractError("OpenCLI 最近帖子仅支持 1–200 条快照，没有可续跑的分页游标。")
        rows = self._run("twitter", "tweets", [source.id, "--limit", str(page_size)])
        items: list[MediaItem] = []
        invalid = 0
        for row in rows[:page_size]:
            ident, body = row.get("id"), row.get("text")
            if not isinstance(ident, str) or not re.fullmatch(r"[0-9]+", ident) or not isinstance(body, str):
                invalid += 1
                continue
            author = str(row.get("author") or source.id).lstrip("@")
            handle = author if re.fullmatch(r"[A-Za-z0-9_]{1,15}", author) else source.id
            url = f"https://x.com/{handle}/status/{ident}"
            post = SourceRef(platform="twitter", kind="post", id=ident, url=url, canonical_url=url)
            items.append(
                MediaItem(
                    source=post,
                    title=body[:100],
                    text=body,
                    creator=author,
                    published_at=parse_date(row.get("created_at")),
                    provenance=self.provenance(),
                    extras={
                        key: json.dumps(value, ensure_ascii=False)
                        for key, value in row.items()
                        if key not in {"id", "text", "author", "url", "created_at"}
                    },
                )
            )
        warnings = ["最近帖子快照；上游可能静默返回部分结果，完整性未知，不代表全部历史或已追平。"]
        if invalid:
            warnings.append(f"{invalid} 条不符合契约；有效条目已保留。")
        if rows and not items:
            raise ContractError("OpenCLI 帖子响应没有可用的稳定 ID 和正文。")
        return CatalogPage(items=items, title=f"@{source.id}", completeness="unknown", warnings=warnings)


def parse_date(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            result = parsedate_to_datetime(value)
        except (ValueError, TypeError):
            return None
    return result if result.tzinfo else result.replace(tzinfo=UTC)


def normalize_video(source: SourceRef, rows: list[dict[str, Any]]) -> MediaItem:
    fields: dict[str, Any] = {}
    for row in rows:
        if not isinstance(row.get("field"), str) or "value" not in row or row["field"] in fields:
            raise ContractError("OpenCLI 元数据 field/value 契约不匹配。")
        fields[row["field"]] = row["value"]
    ident_key = "videoId" if source.platform == "youtube" else "bvid"
    if fields.get(ident_key) != source.id or not isinstance(fields.get("title"), str) or not fields["title"]:
        raise ContractError("OpenCLI 返回了不同视频或缺少标题。")
    part = source.bilibili_part
    if part is not None and (str(fields.get("page")) != str(part)
                             or not re.fullmatch(r"[1-9][0-9]*", str(fields.get("cid", "")))):
        raise ContractError("OpenCLI 返回的分 P 序号或视频片段 ID 与请求不匹配。")
    duration = re.search(r"(?:^|\()(\d+)s\)?$", str(fields.get("duration", "")))
    return MediaItem(
        source=source,
        title=fields["title"],
        creator=str(fields.get("channel" if source.platform == "youtube" else "author") or "") or None,
        published_at=parse_date(fields.get("publishDate" if source.platform == "youtube" else "publish_time")),
        duration_seconds=int(duration[1]) if duration else None,
        extras={str(key): str(value) for key, value in fields.items() if value is not None},
    )
