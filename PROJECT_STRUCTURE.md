# MovieMuse 项目结构与运行边界

这份文件是新会话和维护者的快速导航。判断某项修改属于哪里时，先确定它运行在哪台机器、由哪个进程拥有、数据写到哪里，再进入对应目录。

## 两个应用的开发分工

| 需求 | MovieMuse 本体（控制端） | Windows 接收端（Worker） |
| --- | --- | --- |
| 页面 | [控制台](frontend/src/) 管理媒体、订阅、队列和翻译设置 | [客户端](frontend/worker/src/) 展示本机活动、模型和设备状态 |
| 后端 | [控制端服务](app/controller/) 持有媒体库、订阅和后处理状态，负责派发、验收和入库 | [接收端服务](app/worker/) 管理 GPU 环境、模型、就绪检查和软件更新 |
| 本地联调 | `start_local_console.bat`，默认 18180，使用 `data/local-console` | `start_local_backend.bat`，默认 18181，使用 `data/local-backend` |
| 前端构建（从 frontend 运行） | `npm run build` → `dist/` | `npm run build:worker` → `worker-dist/` |
| 发布入口 | [Dockerfile](deploy/unraid-frontend/Dockerfile) | [Windows 打包脚本](deploy/windows-backend/build_release.ps1) |

两端都加载 [app/main.py](app/main.py)。Windows 启动脚本和桌面启动器默认设置 `COMPUTE_NODE_ONLY=1`。直接运行 `run_worker.py` 时需要自行设置这个变量。当前两个发布包仍包含共用的 Python 应用代码。

**以字幕任务为例**，控制端保存配置、选择媒体并派发任务。接收端准备模型，调用 [共享字幕服务](app/shared/subtitle_service.py) 识别和翻译。控制端取回结果，校验字幕并关联视频。选用本地计算时，控制端也能调用同一份字幕服务。

- 两端服务都可以导入 `app/shared/`，彼此通过 API 协作。共享层只依赖本层和外部库。依赖方向由 [边界测试](tests/test_app_boundaries.py) 检查。
- [app/main.py](app/main.py) 创建 FastAPI 应用，组装服务、跨端回调和路由，并保留部分本地 Python 调用入口。新增业务逻辑请放到下表对应模块。
- 本机双端联调双击 `start_local_dev.bat`，使用独立目录 `data/local-dev/`，前端端口为 5173 和 5174。双击 `restore_local_dev.bat` 恢复场景或切换历史副本。详见[本地开发指南](docs/deployment/LOCAL_DEV.md)。
- Unraid 隔离开发使用 `sync_unraid_dev.bat` 或 `watch_unraid_dev.bat`，只同步到 `moviemuse-dev` 的 18197 控制端。详见[增量同步与热重载](docs/deployment/UNRAID_DEV.md)。
- Unraid 与 Windows 真机联调双击 `start_unraid_pair.bat`，包含同步监听。用 `test_unraid_pair.bat` 跑一条合成样片，用 `stop_unraid_pair.bat` 等待空闲后停止本机进程。详见[双端开发与验收](docs/deployment/UNRAID_PAIR.md)。
- v3.2.0 正式控制端 18188 统一调度[常驻标准库](docs/deployment/INSTANT_PLAY.md)。18197 只供隔离测试，避免两个实例同时调度生产下载。详见[迁移说明](docs/releases/v3.2.0.md)。
- 日常单独调试重复扫描仍用 18183，见 [AGENTS.md](AGENTS.md)。
- 正式安装和旧库升级见 [Docker 部署](deploy/unraid-frontend/README.md)，本地验收见 [发布流程](docs/releases/README.md)。

### 后端代码导航

