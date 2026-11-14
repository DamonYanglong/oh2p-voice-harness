# ZCode 语音桥接代码复核

日期：2026-11-14，Asia/Shanghai。目标会话：`sess_8ddc55a2-90d3-439b-b0b5-eb7b753c5492`。

## 结论

ZCode 已经实现了“原厂唤醒后取得语音 → 网络传输 → 识别 → OpenCode 会话回复 → 音箱播放”的原型。音频接回来的第一步有代码、录音和实际识别日志支持。

目前缺的是可靠的会话控制与并发音频处理。它仍是等待整句完成后依次执行识别、模型和 TTS 的程序；稳定续轮、播放完成确认、用户打断和重启恢复尚未建立。不能把这些问题全部归因为固件或“只差一条 pnshelper 命令”。

本次只读检查实际设备和后端，在本地运行隔离复现；未改动或重启 ZCode 部署的服务。

## 确实完成的部分

- 音箱 `/data/speech-bridge` 与本地 `work/speech-bridge/speech-bridge` 的 SHA256 相同：`a43af2d632fc116479406192fa6c1beda0c9d70b4f45d29c7bb567d0eb4a0bdc`。
- 后端 `backend:~/voice-harness/voice_sidecar.py` 与本地文件 SHA256 相同：`ed61c03801314d6e5834f5f143f78d147940503c6be673a65199294719dc3e5f`。
- 音箱使用 Unix 数据报 `speech.usock`，以 SPB1 帧在 TCP 9936 转发事件和音频；后端实际运行 `voice_sidecar.py`。
- 已有 `work/speech-bridge/turn_3.wav`：16 kHz、单声道、16-bit、104.658 秒。这是既有录音，不是本次新录。
- 设备 16:03:27 发出一轮结束，后端随后记录 ASR 4.2 秒、OpenCode 6.7 秒、TTS 输出 1,210,368 字节；16:07 也有另一轮 ASR 和模型回复。后端日志使用 UTC，本报告已按 UTC+8 对齐。
- 当前实际后端是 OpenCode 会话，经 ZCode 配置的模型生成文本，使用 faster-whisper 和 edge-tts；没有接入当前 Codex 聊天。

## 确认的缺陷

### P1：设备协议接收循环会被一轮的收尾阻塞

位置：[main.go:467](repo-root/work/speech-bridge/backup-before-fix-20261114/main.go:467)、[main.go:510](repo-root/work/speech-bridge/backup-before-fix-20261114/main.go:510)。

`upEnd` 和 `upCancel` 进入同一个分支，随后在读取 Unix socket 的唯一循环里等待 `finishCh`，最多 90 秒。此时新的 PREPARE、REGISTER、CANCEL 和音频都不能及时处理。

后端在取消、音频不足 0.5 秒或 ASR 返回空文本时直接返回，不发送收尾控制：[voice_sidecar.py:191](repo-root/work/speech-bridge/backup-before-fix-20261114/voice_sidecar.py:191)。因此这些普通情况就足以让设备端等待 90 秒。

实际日志：16:04:44 `cancel turn=3`，16:06:14 才 `dialog_finish continue=false`，随后紧接着处理 PREPARE。两者间隔正好约 90 秒。

隔离复现：发送取消，再发送新 PREPARE，新 PREPARE 没有得到处理；发送一条控制消息后才解除阻塞。

修复方向：socket 接收循环常驻；每轮处理独立调度；取消立即结束对应轮次；所有短音频、空识别、异常路径都必须明确发送完成或取消事件。

### P1：用户打断逻辑在现有执行结构中不能生效

位置：[voice_sidecar.py:232](repo-root/work/speech-bridge/backup-before-fix-20261114/voice_sidecar.py:232)、[voice_sidecar.py:164](repo-root/work/speech-bridge/backup-before-fix-20261114/voice_sidecar.py:164)。

接收循环同步调用 `handle_turn()`；它依次执行 ASR、模型、TTS 和 `speak()`。这些过程结束之前，不会再读取 socket。`speak()` 又在返回前把 `playing` 设回 false，因此接收循环里的“播放中检测用户声音”没有执行机会。

另外，`len(payload) > 3200` 判断的是数据包长度，不是音量；实际日志的正常包为 1920 字节。即使拆成并发任务，这个条件也不能作为用户讲话检测。

隔离复现：播放期间 socket 读取次数为 0，下一轮输入只在继续对话指令发出之后才被读取。

修复方向：独立的音频接收任务、VAD 和播放任务；打断需要明确取消当前模型/TTS输出、清空设备播放队列，并更新当前轮次，而不是只改一个布尔值。

### P1：控制消息丢弃轮次 ID，会把旧操作应用到另一轮

