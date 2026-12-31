# EX 双工语音插件

JetMax 现场使用[分阶段部署手册](../../../docs/DUPLEX_JETMAX.md)和[实测记录表](../../../docs/DUPLEX_JETMAX_CHECKLIST.csv)。配套宿主改动见 [A.E.B #5](https://github.com/Steven-Wang-120/A.E.B./pull/5)。

双工版使用本机 PortAudio 设备。采集、播放、设备选择和 WebRTC 回声参考改自现有 JEV 模块。通用帧处理、播放回执和传输放在 `astrbot_ex/core/audio`。原 JEV 插件仍可独立使用。当前双工插件使用 EX 进程的 Python 环境和独立工作线程。

## 接入

1. 在 EX 根目录的运行环境执行 `python -m pip install -r plugins/special/astrbotex_voice_duplex/requirements.txt`。本机需有可用的 PortAudio 和支持 16 kHz 单声道 PCM16 同时收放的设备。缺少 WebRTC 绑定时，安装绑定或在使用耳机、硬件消回声时明确关闭软件 AEC。
2. 在 EX 主机单独生成一对 ZeroMQ CURVE 密钥。仅将本机公钥交给 A.E.B。将本机私钥作为 `ASTREX_DUPLEX_SECRET`，将 A.E.B 公钥作为 `AEB_DUPLEX_PUBLIC` 注入 EX 进程。密钥为 40 字符 Z85。密钥生成命令见 A.E.B 的 docs/DUPLEX.md。云端凭据仅配置在 A.E.B。
3. 在插件页启用「双工语音 · A.E.B」。在语音页选择该插件，配置地址、设备和 AEC。地址默认 `tcp://127.0.0.1:8775`，跨机使用 A.E.B 实际监听地址。刷新并检查设备，停止其他连续语音，保存设置，启动运行时后手动开启连续对话。插件启用、保存、运行时启动均不会自动开麦。
4. 状态为已连接后，音频会持续上传给 A.E.B 和云端。对话文本在进程内保留最近 80 条并发布到插件 transcript 主题。请避免在敏感环境启用。没有声纹授权或独立的定向唤醒保证。
5. 打断会丢弃未播放音频并取消当前回答。断线重新建立媒体会话，最多重试 3 次，间隔 1、2、4 秒。停止对话不会取消已提交动作。任务操作需核对机器人、意图、任务编号后单独确认。取消任务也须通过任务系统完成。紧急情况使用已有设备停机机制。

## 任务通知

A.E.B 同时启用双工任务和 duplex_task_notifications 时，可以在用户没有询问的情况下播报任务结果。语音页与导出记录将已播完的消息标为“任务通知”。插件仍使用原有音频通道，向 transcript 主题发送的此类助手消息附带 source=task。打断或断线没有完整播放回执时不追加这条转写。任务进度和执行状态仍以任务系统为准。

## 插话快速降音

语音页的“插话快速降音”对应 ducking_enabled，默认开启。仅在 WebRTC AEC 同时开启时生效，关闭软件 AEC 后保留偏好并自动旁路。停止连续对话后再修改和保存。设备只在手动开启会话时打开。

语音检测使用消回声后的近端数据，在播放回调取出缓存帧后才降音。实际播放的 PCM 同时送回 AEC 作为参考。降音不清空队列、不修改上行 PCM、不发送取消指令。模型确认插话或用户手动打断时仍按原流程清播。环境中其他人的讲话也可能触发短时降音。

## 离线插话回放

在 EX 根目录运行下面的命令。输入为 A.E.B 的 scripts/verify_duplex_barge.py 导出的双声道 PCM16 WAV，左侧是合成输入，右侧是虚拟播放。--after-ms 填第一段输入的长度，示例为 4820 ms。--output 可省略，指定时会新建一份干净输入场景的对照录音。脚本不连接模型或声卡，也不改变运行时配置。

```powershell
python scripts/replay_duplex_barge.py compare-670.wav --after-ms 4820 --output duck-670.wav
```

使用插件已有的 [pywebrtc-audio 0.2.0](https://pypi.org/project/pywebrtc-audio/0.2.0/) 和每帧 20 ms 的 PCM。连续两帧语音概率至少 0.6 且 RMS 不低于 128 时，下一帧线性降到 1/8 振幅。当前播报期间保持最多 1000 ms，播放队列释放后缩至最多 240 ms，再用 80 ms 恢复。真实声场需要另测。纯 WAV 回放用下行非零帧估计正在播放的状态。用户与机器人同时有声时，overlap_db 统计播放能量变化，full_duck_ms 统计插话开始到降音完成的时间。云端仍按自己的节奏断句。

| 条件 | 输入与用途 |
| --- | --- |
| clean | 左侧原始输入，用于评估干净语音的响应速度 |
| double | 用户输入叠加延迟 60 ms、振幅系数 0.35 的实际回放及固定种子的噪声，再经软件 AEC |
| echo | 去掉用户输入，仅保留模拟回声与噪声，检查 AEC 后的误降音 |
| bypass | 同样的纯回声场景，关闭 AEC，作为误触发对照 |

回放复用正式降音实现并固定云端下行，无法验证降音对后续模型输出的影响。false_duck_ms 只统计有声播放帧。检测结果不用于判定说话对象、提交任务、取消动作或写入会话记录。

## 现场排查

- 连接超时先检查两端公钥、地址、端口和监听开关。若收到 closed，检查 A.E.B 的模型权限、网络、鉴权与会话状态。
- 设备检查会验证输入和输出格式，实际共享流能否同时打开仍取决于驱动。队列溢出或输入丢帧会终止会话，避免把缺失片段拼成一条命令。
- 更换插件前先停止当前语音。停用双工插件并关闭 A.E.B 的 duplex_enabled 即可回到旧链路。不要在两个录音进程中同时打开同一设备。

## 验证

从 EX 根目录执行 `python -m pytest -q tests/test_duplex_audio.py tests/test_voice_dashboard.py tests/test_voice_dashboard_http.py`。第一组使用合成 PCM，安装 pywebrtc-audio 后还会运行真实 WebRTC 算法的延迟回声测试。完整跨仓测试与实机验收表见 A.E.B 的 docs/DUPLEX.md。