| 场景 | 负责模块 |
| --- | --- |
| 控制台页面、仪表盘、重复扫描、移动 | `controller/ui.py`、`dashboard.py`、`scan.py`、`moves.py` |
| 发现和配对 | 本体由 `controller/worker_connection.py` 发起，接收端由 `worker/api.py` 和 `worker/pairing.py` 验证并保存连接信息 |
| 接收端控制台和设备状态 | `worker/ui.py`、`worker/status.py`、`worker/runtime.py` |
| 配置、令牌校验和硬件检测 | `shared/compute_settings.py`、`shared/access.py`、`shared/metrics.py` |
| 转码 | `shared/compute_api.py` 接收请求，`shared/transcode.py` 编排执行，`shared/transcode_store.py` 持久化任务，`shared/transcode_output.py` 校验视频并安全发布，`shared/ffmpeg.py` 构造命令并解析进度 |
| 结果归属 | 有回调地址时只回传结果；本机任务通过入口传入的回调交给 `controller/worker_results.py`。共享层不直接修改订阅和媒体库 |
| 路径和缓存 | 本体将远端路径映射回控制台并缓存任务，见 `controller/path_mapping.py`、`controller/subtitle_cache.py`。两端执行前共用 `shared/path_policy.py` |
| 控制台会话与系统设置 | [auth.py](app/controller/auth.py) 维护登录会话和访问检查，[console.py](app/controller/console.py) 提供仪表盘和媒体页面，[network.py](app/controller/network.py) 处理系统配置、代理与连接测试 |
| 字幕任务 | [subtitles/](app/controller/subtitles/) 中的 `jobs.py` 注册任务和文件接口，`submission.py` 选择本地执行或远程派发，`batches.py` 接收扫描和批量提交，`remote.py` 封装对算力端的请求 |
| 字幕设置与状态 | [subtitles/](app/controller/subtitles/) 中的 `settings.py` 和 `config.py` 管理控制台设置与同步，`status.py` 处理配对和离线状态，`compare.py` 负责翻译对比 |
| 字幕执行环境 | 两端各自持有一个 [SubtitleRuntime](app/shared/subtitle_runtime.py)。[ComputeConfig](app/shared/compute_settings.py) 保存本地配置，运行中只热更新翻译参数，Worker 并发限制由入口注入 |
| 元数据与资源 | [metadata/](app/controller/metadata/) 中的 `search.py`、`listings.py`、`rankings.py` 和 `details.py` 查询与合并数据，`cache.py` 在外部请求失败时尝试过期缓存，`assets.py` 和 `maintenance.py` 负责封面、预告和定时维护 |
| Jellyfin 与下载集成 | [jellyfin/](app/controller/jellyfin/) 中的 `library.py` 查询媒体库，`integration.py` 解析媒体并派发任务，`repair.py` 处理演员信息修复和刷新。[integrations.py](app/controller/integrations.py) 提供 MTeam、下载器选项和集成测试接口 |
| 消息与日志 | [messaging/](app/controller/messaging/) 中的 `log_events.py` 将业务日志映射为通知，`delivery.py` 调用 [通知模板与去重逻辑](app/controller/notifications.py)，`api.py`、`commands.py` 和 `wechat_client.py` 处理企业微信回调、指令与发送 |

应用通过 [ApplicationLifecycle](app/controller/lifecycle.py) 管理启动和关闭。控制端启动订阅轮询，接收端只初始化字幕引擎。退出时先通知轮询停止，控制端关闭外部数据源，再释放已加载的字幕引擎。相关回归用例见 [test_application_services.py](tests/test_application_services.py)。

### 订阅与后处理

这两个流程都属于控制端。入口通过 [dependencies.py](app/controller/dependencies.py) 提供现有数据库服务、通知和计算接口。订阅持久化继续由 [subscription_service.py](app/controller/subscription_service.py) 负责，任务与媒体版本继续由 [postprocess_service.py](app/controller/postprocess_service.py) 负责。

