# OH2P 对话链路：ZCode 分析复核

复核日期：2026-11-14。对象：ZCode 会话 `sess_8ddc55a2-90d3-439b-b0b5-eb7b753c5492`，以及通过 `ssh oh2p` 登录的用户音箱。

## 结论

复用原厂语音前端、在音箱内运行自己的 harness，这个方向成立。但所引用的分析把进程、脚本和字符串线索写成了已经完整验证的音频架构，其中 PCM 接入、默认 TTS、唤醒厂商和 VOIP 含义需要纠正。当前证据不足以证明原厂对话的完整云端拓扑及端到端延迟。

本次仅读取运行状态、脚本和静态文件；没有停服务、替换 socket、修改固件或配置，没有采集或上传麦克风音频，也没有运行第三方 Agent 启动脚本。

## 会话和设备身份

- 已找到本地会话日志：`C:\Users\Damon\.zcode\cli\rollout\model-io-sess_8ddc55a2-90d3-439b-b0b5-eb7b753c5492.jsonl`。
- 只提取本次涉及的语音分析段及对应 5 个工具结果，未复制请求头或整段其他聊天。
- 摘录：[zcode-voice-excerpts.txt](../../work/voice-review/zcode-voice-excerpts.txt)。它说明原分析主要依据进程表、二进制 strings 和 wakeup.sh 前 60 行，并未测量延迟或追踪完整音频数据流。
- SSH 实测 `uid=0(root)`；运行固件 `1.62.2`，型号 `OH2P`；内核 `Linux 4.9.61 aarch64`。这更新了之前离线报告中“当前运行固件/内核未确认”的状态；本轮没有读取活动槽选择变量。
- 身份证据：[identity.txt](../../work/voice-review/runtime/identity.txt)。

## 逐项复核

### 1. 语音前端存在：正确；SoundAI 0.4：未适用于当前设备

`mipns-xiaomi` 运行参数确实为 `-c /usr/share/mipns/ -r opus32 -l`。它加载 `libvpm.so`、`libmdspeech.so`。`micocfg_speech_vendor` 当前返回 **xiaomi**。

二进制帮助文本列举 SoundAI 的 0.4、Gmems 的 0.25、其他厂商的 0，属于通用参数说明。不能据此认定当前 OH2P 使用 SoundAI 及 0.4 阈值，也不能据此认定具体计算运行在 DSP。

证据：[vendor-maps-status.txt](../../work/voice-review/runtime/vendor-maps-status.txt)、[pns 启动脚本](../../work/voice-review/runtime/etc__init.d__pns.txt) 第 87–103、223–237 行。

### 2. `/data/vpm_raw.pcm` 不是已经证实的实时订阅入口

当前该路径不存在。静态字符串在该路径旁明确出现 `tiny_mipns record file ... create`，支持“录音落盘路径”的判断；它出现于二进制中，不等于当前持续输出 PCM，更不等于其他进程可安全订阅的 FIFO。

当前 `xiaoai-agent` 源码接管的是 **`/tmp/mico_aivs_lab/usock/speech.usock` Unix datagram socket**。服务需要处理注册、流准备、音频、取消、结束和向下控制消息，不是简单打开一个文件读取裸 PCM。

启动脚本临时覆盖 pns 启动参数，移除 `-r opus32`，让上行改用 PCM；Agent 占用原 speech socket，同时保留原生 `common.usock` 相关服务。当前本机仍是原厂 `opus32` 参数，不能把当前上行直接当作 PCM。

证据：[speech.rs](../../work/voice-review/source/speech.rs) 第 13–42、125–131、293–405 行；[start-agent.sh](../../work/voice-review/source/start-agent.sh) 第 303–310、352–417 行；[static-string-evidence.json](../../work/voice-review/static-string-evidence.json)。

### 3. `wakeup.sh` 更准确地说是事件处理脚本

脚本收到 `WuW`、`asrstart`、`think`、`multirounds` 等参数后控制灯、提示音、播放器及服务通知。它提供了可观察的事件钩子，但不能把它等同于完整的对话状态机。主状态、音频传输和轮次控制还在原厂二进制及 IPC 协议中。

当前开源 Agent 已通过 `speech.usock` 处理唤醒/续轮事件，不依赖注入 wakeup.sh 来获取全部控制。其后续轮次还会调用 `pnshelper event_notify`。

证据：[wakeup.sh](../../work/voice-review/runtime/bin__wakeup.sh.txt) 第 134–235 行；[main.rs](../../work/voice-review/source/main.rs) 第 405–435 行。

### 4. 项目的默认 TTS 路径：原分析写错

真实默认调用为：

```text
Agent 的回复文本
  → /usr/sbin/tts_play.sh --notify-pns
  → ubus call mibrain text_to_speech（save=1）
  → 解析返回的音频文件 path
  → miplayer -f <path>
```

所以它默认复用系统 TTS；不是 Agent 自己合成音频，再统一用 `mediaplayer player_play_url` 播放。后者是真实存在的播放接口，但播放已有音频与把文本合成语音是两种功能。

此外，`/data/mipns/tts_downloading` 仅凭文件名和 `creat failed` 字符串不能被认定为“下载得到的 Opus 音频文件”；本次没有证明其文件格式或确切用途。

