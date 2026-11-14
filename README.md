# OH2P Voice Harness

把 Xiaomi 智能音箱 Pro（OH2P / "小爱音箱 Pro 2026"）变成你自己的语音助手前端：
**原厂唤醒与麦克风阵列负责"听"，你自己的后端负责"思考"，音箱负责"说"**。

```
"小爱同学" 唤醒 ──► speech-bridge (音箱内, Go)
                        │  speech.usock 协议接管 (16kHz PCM 流)
                        ▼  TCP SPB1 帧
                 voice-sidecar (后端, Python)
                        ├─ faster-whisper  本地转写 (CPU, 免费)
                        ├─ OpenCode serve  常驻会话大脑 (任意 provider, 如 GLM Coding Plan)
                        └─ edge-tts         免费语音合成
                        │  音频帧回传
                        ▼
                    音箱播放回复
```

本项目包含三部分，可独立使用：

| 目录 | 内容 |
|---|---|
| [`flashing/`](flashing/) | 刷机方案：SSH 开启 + RSA 免密登录 + 禁 OTA + 自启动钩子的 4 补丁组合，及 SquashFS 重打包流程 |
| [`bridge/`](bridge/) | 音箱端 speech.usock 接管程序（Go, 静态 ARM32, ~2.4MB），含单元测试 |
| [`sidecar/`](sidecar/) | 后端语音网关（Python）：转写/会话/合成/播放控制，含单元测试与部署脚本 |
| [`docs/`](docs/) | speech.usock 协议规格、原厂对话链路分析、代码复核报告 |

## 它能做什么

- 喊"小爱同学"唤醒后，**16kHz PCM 音频流实时转发到你的电脑/服务器**
- 你说完整句（静音 1.2s 自动断句），本地 Whisper 转写
- 文本进入 **OpenCode 常驻会话**（可用 GLM Coding Plan / 任意 OpenAI 兼容订阅），保留完整对话记忆
- 回复经 edge-tts 合成回流音箱播放，播完自动进入续轮等待
- 全链路 systemd 常驻，音箱重启自动恢复接管

## 协议：speech.usock（逆向成果）

原厂语音前端 `mipns-xiaomi` 通过 Unix DGRAM socket `/tmp/mico_aivs_lab/usock/speech.usock`
与"语音应用"通信。谁 bind 这个 socket，谁就是语音应用。完整消息规格
（protobuf 风格 TLV、上行 8 种/下行 6 种消息、全双工续轮控制）见
[docs/接管流程.md](docs/接管流程.md)。

协议语义逆向自 [stevenjoezhang/xiaoai-agent](https://github.com/stevenjoezhang/xiaoai-agent)
的 `speech.rs`（commit `9be04e56`），并向其作者致谢——本项目站在它的肩膀上。

## 快速开始

### 1. 刷机（获取 root + SSH）

见 [flashing/README.md](flashing/README.md)。核心产物：
4 个文本补丁 + 重打包的 `root-patched.squashfs`，经 Amlogic USB 工具刷入 system0。
system1 原厂分区保持不动，随时一条命令回滚。

### 2. 构建 bridge（交叉编译，静态无依赖）

```bash
cd bridge
GOOS=linux GOARCH=arm GOARM=7 CGO_ENABLED=0 go build -ldflags='-s -w' -o speech-bridge .
go test ./...
```

### 3. 部署后端

```bash
cd sidecar
pip install faster-whisper edge-tts numpy   # 音频栈
# 需要 ffmpeg 与 OpenCode (opencode serve, 端口 4096)
python3 test_sidecar.py                     # 单元测试
```

用 [sidecar/deploy/](sidecar/deploy/) 中的 `deploy.py`、`bridge-service.sh`
完成音箱端安装与 systemd 常驻（含失败自动回滚原厂语音服务）。

## 硬件/软件实测环境

- Xiaomi 智能音箱 Pro（OH2P），ROM 1.62.2（2026-04-17 构建）
- 内核 Linux 4.9.61 aarch64，用户态 ARM32 hard-float glibc 2.25（LEDE/OpenWrt 系）
- 后端：任意 Linux（实测 Intel N200 迷你主机 / 10GB 内存即够）

## 已知边界

- 当前为**半双工**：一句一说；续轮免唤醒已实现，流式打断/全双工在 roadmap
- TTS 走 edge-tts（网络），ASR 走本地 Whisper（small int8，转写约实时 1/5）
- 刷机会失去保修；本项目仅供自有设备研究使用

## License

MIT