| 修改目标 | 代码位置 |
| --- | --- |
| 订阅、洗版和计划任务接口 | [subscriptions/api.py](app/controller/subscriptions/api.py) |
| 定时触发、同分钟去重、结果记录 | [schedule.py](app/controller/subscriptions/schedule.py) |
| 轮询、筛选和待下载队列 | [polling.py](app/controller/subscriptions/polling.py)、[selection.py](app/controller/subscriptions/selection.py) |
| 演员身份、订阅详情与缓存接口 | [identities.py](app/controller/subscriptions/identities.py)、[metadata.py](app/controller/subscriptions/metadata.py) |
| 已有媒体比对、订阅状态和洗版关联 | [library.py](app/controller/subscriptions/library.py)、[wash.py](app/controller/subscriptions/wash.py) |
| 按番号加锁、挑选资源、推送与绑定种子 | [acquisition.py](app/controller/subscriptions/acquisition.py)、[qbittorrent.py](app/controller/postprocessing/qbittorrent.py) |
| 下载进度、种子接管、主文件识别 | [downloads.py](app/controller/postprocessing/downloads.py) |
| 任务列表、重试、取消、Worker 回调 | [postprocessing/api.py](app/controller/postprocessing/api.py)、[task_center.py](app/controller/postprocessing/task_center.py) |
| 认领任务、并发限制、派发和离线恢复 | [queue.py](app/controller/postprocessing/queue.py)、[dispatch.py](app/controller/postprocessing/dispatch.py)、[recovery.py](app/controller/postprocessing/recovery.py) |
| 常驻标准库订阅、持久状态与单片推进 | [resident.py](app/controller/subscriptions/resident.py)、[standard_queue.py](app/controller/subscriptions/standard_queue.py)、[standard_runner.py](app/controller/subscriptions/standard_runner.py) |
| 标准库试算、历史订阅复核与工作副本保留 | [maintenance.py](app/controller/subscriptions/maintenance.py)、[subscription_review.py](app/controller/subscriptions/subscription_review.py)、[copy_maintenance.py](app/controller/subscriptions/copy_maintenance.py)、[work_copy.py](app/controller/postprocessing/work_copy.py) |
| 历史播放关联核对、版本对比和逐片确认 | [history_links.py](app/controller/subscriptions/history_links.py)、[HistoryReview.vue](frontend/src/components/HistoryReview.vue)、[historyReview.mjs](frontend/src/lib/historyReview.mjs) |
| 完工交接协议、试算面板和公共封面操作 | [library_receipt.py](app/shared/library_receipt.py)、[MaintenanceReview.vue](frontend/src/components/MaintenanceReview.vue)、[CoverActions.vue](frontend/src/components/CoverActions.vue) |
| 选种、原始版本档案、策略和试算 | [release.py](app/controller/subscriptions/release.py)、[release_policy.py](app/controller/subscriptions/release_policy.py)、[ReleasePolicyPanel.vue](frontend/src/components/ReleasePolicyPanel.vue) |
| 经授权的新订阅洗版、切换和回退 | [upgrades.py](app/controller/subscriptions/upgrades.py)、[upgrade_runner.py](app/controller/subscriptions/upgrade_runner.py)、[upgrade_files.py](app/controller/postprocessing/upgrade_files.py) |
| 标准库分阶段进度与字幕确认 | [stages.py](app/controller/subscriptions/stages.py)、[LibraryStages.vue](frontend/src/components/LibraryStages.vue)、[playback.py](app/controller/jellyfin/playback.py) |
| 算力端 AV1 验收协议和自适应抽检 | [av1_validation.py](app/shared/av1_validation.py)、[av1_sampling.py](app/shared/av1_sampling.py) |
| 播放文件归属、缓存迁移和原子切换 | [standard.py](app/controller/postprocessing/standard.py)、[instant_play.py](app/controller/postprocessing/instant_play.py)、[playback.py](app/controller/jellyfin/playback.py) |
| 文件和字幕校验、版本激活、回收站与附属文件 | [validation.py](app/controller/postprocessing/validation.py)、[activation.py](app/controller/postprocessing/activation.py)、[media.py](app/controller/postprocessing/media.py) |
| 已入库视频的字幕补做、取消和异常收尾 | [repairs.py](app/controller/postprocessing/repairs.py)、[补做流程测试](tests/test_subtitle_repairs.py) |

**字幕补做**沿用已有后处理记录。控制端在任务数据中保存媒体版本 ID、成品路径、原字幕任务 ID、本次补做标识和新字幕任务 ID。仅当当前活动版本、路径和本次任务仍匹配时，才发布校验通过的中文字幕。取消或失败时视频仍为已完成，补做状态和原因可在任务历史中查看，不重新执行入库、洗版或源文件清理。

远程补做要求 Worker 在节点状态中声明 `isolated_subtitle_repair`。升级时先更新 Worker，再更新控制端。补做产物保留在原字幕输出目录下的 `.moviemuse-repairs/<字幕任务 ID>/`，可供任务记录读取。无原文时停止补做，普通字幕任务的完整重试仍可使用。派发 120 秒后仍无任务 ID，或连续 3 次查询异常时，在轮询中结束本次补做并允许手动重试。控制端已取消但 Worker 离线时，不能保证远端计算立即停止，迟到结果不会发布。

