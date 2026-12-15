# 部署

- [本机运行](#本机运行)
- [局域网共享](#局域网共享)
- [Docker](#docker)
- [出口代理](#出口代理)
- [数据目录](#数据目录)
- [升级](#升级)

## 本机运行

只需要 Python 3.9+，不用 `pip install` 任何依赖。

| 脚本 | 平台 | 行为 |
|---|---|---|
| `start-qoder-proxy.bat [端口]` | Windows | 后台分离运行并自动用默认浏览器打开控制台（设 `QD_NO_OPEN=1` 可跳过）。可以关掉启动窗口，日志写入 `logs\gateway.log` / `logs\gateway.err.log` |
| `stop-qoder-proxy.bat` | Windows | 按 `qoder-proxy.pid` 停止。只停命令行里含 `qoder_proxy.py` 的那个进程，不会误杀其他 Python |
| `./start-qoder-proxy.sh [端口]` | Linux / macOS | 前台运行，终端就是进程的生命周期，`Ctrl+C` 或关闭终端即停止；同时写 `qoder-proxy.pid` |
| `./stop-qoder-proxy.sh [端口]` | Linux / macOS | 按 `qoder-proxy.pid` 停止（先 TERM，10s 不退再 KILL）。只停命令行里含 `qoder_proxy.py` 的那个进程；pid 文件缺失时按「进程名 + --port」兜底，不会误杀编辑器或另一份检出 |

默认端口是 **8790**，要改就在后面跟端口号，例如 `start-qoder-proxy.bat 8791`。Linux / macOS 首次使用前先执行 `chmod +x *.sh`。

脚本会自动寻找 Python，查找顺序如下：

1. 脚本目录下的便携运行时 `python/`
2. PATH 上的 `python3` / `python`；Windows 上还会找 `py` 启动器
3. Codex 自带的运行时

Linux / macOS 可以用 `QD_PROXY_PYTHON=/usr/bin/python3.12 ./start-qoder-proxy.sh` 指定解释器。

也可以直接运行：

```bash
python qoder_proxy.py --port 8790
```

## 局域网共享

| 平台 | 命令 |
|---|---|
| Windows | `python qoder_proxy.py --lan --port 8790`（可附带 `--api-key <Key>`） |
| Linux / macOS | `./start-qoder-proxy-lan.sh [端口] [API Key]` |

两者都在**前台**运行，关闭窗口即停止。

- 监听所有网卡，Base URL 是 `http://<本机局域网 IP>:8790/v1`
- 局域网模式必须使用 API Key。不指定时，首次启动会生成一个 `qd-` 开头的随机 Key，保存到 `accounts/settings.json`，之后重启继续使用同一个。Key 不写入启动日志
- 其他设备访问看板也需要单独的面板密码。请先在服务器终端交互设置，不要把面板密码或 API Key 放进 URL；跨设备管理建议使用 HTTPS 或 SSH 转发。

其他设备连不上时，放行防火墙：

| 平台 | 命令 |
|---|---|
| Windows | 运行 `allow-firewall.bat [端口]`（会弹出 UAC 请求管理员权限） |
| Linux / macOS | `sudo ./allow-firewall.sh [端口]`（自动识别 ufw / firewalld / nftables / iptables） |
| WSL2 | 在 WSL 内运行 `allow-firewall.sh`，它会打印 Windows 侧还需要执行的防火墙规则和 `netsh portproxy` 命令 |

## Docker

镜像发布在 GHCR，支持 `linux/amd64` 和 `linux/arm64`。

```bash
# 使用预构建镜像（docker-compose.yml 的默认配置）
docker compose pull
docker compose up -d
docker compose logs -f
```

从源码构建：把 `docker-compose.yml` 里的 `image:` 注释掉，改用 `build: .`，然后执行 `docker compose up -d --build`。

不用 compose 的话：

```bash
docker run -d --name qoder-proxy --restart unless-stopped \
  -p 127.0.0.1:8790:8790 \
  -v "$(pwd)/accounts:/app/accounts" \
  -v "$(pwd)/logs:/app/logs" \
  ghcr.io/winter-maple/qoder2api:latest
```

**镜像 tag**（[包页面](https://github.com/winter-maple/qoder2api/pkgs/container/qoder2api)）：

| Tag | 含义 |
|---|---|
| `latest` | 最新发布版 |
| `1.1` | 1.1.x 系列的最新版 |
| `1.1.16` | 固定版本 |
| `sha-<短提交>` | 固定到某次构建 |

**容器配置：**

- 默认只在宿主机 `127.0.0.1:8790` 发布端口；容器内仍监听 bridge 接口。需要局域网访问时，显式修改端口映射并限制防火墙或反向代理的访问来源。
- 面板首设：`docker compose exec qoder-proxy python qoder_proxy.py --set-panel-password`；使用 `docker run` 时，将 `docker compose exec` 改为 `docker exec -it`。
- 容器以 `--lan` 与非 root 用户 `appuser`（UID/GID 1000）启动，会强制使用 API Key：要么通过 `API_KEY` 环境变量传入，要么在首次启动时自动生成并写入挂载的 `accounts/settings.json`。宿主机绑定挂载目录需确保 UID 1000 可读写（如 `chown -R 1000:1000 accounts logs`）。推理 Key 不写入日志，可登录面板后管理
- 环境变量：`HOST`（默认 `0.0.0.0`）、`PORT`（默认 `8790`）、`API_KEY`、`TZ`（默认 `Asia/Shanghai`）。改 `PORT` 时要同步修改 `ports:` 映射
- 需要持久化的目录：`/app/accounts`（账号与配置）和 `/app/logs`（网关日志与 `logs/usage/usage.jsonl` 用量流水；旧部署可只读挂载 `/app/usage` 自动迁移）。NAS 或长期部署建议挂载绝对路径
- 镜像自带健康检查，探测的是 `/ping`

### Claude Code 连续工具调用

白名单模型（Qwen / GLM / DeepSeek / Kimi）默认在 `cn` 和 `intl` 两个出口保留结构化工具历史，
不再把 `assistant.tool_calls` 和 `role:tool` 改写为正文信封，减少模型复述工具协议后提前结束的问题。
缺少工具 ID 的历史仍会回退；`QD_STRUCTURED_TOOL_HISTORY=off` 可关闭，
`QD_STRUCTURED_TOOL_HISTORY_REALMS=cn` 可恢复仅国内区启用的范围。

上游只返回截断工具数组、或正文里出现 `[Bash 工具调用]` 等伪调用时，网关会明确返回协议错误
（Anthropic 流式为 `event: error`，非流式为 HTTP 502），不会伪装成成功的 `end_turn`。
这类参数不完整的调用不会被猜测执行；代码围栏中的格式示例仍作为普通正文返回。

### 容器停止与 SIGTERM（#156）

镜像默认以 Python 作为 PID 1，进程现显式处理 SIGTERM：退出监听循环并关闭 socket，随后运行 PID 文件等退出清理。不要在主线程的信号处理器中调用 `HTTPServer.shutdown()`，它会等待同线程的 `serve_forever()` 返回而死锁。

`docker stop` 不再依赖宽限期结束后的 SIGKILL；发布流水线用真实默认容器验证停止耗时和退出码（必须为 0，而不是 137）。退出会中断仍在执行的请求，不承诺等待所有上游推理完成。Compose 的 `init: true` 可作为用户侧额外选项，但修复不依赖它，直接 `docker run` 同样适用。

### 容器启动自检

有几类问题会让网关「莫名失效」，在容器里尤其常见。网关每次启动都会检查，发现问题就在日志里打印 WARN，结果也可以在 `/health` 的 `env` 字段中查看：

| 检查 | 为什么重要 |
|---|---|
| 与上游的时钟偏差超过 120 秒 | COSY 签名带时间戳，时钟偏差太大会让所有请求直接 401。同步宿主机时间即可 |
| `accounts/` 不可写 | 设备身份无法落盘，每次重建容器都会换一台「设备」 |
| 容器里启用了国际版账号（只在容器中检查） | 数据中心出口访问国际版网关容易被风控，表现为聊天一直排队。建议改用住宅出口，或改用国内版，见[风控处置手册](risk-control-playbook.md) |

### 容器里的设备身份

推理请求使用按账号 UID 派生的设备身份，跟容器无关。**只有签到 / 活动链路**需要官方 UMID 组件给出的真实机器身份：镜像构建时已经从官方 npm 包里提取了这个组件。

这个身份是「容器级」的，容器一重建就会变。为此网关会把首次拿到的身份缓存到 `accounts/machine_identity.json`，之后一直复用。所以：

- 只要 `accounts/` 是挂载卷，重启、重建、升级容器都不会更换设备身份
- 不要在多台机器之间共享同一个 `accounts/`，这个文件代表的是一台物理设备

相关开关：

| 变量 | 作用 |
|---|---|
| `QD_MACHINE_IDENTITY_CACHE=off` | 关闭落盘缓存 |
| `QD_MACHINE_IDENTITY_RESET=1` | 启动时清空缓存并换一个新身份（直接删除缓存文件效果相同） |
| `QD_MACHINE_IDENTITY_CACHE_TTL=<秒>` | 定期轮换身份，默认 `0` 表示永不过期 |

如果你不挂载 `accounts/`，又希望重启后身份不变，可以在 compose 里固定网卡 MAC（`mac_address:`，请自己生成一个，不要照抄示例），或者改用 `network_mode: host`。这两种做法都只能保证「重启不变」，重建容器还是会换身份。

## 出口代理

网关访问上游时，**只读取环境变量里的代理**：`HTTPS_PROXY` / `HTTP_PROXY` / `ALL_PROXY`（大小写均可）。没有设置时直接连接。每个请求都会重新读取，所以开关代理不需要重启网关。

- **Windows 不读取系统代理**（即注册表 / WinINET 里的设置）。如果你的机器必须通过系统代理才能上网，需要显式设置一次，然后重启网关：
  ```bat
  setx HTTPS_PROXY http://127.0.0.1:7897
  ```
- TUN / fake-ip 模式的透明代理（例如 Clash）无需任何设置，网关能识别 fake-ip 网段
- Docker 用 `-e HTTPS_PROXY=...` 传入

## 数据目录

| 路径 | 内容 |
|---|---|
| `accounts/*.json` | 每个账号一个文件，**Token 以明文保存**，不要外传或同步到网盘 |
| `accounts/settings.json` | 面板密码摘要、API Key、模型闸门、限额配置 |
| `accounts/machine_identity.json` | 缓存的机器身份 |
| `accounts/models-cache-<区域>.json` | 上次成功获取的官方模型清单，7 天内有效。上游暂时不可用时用它兜底 |
| `accounts/scheduler/state.json` | 调度器状态 |
| `logs/usage/usage.jsonl` | 请求流水（按体积自动轮转） |
| `logs/usage/usage-summary.json` | 用量汇总 |

两个目录的位置可以分别用 `--accounts-dir`（或 `ACCOUNTS_DIR`）和 `--usage-dir`（或 `QD_PROXY_USAGE_DIR`）修改。

## 升级

| 部署方式 | 升级步骤 |
|---|---|
| **一键更新（源码部署）** | 看板「运行信息」→ 有新版本时点 **一键更新**，见下 |
| 源码（手动） | `git pull`，然后重启网关：Windows 先 `stop-qoder-proxy.bat` 再 `start-qoder-proxy.bat`；
Linux / macOS 先 `./stop-qoder-proxy.sh` 再 `./start-qoder-proxy.sh`（常驻/launchd 场景直接 restart 也可） |
| Docker | `docker compose pull && docker compose up -d` |

各版本的变更见[更新日志](../CHANGELOG.md)。

### 一键更新（看板按钮）

检测到新版本后，「运行信息」卡片会出现 **一键更新** 按钮。点击后网关自己完成：

1. 从 **GitHub 官方 release** 下载源码 tarball（只认这一个来源）；
2. 解压到临时目录，**逐个 `.py` 编译校验**，并核对 `VERSION` 必须等于目标 tag；
3. 把本次会被覆盖的文件**先备份**到 `backups/update-<旧版本>-<时间戳>/`；
4. 覆盖代码文件后**自动重启**（按原启动参数拉起新进程）；
5. 页面轮询 `/health`，版本变化后自动刷新。

**不会被覆盖的**：`accounts/`（账号与设置）、`python/`（内置运行时）、`backups/`、`.git/`、日志与 PID 文件。

任一步失败都会**从备份回滚**并保留旧版本运行；失败原因会直接显示在卡片上。

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `QD_UPDATE_DISABLE` | 关 | 设为 `1` 完全禁用更新端点（只保留「检查新版本」） |
| `QD_UPDATE_ALLOW_REMOTE` | 关 | 更新端点默认**只允许本机**访问；设为 `1` 才允许远程触发（面板会话仍然是必需的） |
| `QD_UPDATE_ALLOW_CONTAINER` | 关 | 容器里默认拒绝自更新（镜像重建会覆盖），改为在宿主机 `docker compose pull` |

> 容器部署请用 `docker compose pull`：镜像里的代码由镜像决定，容器内自更新会被下次重建覆盖。

## 关闭网关（面板按钮 / `POST /admin/shutdown`）

面板「设置 → 运行信息 → 关闭网关」与 `POST /admin/shutdown` 都能停掉网关进程，
等价于 stop 脚本。安全模型与一键更新一致：**面板会话 + 本机来源 + 请求体显式
`{"confirm": true}`**，容器里也可用（只是进程退出，`restart: unless-stopped` 的
容器策略会按编排决定是否重新拉起）。

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `QD_SHUTDOWN_DISABLE` | 关 | 设为 `1` 完全禁用关闭端点，面板按钮同时隐藏 |
| `QD_SHUTDOWN_ALLOW_REMOTE` | 关 | 默认仅接受 loopback 直连，带 `Forwarded` / `X-Forwarded-For` / `X-Real-IP` / `CF-Connecting-IP` 的代理请求也拒绝；设 `1` 才放开（面板会话仍然必需） |

`200` 仅确认关停已安排，延迟不是响应刷新同步保证，也不承诺排空在途请求。若反向代理移除了所有来源头，服务端无法仅凭 loopback socket 区分它与本机直连；需要在代理层禁用此路由或设置 `QD_SHUTDOWN_DISABLE=1`。

关闭后必须用启动脚本重新拉起（Windows `start-qoder-proxy.bat` /
Linux·macOS `./start-qoder-proxy.sh`）。正在转发的请求可能被中断，请避开高峰期操作。
容器里更推荐 `docker compose restart`：它走 SIGTERM，收尾路径相同且不需要重启镜像。
