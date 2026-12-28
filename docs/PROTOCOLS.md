# 三套协议对照：Hermes 渲染器（grok 形状） × MOSS-Live × 千问 Qwen-Omni-Realtime

结论先行：**上游两家接口不一样**，能复用的是渲染器侧（插件 + 本地端点 +
工具转交语义）。桥的共性是“对渲染器只说 grok 形状、对上游说上游形状”；
差异全在适配器内部。

## 1. 连接与鉴权

| | 渲染器 ↔ 本地桥 | 桥 ↔ MOSS | 桥 ↔ 千问 |
|---|---|---|---|
| 地址 | `ws://127.0.0.1:<port>/realtime` | `wss://api.moss.cn/v1/realtime?model=moss-live-1.1` | `wss://<workspace>.<region>.maas.aliyuncs.com/api-ws/v1/realtime?model=<model>` |
| 鉴权 | 子协议 `xai-client-secret.<bridge-token>`（渲染器自带形状，桥在本地校验） | 握手头 `Authorization: Bearer <MOSS Key>` | 握手头 `Authorization: Bearer <DashScope Key>` |
| Key 存放 | 本地 `.env`，不进浏览器 | 同左，桥持有 | 同左，桥持有 |

> 浏览器 WebSocket 不能带自定义 Authorization 头，这是“必须有本地桥持 Key”的根本原因。

## 2. 事件形状

- **渲染器 / 千问**：OpenAI-Realtime 家族，消息形如 `{"type": "session.update", ...}`。
- **MOSS**：自定义，消息形如 `{"action": "session.update", "data": {...}}`；
  音频走**二进制帧**，并用紧邻的 `response.audio.context`（携带 run/turn/chunk id）配对。

共同概念（名字相近、字段要逐个对）：

| 概念 | 渲染器 | MOSS | 千问 |
|---|---|---|---|
| 建会话 | （无 session.created，直接等 session.updated） | `attach_session` → `session_attached` 后才算就绪 | `session.created` → `session.update` → `session.updated` |
| 配置会话 | `session.update {session:{...}}` | 需三步：`session.update`（人设/instructions/工具）+ `media.configure`（采样率/playback）+ 可选 `change_voice`，每步等回执且 error 必须为空（任一字段非法整条失效） | `session.update` 一步，字段更接近 OpenAI 形状 |
| 上行音频 | base64 的 `input_audio_buffer.append`（16k PCM） | 解码 base64 后按实时节奏发二进制帧，停话后继续发静音帧 | 基本原样透传（pcm） |
| 下行音频 | `response.audio.delta`（base64） | 二进制帧 + `response.audio.context` 配对后合成 delta | `response.audio.delta` 原样 |
| 打断 | `conversation.item.truncate` | `response.audio.stop` → 停发该 run + 合成 cancelled 的 `response.done` | `response.done` 状态透传为主 |
| 工具调用 | 平铺 `{type:function,name,description,parameters}` | 平铺，`response.function_call_arguments.done` 的 data 里取 call_id/name/arguments | 需改嵌套 `{type:function,function:{...}}`，事件侧与渲染器同形 |
| 工具结果回填 | `conversation.item.create{function_call_output}` + `force_message` 原样播报 | 先回执（状态文本改“已受理正在处理”防嘴模型重调），等 `conversation.item.created` 后用 `response.create{speech,interrupt}` 原样播报（≤2000 字分段） | 改写状态型输出为明确指令（防循环重调），`force_message` 转 `<system>原样说出…</system>` 消息 + `response.create` |
| 原样播报 | `force_message`（xAI 专有项） | MOSS 无此项 → `response.create{speech}` | 千问无此项 → 系统消息 + `response.create` |
| 待机省钱 | 无此概念（靠桥设） | `idle_timeout_s` + `wake_policy{speech}`，静默进待机价 | 无对应参数，按千问侧计价 |

## 3. 桥的共性骨架（两个适配器共享的设计）

1. 一条渲染器 WS = 一个上游会话；
2. 密钥只在本地桥，日志只记事件名与用量数字，不记音频/转写/密钥；
3. 工具结果“防死循环”改写：渲染器先回的只是状态确认，嘴模型若把它读成
   “还没答出来”会反复重调同一工具，所以桥改写成大白话说明；
4. 每轮先调工具的硬规则（防止嘴模型不调工具就自答“让我查一下”）写进 instructions；
5. 渲染器问候语是写死的英文，桥在翻译层替换为配置的中文问候。

## 4. MOSS 接入要点（实测笔记）

- 握手后第一条必须是 `attach_session`（`delegation:none`，Hermes 自己就是后台大脑，
  不要再启用 MOSS 的委派）；等 `session_attached` 存好 `session_id`。
- `session.update`：`reply_language` 只能填代码（如 `zh`，填 `zh-CN` 整条失败）；
  persona.prompt ≤ 8000 字、instructions 累计 ≤ 16000；未知字段整条拒绝。
- `media.configure` 输出 `pcm16/24000`、`playback:"server"`（服务端代确认播放完成，
  简单但打断时“实际听到哪句”不精确）；语速用 `media.output.configure{speed}`。
- 音色：公开音色 `GET /v1/audio/voices/public`（需 Key，分页游标），
  `change_voice` 的 `voice_name` 是列表里 `data[].id`（UUID），通话中切换下一轮生效。
- 结束必须走完：`session.close` 后保持连接等 `session.closed`（≤5s）读 `data.usage`，
  直接断线收不到用量回执。单连接最长 60 分钟。
- 计费：语音活跃约 ¥0.25/分钟、待机约 ¥0.05/分钟（以官方价格页为准）；
  加入时预占约 3 分钟额度做余额校验。

## 5. 千问接入要点

- 模型默认 `qwen3.8-omni-flash-realtime`，也可用 `qwen3.5-omni-plus-realtime` 等，
  改 `QWEN_LIVE_MODEL` 即可；端点区域由 `QWEN_LIVE_REGION` 决定。
- `session.update` 需：`modalities:["text","audio"]`、扁平的
  `input/output_audio_format:"pcm"`、`voice`；工具要嵌套为
  `{type:"function", function:{name,description,parameters}}`；
  `turn_detection` 只保留 `type`（默认 `server_vad`）与 `silence_duration_ms`。
- 其余事件（音频 append、转写、工具调用下行）与渲染器同形，直接透传即可。
