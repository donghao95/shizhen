# 拾帧

拾帧是供单个用户使用的本地视频分拣工具。先扫描目录、生成关键帧，再逐条归档或移入应用回收站。支持截图审查、Live 短片、快捷键、批量清理、恢复与撤回。

公开版本默认关闭实验性竖滑。源码保留，前端入口、后端接口和媒体预热同时关闭；成熟后再随正式版本开放。

## 安装

首版面向 x86_64 飞牛 fnOS，最低版本以应用中心详情为准。安装向导填写一个现有 NAS 账号。安装完成后，在飞牛应用中心的拾帧设置里授权待分拣和归档目录。打开拾帧，选择已授权目录并点击「检查权限」，通过后保存。Python 3.12 由飞牛应用依赖提供，视频处理使用设备上的 FFmpeg。

源码运行要求 Python 3.11+、`ffmpeg` / `ffprobe`；前端修改需要 Node.js 22+：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-release.txt
.venv/bin/python -m pip install --no-deps -e .
.venv/bin/python run.py
```

打开 `http://127.0.0.1:8858`。仓库已带前端构建产物；修改前端后执行 `cd frontend && npm ci && npm run build`。Windows 请创建本机 `.venv` 后用 `一键启动.bat`。开发启动默认只监听本机；局域网访问需显式传 `--host 0.0.0.0`。

设置源目录与归档目录并保存，扫描后开始审查。完整说明见[使用指南](docs/使用指南.md)，开发与 FPK 构建见[开发与发布](docs/开发与发布.md)，数据边界见[架构与数据](docs/架构与数据.md)。

## 数据与安全

删除会移动到应用回收站；清空回收站或保留期到期会永久删除。归档覆盖已有同名目标由设置决定，默认允许覆盖。重要媒体仍需独立备份。

设置和操作日志保存在应用数据目录，截图、会话和原地归档标记保存在源目录 `.shizhen/`。删除该目录会丢失会话和原地归档标记。飞牛正式版只允许绑定账号使用。详见[安全说明](docs/安全说明.md)、[隐私政策](docs/隐私政策.md)和[使用条款](docs/使用条款.md)。

源码运行可选安装 `pip install '.[subtitles]'`。字幕识别首次使用会下载模型，翻译可配置自定义命令。飞牛正式版提供视频截图和 Live 短片。

## 验证

```bash
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/python -m unittest discover -s tests -q
.venv/bin/python -m ruff check .
.venv/bin/python scripts/check_docs.py
cd frontend && npm test && npm audit
```

开源许可证以根目录 `LICENSE` 为准；第三方依赖许可见 `THIRD_PARTY_NOTICES.md`。未附 LICENSE 的候选快照尚不适合公开分发。
