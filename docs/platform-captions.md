# 视频平台已有字幕

本页列出的平台只接入已有字幕，支持 `transcript`、`context` 及字幕格式导出。不会请求平台生成字幕，也不会在没有字幕时下载音频或调用 ASR。视频下载、账号登录和字幕全文覆盖分别验收。

## 芒果 TV

单视频链接支持 `www.mgtv.com` / `w.mgtv.com` 的 `/b/`、`/v/`；`/h/` 规范为同一视频的 `/b/` 链接。使用现有 yt-dlp Provider，复用已配置的 yt-dlp 代理、浏览器选择和缓存。

```sh
soota ingest "https://www.mgtv.com/b/333652/7329822.html" \
  --want transcript,context --transcript captions-only --provider yt-dlp --max-cost 0 --json
```

`auto` 也能选择这条路线。字幕优先匹配实际请求语言；没有要求的轨道时，保留实际取得的语言。芒果字幕清单没有可信的人工/AI 标记，因此普通轨道记录 `source=unknown`，不根据多语言、节目名或字幕字段名猜测生成方式。使用 `--language zh` 时只能由实际中文轨道满足，不能以英语替代。

## 百度网盘

Provider 名为 `baidu`，平台标识为 `baidu_netdisk`。输入必须是个人网盘的目标视频播放页：

```sh
soota ingest "https://pan.baidu.com/pfile/video?path=%2FVideos%2Fexample.mp4" \
  --want transcript,context --transcript captions-only --provider baidu --max-cost 0 --json
```

在受管 LoreLab 中使用 `lorelab tool soota --` 加上原参数。浏览器可在 LoreLab 设置中选择，也可在 Soota 配置中设置：

```toml
[baidu]
browser = "ego" # 默认 opencli；也可用 SOOTA_BAIDU_BROWSER 临时选择
```

选择 Ego 时复用当前 Ego Lite 登录态，需要已安装 `ego-browser`。选择 OpenCLI 时先在 Browser Bridge 对应的 profile 登录，使用现有 `opencli.profile` / `OPENCLI_PROFILE`。不会复制 Cookie 或修改浏览器工具的安装包。停用 `baidu` 会阻止所有新采集；停用 `opencli` 只阻止选择 OpenCLI 的百度路线。

Agent 已拥有 Ego 任务空间时可临时传入 `SOOTA_BAIDU_EGO_SPACE_ID`，复用其中的自有播放页，Provider 不结束调用方空间。普通读取使用独立空间；失败时保留原空间并沿用稳定名称恢复，不新开空间绕过登录或用户控制。

读取流程为：打开自己拥有的临时播放页，核实文件元数据，复用该播放器实际请求的参数读取 `M3U8_SUBTITLE_SRT` 清单，再取得选中的字幕正文。清单中的 `AI-SUB=YES` 标记为 `auto`，`NO` 为 `official`，未提供标记时保留 `unknown`。同时兼容 URI 属性和百度清单的下一行地址。只接收已支持百度官方域名，逐块限制正文大小；失败、未知、登录限制和空清单都不会触发生成或转写。

缓存按浏览器上下文、账号、文件 ID、文件指纹/大小及请求语言隔离。没有账号身份时不保存可复用的字幕缓存；读取期间账号或文件变化时停止。复用统一内容包之前仍核实文件身份，避免同一 profile 换号后误用旧字幕。带签名的下载地址只在本次内存中使用，不进入缓存或请求日志。

当前限制：

- 分享链接和目录不会自动转存或遍历；请打开目标视频后复制播放页地址。
- 播放器的正常媒体请求尚未出现时返回未知，请先确认该播放页可正常加载；不会猜测会员参数。
- 只读取现成字幕文件；分片字幕清单尚未核实完整拼接时明确停止。
- “文稿”页面文本不作为有时间轴字幕的替代。
- OpenCLI 旧版位置参数 session 与新版 `--session` 形式在运行时检查，不以版本号猜测接口。