排查任务时先确认触发来源。手动运行从任务 API 进入队列，定时下载检查由 `SubscriptionSchedule` 调用 `TaskRecovery.poll_postprocess_once()`。任务列表只读。远程回调先检查令牌和任务终态，再决定是否进入成品校验。跨模块回归见 [控制端流程测试](tests/test_controller_workflows.py) 和 [后处理测试](tests/test_postprocess_flow.py)。

新增模块后，检查 Windows 打包脚本使用的 `git ls-files -- app` 清单是否包含新文件。启动环境应分别验证控制端和 `COMPUTE_NODE_ONLY=1` 接收端。

### 任务执行和取消

后处理单项运行、失败重试、批量运行、自动队列和字幕补做共用并发名额。上限取控制端设置和算力端安全上限中的较小值。SQLite 在同一笔写事务内检查名额和认领任务。名额已满时，普通任务留在可执行队列，字幕补做保留视频的已完成状态并提示稍后重试。纯本地文件处理不占算力名额。

接收端还会独立限制实际转码并发。每个执行进程首次调度时按本机硬件确定上限，显存达到 16 GiB 时为 2，其他情况为 1。额外请求按到达调度器的顺序在本机排队，支持在启动前取消。分配名额后才启动执行线程，覆盖准备、FFmpeg 执行和成品发布，回调不占名额。外部请求不能提高本机上限。仍要求每个接收端数据目录只启动一个服务进程。

Windows 接收端通过 [windows_encoder.py](app/shared/windows_encoder.py) 在创建 FFmpeg 时将其绑定到专属 Windows Job Object，只有接收端持有该对象的句柄。进程崩溃时系统关闭句柄并终止所属子进程。创建保护失败时任务失败，不启动失去监管的进程。该保护只覆盖升级后由本服务启动的 Windows 转码。升级前已残留的进程需人工核对，不按进程名或历史 PID 批量终止。

部署时先更新 Windows 接收端，再更新 MovieMuse 控制端。接收端新增 `POST /api/transcode/jobs/{job_id}/cancel`，沿用算力端令牌认证，请求体需携带对应的 `task_id`。暂停接单时仍允许取消。接收端只操作进程内登记的本次 FFmpeg 子进程，确认进程已退出后再返回结果。取消不会清理已有文件或未完成的输出文件。

发出转码取消请求后，控制端进入 `cancel_pending`，保留记录、拒绝删除和重新派发、忽略迟到的入库回调。后台轮询和任务中心的“重试取消”都会核对本次执行 ID。

- 接收端的取消回执或完整清单确认同一任务、同一次执行已经结束时，控制端完成原取消或过期请求。
- 接收端清单包含实际运行进程对应的 `process_job_ids`（无在运行子进程时省略）。旧接收端兼容原清单格式。清单截断时补查全量记录。断线、缺少配对、清单不完整或进程与记录冲突时，不以任务缺失为由自动释放名额。
- 取消接口连续返回 404 或 405，并且至少两次完整清单在宽限期前后均找不到同一次执行时，进入 `worker_cancel_review`。仅释放调度名额，不自动确认终止、重试、入库或删除。后续重新发现活动任务会恢复名额占用。单纯超时不会自动释放名额。
- 任务中心提供单项“核对停止”。用户须先核实接收端 FFmpeg 已停止。`POST /api/postprocess/tasks/{task_id}/confirm-stopped` 要求对应的 `job_id` 和 `confirmed=true`，服务端再次检查当前任务和在线完整清单，记录人工确认来源。普通超时后，完整清单持续未见该任务且已过宽限期时也可人工核对。此操作不会终止进程或删除文件。

成品校验和入库意外中断时，控制端核对派发标识和活动媒体版本。未激活的本次任务标记失败，已激活的成品保留并给出告警。两种情况都会释放名额，不自动重复执行入库或清理。相关测试见 [执行安全](tests/test_execution_safety.py) 和 [接收端进程控制](tests/test_compute_boundaries.py)。

### 控制端与接收端协议

[共享协议](app/shared/compute_protocol.py) 独立于软件发布版本。接收端在节点状态中返回 `protocol_min_version`、`protocol_version` 和 `capabilities`。当前控制端选择 v1。接收端声明的范围包含 v1 且支持设备身份、成品摘要、转码取消时可以派发。隔离字幕补做和存储管理另行检查对应能力。新任务保存协商版本，核对派发响应、回调和补查清单。版本冲突或声明不完整时保留在途任务，任务中心提示升级，不用不兼容的清单确认任务丢失。

