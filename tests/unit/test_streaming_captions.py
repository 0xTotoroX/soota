import copy
import json

import pytest

from soota.billing import provider_enabled
from soota.errors import AuthBudgetError, ContractError, SourceError
from soota.models import TranscriptMode, TranscriptSource, TranscriptStatus
from soota.pipeline import estimate
from soota.providers import streaming
from soota.providers.priority import quote_rows
from soota.routing import CAPTION_ONLY_PLATFORMS, recognize
from soota.transcripts.formats import read_cues

URLS = {
    "tencent": "https://v.qq.com/x/page/a1234567890.html",
    "youku": "https://v.youku.com/v_show/id_XExample123==.html",
    "iqiyi": "https://www.iqiyi.com/v_Example001.html",
}


def response(platform, tracks=True):
    source = recognize(URLS[platform])
    page = {"url": source.canonical_url, "title": "Synthetic video", "restricted": False}
    if platform == "tencent":
        return {
            **page,
            "native_id": source.id,
            "manifest_ready": True,
            "duration": 20,
            "tracks": [{"url": "https://video.qq.com/example.srt", "language": "zh", "format": "srt"}]
            if tracks
            else [],
        }
    if platform == "youku":
        body = {
            "data": {
                "enc": 0,
                "e": {"code": 0},
                "data": {
                    "video": {"encodeid": source.id + "==", "title": "Synthetic video", "seconds": 20, "limited": 0},
                    "controller": {"pay_info_ext": '{"can_play":true}'},
                    "subtitle": [
                        {
                            "url": "https://subtitle.alicdn.com/example.srt",
                            "subtitle_info_code": "zh",
                            "auto_translation": True,
                        }
                    ]
                    if tracks
                    else [],
                },
            }
        }
        row = {
            "host": "un-acs.youku.com",
            "path": "/h5/mtop.youku.play.ups.appinfo.get/1.1/",
            "body": "callback(" + json.dumps(body) + ");",
        }
    else:
        body = {
            "code": "A00000",
            "data": {
                "tvid": 123,
                "dstl": "https://meta.video.iqiyi.com",
                "program": {
                    "stl": [{"lid": 1, "ss": 1, "srt": "/example.srt"}] if tracks else [],
                },
            },
        }
        row = {"host": "cache.video.iqiyi.com", "path": "/dash", "request_id": "123", "body": json.dumps(body)}
    return {"page": json.dumps(page), "responses": [{**row, "status": 200, "complete": True}]}


@pytest.mark.parametrize("platform", URLS)
def test_captions_only_route_and_free_estimate(settings, platform):
    source = recognize(URLS[platform] + "?tracking=example")
    caps = streaming.capabilities_for(source)
    assert source.platform == platform and platform in CAPTION_ONLY_PLATFORMS
    assert caps.inspect and caps.captions and not caps.audio and not caps.catalog
    assert "?" not in source.canonical_url
    row = quote_rows(settings, source, "captions", ["streaming"])[0]
    assert row["estimated_cost_usd"] == 0
    result = estimate(settings, URLS[platform], transcript=TranscriptMode.AUTO, provider="auto")
    assert result.data["provider"] == "streaming" and result.data["conditional_audio"] is None
    with pytest.raises(Exception, match="已有字幕"):
        estimate(settings, URLS[platform], transcript=TranscriptMode.ASR)


@pytest.mark.parametrize("platform", URLS)
def test_existing_caption_uses_shared_conversion(settings, monkeypatch, platform):
    raw = response(platform)
    monkeypatch.setattr(streaming, "read_muted_opencli", lambda *args, **kwargs: raw)
    monkeypatch.setattr(
        streaming, "download_caption", lambda *args, **kwargs: "1\n00:00:01,000 --> 00:00:02,000\nExample caption\n"
    )
    provider = streaming.StreamingProvider(settings)
    item = provider.inspect(recognize(URLS[platform]))
    acquired = provider.get_captions(item)
    cues = read_cues(acquired.payload.format, acquired.payload.body)
    assert acquired.status == TranscriptStatus.READY and len(cues) == 1
    assert acquired.source == (TranscriptSource.AUTO if platform == "youku" else TranscriptSource.UNKNOWN)
    assert item.provenance["browser_muted"] is True
    assert all(not row.billed for row in provider.records)


