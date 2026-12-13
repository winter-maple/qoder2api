# Qoder Multi-Account Reverse Proxy Gateway (CN + Intl)

# ---------------------------------------------------------------------------
# 构建期：提取 UMID 原生组件（@qoder-ai/qodercli 内嵌的 runtime-info）
# 纯标准库 python 实现（不需要 node）；npm 包只在 builder 阶段存在——31MB 的
# tarball 与下载过程都不会进入最终镜像。提取失败不阻断构建：那种情况下网关
# 退化为 derived 身份（活动列表可能被服务端过滤，见 issue #10），功能仍可用。
# ---------------------------------------------------------------------------
FROM --platform=$BUILDPLATFORM python:3.12-alpine AS umid-builder
ARG TARGETARCH
ARG QODERCLI_VERSION=1.1.109
ARG REQUIRE_UMID=0
WORKDIR /build
COPY _install_umid.py ./
RUN apk add --no-cache ca-certificates && \
    arch="x64"; [ "$TARGETARCH" = "arm64" ] && arch="arm64"; \
    mkdir -p /build/umid && \
    if ! python _install_umid.py --platform linux --arch "$arch" --version "$QODERCLI_VERSION" --dest /build/umid; then \
      if [ "$REQUIRE_UMID" = "1" ]; then echo "ERROR: UMID extraction failed" >&2; exit 1; fi; \
      echo "WARN: UMID extraction failed (gateway will fall back to derived identity)" >&2; \
    fi

FROM --platform=$BUILDPLATFORM node:22-alpine AS web-builder
WORKDIR /build/web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
RUN npm run build:export

FROM python:3.12-alpine

# Set environment
# 注：API_KEY 默认为空，只作为 compose / docker run -e 的覆盖入口，不承载任何密钥。
# （docker build 的 SecretsUsedInArgOrEnv lint 提示来自变量名，而非真实密钥内容。）
ENV PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8790 \
    API_KEY= \
    TZ=Asia/Shanghai

WORKDIR /app

# Alpine timezone & certs + UMID 组件的 glibc 兼容层（issue #12）：
#   提取出的 runtime-info 是 glibc 动态链接的 ELF（依赖 libstdc++），alpine 是
#   musl——缺 /lib64/ld-linux-x86-64.so.2 与 libstdc++.so.6 时 exec 会直接失败
#   （exit 127，观感像「文件不存在」，实为组件在但跑不起来）。
#   gcompat 提供 glibc ABI 兼容层，libstdc++/libgcc 补齐 C++ 运行时（约 +3.1MB）。
RUN apk add --no-cache tzdata ca-certificates gcompat libstdc++ libgcc su-exec && \
    cp /usr/share/zoneinfo/${TZ} /etc/localtime && \
    echo "${TZ}" > /etc/timezone

# Optional image codec is bundled in official images; native text-only use stays stdlib.
RUN python -m pip install --no-cache-dir "Pillow>=12.1.1,<13"

# Copy application files (AES/RSA/COSY signing remain pure-stdlib implementations)
COPY qoder_proxy.py qoder_accounts.py qoder_catalog.py qoder_fingerprint.py \
     qoder_scheduler.py qoder_settings.py qoder_sign.py qoder_tasks.py \
     qoder_anthropic.py qoder_anthropic_web.py qoder_updater.py \
     qoder_pricing.py qoder_activity.py qoder_webtools.py qoder_official_web.py qoder_web_response.py qoder_external_web.py qoder_session_cache.py \
     qoder_keepalive.py qoder_images.py qoder_image_upload.py qoder_cache.py qoder_admin.py qoder_routing.py qoder_logpaths.py qoder_net_policy.py \
     qoder_identity_guard.py qoder_traffic_guard.py qoder_http_pool.py \
     qoder_tool_recovery.py qoder_responses.py qoder_usage_stats.py qoder_models.py qoder_request_norm.py \
     qoder_stream.py qoder_web_tools.py qoder_inference_routes.py qoder_admin_routes.py \
     qoder_runtime.py qoder_http_security.py qoder_usage_store.py qoder_cli.py \
     qoder_http_base.py qoder_chat_routes.py qoder_panel_routes.py \
     qoder_body_builder.py qoder_upstream_policy.py qoder_upstream_client.py \
     qoder_machine_identity.py qoder_account_import.py qoder_account_quota.py \
     qoder_account_net.py qoder_account_helpers.py qoder_account_pool.py \
     qoder_wb_compat.py qoder_wb_accounts.py qoder_wb_telemetry.py qoder_wb_admin.py qoder_webhooks.py \
     baseprompt.json CHANGELOG.md LICENSE THIRD_PARTY_NOTICES.md ./

# 官方模型目录快照（运行时优先读取；缺失会回退 qoder_catalog.py 内嵌冻结副本）
COPY qoder_catalog_intl.json qoder_catalog_cn.json ./
COPY --from=web-builder /build/web/out /app/web/out

# UMID 原生组件（构建期提取；运行时 qoder_accounts.runtime_info_exe() 在
# POSIX 下按 <repo>/umid/runtime-info 查找）。builder 提取失败时这里是空目录。
COPY --from=umid-builder /build/umid /app/umid
COPY scripts/docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

# Create non-root runtime user and writable data directories (least privilege).
# Application code (/app/*.py, /app/*.json, /app/web/out) stays owned by root:root
# (read-only to appuser). Entrypoint aligns ownership on mounted data volumes
# (/app/accounts, /app/logs) when started as UID 0, then drops privileges to
# appuser (UID 1000) via `exec su-exec appuser`. Explicit `--user 1000:1000`
# also works directly without invoking su-exec.
RUN chmod 0755 /usr/local/bin/docker-entrypoint.sh && \
    addgroup -S -g 1000 appuser && \
    adduser -S -u 1000 -G appuser -h /app appuser && \
    mkdir -p /app/accounts /app/usage /app/logs/usage /app/backups /app/umid && \
    chown -R appuser:appuser /app/accounts /app/usage /app/logs /app/backups /app/umid

# Volume persistence for credentials and usage logs
VOLUME ["/app/accounts", "/app/usage", "/app/logs"]

EXPOSE 8790

# 健康探针（wb 同款）：/ping 永远 200 且不查账号池、不需要任何密钥；URL 跟随
# PORT，容器重映射端口后仍能正确报告健康状态。
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/ping' % os.environ.get('PORT','8790'), timeout=3)" || exit 1

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]

# 监听参数由上面的 ENV HOST/PORT 提供（qoder_proxy.py 的 argparse 默认值直接
# 读环境变量），所以 docker run -e PORT=9000 与 compose 的 environment 真的生效；
# 需要附带其它命令行参数时用 compose 的 command: 覆盖本 CMD。
#
# --lan 令容器在 bridge 网络可达并要求 API Key；不要将容器端口发布到所有
# 宿主机接口。随附 Compose 默认只发布到 127.0.0.1。面板须在服务端终端
# 用 --set-panel-password 设置独立密码，镜像不内置可用面板口令。
CMD ["python", "qoder_proxy.py", "--lan"]