证据：[config.rs](../../work/voice-review/source/config.rs) 第 84–92 行；[device.rs](../../work/voice-review/source/device.rs) 第 20–31 行；[tts_play.sh](../../work/voice-review/runtime/usr__sbin__tts_play.sh.txt) 第 42–88 行；[ubus 接口](../../work/voice-review/runtime/ubus-methods.txt)。

### 5. VOIP 存在：正确；`wakeup_start` 等于“开启全双工”：证据不成立

`voip_helper` 实际是 shell 脚本，支持 callin/callout/pickup/hangup/ringback 等电话事件，并列有 agora、cmcc-ims 供应商。`wakeup_start` 经默认分支转发为 `ubus call voip action` 的事件通知。仅此不足以确定该事件在 voip_service 内部的完整动作，更不能把电话服务等同于原厂连续对话引擎。

不过，设备支持同时采集和播放有更直接的证据：同一 `mipns-xiaomi` PID 同时持有 `/dev/snd/pcmC0D3c` 和 `/dev/snd/pcmC0D2p`，两者状态均为 RUNNING。采集配置为 48 kHz、4 声道、S32_LE，播放为 48 kHz、2 声道、S16_LE。这支持并行音频输入输出，但不代表任意自定义播放路径的 AEC、远场打断效果已经验证。

证据：[进程及 FD](../../work/voice-review/runtime/voice-processes.txt)、[ALSA 配置](../../work/voice-review/runtime/audio-status.txt)、[ALSA 状态](../../work/voice-review/runtime/vendor-maps-status.txt)。这些是只读状态，没有进行录音/播放实验。

### 6. 原厂完整云端拓扑和延迟：仍需验证

`mibrain_service` 中存在 `https://api.ai.xiaomi.com/aivs/soundbox/audio` 字符串，说明固件含有这条接口相关实现；不能证明当前每次语音都走它。`mico_aivs_lab` 还加载 `libaivs_sdk.so`，只在主程序里找不到域名，也不能推断域名必定由配置下发。

`micont_rtmapp` 的符号涉及 continuity、netbus、设备发现、channel、MiplayTransport 等。把它直接定位成“小爱对话专用云端指令通道，且不传音频”缺少调用关系证据。`vis_audio.fifo` 和 `mis_audio.fifo` 的存在同样不足以把它们接进所画的语音上行主链路。

“小爱 2–4 秒由下载 Opus 导致”“豆包 RTC 几百毫秒且必然端到端”都没有在该会话中得到延迟实测。RTC/WebSocket 是传输选择；ASR→LLM→TTS 或语音到语音是模型/服务架构，不能只凭传输协议判断后者。

### 7. VSZ 不等于物理内存占用

原分析的 365 MB / 164 MB 来自 VSZ。本次读到：

| 进程 | VmSize | VmRSS |
|---|---:|---:|
| mipns-xiaomi | 374408 kB | 20408 kB |
| mico_aivs_lab | 168672 kB | 6096 kB |
| micont_rtmapp | 140216 kB | 2828 kB |

RSS 是当时驻留内存快照，也不能把共享页简单相加成系统总占用。

## 对自己的 harness 的含义

可借鉴的接管边界是 **原厂语音前端 ↔ speech.usock**。大体方案为：

```text
原厂麦克风 / VPM / 唤醒
        ↕ speech.usock 消息协议（控制 + 音频）
自己的端侧 harness
        ↔ 实时语音服务
        → 音频播放适配层 → 扬声器
        ↔ 本地持久化记忆
```

这张图是拟采用的边界，不代表全部已在本机实测成功。播放适配层要验证与原厂 AEC 参考信号、音频焦点及中断清缓冲的配合；直接写 ALSA 不保证降低总延迟，且可能与已有设备占用冲突或改变回声参考路径。

尤其要注意：当前仓库 `speech.rs` 第 531–555 行会暂时关闭原厂 `dialog_continuous`，注释明确是为其分段 Agent 对话服务。它的连续对话控制和系统 TTS 可供参考，但不能直接当作已实现我们想要的持续语音到语音全双工 harness。应先验证协议接管、处理后 PCM 的格式与连续性、流式播放、播放中说话的 AEC/打断，再加持久化记忆。

## 源码版本

本次通过 GitHub 读取的 `main` 指向 `9be04e56c329cb83ad5169e9e06794e8d7097a0e`，所有源码比较均固定在该提交：

- [speech.rs](https://github.com/stevenjoezhang/xiaoai-agent/blob/9be04e56c329cb83ad5169e9e06794e8d7097a0e/xiaoai-agent/src/speech.rs)
- [config.rs](https://github.com/stevenjoezhang/xiaoai-agent/blob/9be04e56c329cb83ad5169e9e06794e8d7097a0e/xiaoai-agent/src/config.rs)
- [start-agent.sh](https://github.com/stevenjoezhang/xiaoai-agent/blob/9be04e56c329cb83ad5169e9e06794e8d7097a0e/xiaoai-agent/start-agent.sh)

运行态采集命令、退出状态及内容哈希：[manifest.json](../../work/voice-review/runtime/manifest.json)。个别猜测的 init 文件名不存在已保留非零退出码，不计为读取成功；实际已读取到 pns、mico_aivs_lab、voip、wakeup.sh 和 tts_play.sh。
