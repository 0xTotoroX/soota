"""[INPUT]: 百度网盘个人视频播放链接、OpenCLI/Ego 登录上下文与已有字幕轨道。
[OUTPUT]: BaiduProvider 的元数据和原始字幕，显式保留 AI/语言及未知状态。
[POS]: 免费只读 Provider；复用浏览器传输、共享转换与账号隔离缓存，不生成字幕。
[PROTOCOL]: 变更时更新此头部，然后检查 AGENTS.md
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
import warnings
from pathlib import Path
from typing import Any

from soota.billing import provider_enabled
from soota.config import SootaSettings
from soota.errors import AuthBudgetError, ContractError, InputError, SourceError
from soota.models import (
    CapabilitySet,
    CaptionAcquisition,
    CaptionPayload,
    CaptionTrack,
    MediaItem,
    RequestRecord,
    SourceRef,
    TranscriptSource,
    TranscriptStatus,
)
from soota.providers.browser import download_caption, official_url, read_opencli
from soota.providers.opencli_context import resolve_profile
from soota.providers.opencli_runtime import OpenCLIRuntime, RuntimeUnavailable
from soota.providers.process import run_process
from soota.providers.ytdlp import select_track
from soota.storage.cache import CacheStore


def capabilities_for(source: SourceRef) -> CapabilitySet:
    supported = source.platform == "baidu_netdisk" and source.kind == "video"
    return CapabilitySet(inspect=supported, captions=supported)


def subtitle_url(value: str) -> str:
    return official_url(value, ("baidu.com", "baidupcs.com", "baidubce.com"))


def parse_manifest(body: str) -> list[dict[str, Any]]:
    if not body.lstrip("\ufeff \r\n").startswith("#EXTM3U"):
        raise ContractError("百度字幕清单不是有效的 M3U8。")
    lines = body.splitlines()
    tracks = []
    for index, line in enumerate(lines):
        if not line.startswith("#EXT-X-MEDIA:"):
            continue
        attrs = {
            key: value.strip('"') for key, value in re.findall(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', line.split(":", 1)[1])
        }
        if attrs.get("TYPE") != "SUBTITLES":
            continue
        url = attrs.get("URI")
        if not url and index + 1 < len(lines) and not lines[index + 1].startswith("#"):
            url = lines[index + 1].strip()
        if not url:
            raise ContractError("百度字幕轨道缺少下载地址。")
        marker = attrs.get("AI-SUB")
        kind = (
            TranscriptSource.AUTO
            if marker == "YES"
            else (TranscriptSource.OFFICIAL if marker == "NO" else TranscriptSource.UNKNOWN)
        )
        tracks.append(
            {
                "url": subtitle_url(url),
                "language": {"中文": "zh", "英文": "en"}.get(
                    attrs.get("LANGUAGE", ""), attrs.get("LANGUAGE", "").replace("_", "-")
                ),
                "name": attrs.get("NAME"),
                "kind": kind,
            }
        )
    return tracks


class BaiduProvider:
    name = "baidu"

    def __init__(self, settings: SootaSettings) -> None:
        if not provider_enabled(settings, self.name):
            raise InputError("百度字幕或其浏览器连接已停用。")
        self.settings = settings
        self.runtime = OpenCLIRuntime(settings)
        self.profile = (
            resolve_profile(settings.opencli.profile) if settings.baidu.browser == "opencli" else "ego-default"
        )
        self.records: list[RequestRecord] = []
        self.identities: dict[str, dict[str, Any]] = {}

    def _read(self, source: SourceRef, mode: str) -> dict[str, Any]:
        script = Path(__file__).with_name("baidu_browser.js").read_text(encoding="utf-8")
        script = script.replace(
            "__SOOTA_REQUEST__",
            json.dumps(
                {
                    "url": source.canonical_url,
                    "mode": mode,
                    "max_bytes": self.settings.opencli.max_output_bytes,
                }
            ),
        )
        if self.settings.baidu.browser == "ego":
            return self._checked_read(self._read_ego(source, script), mode)
        value = read_opencli(
            self.settings,
            source,
            script,
            profile=self.profile,
            operation="baidu/subtitle",
            session_prefix="soota-baidu",
            runtime=self.runtime,
            runner=run_process,
        )
        return self._checked_read(value, mode)

    def _checked_read(self, value: Any, mode: str) -> dict[str, Any]:
        self.records.append(
            RequestRecord(endpoint=f"baidu:{self.settings.baidu.browser}:{mode}", billed=False, estimated_cost_usd=0)
        )
        if not isinstance(value, dict):
            raise ContractError("百度浏览器采集结果不是对象。")
        if value.get("status") == "auth":
            raise AuthBudgetError("百度网盘需要登录或目标文件的访问权限。")
        return value

    def _read_ego(self, source: SourceRef, script: str) -> dict[str, Any]:
        binary = shutil.which("ego-browser")
        if not binary:
            raise RuntimeUnavailable("未找到 Ego 浏览器连接工具。")
        # A stable name resumes a failed read instead of creating another browser space.
        name = "soota-baidu-" + hashlib.sha256(source.canonical_url.encode()).hexdigest()[:16]
        external = self.settings.baidu.ego_space_id
        choose = f"await taskSpace({external})" if external else f"await taskSpace({json.dumps(name)})"
        program = f"""const task = {choose};
