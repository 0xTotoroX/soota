import httpx
import pytest

from soota.errors import ContractError
from soota.providers import browser, streaming
from soota.routing import recognize
from soota.transcripts.conversion import convert_captions

VTT = "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nExample caption\n"
PLAYLIST = "#EXTM3U\n#EXT-X-PLAYLIST-TYPE:VOD\n#EXTINF:20,\nsub.vtt\n#EXT-X-ENDLIST\n"


def mock_http(monkeypatch, handler):
    client = httpx.Client
    monkeypatch.setattr(browser.httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(handler), **kw))


def test_native_tencent_vod_caption_uses_final_playlist_base_and_shared_conversion(settings, monkeypatch):
    requests = []

    def handler(request):
        requests.append(str(request.url))
        if request.url.path == "/caption.m3u8":
            return httpx.Response(302, headers={"Location": "/resolved/list.m3u8"})
        if request.url.path == "/resolved/list.m3u8":
            return httpx.Response(200, text=PLAYLIST)
        assert request.url.path == "/resolved/sub.vtt"
        return httpx.Response(200, text=VTT)

    mock_http(monkeypatch, handler)
    source = recognize("https://v.qq.com/x/page/a1234567890.html")
    raw = {"url": source.canonical_url, "native_id": source.id, "manifest_ready": True,
           "tracks": [{"url": "https://sub.v.smtcdns.com/caption.m3u8", "language": "zh", "format": "hls-vtt"}]}
    monkeypatch.setattr(streaming, "read_muted_opencli", lambda *a, **kw: raw)
    provider = streaming.StreamingProvider(settings)
    item = provider.inspect(source)
    result = convert_captions(provider.get_captions(item))
    assert len(result.segments) == 1 and result.segments[0].start_ms == 1000
    assert result.segments[0].text == "Example caption"
    assert len(requests) == 3 and len(provider.records) == 4
    assert all(not row.billed for row in provider.records)
    assert "smtcdns" not in str(item.provenance)


@pytest.mark.parametrize("playlist", [
    PLAYLIST.replace("#EXT-X-ENDLIST", ""),
    PLAYLIST.replace("#EXTINF:20,", "#EXT-X-KEY:METHOD=AES-128,URI=secret\n#EXTINF:20,"),
    PLAYLIST.replace("#EXTINF:20,", "#EXT-X-MAP:URI=init\n#EXTINF:20,"),
    PLAYLIST.replace("sub.vtt", "sub.vtt\n#EXTINF:20,\nnext.vtt"),
    PLAYLIST.replace("sub.vtt", "video.ts"),
    PLAYLIST.replace("sub.vtt", "https://qq.com.unrelated.invalid/private.vtt"),
])
def test_unsupported_or_foreign_playlist_stops_before_child_download(settings, monkeypatch, playlist):
    requests = []

    def handler(request):
        requests.append(request.url.path)
        return httpx.Response(200, text=playlist)

    mock_http(monkeypatch, handler)
    with pytest.raises(ContractError):
        browser.download_vod_caption(settings, "https://video.qq.com/caption.m3u8", domains=("qq.com",),
                                     referer="https://v.qq.com/", records=[], endpoint="test")
    assert requests == ["/caption.m3u8"]


@pytest.mark.parametrize("body", [
    "<html>login required</html>",
    VTT.replace("WEBVTT", "WEBVTT\nX-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:900000"),
])
def test_unverified_caption_timebase_is_rejected(settings, monkeypatch, body):
    mock_http(monkeypatch, lambda r: httpx.Response(200, text=PLAYLIST if r.url.path.endswith("m3u8") else body))
    with pytest.raises(ContractError):
        browser.download_vod_caption(settings, "https://video.qq.com/caption.m3u8", domains=("qq.com",),
                                     referer="https://v.qq.com/", records=[], endpoint="test")
