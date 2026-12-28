# hermes-live-bridge

把国内实时双工语音模型（MOSS-Live、通义千问 Qwen-Omni-Realtime）接进 Hermes 桌面端语音模式。

Bridge Hermes desktop's voice mode to domestic realtime duplex voice models
(MOSS-Live-1.1 and Qwen-Omni-Realtime), without modifying Hermes core source.

## 这是什么 / What this is

Hermes 桌面端的渲染器（renderer）只认固定的一张语音引擎表，里面 `grok-live` 一行
期待的是 xAI 形状的实时协议。本仓库用两件套把它指向本地桥：

1. **用户插件** `plugin/hermes-live-bridge/`：仅在内存里把 `grok-live` 这一行
   改指向本地桥。不动 Hermes 核心源码，Hermes 更新时最多需要重装插件。
2. **本地桥**（二选一，按上游协议不同）：
   - `bridges/moss_live_bridge.py` —— MOSS 用自定义 `{action, data}` 协议 + 二进制音频帧，
     需要完整状态机（attach/配置三件套、run 配对、工具续答、打断、待机）。
   - `bridges/qwen_live_bridge.py` —— 千问是 OpenAI-Realtime 形状，和渲染器基本同形，
     只需薄翻译：工具嵌套、`force_message` 转系统消息、状态输出防死循环改写。

```
桌面渲染器 (grok-live 形状)   <->   本地桥 (ws://127.0.0.1:18765/realtime)   <->   MOSS 云端 / 千问云端
                                        本地桥持有上游 API Key（.env 文件）
```

> 两家上游接口并不一样（见 `docs/PROTOCOLS.md`），能共用的是“渲染器这一侧”：
> 同一套插件、同一个本地端点形状、同一套工具转交语义。桥按上游分别适配。

## 状态 / Status

- **MOSS 桥**：已实测跑通（双工对话、打断、工具转交、静默待机、语速调节均验证过）；
  发布版与实测版仅差脱敏改动（路径/人设/音色改配置项）。
- **千问桥**：由已实测过的旧版桥还原并参数化；消息翻译有离线单元测试覆盖，
  发布版形态下首次实连前请先跑 `tests/`，再用小额额度自测。
- 依赖：Python 3.11+ 与 `bridges/requirements.txt`（仅 `websockets`）；
  桌面端为 Windows 实测，桥本体是跨平台 Python，仅自启脚本需按系统自行适配。

## 目录结构

```
bridges/   moss_live_bridge.py（MOSS 完整状态机） / qwen_live_bridge.py（千问薄翻译）
plugin/    hermes-live-bridge（只改 grok-live 一行的用户插件）
examples/  fake_renderer_test.py（假渲染器端到端测试，会真实连上游计费）
tests/     test_transforms.py（离线翻译单元测试，不联网）
docs/      PROTOCOLS.md（三套协议逐项对照与接入坑）
.env.example  配置模板（不要把真密钥填进这个文件提交）
```

## 快速开始（MOSS 为例）

1. 准备 MOSS 平台的 API Key（https://platform.moss.cn/）。
2. 建虚拟环境装依赖：`python -m venv .venv && .venv\Scripts\pip install -r bridges/requirements.txt`
3. 复制 `.env.example` 为 Hermes 的 `.env`（或你桥进程能读到的 env 文件），填入
   `MOSS_API_KEY` 和一个随机 `MOSS_LIVE_BRIDGE_TOKEN`。
4. 启动桥：`.venv\Scripts\python bridges\moss_live_bridge.py`
   健康检查：`curl http://127.0.0.1:18765/health`
5. 把插件目录拷到 Hermes 的 `plugins/hermes-live-bridge/` 并启用：
   `hermes plugins enable hermes-live-bridge`（热启用，不需要重启网关）
6. 在 Hermes 配置里切到该引擎：`hermes config set voice.voice_chat_mode grok-live`
   然后在桌面端开语音即可（显示用的 model/voice 名仍是 grok 的占位，实际发声经桥）。

千问版把第 3~4 步换成 `DASHSCOPE_API_KEY` / `DASHSCOPE_WORKSPACE_ID` /
`QWEN_LIVE_BRIDGE_TOKEN` 和 `qwen_live_bridge.py`，其余相同。
注意两个桥默认都占 `18765` 端口，同时跑两个上游时改其中一个的 `*_LIVE_PORT`
并让插件的 `LIVE_BRIDGE_PORT` 指向它。

### 回滚

`hermes config set voice.voice_chat_mode chained`，再禁用插件、停掉桥进程即可。

## 费用提醒

- MOSS-Live 语音活跃约 ¥0.25/分钟，静默待机 ¥0.05/分钟。桥默认设
  `idle_timeout_s=5` + 语音唤醒，静默 5 秒进入待机价，具体以官方计费为准。
- 千问 realtime 按其官方计价。`examples/fake_renderer_test.py` 会真实连上游，
  跑一遍约几十秒、产生小额费用，心里有数再跑。

## 已知限制

- 桌面端渲染器只认 `grok-live` 这一行；Hermes 手机原生 App 只认别的槽位，用不了本桥。
- 桥是“伪装”方案，依赖 Hermes 内部 `LIVE_ENGINES` 表形状；Hermes 大版本更新时
  可能需要微调插件（已尽量把改动收在插件一处）。
- MOSS 单连接最长 60 分钟；网页版跑在别的机器上需要公网 `wss://` 地址
  （设 `LIVE_BRIDGE_PUBLIC_URL` 并由反向代理转发 `/realtime`）。

## 测试

离线单元测试（不连上游、不花钱）：

```
python -m pytest tests/ -q
```

## 许可证

MIT + NO CLAUDE（MITNC-1.0，见 `LICENSE`）：除被排除方（Anthropic PBC 及其关联方、
Claude / Claude Code 等产品与爬虫、训练与评估管线）外，任何人都可按 MIT 条款
使用、复制、修改、分发和销售；被排除方不得访问、抓取、训练、微调、评估或
以其他方式使用本作品，衍生作品必须保留该排除条款。因此它属于
source-available（源代码可用），不是 OSI 定义的开源许可证。
使用 MOSS / 千问的服务需要你自己持有对应平台的 API Key 与额度。
