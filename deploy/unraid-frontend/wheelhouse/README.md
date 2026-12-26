本目录只用于可选的 Linux Python 依赖离线安装。为目标架构和 Python 3.12 准备来自可信源的完整 wheel 集合，构建时传入 `--build-arg MOVIEMUSE_OFFLINE_WHEELS=1`。构建阶段只读挂载，镜像不包含此目录。默认从 PyPI 安装。
