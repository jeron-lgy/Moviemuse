# Unraid 与 Windows 双端实机开发

如果开发控制端已启用[常驻标准库](UNRAID_DEV.md#常驻标准库)，Windows 仅负责计算和本地代码同步。关闭开发机后，下载、硬链接、刮削及原片播放仍由 Unraid 提供。重新启动双端工具时使用原配对和同一设备 ID。请在正常任务空闲时运行会更改编码设置的合成回归。

常驻模式下，`/__dev_version` 返回 `resident=true` 和 `trial_enabled=false`。后者只控制旧版单片 SMB 传输，不影响标准库订阅、转码或字幕。旧传输程序不再每 15 秒通过 SSH 启动容器内的 Python 进程。标准库允许 `.trial-online` 心跳过期，无需手动更新或删除这个文件。

Windows 重启后运行 `start_unraid_pair.bat`。控制端有在途任务且等待版本切换时，启动器会先恢复 Worker，避免互相等待。已保存的模型清单等额外设置不影响原有配对检查。任务中心出现 `worker_interrupted` 时，常驻标准库只在确认原作业已终止、没有成品且临时文件归属无误后自动重新编码一次。其余任务仍使用原有恢复策略。

验证保留做种源、先播放原片再切换 AV1 时，使用[标准库验证说明](INSTANT_PLAY.md)。该入口只创建新样片，不接管旧任务。

这套环境复用 [Unraid 开发容器](UNRAID_DEV.md)，配套运行源码版 Windows Worker。开发专用代码在 `devtools/`。应用代码仍从本机仓库同步，不在服务器上编辑。

## 日常操作

1. 双击 `start_unraid_pair.bat`。首次运行会同步控制端、准备模型、启动本机推理服务和 Worker、核对设备身份并下发配置。看到“已通过控制端核对 Worker 身份及协议”后，打开 [Unraid 开发控制台](http://192.0.2.9:18197/) 和 [Windows Worker](http://127.0.0.1:5175/)。首次登录可双击 `show_unraid_dev_login.bat` 查看开发账号。
2. 保存本机源码。控制端 Python 自动重载，控制端 Vue 本机构建并整页刷新，Worker Vue 使用 Vite HMR。Worker 或共享 Python 代码变更会在控制端预检和同步成功、双端空闲后重启本机 Worker。控制端 Python 重载可能要求重新登录。修改启动工具自身后，请重新启动双端环境。
3. 双击 `test_unraid_pair.bat` 跑一条新样片。每次使用独立的 `MMDEV-年月日时分秒` 编号。脚本不依赖真实 qB 种子或生产媒体。可在开发控制端查看任务、版本和事件。
4. 双击 `stop_unraid_pair.bat`，或在前台运行时按 Q。启动器等待开发任务空闲，然后停止本机同步、Worker、Vite 和本次启动的 Ollama。Unraid 开发容器和测试数据保留，控制端会显示开发 Worker 离线。请勿在运行任务时强关窗口。

双端入口已经包含增量监听。若单独的 `watch_unraid_dev.bat` 正在运行，先在其窗口按 Ctrl+C。再次打开双端入口会尝试复用已启动的联调服务。

## 真实样片验收

- 使用 Windows 自带英语语音合成和 FFmpeg 测试图生成本地 H.264/AAC 样片，复制到专用输入目录并核对 SHA-256。
- 通过 SSH 在开发容器中调用应用的单任务派发服务。只创建一条合成的 `external_qb` 类型任务。样片测试会将开发后处理设置切到 AV1、av1_nvenc、p1、CRF 36，开启这类任务的转码和字幕处理。保持自动派发、订阅轮询、外部接管和源文件回收关闭。
- Windows 执行 NVENC 转码，并向控制端真实 HTTP 回调。控制端验收视频后派发字幕，Worker 使用 Whisper small（CUDA FP16）识别，Ollama gemma3:12b 翻译。开发控制端每 3 秒检查已提交的字幕结果，沿用应用的字幕校验和版本激活流程。入库指 MovieMuse 内的活动版本，未配置 Jellyfin。
- 检查单次派发与回调、设备身份、唯一活动版本、源片哈希、视频完整解码、编码、音频、分辨率、帧数、时长以及中文 SRT 和 VTT 的时间轴。失败或超时不会自动重试。样片及记录保留在 `data/unraid-dev/pair/runs/<编号>/`，成品在开发共享的 `output/<编号>/`。

## 多任务和恢复回归

- 双击 `check_unraid_pair.bat` 或运行 `.\test_unraid_pair.bat --regression`。脚本在开发容器内用初始管理员账号调用实际控制端接口。已改密的实例需要另行提供可用的测试登录方式，脚本不会重置密码。
- 每轮增加一组同番号的模拟订阅、两个不同来源的任务和一条失败历史。检查原绑定不变、无绑定时报告冲突、单项和批量派发以及失败重试均被拦截。然后对不同番号的合成样片并发提交六次，要求一次派发、五次跳过，最后完成正常成品验收。冲突记录保留供页面复查。
- 强制中断和模拟翻译失败仅在独占的开发环境里手动测试。日常回归脚本不结束进程，也不更改翻译地址。开发 Worker 意外退出时，启动器在 60 秒内最多自动重启一次。控制端每 3 秒核对已派发的转码和字幕任务，保留回调等待时间，不自动重发。中断后确认设备 ID、任务和临时文件，再决定是否手动重试。
- 已入库的视频有原文字幕时选择“仅重试翻译”。识别中断且原文缺失时选择“重新识别并翻译”。两种操作均在独立补做目录执行，校验任务与活动版本后发布字幕，不重复转码或新建视频版本。

## 端口与数据

| 组件 | 地址 | 数据 |
| --- | --- | --- |
| Unraid 开发控制端 | `192.0.2.9:18197` | `/mnt/user/appdata/moviemuse-dev/private/data` |
| Worker API | `192.0.2.46:18198`、`127.0.0.1:18198` | `data/unraid-dev/pair/worker/` |
| Worker 前端 | `127.0.0.1:5175` | Vite 代理本机 18198 |
| Ollama | `127.0.0.1:18199` | 使用本机已有模型缓存，无需拉取 |

- `/sandbox` 对应 `\\192.0.2.9\appdata\moviemuse-dev\test-media`。只为开发目录调整组权限，顶层为 root:100 的 0750，测试媒体目录为 99:100 的 2770，`private` 保持 root 的 0700。现有 SMB 用户组内其他成员可能访问合成样片，勿放入敏感数据。
- Worker 局域网接口只接受来自 Unraid 地址、带正确开发凭据的计算请求。管理页面仅本机使用。端点为局域网 HTTP，只在可信网络使用。开发凭据由启动器生成并通过 SSH 标准输入传送，保留在双方的独立开发数据中。
- 启动时按开发模板配置两端。初始预览副本使用沙箱。常驻控制端增加 `/mnt/user/media/moviemuse` 到 `/media/moviemuse` 的单一挂载。Windows Worker 增加 `\\192.0.2.9\media\moviemuse\downloads` 和 `\\192.0.2.9\media\moviemuse\processing\transcode` 两个计算路径，保留旧沙箱。不要把整棵媒体共享加入 Worker 的路径白名单。
- 需要 Windows Python 3.12 及以上的项目虚拟环境、Node.js 与前端依赖、Windows 英语语音、FFmpeg/ffprobe、CUDA 依赖、已缓存的 Systran faster-whisper-small 和 Ollama gemma3:12b、SSH 别名 `unraid` 以及开发目录的 SMB 访问权限。首次启动会从本机缓存复制 Whisper small 到独立目录。
- 日志在 `data/unraid-dev/pair/`。查看 `worker.log`、`worker-ui.log`、`ollama.log`，以及启动窗口中的同步输出。后台运行时可将标准输出和错误流分别重定向到 `pair.out.log` 和 `pair.err.log`。控制端回调可用 `ssh unraid docker logs --tail 60 moviemuse-dev` 核对。不要提交这些生成的数据。
