"""Native player identity, AI labels and normal playback boundaries."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from soota.providers import streaming


@pytest.mark.parametrize("caption_type,format_name", [(1, "srt"), (2, "vtt"), (3, "hls-vtt"), (99, "unsupported")])
def test_tencent_native_caption_format_is_not_guessed(caption_type, format_name):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required for browser contract")
    script = Path(streaming.__file__).with_name("streaming_browser.js").read_text().replace(
        "__SOOTA_REQUEST__", json.dumps({"platform": "tencent", "id": "Example"})
    )
    setup = r"""
const vm=require('node:vm');
const context={parseData:{vitem:{vid:'Example'},subtitleList:[{captionType:TYPE,url:'https://video.qq.com/sub',lang:'zh'}]}};
vm.runInNewContext(SCRIPT,{window:{SuperPlayer:{instancesMap:{one:{currentPlayItem:'Example',
 flowManager:{currentFlowNodeChain:{nodes:[{inputGetinfoCtx:context}]}}}}}},
 document:{title:'Example',body:{innerText:''}},location:{origin:'https://v.qq.com',pathname:'/x/page/Example.html'}
}).then(result=>process.stdout.write(result));
"""
    result = subprocess.run(
        [node, "-e", setup.replace("TYPE", str(caption_type)).replace("SCRIPT", json.dumps(script))],
        capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["tracks"][0]["format"] == format_name


def test_domestic_wait_does_not_start_hidden_media():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required for browser contract")
    script = Path(streaming.__file__).with_name("streaming_browser.js").read_text().replace(
        "__SOOTA_REQUEST__", json.dumps({"platform": "youku", "id": "Example"})
    )
    setup = r"""
const vm=require('node:vm');let playCalls=0;
const media={muted:false,play:()=>{playCalls++;}};
vm.runInNewContext(SCRIPT,{
  document:{title:'Example',body:{innerText:''},querySelectorAll:()=>[media]},
  location:{origin:'https://v.youku.com',pathname:'/v_show/id_Example.html'},
  setTimeout:(f)=>{f();},
}).then(()=>process.stdout.write(JSON.stringify({playCalls,muted:media.muted})));
"""
    result = subprocess.run([node, "-e", setup.replace("SCRIPT", json.dumps(script))],
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"playCalls": 0, "muted": True}


@pytest.mark.parametrize("case", ["ready", "wrong_id", "vip"])
def test_iqiyi_prefetch_is_bound_to_url_and_omits_unrelated_player_data(case):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required for browser contract")
    script = Path(streaming.__file__).with_name("streaming_browser.js").read_text().replace(
        "__SOOTA_REQUEST__", json.dumps({"platform": "iqiyi", "id": "v_Example001"})
    )
    setup = r"""
const vm=require('node:vm');const testcase=CASE;
const stage={playInfo:{isVIPMovie:testcase==='vip'},fastPlay:{patchToID:()=>123,_accData:{
  tvid:123,videoInfo:{tvId:123,title:'Example',payMark:0},
  dashData:{code:'A00000',data:{tvid:testcase==='wrong_id'?456:123,dstl:'https://meta.video.iqiyi.com',
    program:{stl:[{lid:1,srt:'/example.srt'}],video:[{signedUrl:'private-media'}]}}}
}}};
vm.runInNewContext(SCRIPT,{window:{playbackPageStageStatus:stage},
 document:{title:'Example',body:{innerText:''},querySelectorAll:()=>[]},
 location:{origin:'https://www.iqiyi.com',pathname:'/v_Example001.html',href:'https://www.iqiyi.com/v_Example001.html'},
 setTimeout:(f)=>{f();},
}).then(result=>process.stdout.write(result));
"""
    result = subprocess.run(
        [node, "-e", setup.replace("CASE", json.dumps(case)).replace("SCRIPT", json.dumps(script))],
        capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 0, result.stderr
    assert "private-media" not in result.stdout
    data = json.loads(result.stdout)
    if case == "wrong_id":
        assert "prefetched_manifest" not in data
    else:
        assert data["native_id"] == data["url_native_id"] == "123"
        assert data["restricted"] == (case == "vip")
        assert len(data["prefetched_manifest"]["data"]["program"]["stl"]) == 1
