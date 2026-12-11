# Third-party notices

拾帧的许可证仅适用于自身代码。第三方依赖仍受各自许可证约束。

## Vue

前端包含 Vue 的运行时代码。以下为 Vue / @vue 系列包的 MIT 许可：

```text
The MIT License (MIT)

Copyright (c) 2018-present, Yuxi (Evan) You

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
THE SOFTWARE.
```

## Python runtime dependencies

FPK 带有 `requirements-release.txt` 列出的原始 wheel 包。各 wheel 的
`*.dist-info/METADATA`、`licenses/`、`LICENSE*` 文件保留许可与版权声明；离线安装不会删除它们。
FastAPI、Starlette、Pydantic、AnyIO、Uvicorn 等依赖的项目及版本以此清单和 wheel 元数据为准。

飞牛 Python 运行时作为平台依赖单独安装。FFmpeg / ffprobe 由用户所在设备提供，
本包不重新分发 FFmpeg 二进制或字幕模型。可选模型的许可与下载条款需按所选模型核对。

构建工具 Vite、Rollup 与 source-map-js 不作为应用运行时单独分发。
