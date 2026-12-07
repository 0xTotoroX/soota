"""[INPUT]: 腾讯/优酷/爱奇艺国内播放页，原生静音浏览器及已有字幕。
[OUTPUT]: 绑定视频身份的字幕正文，支持完整 VTT 的 VOD 包装；空轨道保持 unknown。
[POS]: 独立免费 Provider，只取已有字幕，转换继续委派共享格式层。
[PROTOCOL]: 变更时更新此头部，然后检查 AGENTS.md
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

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
from soota.providers.browser import download_caption, download_vod_caption, read_muted_opencli
from soota.providers.opencli_context import resolve_profile
from soota.providers.ytdlp import select_track
from soota.routing import BROWSER_CAPTION_PLATFORMS, recognize

DOMAINS = {
    "tencent": ("qq.com", "gtimg.cn", "gtimg.com", "v.smtcdns.com"),
    "youku": ("youku.com", "alicdn.com", "ykimg.com"),
    "iqiyi": ("iqiyi.com", "qiyi.com", "iqiyipic.com"),
}
PATTERNS = {"youku": "mtop.youku.play.ups.appinfo.get|/ups/get.json", "iqiyi": "cache.video.iqiyi.com/dash"}
IQ_LANGUAGES = {1: "zh-Hans", 2: "zh-Hant", 3: "en"}


def capabilities_for(source: SourceRef) -> CapabilitySet:
    supported = source.platform in BROWSER_CAPTION_PLATFORMS and source.kind == "video"
    return CapabilitySet(inspect=supported, captions=supported)


def _json(body: Any) -> dict[str, Any]:
    if isinstance(body, str):
        raw = body.strip()
        # 原生 UPS 既有 JSON 也有 JSONP；不执行返回的 JavaScript。
        if not raw.startswith("{") and "(" in raw and raw.rstrip(";").endswith(")"):
            raw = raw[raw.index("(") + 1 : raw.rfind(")")]
        try:
            body = json.loads(raw)
        except ValueError:
            raise ContractError("视频站元数据不是完整 JSON。") from None
    if not isinstance(body, dict):
        raise ContractError("视频站元数据结构不受支持。")
    return body


def _iqiyi_manifest(body: Any, request_id: str, title: str | None) -> dict[str, Any]:
    payload = _json(body)
    if payload.get("code") != "A00000":
        raise AuthBudgetError("爱奇艺播放信息受限或返回错误。")
    data = payload.get("data", {})
    native_id = str(data.get("tvid", ""))
    if not native_id or native_id != request_id:
        raise ContractError("爱奇艺字幕信息与原生视频身份不一致。")
    if data.get("prv") or data.get("preview"):
        raise AuthBudgetError("爱奇艺返回试看信息，未获取完整字幕。")
    tracks = []
    base = data.get("dstl") or ""
    for track in data.get("program", {}).get("stl") or []:
        format_name = next((fmt for fmt in ("srt", "webvtt", "xml") if track.get(fmt)), None)
        if format_name is None:
            raise ContractError("爱奇艺字幕格式尚未支持。")
        path = track[format_name]
        url = path if path.startswith(("https://", "http://")) else base.rstrip("/") + "/" + path.lstrip("/")
        tracks.append({"url": url, "format": "vtt" if format_name == "webvtt" else format_name,
                       "language": IQ_LANGUAGES.get(track.get("lid"), ""), "kind": "unknown"})
    return {"native_id": native_id, "title": title, "tracks": tracks}


def manifest(source: SourceRef, result: dict[str, Any]) -> dict[str, Any]:
    page = _json(result.get("page", result))
    actual = recognize(str(page.get("url", "")))
    if (actual.platform, actual.id) != (source.platform, source.id):
        raise ContractError("浏览器已离开目标视频，未获取其他视频的字幕。")
    if page.get("restricted"):
        raise AuthBudgetError("目标视频受登录、试看或会员权限限制，未获取完整字幕。")
    if source.platform == "tencent":
        if page.get("manifest_ready") is not True or page.get("native_id") != source.id:
            raise SourceError("尚未取得目标腾讯视频的完整播放信息。")
        return page
    if source.platform == "iqiyi" and "prefetched_manifest" in page:
        native_id = str(page.get("native_id", ""))
        if not native_id or native_id != str(page.get("url_native_id", "")):
            raise ContractError("爱奇艺预载信息与当前播放地址不一致。")
        return _iqiyi_manifest(page["prefetched_manifest"], native_id, page.get("title"))
    candidates = []
    for response in result.get("responses", []):
        host, path = response.get("host", ""), response.get("path", "")
        valid = (
            source.platform == "youku"
            and (host == "youku.com" or host.endswith(".youku.com"))
            and ("mtop.youku.play.ups.appinfo.get" in path or path == "/ups/get.json")
        ) or (source.platform == "iqiyi" and host == "cache.video.iqiyi.com" and path == "/dash")
        if not valid:
            continue
        if response.get("status") != 200 or response.get("complete") is not True:
            raise SourceError("视频站播放信息尚未完整返回。")
        data = _json(response.get("body"))
        if source.platform == "youku":
            wrapper = data.get("data", {})
            if isinstance(wrapper, dict) and "enc" in wrapper:
                if not isinstance(wrapper.get("data"), dict):
                    raise ContractError("优酷返回非明文播放信息，未尝试解密。")
                if wrapper.get("e", {}).get("code", 0):
                    raise AuthBudgetError("优酷播放信息受限。")
                data = wrapper.get("data", {})
            else:
                data = wrapper
            if not isinstance(data, dict):
                raise ContractError("优酷播放信息结构不受支持。")
            video = data.get("video", {})
            if str(video.get("encodeid", "")).rstrip("=") != source.id:
                continue
            pay = _json(data.get("controller", {}).get("pay_info_ext", {}))
            if video.get("limited") or pay.get("can_play") is False:
                raise AuthBudgetError("优酷目标视频受播放权限限制。")
            tracks = []
            for track in data.get("subtitle") or []:
                lang = track.get("subtitle_info_code", track.get("lang", ""))
                if isinstance(lang, list):
                    lang = "+".join(lang)
                tracks.append(
                    {
                        "url": track.get("url"),
                        "language": lang,
                        "kind": "auto" if track.get("auto_translation") in (True, 1) else "unknown",
                    }
                )
            candidates.append(
                {
                    "native_id": source.id,
                    "title": video.get("title"),
                    "duration": video.get("seconds"),
                    "tracks": tracks,
                }
            )
        else:
            candidates.append(_iqiyi_manifest(data, str(response.get("request_id", "")), page.get("title")))
    if not candidates or len({row["native_id"] for row in candidates}) != 1:
        raise SourceError("未取得唯一目标视频的播放信息，未将未知状态当作无字幕。")
    return candidates[-1]


class StreamingProvider:
    name = "streaming"

    def __init__(self, settings: SootaSettings) -> None:
        if not provider_enabled(settings, self.name):
            raise InputError("视频站字幕或其 OpenCLI 浏览器连接已停用。")
        self.settings = settings
        self.profile = resolve_profile(settings.opencli.profile)
        self.records: list[RequestRecord] = []
        self.manifests: dict[str, dict[str, Any]] = {}

    def inspect(self, source: SourceRef) -> MediaItem:
        if not capabilities_for(source).inspect:
            raise SourceError("视频站字幕仅支持腾讯、优酷和爱奇艺国内站单视频播放页。")
        script = (
            Path(__file__)
            .with_name("streaming_browser.js")
            .read_text(encoding="utf-8")
            .replace("__SOOTA_REQUEST__", json.dumps({"platform": source.platform, "id": source.id}))
        )
        url = source.canonical_url + ("?__debugSuper=1" if source.platform == "tencent" else "")
        raw = read_muted_opencli(
            self.settings,
            source,
            script,
            profile=self.profile,
            navigation_url=url,
            capture_pattern=PATTERNS.get(source.platform),
        )
        self.records.append(
            RequestRecord(endpoint=f"streaming:{source.platform}:manifest", billed=False, estimated_cost_usd=0)
        )
        if not isinstance(raw, (dict, str)):
            raise ContractError("视频站字幕读取结果不受支持。")
        data = manifest(source, _json(raw))
        self.manifests[source.cache_identity] = data
        duration = data.get("duration")
        return MediaItem(
            source=source,
            title=data.get("title"),
            duration_seconds=int(duration) if isinstance(duration, (int, float)) else None,
            provenance={
                "provider": self.name,
                "read_existing_only": True,
                "browser_muted": True,
                "native_video_id": data["native_id"],
            },
        )

    def get_captions(self, item: MediaItem) -> CaptionAcquisition:
        data = self.manifests.get(item.source.cache_identity)
        if data is None:
            raise ContractError("读取视频站字幕前必须核实视频身份和访问状态。")
        tracks = [{**track, "kind": TranscriptSource(track.get("kind", "unknown"))} for track in data["tracks"]]
        selected = select_track(
            {kind.value: [t.get("language", "") for t in tracks if t["kind"] == kind] for kind in TranscriptSource},
            self.settings.default_language,
        )
        if not selected:
            return CaptionAcquisition(status=TranscriptStatus.UNKNOWN, reason="no_existing_subtitle_tracks")
        chosen = next(t for t in tracks if (t.get("language", ""), t["kind"]) == selected)
        url = chosen.get("url")
        if not isinstance(url, str):
            raise ContractError("视频站字幕轨道缺少地址。")
        format_name = chosen.get("format") or urlsplit(url).path.rpartition(".")[2].lower()
        if format_name not in {"srt", "vtt", "xml", "ttml", "hls-vtt"}:
            raise ContractError("该视频站字幕格式尚未核实，未冒充完整字幕。")
        downloader = download_vod_caption if format_name == "hls-vtt" else download_caption
        body = downloader(
            self.settings,
            url,
            domains=DOMAINS[item.source.platform],
            referer=item.source.canonical_url,
            records=self.records,
            endpoint=f"streaming:{item.source.platform}:subtitle-body",
        )
        if body.lstrip().startswith("#EXTM3U"):
            raise ContractError("字幕是分片清单，尚未核实完整拼接。")
        return CaptionAcquisition(
            status=TranscriptStatus.READY,
            source=chosen["kind"],
            language=chosen.get("language") or None,
            tracks=[CaptionTrack(language=t.get("language", ""), kind=t["kind"], name=t.get("name")) for t in tracks],
            payload=CaptionPayload(format="vtt" if format_name == "hls-vtt" else format_name, body=body),
        )

    def cache_captions(self, item: MediaItem, result: CaptionAcquisition) -> None:
        # 不跨账号缓存播放接口、签名地址或会员状态；成品包仍由统一任务层保存。
        return None