未声明任何协议字段的旧接收端沿用旧版接口和已有功能标志，控制端显示旧版兼容模式。已经按 v1 派发的任务需要兼容的原设备回执，切换到旧接收端不会降低该次验收要求。建议先升级接收端，再升级控制端。

### 重启和断线恢复

控制端在后台轮询线程启动时核对未结束任务。启用订阅轮询后，每轮间隔约 30 秒，有在途任务时在两次定时后处理之间补查算力端。补查不主动派发可执行队列，原有自动运行开关和后处理计划仍然生效。打开任务中心只读取状态。

- `APP_DATA_DIR/worker-id` 保存安装时生成的设备 ID，重启、重新配对、切换地址和重建转码任务库都沿用这个 ID。迁移原接收端时保留该文件，独立新设备不要复制它。ID 文件损坏时恢复原文件，删除会生成新身份。接收端顶部显示 ID 前 8 位，悬停可查看完整值。
- [设备绑定](app/controller/worker_binding.py) 记录每次转码和后处理字幕任务使用的设备。连接其他设备时保留在途任务及名额，暂停用新设备的清单、取消结果和字幕状态做判断。原设备的有效转码回调仍可完成验收。新派发给旧接收端的任务仅能绑定地址，无法识别同地址换机。设备 ID 不替代配对令牌。
- 转码请求发出前，控制端先保存本次派发的任务 ID。回执中断时保留该 ID，轮询和回调按同一 ID 核对。接收端对保留记录中的相同 ID 去重，重启后仍生效。暂停接单时仍核对在途任务。
- 状态摘要不完整时再查询完整清单。断线、未配对、清单无法核实期间不认定任务丢失。至少两次完整清单都找不到同一任务，且超过丢失宽限期后，才允许退回可执行队列。若已有输出文件，则保留文件并提示核对，不自动覆盖。
- 接收端重启后，已结束任务保留结果，排队、运行或取消中断的任务记为 `worker_interrupted`，控制端核对任务 ID 后释放名额。重试从头转码，不从中间帧续转。控制端已保存完成回报且成品可见时可继续校验。文件复制、版本切换、清理等步骤中断后先核对活动版本，无法确认时进入人工检查，不自动重放。
- 转码或字幕进度长期未变化时，任务中心显示提醒。进度恢复后自动消除提醒。算力端离线时暂停查询字幕任务，避免断线消耗字幕补做的失败次数。

### 接收端断电恢复与输出保护

- 启动时先从 `APP_DATA_DIR/transcode_jobs.sqlite3` 恢复转码清单，再开放接单和控制端轮询。本地执行也使用这一机制。每个数据目录仅供一个执行进程使用。任务入队、开始、取消、发布前和结束时写入状态，普通进度最多每 5 秒保存一次。历史默认保留 200 条，受 `IN_MEMORY_JOB_HISTORY_LIMIT` 限制，只淘汰已结束记录。数据库不保存回调凭据、命令、模板或 FFmpeg 日志。
- FFmpeg 将输出写入目标目录的 `.moviemuse-<随机值>.part`，标准命令和自定义模板都使用此路径。自定义模板应把 `{output}` 作为独立输出参数。接收端需要在 PATH 或 FFmpeg 同目录找到 ffprobe。编码、时长、分辨率和大小校验通过后才发布。Windows 使用禁止覆盖的重命名，POSIX 要求目标目录支持硬链接。重试遇到原路径已有文件时，控制端另选文件名。
- 新接收端发布前分块计算成品 SHA-256，摘要随本次任务凭据保存在任务库中，并通过回调或清单传给控制端。[成品复核](app/controller/postprocessing/identity.py) 在回调、恢复和字幕处理结束时核对派发路径、执行 ID、设备 ID 和成品摘要。每次验收需要完整读取文件，激活和回收前再比对控制端本地文件标识。若文件变化，停止后续入库或清理并登记待核对成品。已激活的版本记录保留并提示人工检查。旧回执没有摘要时仍按原视频校验流程处理。
- 在文件发布与状态写回之间中断时，只有目标的设备号、文件标识、大小和修改时间均与已校验文件一致，才恢复为 `worker_done`。控制端仍会独立校验。无法确认时保留原件和临时文件，按转码清单的 `temporary_path` 核对，确认没有进程写入后再人工处理。重启不重放回调，不自动删除残留文件。
- 字幕清单 `subtitle_jobs.json` 及 SRT、VTT 文件逐个写入同目录临时文件，刷新后原子替换。中断状态在启动时回写，单条损坏记录跳过，无法解析的整份清单保留为 `subtitle_jobs.<随机值>.corrupt`。空识别或空翻译不会覆盖已有字幕。

