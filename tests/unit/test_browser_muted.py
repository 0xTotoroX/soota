"""Exercise native mute ordering and failure boundaries without a real browser."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from soota.providers import browser


@pytest.mark.parametrize("fail", ["", "mute", "identity", "read", "capture"])
def test_native_mute_precedes_navigation_and_only_owned_tab_is_closed(tmp_path, fail):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required for browser transport contract")
    trace = tmp_path / "trace.jsonl"
    client = tmp_path / "client.mjs"
    client.write_text(
        "import {appendFileSync} from 'node:fs';\n"
        f"const fail={json.dumps(fail)}, trace={json.dumps(str(trace))};\n"
        r"""
export const state={url:'',muted:false};
export const record=(event)=>appendFileSync(trace,JSON.stringify(event)+'\n');
export async function sendCommand(action, params) {
  if(action!=='chrome-call')throw Error('unexpected action');
  const args=params.chromeArgs;
  record([params.chromeMethod,...args]);
  switch(params.chromeMethod) {
    case 'tabs.query':return [{id:99,windowId:8}];
    case 'tabs.create':state.url=args[0].url;return {id:42};
    case 'tabs.update':
      if(args[0]!==42)throw Error('touched unrelated tab');
      state.muted=fail!=='mute';return {mutedInfo:{muted:state.muted}};
    case 'tabs.get':return {url:state.url,mutedInfo:{muted:state.muted}};
    case 'tabs.remove':if(args[0]!==42)throw Error('closed unrelated tab');return null;
    default:throw Error('unexpected Chrome method');
  }
}
export async function bindTab(){record(['bind']);}
export async function sendCommandFull(action,params){
  if(action!=='navigate'||!state.muted)throw Error('navigation before mute');
  record(['navigate',params.url]);state.url=params.url;return {page:'owned-target'};
}
export const failure=fail;
"""
    )
    page = tmp_path / "page.mjs"
    page.write_text(
        "import {state,record,failure} from './client.mjs';\n"
        """
export class Page {
  setActivePage(value){if(value!=='owned-target')throw Error('wrong page');}
  async evaluate(script){
    if(script==='location.href')return failure==='identity'?'https://unrelated.invalid/':state.url;
    record(['read']);if(failure==='read')throw Error('tab_private_response_must_not_leak');
    return {status:'ready'};
  }
  async startNetworkCapture(pattern){record(['capture-start',pattern]);return true;}
  async readNetworkCapture(){return [
    {url:'https://cache.video.iqiyi.com/dash?tvid=123&token=private-token',responseStatus:200,
     responsePreview:'{"code":"A00000"}',captureComplete:true,responseBodyTruncated:false,
     requestHeaders:{Cookie:'private-cookie'},responseHeaders:{'Set-Cookie':'private-cookie'}},
    {url:'https://media.iqiyi.com/example.ts',responsePreview:'private-media'},
  ];}
  async closeWindow(){record(['release']);}
}
"""
    )
    request = {
        "page_module": page.as_uri(),
        "client_module": client.as_uri(),
        "profile": "test-context",
        "session": "soota-captions-test",
        "url": "https://v.qq.com/x/page/a1234567890.html",
        "script": "READ_ONLY",
        "max_bytes": 10000,
    }
    if fail == "capture":
        request["capture_pattern"] = "cache.video.iqiyi.com/dash|mtop.youku.play.ups.appinfo.get"
    result = subprocess.run(
        [node, str(Path(browser.__file__).with_name("browser_muted.js"))],
        input=json.dumps(request),
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.stdout, result.stderr
    value = json.loads(result.stdout)
    events = [json.loads(line) for line in trace.read_text().splitlines()]
    names = [event[0] for event in events]
    assert events[-2:] == [["release"], ["tabs.remove", 42]]
    assert names.index("tabs.create") < names.index("tabs.update")
    assert events[names.index("tabs.create")][1]["url"].startswith("data:text/html,")
    if fail in {"mute", "identity"}:
        assert "navigate" not in names and "read" not in names
    else:
        assert names.index("tabs.update") < names.index("navigate") < names.index("read")
    if fail in {"mute", "identity", "read"}:
        assert result.returncode == 1 and "error" in value
        assert "private_response" not in result.stdout + result.stderr
    elif fail == "capture":
        assert result.returncode == 0 and value["browser_muted"] is True
        assert names.index("capture-start") < names.index("navigate")
        response = value["value"]["responses"]
        assert len(response) == 1 and response[0]["request_id"] == "123"
        assert "private-" not in result.stdout
        assert "Headers" not in result.stdout
    else:
        assert result.returncode == 0 and value == {"value": {"status": "ready"}, "browser_muted": True}