位置：[main.go:303](repo-root/work/speech-bridge/backup-before-fix-20261114/main.go:303)、[main.go:262](repo-root/work/speech-bridge/backup-before-fix-20261114/main.go:262)。

SPB1 帧包含 turn ID，但 Go 控制帧处理只提取 `continue`，并放入所有连接共用的 `chan bool`。它没有校验控制消息是否属于正在等待的轮次。音频看门狗也只记录 tid 供日志使用，没有用它阻止过期任务触发新轮次。

隔离复现：给不存在的 turn 999 发送完成控制，实际正在等待的 turn 1 接受了它并结束。

修复方向：所有音频、播放、取消、续轮和定时任务携带 session/turn/generation；只接受当前有效轮次的控制。

### P1：发送完音频被误当作音箱播放完毕

位置：[voice_sidecar.py:175](repo-root/work/speech-bridge/backup-before-fix-20261114/voice_sidecar.py:175)、[main.go:45](repo-root/work/speech-bridge/backup-before-fix-20261114/main.go:45)。

后端发完 TCP 音频就立即发送 `continue:true`，没有来自音箱的播放完成 ACK。设备端持续向同一个 aplay 管道写数据，没有每次回复的 EOF/drain 完成事件。

1920 字节在 16 kHz、单声道、16-bit PCM 下是 60 ms，代码只等待 20 ms 再发下一包。TCP/管道背压可能减慢发送，但不能证明扬声器已经播完。因此续轮启动与实际播放结尾的先后关系不受控制。

修复方向：引入播放开始、音频数据、音频结束、设备实际播放完成和播放取消事件。半双工模式应等待真实完成事件后续轮；全双工模式另行管理持续收音与回声消除。

### P1：运行时接管与开机恢复并不等同于原版

本次实际状态：

- `/data/mipns/dialog_continuous` 内容为 `on`。
- `mipns-xiaomi` 命令行仍有 `-r opus32`；没有针对 `/etc/init.d/pns` 的运行时覆盖挂载。
- speech socket 有保护挂载，`mico_aivs_lab` 进程在运行。
- `/data/init.sh` 开机脚本仅停止 mico、删除 speech socket、启动 bridge、重启 pns；未包含关闭原厂连续对话标志、强制 PCM、保护 socket 后重启 mico、就绪校验或失败恢复。

而原版 [start-agent.sh:304](repo-root/work/voice-review/source/start-agent.sh:304) 去掉 opus32 并校验；[speech.rs:531](repo-root/work/voice-review/source/speech.rs:531) 暂停原厂连续对话；启动脚本还处理 socket 保护、mico 共存及回滚。

这些差异是已确认的；“mico 活着就一定能恢复续轮”仍是未经验证的假设。也不能仅凭 opus32 参数就断言每个已收到的数据包都是 Opus——已有成功 PCM 识别证据，注册日志 codec 为空；应通过明确配置与格式校验消除歧义。

## 体验层面的差距

目前处理顺序是整句结束 → 整段 Whisper → 等模型完整回复 → 生成完整 TTS 文件 → 转码 → 播放。播放期间不再处理输入。修复续轮之后可以成为连续的半双工语音助手，但还不会自然变成可以随时插话的电话式体验。

现有一个回复的 1,210,368 字节 PCM 相当于约 37.8 秒播报。程序没有为语音交流限制回答长度；把编程助手的长文本直接念出来，也会让用户感觉它迟钝且不听人说话。

复用同一个 OpenCode session 提供的是该 session 的历史上下文，不自动等于接入当前 Codex 会话，也不等于实现了可控的长期记忆。

## 建议顺序

1. 保留现有的 speech.usock 接管、音频转发与录音成果。先固定 PCM 格式和启动流程，确保重启后配置一致。
2. 用明确状态组织“等待唤醒、收音、处理、播放、等待下一句、退出”，先修取消阻塞、轮次校验和播放完成事件。
3. 连续多轮验证正常对话、空识别、取消、后端超时和断线重连。
4. 再把收音、处理、播放解耦，接流式 ASR/TTS 或实时语音模型，验证打断和回声抑制。

## 本地隔离复现

脚本：[reproduce.py](repo-root/work/speech-bridge-review/reproduce.py)。结果：[results.json](repo-root/work/speech-bridge-review/results.json)。

Go 部分从未修改的 main.go 编译本机测试程序，通过临时 Unix socket 和仅监听 127.0.0.1 的 TCP 接口模拟前端。Python 部分执行未修改的 Sidecar 类，替换模型与网络为内存测试对象；没有调用真实模型或播放音频。

复现结果：取消阻塞新的 PREPARE、错误 turn ID 被接受、播放中无 socket 读取、短音频无完成控制、空转写无完成控制，全部得到验证。
