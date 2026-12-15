<p align="center">
  <img src="web/public/favicon/android-chrome-192x192.png" width="84" height="84" alt="qoder2api" />
</p>

<h1 align="center">qoder2api</h1>

<p align="center">
  将 Qoder 国内版（<code>qoder.com.cn</code>）与国际版（<code>qoder.com</code>）封装为 OpenAI / Anthropic 兼容接口的多账号反代网关与现代化 Web 控制台
</p>

<p align="center">
  <a href="https://github.com/winter-maple/qoder2api/releases"><img src="https://img.shields.io/github/v/release/winter-maple/qoder2api?style=flat-square&label=Release" alt="Release"></a>
  <a href="https://github.com/winter-maple/qoder2api/actions/workflows/tests.yml"><img src="https://img.shields.io/github/actions/workflow/status/winter-maple/qoder2api/tests.yml?branch=main&style=flat-square&label=Tests" alt="Tests"></a>
  <a href="https://github.com/winter-maple/qoder2api/pkgs/container/qoder2api"><img src="https://img.shields.io/badge/GHCR-amd64%20%7C%20arm64-2496ED?style=flat-square&logo=docker&logoColor=white" alt="Docker GHCR"></a>
  <img src="https://img.shields.io/badge/Python-3.9%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.9+">
  <img src="https://img.shields.io/badge/Next.js-15-000000?style=flat-square&logo=nextdotjs&logoColor=white" alt="Next.js 15">
  <img src="https://img.shields.io/badge/Python%20Deps-Zero-ff69b4?style=flat-square" alt="Zero Python Dependencies">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-green?style=flat-square" alt="MIT License"></a>
</p>

![qoder2api 控制台总览](docs/img/dashboard.png)

## 核心特性

- **现代化暗黑 Web 控制台（Next.js 15 + React 19）**：提供仪表盘、账号池、API 密钥、模型目录、用量统计、请求流水（含 Agent 调试追踪、工具调用与思考过程分面过滤）、实时流式测试台（Playground）与定时任务，支持 5 种语言切换（简中 / 繁中 / English / 日本語 / 한국어）、`Ctrl+K` 命令面板、出口网络模式切换（直连 / 系统代理 / 自定义代理）与「设置 → 系统更新」一键校验 SHA-256 热更新；前端静态导出后由 Python 网关直接托管，无需常驻 Node 进程。
- **三种主流 API 协议**：原生支持 OpenAI Chat Completions（`/v1/chat/completions`）、Responses API（`/v1/responses`，适配 Codex CLI）、Anthropic Messages（`/v1/messages`，适配 Claude Code），完整覆盖流式思考、多模态图片与工具调用。
- **双区多账号池、临期优先路由与多通道 Webhook 告警**：国内版（CN）/ 国际版（INTL）独立账号池、出口代理与官方动态模型目录，按模型自动选区；支持轮询、会话亲和、临期积分优先（`expiring-first`）路由与故障/满槽自动换号，并内置飞书 / 企业微信 / 钉钉 / Telegram / Discord / Bark / 通用 JSON 告警推送。
- **精准积分构成与临期提醒**：主余额仅统计通用可用积分（套餐内 + 资源包 + 共享池），限时活动赠送的 SOTA / QBot 专属积分包以 `+N 专属` 徽章和到期倒计时独立呈现，账目一目了然。
- **严格的 API 密钥与模型闸门**：支持为单个 API Key 绑定区域（国内版 / 国际版 / 不限）与模型白名单（含别名与通配符），`/v1/models` 返回列表与实际推理拦截完全一致，并支持全局模型禁用即时生效。
- **官方客户端对齐与每日自动签到**：协议签名与设备身份对齐 `qodercli 1.1.112`；内置按每日 `10:00（UTC+8）` 换轮的自动签到与 Token 保活调度器，准确区分实领、本轮已签与暂无活动。
- **零 Python 第三方依赖与多架构容器**：网关核心仅使用 Python 标准库（COSY 签名、AES / RSA 均为纯 Python 实现）；同时提供预构建的 `linux/amd64` 与 `linux/arm64` Docker 镜像（`ghcr.io/winter-maple/qoder2api`）。

## 快速开始

### 方式一：下载便携包直接运行（推荐，无需 Docker / Node.js）

仅需本机已安装 **Python 3.9+**（零第三方依赖，无需 `pip install`）：