### 文件与存储

在 MovieMuse 的 **任务中心 → 文件与存储** 中查看当前执行端的磁盘、转码任务库和异常产物。页面打开或手动刷新时才查询文件状态。控制端使用登录会话访问 `/api/postprocess/storage`，远端模式通过配对令牌访问接收端 `/api/transcode/storage`。两端均使用 GET 查询、POST 提交单项操作。旧接收端离线或不支持此接口时，控制端仍可核对本地成品。

- `shared/transcode_storage.py` 检查实际输出目录和任务数据目录的剩余空间。FFmpeg 运行前、运行中约每 5 秒和发布前检查，空间不足或无法读取时停止本次转码，保留异常文件。控制端复制原片入库前还会计入源文件大小。转码启动前按源文件大小和预估比例申请空间，原片复制按源文件大小申请。检查和预留在同一把锁内完成，按文件系统卷累计，只计算尚未写入的部分。每次运行中复查会扣除该任务已写入临时文件的大小。失败、取消和完成时释放预留，排队等待的任务尚未占用磁盘额度。
- 预留由当前执行进程维护，不实际创建占位文件。重启后实际剩余空间已经反映原有临时文件。不同机器或进程同时写入同一个共享目录时不会共享预留额度。输出可能大于预测值，最低保留和运行中复查仍然生效。
- 转码库中的 `artifacts` 表独立保存异常文件信息，普通任务历史淘汰后仍可核对。只处理本系统登记的转码产物，不递归扫描或自动删除媒体目录下的文件。任务进行中、文件身份变化、超出允许目录、硬链接、符号链接和无法核实的历史残留禁止清理。清理要求单项确认，按登记的临时路径和文件身份重新核对。旧版本已结束任务若无原始文件身份，只展示残留供人工检查。
- 未确认成品支持只读校验及明确确认后标记保留。两者都不自动激活版本、入库、删除或移动成品。标记保留不改变任务失败状态。控制端在 `subscriptions.sqlite3` 的 `unconfirmed_products` 表独立保存每次执行的核对记录。升级时导入仍存在的失败记录，重试、删除原任务和重启都保留核对记录。文件暂不可见时仍保留原路径，后续派发避开该路径。标记保留仅对该记录和当时的文件标识生效，文件标识改变后会再次列出。有发布摘要时，只读校验还会比对文件内容。
- `shared/transcode_store.py` 启动时使用 SQLite `quick_check` 检查 `transcode_jobs.sqlite3`。在关键状态变化后，[快照模块](app/shared/sqlite_snapshots.py) 使用 SQLite 在线备份并校验临时快照，再轮换最近三份快照。最新文件沿用 `transcode_jobs.backup.sqlite3`，较早两份依次为 `transcode_jobs.backup.2.sqlite3` 和 `transcode_jobs.backup.3.sqlite3`。恢复时按此顺序选择通过完整性与表结构检查的快照，跳过已损坏的文件。损坏的原库及关联日志保存在同目录的 `transcode_jobs.<随机值>.corrupt` 及其同名前缀文件中。有有效快照时恢复快照，否则建立空库并提示历史不完整。接收端任务库不可用时暂停新转码接单，待在途执行退出后再次打开管理页面或接单时重试。数据库被锁定或无法访问时不会按损坏处理。记录缺失且已知接收端历史不完整时，控制端要求人工核对，不自动重新派发。
- 控制端单独备份 `subscriptions.sqlite3`，涵盖订阅、后处理任务、媒体版本和待核对成品。后台轮询线程首次检查时创建快照，之后每 6 小时轮换一次，关闭业务轮询也会执行备份。快照命名沿用上述规则，前缀为 `subscriptions`。任务中心的“文件与存储”可查看快照数、控制端最近备份时间和执行端恢复来源。
- 两端快照均在对应的本机数据目录内，不能抵御整盘损坏。快照包含业务配置和路径，按照原数据库权限保护。原片、模型、外部服务数据和其他数据库不在备份范围内。

