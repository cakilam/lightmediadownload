# lightmediadownload

一个面向 Docker 部署的 HLS、Bilibili、YouTube 等网络视频下载与自动合并工具。参考
[mediago-dev/mediago](https://github.com/mediago-dev/mediago) 的使用方式，
但下载、队列和合并链路独立实现，重点解决 Docker 版分片下载后不合并、
合并慢、合并失败仍显示成功的问题。

## Docker Hub 镜像

已发布到 Docker Hub，当前镜像架构为 `linux/amd64`：

```text
k1rashark/lightmediadownload:1.1.1
k1rashark/lightmediadownload:latest
```

推荐直接使用镜像版 Compose：

```bash
docker compose -f docker-compose.hub.yml pull
docker compose -f docker-compose.hub.yml up -d
```

也可以在 NAS SSH 中直接运行：

```bash
docker run -d \
  --name lightmediadownload \
  --restart unless-stopped \
  -p 18765:18765 \
  -v /volume1/docker/lightmediadownload/data:/data \
  -v /volume1/media/Lightmedia:/downloads \
  -e LMD_DOWNLOAD_DIR=/downloads \
  k1rashark/lightmediadownload:1.1.1
```

打开 `http://服务器地址:18765`。

## Compose构建
```services:
  lightmediadownload:
    build:
      context: .
      dockerfile: Dockerfile
    image: k1rashark/lightmediadownload:1.1.1
    container_name: lightmediadownload
    restart: unless-stopped
    ports:
      - "${LMD_HTTP_PORT:-18765}:18765"
    volumes:
      - ./data:/data
      - "${LMD_HOST_DOWNLOAD_DIR:-./data/downloads}:/downloads"
    environment:
      LMD_PORT: "18765"
      LMD_HOST: "0.0.0.0"
      LMD_DOWNLOAD_DIR: "/downloads"
      LMD_ACCESS_TOKEN: "${LMD_ACCESS_TOKEN:-}"
      LMD_MAX_ACTIVE_TASKS: "${LMD_MAX_ACTIVE_TASKS:-1}"
      LMD_DEFAULT_CONCURRENCY: "${LMD_DEFAULT_CONCURRENCY:-8}"
      LMD_MAX_SEGMENT_CONCURRENCY: "${LMD_MAX_SEGMENT_CONCURRENCY:-32}"
      LMD_KEEP_SEGMENTS: "${LMD_KEEP_SEGMENTS:-false}"
      LMD_INSECURE_TLS: "${LMD_INSECURE_TLS:-false}"
      TZ: "${TZ:-Asia/Shanghai}"
    stop_grace_period: 45s
```

## 源码构建

```bash
docker compose up -d --build
```

`docker-compose.yml` 是源码构建模式，要求整个项目目录里同时存在
`Dockerfile`、`app.py`、`lightmedia/` 和 `web/`。绿联 Docker 项目不能只粘贴
Compose 内容，否则会出现 `open Dockerfile: no such file or directory`。

数据库、缩略图和临时分片默认保存在宿主机的 `./data` 目录。下载成品默认保存在
`./data/downloads`，也可以通过 `LMD_HOST_DOWNLOAD_DIR` 指向 NAS 上的其他共享文件夹。

```text
data/
├── work/          # 分片与重试工作目录
├── thumbnails/    # 媒体库缩略图
└── lightmedia.db  # SQLite 任务记录

data/downloads/    # 默认成品目录，可在 .env 中修改
└── *.mp4 / *.mkv
```

## 界面

![下载队列](screenshots/queue-light.png)

![深色模式](screenshots/queue-dark.png)

![媒体库](screenshots/library.png)

![任务配置](screenshots/task-dialog.png)

![深色设置](screenshots/settings-dark.png)

![移动端](screenshots/queue-mobile.png)

![网络视频与媒体参数](screenshots/queue-site-support.png)

如果服务暴露在公网，建议设置访问令牌：

```bash
LMD_ACCESS_TOKEN=请换成随机长令牌 docker compose up -d --build
```

也可以复制 `.env.example` 为 `.env` 后修改。

## NAS 保存位置

在 `.env` 中把下载目录指向绿联 NAS 的媒体共享文件夹。建议单独创建目录，
不要直接使用整个主共享目录：

```ini
LMD_HOST_DOWNLOAD_DIR=/volume1/media/Lightmedia
```

修改后重新启动：

```bash
docker compose up -d
```

Compose 会把这个宿主机路径挂载为容器内的 `/downloads`。数据库、缩略图和
临时分片仍保存在项目的 `./data` 中。Docker 版设置页会显示当前容器下载目录。

## 为什么合并更稳

- 分片先写临时文件，再原子重命名，下载中断不会留下可被误判为成功的半文件。
- 支持主播放列表清晰度选择、独立音轨、`EXT-X-MAP`、字节范围分片、
  `AES-128` 密钥轮换和分片 Cookie/Referer/自定义请求头。
- 分片下载、拼接、合并、成品校验是四个独立阶段，界面不会提前显示完成。
- 默认使用 ffmpeg `-c copy` 快速无损封装，不执行耗时的 `faststart` 二次搬迁。
- 无损封装失败后先尝试时间戳兼容重封装，仍未通过才使用 H.264/AAC 转码兜底。
- 只有 ffmpeg 退出码为 0、输出文件存在且 ffprobe 能识别音视频流时才标记成功。
- 独立音轨场景会额外检查成品中确实存在音频流，避免只合并出视频轨。

## 功能

- Docker Web UI，桌面与移动端响应式布局，浅色/深色主题。
- 并发分片下载、任务队列、暂停/取消、失败重试、实时速度和分片进度。
- 下载任务卡片实时显示分辨率、HDR10、HLG、Dolby Vision 或 SDR 状态。
- HLS 直链使用内置并发下载器；Bilibili、YouTube 和其他
  yt-dlp 支持站点使用网络视频引擎。
- MP4/MKV 输出，清晰度预检，Referer、Cookie、User-Agent、额外请求头、
  HTTP 代理和任务级并发配置。
- 媒体库内直接播放、范围请求、缩略图、下载和删除。
- SQLite 持久化；服务重启后自动恢复未完成任务。
- 纯 Python 标准库 Web 服务，网络视频引擎使用 yt-dlp。
- amd64/arm64 均可通过同一 Dockerfile 构建，镜像内包含 ffmpeg、ffprobe、
  OpenSSL、yt-dlp、Deno、tini 和 gosu。

## 环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `LMD_HTTP_PORT` | `18765` | Docker Compose 映射到宿主机的端口 |
| `LMD_ACCESS_TOKEN` | 空 | 可选访问令牌；设置后 UI/API 需要认证 |
| `LMD_HOST_DOWNLOAD_DIR` | `./data/downloads` | NAS 宿主机上的成品保存目录 |
| `LMD_MAX_ACTIVE_TASKS` | `1` | 同时执行的任务数，范围 1-8 |
| `LMD_DEFAULT_CONCURRENCY` | `8` | 新任务默认分片并发 |
| `LMD_MAX_SEGMENT_CONCURRENCY` | `32` | 单任务并发上限 |
| `LMD_KEEP_SEGMENTS` | `false` | 成功后是否保留临时分片 |
| `LMD_INSECURE_TLS` | `false` | 是否跳过 HTTPS 证书校验 |
| `TZ` | `Asia/Shanghai` | 容器时区 |

高级环境变量还包括 `LMD_DATA_DIR`、容器内目录 `LMD_DOWNLOAD_DIR`、
`LMD_FFMPEG_BIN`、`LMD_FFPROBE_BIN`、`LMD_OPENSSL_BIN`、
`LMD_REQUEST_TIMEOUT` 和 `LMD_USER_AGENT`。

界面字体使用本地内置的 Noto Sans SC，SIL Open Font License 1.1，
许可证见 `web/fonts/LICENSE-noto-sans-sc.txt`。

## API

健康检查无需令牌：

```bash
curl http://localhost:18765/api/health
```

创建任务：

```bash
curl -X POST http://localhost:18765/api/tasks \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -d '{
    "url": "https://example.com/master.m3u8",
    "filename": "demo",
    "quality": "1080",
    "format": "mp4",
    "concurrency": 8,
    "headers": {
      "Referer": "https://example.com/",
      "User-Agent": "Mozilla/5.0"
    }
  }'
```

查询任务：

```bash
curl -H "Authorization: Bearer YOUR_TOKEN" \
  http://localhost:18765/api/tasks
```

其他接口：

- `POST /api/inspect`：解析播放列表、清晰度和分片数
- `GET /api/bootstrap`：任务、媒体库、存储和引擎状态
- `POST /api/tasks/{id}/cancel`：停止任务
- `POST /api/tasks/{id}/retry`：重试失败任务
- `GET /api/files`：文件列表
- `GET /api/files/{name}?inline=1`：支持 Range 的播放/下载地址
- `DELETE /api/files/{name}`：删除文件

## 本地运行

宿主机需要 Python 3.12、ffmpeg、ffprobe 和 OpenSSL：

```bash
python app.py
```

运行单元测试：

```bash
python -m unittest discover -s tests -v
```

## 使用边界

- 直接 HLS 主要面向 VOD；直播列表会下载任务创建时当前可见的分片快照。
- Bilibili、YouTube 等站点由 yt-dlp 支持。高清、会员或登录内容需要在任务
  的请求参数里填写对应 Cookie；当前版本不下载 yt-dlp 不支持的 DRM 内容。
- 网络视频直播流暂不支持。
- 支持 MPEG-TS 与 fMP4 HLS 分片；`SAMPLE-AES`/DRM 加密流不支持。
- 仅支持 HTTP/HTTPS 播放列表和 HTTP/HTTPS 代理。
- 请只下载你有权保存的内容，并遵守来源网站的条款与当地法律。