- 前往 [GitHub Releases](https://github.com/winter-maple/qoder2api/releases) 下载 **`qoder2api-vX.Y.Z-portable.zip`**（已内置预构建 Web 控制台），解压后先初始化面板密码：
  ```bash
  python qoder_proxy.py --set-panel-password
  ```
- **Windows**：双击 **`start-qoder-proxy.bat`**，后台启动并自动用默认浏览器打开 `http://127.0.0.1:8790/`（设置 `QD_NO_OPEN=1` 可跳过自动打开浏览器；停止时双击 `stop-qoder-proxy.bat`）。
- **Linux / macOS**：执行 `chmod +x *.sh && ./start-qoder-proxy.sh`，然后浏览器访问 `http://127.0.0.1:8790/`。

### 方式二：Docker Compose（推荐用于服务器 / NAS）

```bash
git clone https://github.com/winter-maple/qoder2api.git
cd qoder2api
docker compose up -d

# 首次初始化面板登录密码
docker compose exec qoder-proxy python qoder_proxy.py --set-panel-password
```

> 默认拉取 `ghcr.io/winter-maple/qoder2api:latest` 镜像且仅绑定宿主机 `127.0.0.1:8790`；容器模式强制启用 API Key，首次启动会自动生成随机 Key 并输出到容器日志。局域网共享、自定义端口与出口代理见 [部署指南](docs/deployment.md)。

### 方式三：从源码构建运行（Windows / Linux / macOS）

需要 **Python 3.9+** 与 **Node.js 22.6+**（仅前端静态构建与前端单测需要）：

```bash
git clone https://github.com/winter-maple/qoder2api.git
cd qoder2api

# 1. 构建前端控制台静态产物（输出到 web/out/）
cd web && npm ci && npm run build:export && cd ..

# 2. 首次初始化面板密码
python qoder_proxy.py --set-panel-password
```

按平台启动网关：

| 平台 | 启动 | 停止 |
|---|---|---|
| Windows | 双击 `start-qoder-proxy.bat`（后台运行并自动打开浏览器，日志写入 `logs\gateway.log`） | `stop-qoder-proxy.bat` |
| Linux / macOS | `chmod +x *.sh && ./start-qoder-proxy.sh`（写 `qoder-proxy.pid`） | `Ctrl+C` 或 `./stop-qoder-proxy.sh` |
| Docker | `docker compose up -d` | `docker compose down` |

启动后访问：

- **Web 控制台**：`http://127.0.0.1:8790/`
- **API 入口**：`http://127.0.0.1:8790/v1`

在控制台「账号」页点击 **+ 添加账号（OAuth / PAT / 本机导入）** 完成授权，即可开始调用。

## 接入客户端

| 客户端 | Base URL | 协议 |
|---|---|---|
| OpenAI 兼容客户端（Cherry Studio、Chatbox、NextChat 等） | `http://127.0.0.1:8790/v1` | Chat Completions |
| Codex CLI | `http://127.0.0.1:8790/v1` | Responses API |
| Claude Code | `http://127.0.0.1:8790`（不带 `/v1`） | Anthropic Messages |

- **模型名**：使用 `GET /v1/models` 返回的模型 `id`（即官方模型名，例如 `Qwen3.8-Max`、`DeepSeek-Flash`）。
- **API Key**：在控制台「API 密钥」页创建，支持限定区域与模型白名单；仅本机运行且未创建任何 Key 时可留空。

```bash
curl http://127.0.0.1:8790/v1/chat/completions \
  -H "Authorization: Bearer $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model": "Qwen3.8-Flash", "messages": [{"role": "user", "content": "你好"}]}'
```

更多客户端接入示例（OpenAI / Codex Responses / Claude Code Anthropic Messages）详见 [客户端接入](docs/clients.md)。

## 文档索引

| 文档 | 说明 |
|---|---|
| [WebUI 说明](WEBUI.md) | Next.js 控制台架构、静态构建、本地联调与安全说明 |
| [部署指南](docs/deployment.md) | 本机 / 局域网 / Docker 部署、防火墙、出口代理与升级 |
| [配置参考](docs/configuration.md) | 命令行参数、环境变量、API Key、模型闸门与限额护栏 |
| [账号与签到](docs/accounts.md) | 添加账号、凭证生命周期、10:00 签到周期与定时调度 |
| [客户端接入](docs/clients.md) | OpenAI / Codex Responses / Claude Code 三种协议接入示例 |
| [模型目录](docs/models.md) | 模型来源、命名、双区路由、峰谷价与思考档位 |
| [接口参考](docs/api.md) | HTTP 端点与鉴权方式 |
| [故障排查](docs/troubleshooting.md) | 常见问题、诊断脚本与已知限制 |
| [风控与排队](docs/risk-control-and-queueing.md) | 上游风控维度、排队机理与官方客户端逆向结论 |
| [风控处置手册](docs/risk-control-playbook.md) | 出口 / 身份 / 调度 / 观测各层风控缓解实践 |
| [实现原理](docs/internals.md) | 请求链路、设备指纹、容错重试与工具调用回读 |
| [开发与测试](docs/development.md) | 模块结构、回归测试套件与维护脚本 |
| [更新日志](CHANGELOG.md) | 版本演进记录 |

发现安全漏洞请通过 [安全报告渠道](SECURITY.md) 私下联系维护者，切勿提交到公开 Issue。

## 致谢

衷心感谢以下优秀开源项目的作者与所有社区贡献者：

- **[qoder2api-hub](https://github.com/shuishuipingan/qoder2api-hub)**（MIT License）：本项目底层双区反代网关、COSY 协议签名、设备指纹防风控与官方客户端兼容内核演进自该项目。
- **[WorkBuddy Manager](https://github.com/ithtelab/workbuddy-manager)**（MIT License）：本项目新版 Next.js 15 暗黑 Web 控制台的多页面架构、交互设计与多语言前端基础改编自该项目。
- **[linux-do/cdk](https://github.com/linux-do/cdk)**（MIT License）：前端设计令牌、`shadcn/ui` 组件层与悬浮导航栏组件由 WorkBuddy Manager 承袭自该项目。

完整的上游版权归属与第三方许可声明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

---

## 免责声明

本项目为独立的非官方自托管网关与管理控制台，与 Qoder 官方无任何隶属或合作关系，且使用原创图形图标，不包含任何 Qoder 官方商标或图形 Logo。本项目仅供技术研究以及个人在私有环境中使用自己合法授权的账号，不提供任何账号、密钥或额度。请严格遵守 Qoder 官方服务条款，不得用于商业转售、恶意并发等滥用行为。

[MIT License](LICENSE) · [Third-Party Notices](THIRD_PARTY_NOTICES.md)