### 控制端离线恢复

控制端启动时检查数据库。有备份但主库缺失，或确认主库已损坏时，启动会停止，防止写入空库。先停止使用该数据目录的全部服务，独立保留数据目录副本。使用安装了项目依赖的 Python，在项目根目录运行下列命令，将路径换成控制端的实际数据目录。

```text
python -m app.controller.database_backups --data-dir "<控制端数据目录>" --confirm-offline
```

[恢复工具](app/controller/database_backups.py) 拒绝覆盖正常数据库，无有效快照时保留现场。恢复会隔离损坏的数据库及关联文件，关闭自动轮询和队列自动运行。未结束的后处理任务标为中断，字幕补做保留已完成的视频状态。快照可能早于实际任务进度，先核对接收端、下载器和媒体版本，再决定是否重试、恢复自动运行。

下列配置在实际执行转码或复制的进程中生效。

| 环境变量 | 默认值 | 作用 |
| --- | ---: | --- |
| `TRANSCODE_ESTIMATE_PERCENT` | 100 | 按输入大小预估转码成品的百分比，最小为 1 |
| `TRANSCODE_MIN_FREE_MB` | 1024 | 输出目录最低保留空间，单位为 MiB |
| `TRANSCODE_DATA_MIN_FREE_MB` | 64 | 任务数据库目录最低保留空间，单位为 MiB |

### 控制端轮询配置

以下环境变量均在控制端配置，单位为秒。

| 变量 | 默认值 | 作用 |
| --- | ---: | --- |
| `POSTPROCESS_CANCEL_MISSING_GRACE_SECONDS` | 60 | 取消请求缺少执行记录时的二次确认宽限期，最短 10 秒 |
| `POSTPROCESS_WORKER_MISSING_GRACE_SECONDS` | 60 | 首次确认转码任务缺失后的等待期，最短 10 秒 |
| `POSTPROCESS_WORKER_STALL_SECONDS` | 1800 | 任务进度停滞提醒，最短 60 秒，不自动终止 |
| `POSTPROCESS_LOCAL_STEP_TIMEOUT_SECONDS` | 1800 | 复查派发、校验和入库等中断步骤，最短 120 秒，跳过本进程仍在执行的步骤 |
| `POSTPROCESS_WORKER_DONE_GRACE_SECONDS` | 15 | 算力端结束后优先等待回调的时间 |
| `POSTPROCESS_WORKER_DONE_MISSING_SECONDS` | 300 | 完成但未找到输出文件时允许的等待时间 |

恢复逻辑见 [recovery.py](app/controller/postprocessing/recovery.py) 和 [worker_results.py](app/controller/worker_results.py)。回归用例见 [test_worker_recovery.py](tests/test_worker_recovery.py)。

## 三个核心运行单元的部署和数据归属

| 运行单元 | 属性 | 运行位置 | 代码归属 | 自有数据 | 不负责 |
| --- | --- | --- | --- | --- | --- |
| MovieMuse Web 控制台 | 主业务应用/控制端 | Unraid Docker 或本机调试服务 | `app/`、`frontend/`、`deploy/unraid-frontend/`（不含 `monitoring/`） | `/data`，正式环境映射到 `/mnt/user/appdata/moviemuse/data` | Windows GPU 计算、宿主稳定性采样 |
| Windows 算力端 | 可选远程 worker | Windows GPU 主机 | `run_worker.py`、`app/worker/`、`frontend/worker/`、`deploy/windows-backend/` | Windows 本地 worker 数据和 Whisper 模型 | 控制台页面、订阅数据库、Unraid 容器管理 |
| Unraid 稳定性监控 | 临时诊断工具/观察端 | Unraid 宿主机 | `deploy/unraid-frontend/monitoring/` | `/mnt/user/appdata/moviemuse/monitoring-data` | 业务处理、自动修复、容器或 session 处置 |

这里的“运行单元”按部署位置和进程所有权划分，不表示必须拆成三个仓库。

辅助集成：

- `browser-extension/moviemuse_jellyfin/`：Jellyfin 浏览器扩展，不属于上述三个常驻运行单元。
- `ops/unraid/`：Unraid 宿主机维护源码，例如 User Scripts。它不是第四个应用，也不属于 MovieMuse 监控；部署和调度属于独立的主机运维变更。
- `tests/`：跨运行单元的本地自动化测试。
- `assets/`：仓库文档图片等静态资料。

