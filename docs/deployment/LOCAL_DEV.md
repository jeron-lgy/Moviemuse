# MovieMuse 本地双端调试

双击仓库根目录的 **`start_local_dev.bat`**。第一次启动会生成综合场景，以后默认继续上一次。四个服务就绪后自动打开两个页面。保留启动窗口，按 **Q** 统一退出。

| 页面 | 浏览器地址 | 对应的 Python API |
| --- | --- | --- |
| MovieMuse 控制台 | [127.0.0.1:5173](http://127.0.0.1:5173) | 127.0.0.1:18180 |
| Worker | [127.0.0.1:5174](http://127.0.0.1:5174) | 127.0.0.1:18181 |

控制台初始账号为 `admin`。在启动窗口按 **O** 打开当前副本，初始密码在 `console/initial_admin_password.txt`。每份副本单独生成密码。Worker 的配对信息由启动器在本地准备，无需填写生产地址或令牌。

## 常用操作

| 按键 | 作用 |
| --- | --- |
| O | 打开当前副本目录，`logs/` 下有四个服务的独立日志 |
| P | 暂停或恢复 Python 重载。暂停时积累的修改会在恢复后生效 |
| W | 关闭或重新启动本地 Worker，保留设备身份和任务记录。忙碌时拒绝下线 |
| Q | 结束当前启动器管理的进程，保留数据。请先等任务完成 |

按键在 Windows 启动窗口中使用。控制台和 Worker 的 Vue、CSS 由 Vite 热更新。开发时访问 5173、5174，直接访问 API 端口可能显示旧的静态构建。

保存 `app/controller/` 或 `app/worker/` 下的 Python 文件时，只重启相应后端。修改 `app/shared/`、`app/main.py` 等公共文件会重启两端。语法未通过、转码或字幕任务仍在处理、任务库忙碌时，重载会推迟。控制台进程重启后，内存登录会话会失效，重新登录即可。长任务调试建议按 P 暂停重载。改动启动器或 Python 依赖后重新启动。

## 复现问题与恢复

先按 Q 结束当前环境，再双击 **`restore_local_dev.bat`**。输入编号并回车，从模板新建一份副本。输入 H 可选回历史副本，直接回车继续当前副本。恢复失败时原副本保持可用。

| 模板 | 验证方法 |
| --- | --- |
| `demo` | 打开任务中心，手动运行 DEMO-101，等待控制端收到回调。可先按 W 模拟离线，观察任务停在等待队列，再按 W 上线并手动运行 |
| `empty` | 无影片、订阅和任务，验证空页面和首次配置 |
| `conflict` | DEMO-102 有两条不同种子的任务。连续刷新订阅列表应保留 A 关联，任务中心两条均提示同番号待核对 |
| `retry` | DEMO-103 带有模拟的转码中断记录。点击重试应完成真实的本地转码 |
| `library` | DEMO-104 已有激活版本，检查历史任务和订阅的入库状态 |
| `upgrade` | 使用缺少升级确认标记的合成数据库。登录后看到 3 条任务的核对页，业务接口暂停。要继续正常调试请切回其他场景 |

综合场景包含 DEMO-101 至 DEMO-104。样片由 FFmpeg 生成，只有测试图和音调。默认使用 CPU 的 libx265 编码，关闭自动字幕、定时轮询、自动派发、外部 qB 接管及其源文件回收。Worker 就绪页可能提示缺少模型，基础转码无需 Whisper。此环境适合功能调试，GPU、跨机器共享路径及旧版数据库迁移仍需单独验收。

## 命令行

在项目根目录的 PowerShell 执行。以下命令分别独立使用。

```powershell
.\start_local_dev.bat --list
.\start_local_dev.bat --restore conflict --prepare-only
.\start_local_dev.bat --use <副本编号>
.\start_local_dev.bat --no-reload --no-browser
.\start_local_dev.bat --console-port 18210 --worker-port 18211 --ui-port 5193 --worker-ui-port 5194
.\.venv\Scripts\python.exe -m unittest discover tests -p test_local_dev.py
```

将 `<副本编号>` 替换为列表中的完整目录名。星号标识当前副本。端口冲突时启动器会报错并退出，支持分别调整四个端口，Vite 代理和两端回调地址跟随调整。

## 数据和边界

每份数据存放于 `data/local-dev/<副本编号>/`。控制端使用 `console/`，Worker 使用 `worker/`，两端共享本副本的 `media/`，回收站为 `trash/`。历史副本保留在本机，含测试凭据，勿上传或提交。启动时会刷新本地配对凭据和连接地址，并清除旧的路径映射、字幕输出及外部模型目录覆盖。

启动器只监听本机回环地址，过滤继承的应用配置，并限制开发 Python 进程向非回环地址发起网络连接。该限制不覆盖浏览器、外部可执行程序或 Windows 文件共享。请只用合成数据，不要填入生产路径、真实服务或密钥。独立重复扫描调试仍按仓库约定使用 18183。

需要项目 Python 环境、Node.js、前端依赖及带 libx264、libx265 的 FFmpeg 和 ffprobe。新机器可在仓库根目录依次运行以下命令。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
npm --prefix frontend ci
.\start_local_dev.bat
```