实测样本：芒果公开视频 `7329822` 取得 `zh-hk` 字幕 887 条，来源类型保留 `unknown`；已登录 Ego 的百度个人视频取得 64 条中文字幕，清单明确提供 `AI-SUB=YES`，记录为 `auto`。两者均成功转换为 context 和 SRT，未获取音频或调用 ASR。这是样本验证，不代表全部视频或分享链接均有字幕。

## 腾讯视频、优酷与爱奇艺国内站

独立 Provider 为 `streaming`；`auto` 按同一能力与费用规则选用。支持腾讯 `v.qq.com/x/page/…html`、`/x/cover/…/…html`，优酷 `v.youku.com/v_show/id_…html`，爱奇艺国内站 `www.iqiyi.com/v_…html` / `w_…html` 单视频链接。国际站不替代国内站验收。

```sh
soota ingest "播放页 URL" --provider streaming --want transcript,context \
  --transcript captions-only --subtitle-format srt,vtt --max-cost 0 --json
```

浏览器使用现有 OpenCLI profile（`opencli.profile` / `OPENCLI_PROFILE`）。先在自有静态空白标签上确认浏览器原生静音，再绑定并打开视频；读取结束再次核对静音并释放自有标签。无法确认静音、窗口或页面身份时停止，不退回可能有声的读取。Browser Bridge 需要原生标签管理、页面绑定及响应采集能力；不会自动升级或重启其他任务的连接。

腾讯读取当前播放器已解析的清单；仅在自有临时 URL 使用 `__debugSuper=1` 开启播放器句柄，不更改访问权限。优酷与爱奇艺读取本次网页实际收到的 UPS / dash 响应；爱奇艺也读取新版页面已有的预载 dash，交叉核对播放 URL 解出的 tvId 与预载视频身份；必要广告播放也保持静音。只选择已有独立文本轨道，正文复用 SRT、VTT、XML/TTML 转换器。腾讯原生类型 3 的 HLS 包装仅支持已结束、含一份完整 VTT 的点播清单；相对地址按最终清单地址解析，子文件继续校验官方域名、大小和 UTF-8。多分片、直播、加密、独立初始化和时间映射明确停止。ASS 与未识别格式同样停止；烧录在画面或翻译视频流里的文字不作为文本轨道。

没有明确生成方式的轨道保留 `unknown`；视频标注“含 AI 生成内容”不能证明字幕由 AI 生成。空轨道返回 `unknown`，不请求生成或启动 ASR。登录、试看与会员受限时停止。接口、签名地址和浏览器凭据不跨任务缓存，复用已有成品包前重新检查当前访问状态。具体视频的字幕下载、时间轴与全文覆盖仍须凭实际产物验收；元数据读取成功不代表取得字幕。

只读取网页自己的播放流程，不强制播放隐藏正片或广告元素，不跳过广告。部分国内站页面在广告结束后才加载播放信息；读取未完成保留未知状态，不能把早期空清单等同于没有字幕。

## 规划、验收与恢复

`plan create` 和 `providers priority show` 使用同一字幕能力和免费来源规则。`providers priority set mgtv captions ...`、`providers priority set baidu_netdisk captions ...` 可设置规则；本页平台均不生成条件 ASR 步骤。显式 `asr` 模式会在派发前拒绝。

先检查 `transcript_status`、真实语言、`transcript_source`、字幕条数及导出文件，再判断采集是否完成。平台返回的最后一个字幕时间点不必等于片尾，不据此单独宣称全片对白完整。登录或上游返回未知时保留原任务，处理原因后恢复；不要把一次空结果缓存为“没有字幕”。

实现参考：[yt-dlp 芒果提取器](https://github.com/yt-dlp/yt-dlp/blob/master/yt_dlp/extractor/mgtv.py)、[百度字幕清单的社区实现](https://github.com/hmjz100/BaiduNetDiskYouthMember)。本实现独立编写只读协议适配，不包含社区脚本的会员、广告或身份修改功能。
