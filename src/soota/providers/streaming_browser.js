/*
[INPUT]: 国内视频站的单视频身份；由原生静音传输在自有页中执行。
[OUTPUT]: 当前播放器身份、带原生格式的腾讯字幕清单及爱奇艺预载清单。
[POS]: 只读既有播放器数据；必要播放只在已静音的自有页发生。
[PROTOCOL]: 变更时更新此头部，然后检查 AGENTS.md
*/
(async () => {
  const request = __SOOTA_REQUEST__;
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  const page = () => ({url: location.origin + location.pathname, title: document.title,
    restricted: /试看已结束|试看结束|应版权方要求|内容暂时无法观看/.test(document.body?.innerText || "")});
  if (request.platform === "tencent") {
    for (let i = 0; i < 80; i++) {
      const player = Object.values(window.SuperPlayer?.instancesMap || {}).find(p => p.currentPlayItem === request.id);
      const context = player?.flowManager?.currentFlowNodeChain?.nodes?.find(n => n.inputGetinfoCtx)?.inputGetinfoCtx;
      const data = context?.parseData || player?.getinfoCtx?.parseData;
      if (data?.vitem?.vid === request.id) {
        return JSON.stringify({...page(), native_id: data.vitem.vid, title: data.title,
          duration: data.duration, restricted: !!context.error || !!data.preview || page().restricted,
          tracks: (data.subtitleList || []).map(t => ({url: t.url, language: t.lang,
            format: ({1: "srt", 2: "vtt", 3: "hls-vtt"})[t.captionType] || "unsupported",
            name: t.name})), manifest_ready: true});
      }
      await sleep(200);
    }
    return JSON.stringify({...page(), manifest_ready: false});
  }
  // 等待网页自己的播放流程；不强制播放隐藏的正片或广告媒体元素。
  for (let i = 0; i < 15; i++) {
    if (request.platform === "iqiyi") {
      const stage = window.playbackPageStageStatus;
      const fast = stage?.fastPlay;
      const acc = fast?._accData;
      const payload = acc?.dashData;
      const data = payload?.data;
      const nativeId = String(acc?.videoInfo?.tvId || "");
      const urlId = fast?.patchToID?.(location.href);
      if (nativeId && nativeId === String(urlId) && nativeId === String(acc.tvid) &&
          nativeId === String(data?.tvid) && payload.code && data.program) {
        return JSON.stringify({...page(), title: acc.videoInfo.title,
          native_id: nativeId, url_native_id: String(urlId),
          restricted: !!stage.playInfo?.isVIPMovie || Number(acc.videoInfo.payMark) > 0 || page().restricted,
          prefetched_manifest: {code: payload.code, data: {tvid: data.tvid, dstl: data.dstl,
            prv: data.prv, preview: data.preview, program: {stl: data.program.stl}}}});
      }
    }
    document.querySelectorAll("video,audio").forEach(media => {
      media.muted = true;
    });
    await sleep(1000);
  }
  return JSON.stringify({...page()});
})()