const target = new URL({json.dumps(source.canonical_url)});
const tabs = await task.tabs();
const matching = tabs.find(t => t.label && t.openedBy === "agent" && (() => {{
  try {{ const u = new URL(t.url); return u.origin === target.origin && u.pathname === target.pathname &&
    u.searchParams.get("path") === target.searchParams.get("path"); }} catch {{ return false; }}
}})());
const page = matching ? task.page(matching.label) : {("await task.newPage()" if external else 'task.page("p1")')};
console.log("SOOTA_BAIDU_SESSION:" + JSON.stringify({{space_id: task.spaceId}}));
if (!matching) {{
  try {{ await page.goto(target.href, {{timeout: 25000}}); }}
  catch (error) {{ if (!String(error).includes("navigation committed")) throw error; }}
}}
const value = await page.evaluate({json.dumps(script)});
if (value?.status === "auth" && {json.dumps(external is None)}) await task.handOff();
console.log("SOOTA_BAIDU_RESULT:" + JSON.stringify(value));
"""
        result = run_process(
            [binary, "nodejs", "-e", program],
            timeout=self.settings.opencli.timeout_seconds,
            max_bytes=self.settings.opencli.max_output_bytes,
        )
        values: dict[str, Any] = {}
        # Ego emits console output on stderr; other supported CLI builds use stdout.
        for line in (result.stdout + "\n" + result.stderr).splitlines():
            for marker in ("SOOTA_BAIDU_SESSION:", "SOOTA_BAIDU_RESULT:"):
                if line.startswith(marker):
                    try:
                        values[marker] = json.loads(line[len(marker) :])
                    except ValueError:
                        raise ContractError("Ego 读取结果的 JSON 不完整。") from None
        if result.returncode or "SOOTA_BAIDU_RESULT:" not in values:
            # 权限提示或接管时保留原空间，不能另建会话绕过用户操作。
            raise SourceError(
                "Ego 百度字幕读取尚未完成。",
                hint="如浏览器出现权限或登录提示，请处理后恢复原任务。",
                details={"browser_session": values.get("SOOTA_BAIDU_SESSION:")},
            )
        session = values.get("SOOTA_BAIDU_SESSION:", {}).get("space_id")
        if type(session) is not int:
            raise ContractError("Ego 未返回自有任务空间。")
        value = values["SOOTA_BAIDU_RESULT:"]
        if not isinstance(value, dict):
            raise ContractError("Ego 百度字幕结果不是对象。")
        if not external and value.get("status") != "auth":
            cleanup = f"const task = await taskSpace({session}); await task.finish({{keep: []}});"
            try:
                closed = run_process([binary, "nodejs", "-e", cleanup], timeout=20, max_bytes=65536)
                if closed.returncode:
                    warnings.warn("百度字幕已读取，但 Ego 临时任务空间清理失败。", RuntimeWarning, stacklevel=2)
            except SourceError:
                warnings.warn("百度字幕已读取，但 Ego 临时任务空间清理超时。", RuntimeWarning, stacklevel=2)
        return value

    def _cache(self, data: dict[str, Any]) -> CacheStore | None:
        if not data.get("account"):
            return None
        key = [
            self.profile,
            data["account"],
            data["fsid"],
            data.get("md5"),
            data.get("size"),
            self.settings.default_language,
        ]
        scope = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()
        return CacheStore(self.settings.cache_dir / "baidu" / scope)

    def inspect(self, source: SourceRef) -> MediaItem:
        if not capabilities_for(source).inspect:
            raise SourceError("百度字幕仅支持个人网盘的视频播放页。")
        data = self._read(source, "inspect")
        if data.get("status") != "ready" or not isinstance(data.get("fsid"), str):
            raise SourceError("未能核实百度视频的文件身份。", hint="确认目标播放页可正常打开并已登录。")
        self.identities[source.cache_identity] = data
        duration = data.get("duration")
        return MediaItem(
            source=source,
            title=data.get("title"),
            duration_seconds=int(duration) if isinstance(duration, (int, float)) else None,
            provenance={
                "provider": self.name,
                "read_existing_only": True,
                "file_identity": hashlib.sha256(
                    json.dumps(
                        [self.profile, data.get("account"), data["fsid"], data.get("md5"), data.get("size")]
                    ).encode()
                ).hexdigest()
                if data.get("account")
                else None,
            },
        )

    def get_captions(self, item: MediaItem) -> CaptionAcquisition:
        identity = self.identities.get(item.source.cache_identity)
        if identity is None:
            raise ContractError("百度字幕读取前必须核实文件身份。")
        cache = self._cache(identity)
        cached = cache.get_json(item.source, "captions") if cache else None
        if cached and 0 <= time.time() - cached.get("timestamp", 0) < self.settings.opencli.metadata_cache_seconds:
            result = CaptionAcquisition.model_validate(cached["result"])
            if result.status == TranscriptStatus.READY and result.payload:
                self.records.append(
                    RequestRecord(endpoint="baidu:cache:captions", billed=False, estimated_cost_usd=0, cache_hit=True)
                )
                return result.model_copy(update={"cache_hit": True})
        data = self._read(item.source, "captions")
        if not data.get("fsid"):
            return CaptionAcquisition(status=TranscriptStatus.UNKNOWN, reason="file_metadata_unavailable")
        if any(data.get(key) != identity.get(key) for key in ("account", "fsid", "md5", "size")):
            raise ContractError("百度字幕读取期间账号或文件发生变化。")
        if data.get("status") != "ready" or not isinstance(data.get("manifest"), str):
            return CaptionAcquisition(status=TranscriptStatus.UNKNOWN, reason="subtitle_manifest_unavailable")
        tracks = parse_manifest(data["manifest"])
        selected = select_track(
            {kind.value: [t["language"] for t in tracks if t["kind"] == kind] for kind in TranscriptSource},
            self.settings.default_language,
        )
        if not selected:
            # 空清单也可能表示尚未生成，不能据此请求生成或触发 ASR。
            return CaptionAcquisition(status=TranscriptStatus.UNKNOWN, reason="no_existing_subtitle_tracks")
        chosen = next(t for t in tracks if (t["language"], t["kind"]) == selected)
        body = self._download(chosen["url"])
        if body.lstrip().startswith("#EXTM3U"):
            raise ContractError("百度返回了分片字幕；尚未核实完整拼接，未冒充完整字幕。")
        format_name = "vtt" if body.lstrip("\ufeff \r\n").startswith("WEBVTT") else "srt"
        return CaptionAcquisition(
            status=TranscriptStatus.READY,
            source=chosen["kind"],
            language=chosen["language"] or None,
            tracks=[CaptionTrack(language=t["language"], name=t["name"], kind=t["kind"]) for t in tracks],
            payload=CaptionPayload(format=format_name, body=body),
        )

    def _download(self, url: str) -> str:
        return download_caption(
            self.settings,
            url,
            domains=("baidu.com", "baidupcs.com", "baidubce.com"),
            referer="https://pan.baidu.com/",
            records=self.records,
            endpoint="baidu:subtitle-body",
        )

    def cache_captions(self, item: MediaItem, result: CaptionAcquisition) -> None:
        cache = self._cache(self.identities[item.source.cache_identity])
        if cache is not None and result.status == TranscriptStatus.READY:
            cache.put_json(
                item.source,
                "captions",
                {"timestamp": time.time(), "result": result.model_dump(mode="json")},
                redact=False,
            )