@pytest.mark.parametrize("platform", URLS)
def test_empty_manifest_is_unknown_and_never_downloads(settings, monkeypatch, platform):
    monkeypatch.setattr(streaming, "read_muted_opencli", lambda *args, **kwargs: response(platform, tracks=False))

    def forbidden(*args, **kwargs):
        pytest.fail("Empty manifests must not download or generate subtitles")

    monkeypatch.setattr(streaming, "download_caption", forbidden)
    provider = streaming.StreamingProvider(settings)
    item = provider.inspect(recognize(URLS[platform]))
    acquired = provider.get_captions(item)
    assert acquired.status == TranscriptStatus.UNKNOWN and acquired.reason == "no_existing_subtitle_tracks"


@pytest.mark.parametrize("platform", URLS)
def test_restricted_page_stops_before_download(platform):
    raw = response(platform)
    page = raw if platform == "tencent" else json.loads(raw["page"])
    page["restricted"] = True
    if platform != "tencent":
        raw["page"] = json.dumps(page)
    with pytest.raises(AuthBudgetError):
        streaming.manifest(recognize(URLS[platform]), raw)


def test_wrong_identity_truncated_and_foreign_response_are_rejected():
    source = recognize(URLS["youku"])
    raw = response("youku")
    raw["responses"][0]["complete"] = False
    with pytest.raises(SourceError):
        streaming.manifest(source, raw)
    raw = response("youku")
    raw["responses"][0]["host"] = "youku.com.unrelated.invalid"
    with pytest.raises(SourceError):
        streaming.manifest(source, raw)
    raw = response("tencent")
    raw["native_id"] = "different"
    with pytest.raises(SourceError):
        streaming.manifest(recognize(URLS["tencent"]), raw)
    raw["url"] = URLS["iqiyi"]
    with pytest.raises(ContractError):
        streaming.manifest(recognize(URLS["tencent"]), raw)


def test_multiple_iqiyi_videos_cannot_be_mixed():
    raw = response("iqiyi")
    other = copy.deepcopy(raw["responses"][0])
    body = json.loads(other["body"])
    body["data"]["tvid"] = 456
    other.update(request_id="456", body=json.dumps(body))
    raw["responses"].append(other)
    with pytest.raises(SourceError):
        streaming.manifest(recognize(URLS["iqiyi"]), raw)


def test_browser_disable_also_disables_streaming(settings):
    settings.routing.disabled_providers.add("opencli")
    assert not provider_enabled(settings, "streaming")
    with pytest.raises(Exception, match="停用"):
        streaming.StreamingProvider(settings)


@pytest.mark.parametrize("suffix", ["==.html", "%3D%3D.html", "%3D%3D", ""])
def test_official_youku_links_keep_the_same_identity(suffix):
    source = recognize("https://v.youku.com/v_show/id_XExample123" + suffix)
    assert source.id == "XExample123"
    assert source.canonical_url == "https://v.youku.com/v_show/id_XExample123.html"


@pytest.mark.parametrize("url", ["https://www.iq.com/play/abc123def45",
                                 "https://wetv.vip/en/play/abcdef12345",
                                 "https://www.youku.tv/v/v_show/id_XExample123.html"])
def test_international_sites_are_not_domestic_acceptance(url):
    with pytest.raises(SourceError):
        recognize(url)


def test_iqiyi_prefetched_manifest_uses_same_parser_and_identity_boundary():
    raw = response("iqiyi")
    page = json.loads(raw["page"])
    page.update(native_id="123", url_native_id="123",
                prefetched_manifest=json.loads(raw["responses"][0]["body"]))
    data = streaming.manifest(recognize(URLS["iqiyi"]), {"page": json.dumps(page), "responses": []})
    assert data["tracks"][0]["language"] == "zh-Hans"
    assert data["tracks"][0]["kind"] == "unknown"
    page["url_native_id"] = "456"
    with pytest.raises(ContractError):
        streaming.manifest(recognize(URLS["iqiyi"]), {"page": json.dumps(page)})