## Web 控制台

```text
app/controller/              扫描、存储、订阅、元数据、后处理和系统设置
frontend/src/                Vue 3 + Vite 控制台源码
deploy/unraid-frontend/      Dockerfile、Compose 和 Unraid 部署说明
tests/                       后端与业务流程 unittest
```

开发顺序：

1. 本体业务改 `app/controller/`，共享实现改 `app/shared/`。
2. UI 先读附近 Vue 文件，复用 `frontend/src/components/ui/` 和 `tokens.css`。
3. 前端请求统一走 `frontend/src/lib/api.js`。
4. 本地测试通过后才构建部署产物。
5. 只有明确要求同步到 Unraid 时，才部署本地构建结果。

本机重复视频调试固定使用 `127.0.0.1:18183`，避免与 Docker 或其他 SQLite 写入者并行。

## Windows 算力端

```text
run_worker.py                         worker 入口
start_windows_backend.bat             本机启动入口
deploy/windows-backend/               分发和部署说明
requirements-windows-worker.lock.txt  Windows 依赖锁定
```

算力端通过 API 接收字幕和转码任务。模型只属于 Windows worker 数据目录，不进入 Git，不应由 Unraid 控制端在远程模式下意外加载。

共享代码例外：

- `app/shared/` 包含字幕执行、路径策略和日志。选择远程计算后，控制端查询状态时不得加载本地模型。
- `app/controller/postprocess_service.py`、订阅数据库和调度循环由 Web 控制端拥有，Windows Worker 不直接管理。

## Unraid 稳定性监控

```text
deploy/unraid-frontend/monitoring/
  collect-moviemuse-health.sh
  summarize-moviemuse-health.sh
  README.md
```

它与 Web 控制台共享部署大类，但不是容器组成部分：

- 脚本运行在 Unraid 宿主机。
- 应用数据和 SQLite 只读。
- 所有运行输出只能进入 `monitoring-data`。
- 本地 Git 文件始终是唯一最新源；禁止直接编辑 Unraid 副本。
- 部署脚本副本和创建 User Scripts/cron 是两个独立授权动作。
- 第一版只告警和留证，不执行 restart、destroy、VACUUM、移动或删除。
- 它会观察宿主机、全部 Docker cgroup 和 libvirt VM，但不拥有这些容器/VM 的配置或
  生命周期；采样这些运行单元不表示把它们的代码并入 MovieMuse 仓库。
- `schema_version=2` 样本加入宿主内存压力、全容器排名、VM QEMU RSS、boot ID、
  采样断档和持久 syslog incident，用于区分容器 memcg OOM、宿主 global OOM 与硬重启。

详细字段、阈值、验证和回滚见 `deploy/unraid-frontend/monitoring/README.md`。

## Unraid 宿主机运维脚本

```text
ops/unraid/
  README.md
  user-scripts/
    u_backup/
      u_backup.sh
      README.md
      tests/
```

这类文件负责 Unraid 自身的维护动作，不是 MovieMuse 的第四个应用：

- `ops/unraid/` 是唯一开发源，现场 User Scripts 目录只是部署副本。
- 每个脚本独占一个目录，README 必须标明源码、现场路径、数据目录、调度、验证和回滚方法。
- 运维脚本可以修改其明确拥有的宿主机目标，但不得顺带修改 MovieMuse、Windows worker 或稳定性监控。
- 同步脚本、启停调度、执行清理是不同的外部状态变更；实施前分别核对授权。
- 运维脚本与业务、Windows worker、监控改动使用独立提交。

## Git 边界

- 业务修复、Windows worker、监控工具和宿主机运维脚本应尽量使用不同提交。
- 监控专项提交只包含 `monitoring/`、本结构导航和必要说明/测试。
- 宿主机运维提交只包含 `ops/unraid/`、必要的结构导航和对应测试。
- `data/`、`docker-data/`、`monitoring-data/`、模型、媒体、SQLite、日志和构建产物都不提交。
- 开始修改前检查 `git status --short --branch`；不得覆盖用户已有改动。
- Unraid 现场副本不是开发分支，不允许从现场反向形成未记录源码。
