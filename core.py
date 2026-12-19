#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
core.py — Docker 打包核心逻辑
被 GUI 调用，通过回调函数推送日志行和进度。
"""

import gzip
import os
import queue
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Optional


# ---------- 项目类型 ----------

class ProjectType:
    NODE = "nodejs"
    PYTHON = "python"
    MAVEN = "maven"
    GRADLE = "gradle"
    GO = "golang"
    DOTNET = "dotnet"
    PHP = "php"
    RUBY = "ruby"
    RUST = "rust"
    CPP = "cpp-cmake"
    FLUTTER = "flutter"
    STATIC = "static"
    CUSTOM = "custom-dockerfile"   # 项目自带 Dockerfile
    # 专项框架
    NEXTJS = "nextjs"
    DJANGO = "django"
    FASTAPI = "fastapi"
    SPRING_BOOT = "spring-boot"
    SPRING_BOOT_GRADLE = "spring-boot-gradle"
    VITE = "vite-spa"
    DENO = "deno"
    ELIXIR = "elixir"
    HASKELL = "haskell"
    JULIA = "julia"
    SWIFT = "swift"
    UNKNOWN = "unknown"


DOCKERFILES = {
    ProjectType.NODE: """\
FROM node:20-alpine AS builder
# 入口不再写死 dist/index.js：优先 package.json 的 main，其次探测 dist/src/根目录常见入口
# 国内源默认走 npmmirror，海外构建可用 --build-arg NPM_REGISTRY=https://registry.npmjs.org 覆盖
ARG NPM_REGISTRY=https://registry.npmmirror.com
WORKDIR /app
COPY {node_lock_files} ./
{node_install}
COPY . .
RUN npm run build --if-present
# 构建完直接裁掉 devDependencies，运行阶段整包复用。
# 旧模板在运行阶段先 npm ci --omit=dev 再 COPY 一份完整 node_modules 覆盖回来，裁剪等于白做。
{node_prune}

FROM node:20-alpine AS runner
WORKDIR /app
ENV NODE_ENV=production
# node 镜像自带 node 用户，跑应用不必是 root
COPY --from=builder --chown=node:node /app ./
USER node
{healthcheck}EXPOSE {port}
CMD ["node", "{node_entry}"]
""",
    ProjectType.PYTHON: """\
FROM python:3.11-slim AS builder
# 国内源默认清华，海外构建可用 --build-arg PIP_INDEX_URL=https://pypi.org/simple 覆盖
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
WORKDIR /app
RUN --mount=type=cache,target=/root/.cache/pip \\
 pip config set global.index-url $PIP_INDEX_URL
COPY requirements.txt .
RUN --mount=type=cache,target=/root/.cache/pip \\
 pip wheel --no-cache-dir --wheel-dir /wheels -r requirements.txt

FROM python:3.11-slim AS runner
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY --from=builder /wheels /wheels
COPY requirements.txt .
RUN pip install --no-cache-dir --no-index --find-links=/wheels -r requirements.txt \\
 && rm -rf /wheels
COPY . .
# 非 root 运行。SQLite 类项目请把数据放到可写挂载目录，见 README
RUN groupadd -r app && useradd -r -g app app && chown -R app:app /app
USER app
{healthcheck}EXPOSE {port}
CMD ["python", "app.py"]
""",
    ProjectType.MAVEN: """\
FROM maven:3.9-eclipse-temurin-21 AS builder
WORKDIR /app
COPY pom.xml .
RUN --mount=type=cache,target=/root/.m2 mvn dependency:go-offline -B -DskipTests || true
COPY . .
# 多模块项目的可执行 jar 不一定在根 target/ 下，统一找出来落到 /app/app.jar
RUN --mount=type=cache,target=/root/.m2 mvn package -B -DskipTests
{jar_pick}

FROM eclipse-temurin:21-jre-alpine AS runner
WORKDIR /app
RUN addgroup -S app && adduser -S app -G app
COPY --from=builder /app/app.jar app.jar
USER app
{healthcheck}EXPOSE {port}
ENTRYPOINT ["java", "-jar", "app.jar"]
""",
    # 普通 Gradle / Java 项目：用 gradle build；bootJar 只存在于 Spring Boot 项目，不能写死
    ProjectType.GRADLE: """\
FROM gradle:8-jdk21 AS builder
WORKDIR /app
COPY *.gradle* ./
RUN --mount=type=cache,target=/root/.gradle gradle dependencies --no-daemon || true
COPY . .
RUN --mount=type=cache,target=/root/.gradle gradle build -x test --no-daemon

FROM eclipse-temurin:21-jre-alpine AS runner
WORKDIR /app
RUN addgroup -S app && adduser -S app -G app
COPY --from=builder /app/build/libs/ /app/libs/
# 去掉 plain / sources / javadoc 附属 jar，只保留可执行的那个
RUN rm -f /app/libs/*-plain.jar /app/libs/*-sources.jar /app/libs/*-javadoc.jar
USER app
{healthcheck}EXPOSE {port}
# -S 按体积倒序：可执行 fat jar 一般最大，比 ls 的字典序可靠
ENTRYPOINT ["sh", "-c", "exec java -jar $(ls -S /app/libs/*.jar | head -1)"]
""",
    ProjectType.SPRING_BOOT_GRADLE: """\
# Spring Boot（Gradle）专项模板：bootJar 单产物 + 非 root 运行
FROM gradle:8-jdk21 AS builder
WORKDIR /app
COPY *.gradle* ./
RUN --mount=type=cache,target=/root/.gradle gradle dependencies --no-daemon || true
COPY . .
RUN --mount=type=cache,target=/root/.gradle gradle bootJar -x test --no-daemon

FROM eclipse-temurin:21-jre-alpine AS runner
WORKDIR /app
RUN addgroup -S spring && adduser -S spring -G spring
COPY --from=builder /app/build/libs/*.jar app.jar
USER spring
ENV SERVER_PORT={port}
{healthcheck}EXPOSE {port}
ENTRYPOINT ["java", "-jar", "app.jar"]
""",
    ProjectType.GO: """\
FROM golang:1.22-alpine AS builder
# 国内代理默认 goproxy.cn，海外可用 --build-arg GOPROXY=https://proxy.golang.org,direct 覆盖
ARG GOPROXY=https://goproxy.cn,direct
WORKDIR /app
ENV GOPROXY=${GOPROXY}
COPY go.* ./
RUN --mount=type=cache,target=/go/pkg/mod go mod download
COPY . .
RUN --mount=type=cache,target=/go/pkg/mod --mount=type=cache,target=/root/.cache/go-build \\
 CGO_ENABLED=0 GOOS=linux go build -ldflags="-s -w" -o /app/server {gotarget}

FROM alpine:3.19 AS runner
WORKDIR /app
RUN apk --no-cache add ca-certificates tzdata \\
 && cp /usr/share/zoneinfo/Asia/Shanghai /etc/localtime \\
 && addgroup -S app && adduser -S app -G app
COPY --from=builder /app/server .
USER app
{healthcheck}EXPOSE {port}
CMD ["./server"]
""",
    ProjectType.DOTNET: """\
FROM mcr.microsoft.com/dotnet/sdk:8.0 AS builder
WORKDIR /src
COPY . .
RUN dotnet restore "{csproj}"
RUN dotnet publish "{csproj}" -c Release -o /out --no-restore

FROM mcr.microsoft.com/dotnet/aspnet:8.0 AS runner
WORKDIR /app
COPY --from=builder /out ./
# 端口以界面上填的为准：.NET 8 默认监听 8080，这里显式对齐
ENV ASPNETCORE_URLS=http://+:{port}
{healthcheck}EXPOSE {port}
ENTRYPOINT ["dotnet", "{assembly}.dll"]
""",
    ProjectType.PHP: """\
FROM composer:2 AS builder
WORKDIR /app
COPY composer.* ./
RUN composer install --no-dev --optimize-autoloader --no-interaction

FROM php:8.3-apache AS runner
# Apache 的站点根目录是 /var/www/html，代码必须落在这里，否则访问是 404
WORKDIR /var/www/html
COPY --from=builder /app/vendor ./vendor
COPY . .
# Apache 默认监听 80，改成界面上填的端口，保证 compose 的 {port}:{port} 对得上
RUN docker-php-ext-install pdo_mysql 2>/dev/null || true \\
 && sed -ri 's/^Listen 80$/Listen {port}/' /etc/apache2/ports.conf \\
 && sed -ri 's/:80>/:{port}>/' /etc/apache2/sites-available/000-default.conf
{healthcheck}EXPOSE {port}
""",
    ProjectType.RUBY: """\
FROM ruby:3.2-alpine AS builder
WORKDIR /app
RUN apk add --no-cache build-base
COPY Gemfile* ./
RUN bundle config set --local frozen false \\
 && bundle install --jobs=4 --retry=3

FROM ruby:3.2-alpine AS runner
WORKDIR /app
COPY --from=builder /usr/local/bundle /usr/local/bundle
COPY . .
{healthcheck}EXPOSE {port}
CMD ["ruby", "app.rb"]
""",
    ProjectType.RUST: """\
FROM rust:1.77-alpine AS builder
# 默认 crates.io 官方源；国内构建可 --build-arg CARGO_REGISTRY_INDEX=sparse+https://mirrors.tuna.tsinghua.edu.cn/crates.io-index/
ARG CARGO_REGISTRY_INDEX=
WORKDIR /app
RUN apk add --no-cache musl-dev \\
 && mkdir -p /usr/local/cargo \\
 && if [ -n "$CARGO_REGISTRY_INDEX" ]; then \\
      printf '[source.crates-io]\\nreplace-with = "mirror"\\n[source.mirror]\\nregistry = "%s"\\n' "$CARGO_REGISTRY_INDEX" \\
        > /usr/local/cargo/config.toml; \\
    fi
COPY Cargo.* ./
RUN mkdir -p src && echo "fn main() {}" > src/main.rs && cargo build --release && rm -rf src
COPY src ./src
RUN cargo build --release

FROM alpine:3.19 AS runner
WORKDIR /app
RUN apk --no-cache add ca-certificates \\
 && addgroup -S app && adduser -S app -G app
COPY --from=builder /app/target/release/{bin} /app/server
USER app
{healthcheck}EXPOSE {port}
CMD ["./server"]
""",
    ProjectType.CPP: """\
FROM gcc:13 AS builder
WORKDIR /app
COPY . .
RUN apt-get update && apt-get install -y cmake \\
 && cmake -S . -B build -DCMAKE_BUILD_TYPE=Release \\
 && cmake --build build -j

FROM debian:bookworm-slim AS runner
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates \\
 && rm -rf /var/lib/apt/lists/*
COPY --from=builder /app/build/{exe} /app/server
RUN groupadd -r app && useradd -r -g app app
USER app
{healthcheck}EXPOSE {port}
CMD ["./server"]
""",
    ProjectType.FLUTTER: """\
# Flutter Web 专项（需要 Flutter SDK，构建较慢）
FROM ghcr.io/cirruslabs/flutter:stable AS builder
WORKDIR /app
COPY pubspec.* ./
RUN flutter pub get
COPY . .
RUN flutter build web

FROM nginx:alpine AS runner
COPY --from=builder /app/build/web /usr/share/nginx/html/
# 同静态站：nginx 默认监听 80，要改成界面上填的端口
RUN printf 'server {\\n  listen {port};\\n  root /usr/share/nginx/html;\\n  index index.html;\\n  location / { try_files $uri $uri/ /index.html; }\\n}\\n' > /etc/nginx/conf.d/default.conf
{healthcheck}EXPOSE {port}
CMD ["nginx", "-g", "daemon off;"]
""",
    ProjectType.STATIC: """\
FROM nginx:alpine
COPY . /usr/share/nginx/html/
# nginx 默认监听 80，这里改成界面上填的端口，否则容器里没人监听 {port}
RUN printf 'server {\\n  listen {port};\\n  root /usr/share/nginx/html;\\n  index index.html;\\n  location / { try_files $uri $uri/ /index.html; }\\n}\\n' > /etc/nginx/conf.d/default.conf
{healthcheck}EXPOSE {port}
CMD ["nginx", "-g", "daemon off;"]
""",
    # ---------- 专项框架模板 ----------
    ProjectType.NEXTJS: """\
# Next.js（SSR 模式）专项模板
FROM node:20-alpine AS builder
# 同 Node 模板：源可覆盖
ARG NPM_REGISTRY=https://registry.npmmirror.com
WORKDIR /app
COPY {node_lock_files} ./
{node_install}
COPY . .
RUN npm run build
# 同 Node 模板：构建后裁剪 devDependencies，运行阶段整包复用，避免二次安装与覆盖
{node_prune}

FROM node:20-alpine AS runner
WORKDIR /app
ENV NODE_ENV=production
# next start 认 PORT 环境变量；不设的话固定监听 3000，和界面填的端口对不上
ENV PORT={port}
COPY --from=builder --chown=node:node /app ./
USER node
{healthcheck}EXPOSE {port}
CMD ["npm", "start"]
""",
    ProjectType.DJANGO: """\
# Django 专项模板（migrate + collectstatic + gunicorn）
FROM python:3.11-slim AS builder
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
WORKDIR /app
RUN pip config set global.index-url $PIP_INDEX_URL
COPY requirements.txt .
RUN pip wheel --no-cache-dir --wheel-dir /wheels -r requirements.txt

FROM python:3.11-slim AS runner
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY --from=builder /wheels /wheels
COPY requirements.txt .
RUN pip install --no-cache-dir --no-index --find-links=/wheels -r requirements.txt \\
 && rm -rf /wheels
COPY . .
# 非 root 运行。SQLite 类项目请把数据放到可写挂载目录，见 README
RUN groupadd -r app && useradd -r -g app app && chown -R app:app /app
USER app
{healthcheck}EXPOSE {port}
CMD ["sh", "-c", "python manage.py migrate --noinput && python manage.py collectstatic --noinput 2>/dev/null; gunicorn {wsgi_module}:application -b 0.0.0.0:{port} -w 4 --timeout 120"]
""",
    ProjectType.FASTAPI: """\
# FastAPI 专项模板（uvicorn 多 worker）
FROM python:3.11-slim AS builder
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
WORKDIR /app
RUN pip config set global.index-url $PIP_INDEX_URL
COPY requirements.txt .
RUN pip wheel --no-cache-dir --wheel-dir /wheels -r requirements.txt

FROM python:3.11-slim AS runner
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY --from=builder /wheels /wheels
COPY requirements.txt .
RUN pip install --no-cache-dir --no-index --find-links=/wheels -r requirements.txt \\
 && rm -rf /wheels
COPY . .
# 非 root 运行。SQLite 类项目请把数据放到可写挂载目录，见 README
RUN groupadd -r app && useradd -r -g app app && chown -R app:app /app
USER app
{healthcheck}EXPOSE {port}
CMD ["uvicorn", "{app_target}", "--host", "0.0.0.0", "--port", "{port}", "--workers", "4"]
""",
    ProjectType.SPRING_BOOT: """\
# Spring Boot 专项模板（分层构建，利用 spring-boot layertools 加速依赖缓存）
FROM maven:3.9-eclipse-temurin-21 AS builder
WORKDIR /app
COPY pom.xml .
RUN mvn dependency:go-offline -B -DskipTests || true
# 多模块项目源码在子目录里，只 COPY src 会漏；直接全量复制
COPY . .
RUN mvn package -B -DskipTests
{jar_pick}

FROM eclipse-temurin:21-jre-alpine AS runner
WORKDIR /app
RUN addgroup -S spring && adduser -S spring -G spring
COPY --from=builder /app/app.jar app.jar
USER spring
# Spring Boot 认 SERVER_PORT，保证和界面填的端口一致（默认 8080）
ENV SERVER_PORT={port}
{healthcheck}EXPOSE {port}
ENTRYPOINT ["java", "-jar", "app.jar"]
""",
    ProjectType.VITE: """\
# Vite / Vue3 / React SPA 前端专项（node 构建 → nginx 托管，nginx 监听界面填的端口）
FROM node:20-alpine AS builder
# 入口不再写死 dist/index.js：优先 package.json 的 main，其次探测 dist/src/根目录常见入口
# 国内源默认走 npmmirror，海外构建可用 --build-arg NPM_REGISTRY=https://registry.npmjs.org 覆盖
ARG NPM_REGISTRY=https://registry.npmmirror.com
WORKDIR /app
COPY {node_lock_files} ./
{node_install}
COPY . .
RUN npm run build

FROM nginx:alpine AS runner
COPY --from=builder /app/dist /usr/share/nginx/html
RUN printf 'server {\\n  listen {port};\\n  root /usr/share/nginx/html;\\n  location / { try_files $uri $uri/ /index.html; }\\n}\\n' > /etc/nginx/conf.d/default.conf
{healthcheck}EXPOSE {port}
""",
    ProjectType.DENO: """\
# Deno 专项（入口自动识别 main.ts / mod.ts / server.ts / index.ts）
FROM denoland/deno:alpine-2.0
WORKDIR /app
COPY . .
# Deno 2 已移除 deno cache；改成类型检查，失败不阻断构建（仅预热依赖）
RUN deno check main.ts 2>/dev/null || true
{healthcheck}EXPOSE {port}
CMD ["run", "--allow-all", "main.ts"]
""",
    ProjectType.ELIXIR: """\
# Elixir / Phoenix 专项（mix run 常驻启动）
FROM elixir:1.16-alpine AS builder
WORKDIR /app
RUN mix local.hex --force && mix local.rebar --force
COPY mix.* ./
RUN mix deps.get --only prod
COPY . .
RUN MIX_ENV=prod mix compile

FROM elixir:1.16-alpine AS runner
WORKDIR /app
COPY --from=builder /app .
# Phoenix 的 runtime.exs 普遍读 PORT；这里对齐界面填的端口，否则固定 4000
ENV PORT={port}
{healthcheck}EXPOSE {port}
# Phoenix 走 phx.server 才会启动 Endpoint；普通 mix 应用仍用 mix run --no-halt
CMD ["sh", "-c", "if [ -f mix.exs ] && grep -q phoenix mix.exs; then mix phx.server; else mix run --no-halt; fi"]
""",
    ProjectType.HASKELL: """\
# Haskell 专项（可执行名取 package.yaml 的 executables:/ *.cabal 的 executable，取不到才退回 app）
FROM haskell:9.6 AS builder
WORKDIR /app
# 不逐个 COPY stack.yaml / package.yaml / *.cabal：三者缺任意一个都会让 COPY 直接失败
COPY . .
RUN stack build --only-dependencies || true
RUN stack build --copy-bins --local-bin-path /out

FROM debian:bookworm-slim AS runner
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends \\
      ca-certificates libgmp10 libstdc++6 \\
 && rm -rf /var/lib/apt/lists/*
COPY --from=builder /out/* /usr/local/bin/
{healthcheck}EXPOSE {port}
CMD ["{hs_exe}"]
""",
    ProjectType.JULIA: """\
# Julia 专项（入口自动识别项目里的 .jl 文件）
FROM julia:1.10
WORKDIR /app
# 不少项目没提交 Manifest.toml，单独 COPY 会失败，这里只锁 Project.toml
COPY Project.toml .
RUN julia --project=. -e 'using Pkg; Pkg.instantiate()'
COPY . .
{healthcheck}EXPOSE {port}
CMD ["julia", "--project=.", "{entry}"]
""",
    ProjectType.SWIFT: """\
# Swift 专项（可执行名取 Package.swift 的 .executable(name:)，取不到才退回 App）
FROM swift:5.10 AS builder
WORKDIR /app
COPY Package.swift ./
RUN swift package resolve
COPY . .
RUN swift build -c release

FROM swift:5.10-slim AS runner
WORKDIR /app
COPY --from=builder /app/.build/release/{swift_exe} .
{healthcheck}EXPOSE {port}
CMD ["./{swift_exe}"]
""",
}

# 多模块 / 多产物项目里挑可执行 jar：优先 manifest 带 Main-Class 的，退化到体积最大的
JAR_PICK_RUN = """RUN JAR=""; \\
    for f in $(find . -type f -name '*.jar' -not -name '*-sources.jar' \\
        -not -name '*-javadoc.jar' -not -name 'original-*'); do \\
      if jar xf "$f" META-INF/MANIFEST.MF 2>/dev/null && grep -q '^Main-Class' META-INF/MANIFEST.MF; then \\
        JAR="$f"; rm -rf META-INF; break; \\
      fi; \\
      rm -rf META-INF; \\
    done; \\
    [ -n "$JAR" ] || JAR="$(ls -S $(find . -type f -name '*.jar' -not -name '*-sources.jar' \\
        -not -name '*-javadoc.jar' -not -name 'original-*') 2>/dev/null | head -1)"; \\
    if [ -z "$JAR" ]; then echo "未找到可执行 jar，请检查 maven 打包配置"; exit 1; fi; \\
    echo "选中的 jar: $JAR"; cp "$JAR" /app/app.jar"""


DOCKERIGNORE = """\
.git
.github
.vscode
.idea
.DS_Store
Thumbs.db
node_modules
dist
build
target
bin
obj
__pycache__
*.pyc
.venv
venv
vendor
.gradle
*.iml
*.log
logs
tmp
.env
.env.*
docker-compose.yml
docker-compose.yaml
.next
staticfiles
.elasticbeanstalk
.DS_Store
"""


# ---------- 输入校验 ----------

IMAGE_NAME_RE = re.compile(r"^[a-z0-9]+([._-][a-z0-9]+)*(\/[a-z0-9]+([._-][a-z0-9]+)*)*$")
TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")


def validate_image_name(name: str) -> str:
    """校验镜像名，返回错误信息（空串表示通过）。"""
    name = name.strip()
    if not name:
        return "镜像名不能为空"
    if name != name.lower():
        return "镜像名必须全部小写（Docker 规范），例如 my-app"
    if not IMAGE_NAME_RE.match(name):
        return "镜像名只能包含小写字母、数字、. _ - 和 / ，例如 my-app 或 registry.example.com/ns/my-app"
    return ""


def validate_tag(tag: str) -> str:
    tag = tag.strip()
    if not tag:
        return "标签不能为空"
    if not TAG_RE.match(tag):
        return "标签只能包含字母、数字、_ . - ，且以字母/数字开头，例如 v1.0 或 latest"
    return ""


def validate_port(port) -> str:
    try:
        p = int(port)
    except (TypeError, ValueError):
        return "端口必须是数字"
    if not (1 <= p <= 65535):
        return "端口必须在 1-65535 之间"
    return ""


def validate_build_args(text: str) -> tuple[dict, str]:
    """解析 KEY=VALUE 每行一个的构建参数，返回 (参数字典, 错误信息)。"""
    args: dict[str, str] = {}
    for i, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            return {}, f"第 {i} 行构建参数格式错误，应为 KEY=VALUE：{line}"
        k, v = line.split("=", 1)
        k = k.strip()
        if not k:
            return {}, f"第 {i} 行构建参数 KEY 为空"
        args[k] = v.strip()
    return args, ""


# ---------- 环境体检与错误翻译 ----------

def docker_preflight() -> None:
    """构建前体检：docker 命令存在 + 守护进程正在运行。"""
    if shutil.which("docker") is None:
        raise RuntimeError("未检测到 docker 命令，请先安装并启动 Docker Desktop")
    rc = subprocess.run(
        ["docker", "info"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
        timeout=30,
    )
    if rc.returncode != 0:
        raise RuntimeError("Docker 守护进程未响应：请确认 Docker Desktop 已启动（托盘图标显示 running）后再重试")


def friendly_error(msg: str) -> str:
    """把常见 Docker 英文报错翻译成小白能看懂的中文提示。"""
    hints = [
        ("error during connect", "无法连接 Docker：请确认 Docker Desktop 已启动"),
        ("cannot connect to the docker daemon", "无法连接 Docker：请确认 Docker Desktop 已启动"),
        ("is the docker daemon running", "Docker 守护进程未运行：请启动 Docker Desktop"),
        ("no space left on device", "磁盘空间不足：请清理 Docker 数据或磁盘后重试"),
        ("port is already allocated", "端口被占用：请更换端口或停止占用该端口的程序"),
        ("i/o timeout", "网络超时：拉取基础镜像失败，请检查网络或配置镜像加速器"),
        ("connection refused", "连接被拒绝：请检查网络或镜像仓库地址是否正确"),
        ("not found: manifest unknown", "找不到基础镜像：当前架构可能没有该镜像，试试单架构 amd64 构建"),
        ("denied: requested access to the resource is denied", "推送被拒绝：请先点「登录镜像仓库」完成 docker login"),
        ("unauthorized: authentication required", "推送被拒绝：请先点「登录镜像仓库」完成 docker login"),
        ("name unknown", "推送失败：仓库地址或命名空间不存在，请核对仓库地址"),
        ("failed to solve", "镜像构建失败：请看上方日志中第一个 ERROR 行定位具体原因"),
        ("dockerfile parse error", "Dockerfile 语法错误：请看上方日志中的行号提示"),
    ]
    low = msg.lower()
    for key, hint in hints:
        if key in low:
            return f"{hint}\n\n原始错误：{msg}"
    return msg


# ---------- 检测 ----------

def _read_text(path: Path, limit: int = 20000) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")[:limit]
    except Exception:
        return ""


def _has_dotnet_project(root: Path, max_depth: int = 3) -> bool:
    """根目录或浅层子目录里有 .csproj / .sln。

    .NET 常见布局是 src/App/App.csproj（csproj 不在根目录），
    只看根目录会把这类项目识别成 unknown。这里限深遍历，避免在超大目录里乱翻。
    """
    if list(root.glob("*.csproj")) or list(root.glob("*.sln")):
        return True
    for depth in range(1, max_depth + 1):
        pattern = "/".join(["*"] * depth) + "/*.csproj"
        if next(iter(root.glob(pattern)), None) is not None:
            return True
    return False


def detect_project_type(root: Path) -> str:
    # 优先级 1：项目自带 Dockerfile —— 直接尊重，不覆盖
    if (root / "Dockerfile").exists():
        return ProjectType.CUSTOM

    # Next.js（必须在 package.json 之前判断）
    if list(root.glob("next.config.*")):
        return ProjectType.NEXTJS

    # Django（必须在普通 Python 之前判断）
    if (root / "manage.py").exists():
        return ProjectType.DJANGO

    # Vite / Vue / Svelte 前端（必须在 package.json 之前判断）
    if (list(root.glob("vite.config.*")) or (root / "vue.config.js").exists()
            or (root / "svelte.config.js").exists()):
        return ProjectType.VITE

    # Deno（有 deno.json 才算，避免与纯 Node TS 项目混淆）
    if (root / "deno.json").exists() or (root / "deno.jsonc").exists():
        return ProjectType.DENO

    # Elixir / Phoenix
    if (root / "mix.exs").exists():
        return ProjectType.ELIXIR

    # Haskell（stack / cabal）
    if ((root / "stack.yaml").exists() or (root / "package.yaml").exists()
            or list(root.glob("*.cabal"))):
        return ProjectType.HASKELL

    # Julia
    if (root / "Project.toml").exists():
        return ProjectType.JULIA

    # Swift
    if (root / "Package.swift").exists():
        return ProjectType.SWIFT

    # Spring Boot（读取 pom.xml 内容判断，在普通 Maven 之前）
    if (root / "pom.xml").exists():
        pom = _read_text(root / "pom.xml")
        if "spring-boot" in pom:
            return ProjectType.SPRING_BOOT
        return ProjectType.MAVEN

    if any((root / f).exists() for f in ["requirements.txt", "pyproject.toml", "setup.py", "Pipfile"]):
        # FastAPI 专项：requirements 含 fastapi/uvicorn 且有 main.py
        req_text = ""
        if (root / "requirements.txt").exists():
            req_text = _read_text(root / "requirements.txt")
        if ("fastapi" in req_text or "uvicorn" in req_text) and (root / "main.py").exists():
            return ProjectType.FASTAPI
        return ProjectType.PYTHON

    if (root / "package.json").exists():
        return ProjectType.NODE
    if any((root / f).exists() for f in ["build.gradle", "build.gradle.kts", "settings.gradle"]):
        # Spring Boot 也可能用 Gradle：bootJar 只在这种项目里存在，必须和普通 Gradle 区分开
        gradle_text = ""
        for name in ("build.gradle", "build.gradle.kts"):
            if (root / name).exists():
                gradle_text += _read_text(root / name)
        if "org.springframework.boot" in gradle_text or "spring-boot" in gradle_text:
            return ProjectType.SPRING_BOOT_GRADLE
        return ProjectType.GRADLE
    if (root / "go.mod").exists():
        return ProjectType.GO
    if _has_dotnet_project(root):
        return ProjectType.DOTNET
    if (root / "composer.json").exists():
        return ProjectType.PHP
    if (root / "Gemfile").exists():
        return ProjectType.RUBY
    if (root / "Cargo.toml").exists():
        return ProjectType.RUST
    if (root / "CMakeLists.txt").exists():
        return ProjectType.CPP
    if (root / "pubspec.yaml").exists():
        return ProjectType.FLUTTER
    if (root / "index.html").exists():
        return ProjectType.STATIC
    return ProjectType.UNKNOWN


def detect_start_file(root: Path, ptype: str):
    """返回 (入口相对路径, 是否为 dist 构建产物)"""
    if ptype == ProjectType.NODE:
        for f in ["dist/index.js", "dist/main.js", "dist/server.js"]:
            if (root / f).exists():
                return f, True
        if (root / "tsconfig.json").exists() or list(root.glob("*.config.js")) or list(root.glob("*.config.ts")):
            return "dist/index.js", True
        for f in ["index.js", "app.js", "server.js", "src/index.js", "src/app.js"]:
            if (root / f).exists():
                return f, False
    if ptype == ProjectType.PYTHON:
        for f in ["app.py", "main.py", "server.py", "manage.py", "wsgi.py", "run.py"]:
            if (root / f).exists():
                return f, False
    if ptype == ProjectType.RUBY:
        for f in ["app.rb", "main.rb", "server.rb", "config.ru"]:
            if (root / f).exists():
                return f, False
    if ptype == ProjectType.DENO:
        for f in ["main.ts", "mod.ts", "server.ts", "index.ts"]:
            if (root / f).exists():
                return f, False
    return None, False


def _dirs_to_keep(root: Path) -> set[str]:
    """构建时必须保留的目录（提交进仓库的成品 / 已 vendor 的依赖）。

    - package.json 没有 build 脚本，却带 dist/：dist 是成品，不能当构建产物删掉
    - Go 项目带 vendor/modules.txt：依赖已 vendor 进仓库
    - 环境变量 DOCKER_PACK_KEEP_DIRS=dist,vendor 可强制追加
    """
    keep: set[str] = set()
    if (root / "package.json").exists() and not _has_npm_build_script(root):
        keep.add("dist")
    if (root / "vendor" / "modules.txt").exists():
        keep.add("vendor")
    keep |= {d.strip() for d in os.environ.get("DOCKER_PACK_KEEP_DIRS", "").split(",") if d.strip()}
    return keep


def _write_dockerignore(root: Path, log: Optional[Callable[[str], None]] = None) -> None:
    """只在缺失时写入 .dockerignore，绝不覆盖用户自己的配置。

    写入时要把「保留目录」剔掉：Docker 是先按 .dockerignore 过滤上下文的，
    构建副本里留了 dist/ 而 .dockerignore 又写着 dist，等于白留。
    """
    p = root / ".dockerignore"
    if p.exists():
        if log:
            log("[detect] 项目已有 .dockerignore，保留不覆盖")
        _dockerignore_append_sensitive(p, log)
        return
    keep = _dirs_to_keep(root)
    lines = [line for line in DOCKERIGNORE.splitlines() if line.strip() not in keep]
    p.write_text("\n".join(lines).rstrip("\n") + "\n", encoding="utf-8", newline="\n")
    if keep and log:
        log(f"[detect] 保留目录不写入 .dockerignore: {', '.join(sorted(keep))}")


# 已有 .dockerignore 时只补这些「泄露即事故」的项，其余规则一律不动用户自己的
DOCKERIGNORE_SENSITIVE = (".git", ".env", ".env.*", ".ssh", "id_rsa", "*.pem", "*.key")


def _dockerignore_append_sensitive(p: Path, log: Optional[Callable[[str], None]] = None) -> None:
    """在项目已有 .dockerignore 末尾补敏感文件排除项（追加，不覆盖、不改用户已有行）。

    很多项目的 .dockerignore 只写了 node_modules，结果 .git 和 .env 被 COPY . . 带进镜像，
    镜像 push 到仓库等于把密钥公开。可用 DOCKER_PACK_DOCKERIGNORE_APPEND=0 关闭这一行为。
    """
    if os.environ.get("DOCKER_PACK_DOCKERIGNORE_APPEND", "1") in ("0", "false", "no"):
        return
    try:
        text = p.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return
    existing = {l.strip().lstrip("/") for l in text.splitlines()
                if l.strip() and not l.lstrip().startswith("#")}
    missing = [r for r in DOCKERIGNORE_SENSITIVE if r not in existing]
    if not missing:
        return
    block = ("\n# --- docker-pack 自动追加：防止密钥/仓库历史进入镜像（不需要可删除） ---\n"
             + "\n".join(missing) + "\n")
    with p.open("a", encoding="utf-8", newline="\n") as f:
        f.write(block)
    if log:
        log(f"[warn] 你的 .dockerignore 未排除 {', '.join(missing)}，已在文件末尾追加（可用 DOCKER_PACK_DOCKERIGNORE_APPEND=0 关闭）")


def _load_template_override(ptype: str) -> Optional[str]:
    """加载用户自定义模板：优先环境变量 DOCKER_PACK_TEMPLATES 目录，
    其次 exe/脚本同级 templates/<ptype>.dockerfile。文件存在时覆盖内置模板。"""
    import sys
    candidates = []
    env_dir = os.environ.get("DOCKER_PACK_TEMPLATES")
    if env_dir:
        candidates.append(Path(env_dir) / f"{ptype}.dockerfile")
    exe_dir = Path(sys.argv[0]).resolve().parent
    candidates.append(exe_dir / "templates" / f"{ptype}.dockerfile")
    candidates.append(Path(__file__).resolve().parent / "templates" / f"{ptype}.dockerfile")
    for p in candidates:
        try:
            if p.is_file():
                return p.read_text(encoding="utf-8")
        except Exception:
            continue
    return None


def _csproj_score(p: Path, root: Path) -> int:
    """给候选 csproj 打分：OutputType=Exe/WinExe 才可能产出可执行 dll，测试工程降权。"""
    score = 0
    text = _read_text(p)
    if re.search(r"<OutputType>\s*(Exe|WinExe)\s*</OutputType>", text, re.I):
        score += 10
    low = (p.stem + " " + p.parent.as_posix()).lower()
    if "test" in low or "spec" in low:
        score -= 5
    if p.stem.lower() == root.name.lower():
        score += 3
    return score


def _first_csproj(root: Path) -> Optional[Path]:
    """挑一个用于 dotnet publish 的工程文件。

    单工程直接用；多工程按分数挑：OutputType=Exe 优先 > 非测试工程 > 与目录同名，
    同分时取层级更浅的那个（src/App/App.csproj 优于 src/App.Tests/...）。
    """
    projs = sorted(root.rglob("*.csproj"))
    if not projs:
        return None
    if len(projs) == 1:
        return projs[0]
    return max(projs, key=lambda q: (_csproj_score(q, root), -len(str(q))))


def _cargo_bin_name(root: Path) -> str:
    """Cargo 产物名：优先 [[bin]] name，其次 [package] name。"""
    text = _read_text(root / "Cargo.toml")
    m = re.search(r'\[\[bin\]\][^\[]*?name\s*=\s*"([^"]+)"', text, re.S)
    if m:
        return m.group(1)
    m = re.search(r'^\s*name\s*=\s*"([^"]+)"', text, re.M)
    return m.group(1) if m else "app"


def _cmake_exe_name(root: Path) -> str:
    """CMake 产物名：取第一个 add_executable(<name>。"""
    text = _read_text(root / "CMakeLists.txt")
    m = re.search(r"add_executable\s*\(\s*([A-Za-z0-9_.\-]+)", text)
    return m.group(1) if m else "app"


def _julia_entry(root: Path) -> str:
    """Julia 入口：src/main.jl 优先，否则挑一个不在 test 目录下的 .jl。"""
    if (root / "src" / "main.jl").is_file():
        return "src/main.jl"
    for p in sorted(root.rglob("*.jl")):
        rel = p.relative_to(root).as_posix()
        if "test" not in rel.lower():
            return rel
    return "src/main.jl"


def _haskell_exe_name(root: Path) -> str:
    """Haskell 可执行名：package.yaml 的 executables: 第一项，其次 *.cabal 的 executable 行。"""
    text = _read_text(root / "package.yaml")
    m = re.search(r"^executables:\s*\n((?:[ \t]+.*\n?)+)", text, re.M)
    if m:
        m2 = re.search(r"^[ \t]+([A-Za-z0-9_-]+)\s*:", m.group(1), re.M)
        if m2:
            return m2.group(1)
    for cabal in sorted(root.glob("*.cabal")):
        m = re.search(r"^executable\s+([A-Za-z0-9_-]+)", _read_text(cabal), re.M)
        if m:
            return m.group(1)
    return "app"


def _swift_product_name(root: Path) -> str:
    """Swift 可执行名 = Package.swift 里 .executable(name: "X") 的 X；找不到退回 App。"""
    text = _read_text(root / "Package.swift")
    m = re.search(r'\.executable\s*\(\s*name\s*:\s*"([^"]+)"', text)
    return m.group(1) if m else "App"


def _go_cmd_names(root: Path) -> list:
    """cmd/<name>/main.go 布局下的可执行名列表（多二进制项目用它挑一个构建）。"""
    cmd_dir = root / "cmd"
    if not cmd_dir.is_dir():
        return []
    return sorted(p.parent.name for p in cmd_dir.glob("*/main.go") if (p.parent / "main.go").is_file())


def _fastapi_target(root: Path) -> str:
    """FastAPI 入口：找 `xxx = FastAPI(` 所在文件，拼成 module:attr（app/main.py → app.main:app）。"""
    for f in sorted(root.rglob("*.py")):
        low = f.relative_to(root).as_posix().lower()
        if any(bad in low for bad in ("test", "venv", "site-packages", "node_modules", ".git")):
            continue
        m = re.search(r"^\s*([A-Za-z_]\w*)\s*=\s*FastAPI\s*\(", _read_text(f), re.M)
        if not m:
            continue
        parts = list(f.relative_to(root).with_suffix("").parts)
        if parts and parts[-1] == "__init__":
            parts = parts[:-1]
        if not parts:
            continue
        return ".".join(parts) + ":" + m.group(1)
    return "main:app"


_NPM_INSTALL_RUN = r"""RUN --mount=type=cache,target=/root/.npm \
 npm config set registry $NPM_REGISTRY \
 && if [ -f package-lock.json ]; then npm ci; \
    else \
      echo "[warn] 没有 package-lock.json，依赖版本不可复现，建议先本地 npm install 生成"; \
      npm install; \
    fi"""

_PNPM_INSTALL_RUN = r"""RUN --mount=type=cache,target=/root/.npm --mount=type=cache,target=/root/.local/share/pnpm/store \
 npm config set registry $NPM_REGISTRY \
 && export COREPACK_NPM_REGISTRY=$NPM_REGISTRY \
 && corepack enable \
 && pnpm install --frozen-lockfile"""

_YARN_INSTALL_RUN = r"""RUN --mount=type=cache,target=/root/.npm \
 npm config set registry $NPM_REGISTRY \
 && export COREPACK_NPM_REGISTRY=$NPM_REGISTRY \
 && corepack enable \
 && (yarn install --immutable || yarn install --frozen-lockfile)"""

_NPM_PRUNE_RUN = "RUN npm prune --omit=dev"
# pnpm prune --prod 在 pnpm 7+ 可用；失败也不阻断构建（只是镜像里会多留 devDependencies）
_PNPM_PRUNE_RUN = "RUN pnpm prune --prod || true"
# yarn 1 的 --production 有效；Yarn Berry 不认这个参数，失败同样不阻断
_YARN_PRUNE_RUN = "RUN yarn install --production --ignore-scripts --prefer-offline || true"


def _node_pm(root: Path) -> str:
    """Node 包管理器：pnpm-lock.yaml > yarn.lock > package.json 的 packageManager 字段 > npm。"""
    if (root / "pnpm-lock.yaml").exists():
        return "pnpm"
    if (root / "yarn.lock").exists():
        return "yarn"
    m = re.search(r'"packageManager"\s*:\s*"(pnpm|yarn)@', _read_text(root / "package.json"))
    if m:
        return m.group(1)
    return "npm"


def _node_lock_files(root: Path, pm: str) -> str:
    """builder 阶段需要 COPY 的清单文件：只列项目里真实存在的文件/目录。

    用精确文件名而不是 `*.lock*` 通配，因为 Docker 的 COPY 通配符匹配不到文件时会直接报错。
    """
    parts = ["package*.json"]
    if pm == "pnpm" and (root / "pnpm-lock.yaml").exists():
        parts.append("pnpm-lock.yaml")
    elif pm == "yarn" and (root / "yarn.lock").exists():
        parts.append("yarn.lock")
        for extra in (".yarnrc.yml", ".yarn"):
            if (root / extra).exists():
                parts.append(extra)
    return " ".join(parts)


def _node_entry(root: Path) -> str:
    """Node 入口：package.json 的 main 优先，其次复用 detect_start_file 的探测结果。

    有 build 脚本时入口可能是构建产物（dist/index.js），文件此刻不存在也正常；
    没有 build 脚本时入口必须是仓库里真实存在的文件。
    """
    main = ""
    try:
        import json
        main = (json.loads(_read_text(root / "package.json")) or {}).get("main") or ""
    except Exception:
        main = ""
    has_build = _has_npm_build_script(root)
    if main and (has_build or (root / main).is_file()):
        return main
    start_file, _ = detect_start_file(root, ProjectType.NODE)
    if start_file:
        # detect_start_file 在没有任何线索时也会返回 dist/index.js（TS/带 config 的项目），
        # 没有 build 脚本却这么返回会让 CMD 指向不存在的产物，这里挡一下
        if has_build or (root / start_file).is_file():
            return start_file
    for c in ["index.js", "server.js", "app.js", "src/index.js", "dist/index.js"]:
        if (root / c).is_file():
            return c
    # 有 build 脚本却探测不到任何入口：产物多半在 dist/，比 index.js 更可能正确
    return main or ("dist/index.js" if has_build else "index.js")


def _healthcheck_snippet(ptype: str, port: int) -> str:
    """按运行镜像里确定存在的工具生成 HEALTHCHECK（探活 = TCP 端口可连，不判 HTTP 状态码）。

    不用 curl/wget：slim 镜像普遍没有；node/python 用自带运行时，alpine 系用 busybox 的 nc，
    php 用 php -r。Julia / Swift 的 debian slim 镜像里没有 nc，默认不加（可自定义模板补）。
    """
    if ptype in (ProjectType.NODE, ProjectType.NEXTJS):
        probe = "node -e \"require('net').connect({port},'127.0.0.1').on('connect',()=>process.exit(0)).on('error',()=>process.exit(1))\""
    elif ptype in (ProjectType.PYTHON, ProjectType.FASTAPI, ProjectType.DJANGO):
        probe = "python -c \"import socket,sys;s=socket.socket();s.settimeout(4);sys.exit(0 if s.connect_ex(('127.0.0.1',{port}))==0 else 1)\""
    elif ptype == ProjectType.PHP:
        probe = "php -r \"exit(fsockopen('127.0.0.1',{port})===false?1:0);\""
    elif ptype in (ProjectType.MAVEN, ProjectType.GRADLE, ProjectType.SPRING_BOOT,
                   ProjectType.SPRING_BOOT_GRADLE, ProjectType.GO, ProjectType.RUST,
                   ProjectType.RUBY, ProjectType.DENO, ProjectType.ELIXIR,
                   ProjectType.STATIC, ProjectType.VITE, ProjectType.FLUTTER):
        probe = "nc -z 127.0.0.1 {port} || exit 1"
    else:
        return ""
    return ("HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 "
            "CMD " + probe.replace("{port}", str(port)) + "\n")


def _apply_language_overrides(
    content: str, root: Path, ptype: str, port: int,
    log: Optional[Callable[[str], None]] = None,
) -> str:
    """把模板里写死的入口名替换成项目真实入口（.NET / Rust / C++ / Julia / Ruby）。"""
    def warn(msg: str) -> None:
        if log:
            log(f"[warn] {msg}")

    content = content.replace("{jar_pick}", JAR_PICK_RUN)

    if ptype in (ProjectType.NODE, ProjectType.NEXTJS, ProjectType.VITE):
        pm = _node_pm(root)
        install = {"pnpm": _PNPM_INSTALL_RUN, "yarn": _YARN_INSTALL_RUN}.get(pm, _NPM_INSTALL_RUN)
        prune = {"pnpm": _PNPM_PRUNE_RUN, "yarn": _YARN_PRUNE_RUN}.get(pm, _NPM_PRUNE_RUN)
        content = content.replace("{node_lock_files}", _node_lock_files(root, pm))
        content = content.replace("{node_install}", install)
        content = content.replace("{node_prune}", prune)

    if ptype == ProjectType.NODE:
        entry = _node_entry(root)
        if entry in ("index.js", "dist/index.js") and not (root / entry).is_file():
            warn("未定位到 Node 入口（package.json 无 main，常见入口文件也不存在），CMD 用 index.js，请手动确认")
        content = content.replace("{node_entry}", entry)

    # 健康检查：模板里有 {healthcheck} 才注入；自定义模板不写就不加
    # 注意：{port} 已在前面被替换，这里必须把 port 传进去
    content = content.replace("{healthcheck}", _healthcheck_snippet(ptype, port))

    if ptype == ProjectType.DOTNET:
        proj = _first_csproj(root)
        if proj is None:
            warn("未找到 *.csproj，.NET 模板使用占位值 app.csproj / app.dll，请手动修改")
            return content.replace("{csproj}", "app.csproj").replace("{assembly}", "app")
        csproj_rel = proj.relative_to(root).as_posix()
        m = re.search(r"<AssemblyName>\s*([^<]+?)\s*</AssemblyName>", _read_text(proj))
        assembly = m.group(1) if m else proj.stem
        return content.replace("{csproj}", csproj_rel).replace("{assembly}", assembly)
    if ptype == ProjectType.RUST:
        return content.replace("{bin}", _cargo_bin_name(root))
    if ptype == ProjectType.CPP:
        return content.replace("{exe}", _cmake_exe_name(root))
    if ptype == ProjectType.JULIA:
        return content.replace("{entry}", _julia_entry(root))
    if ptype == ProjectType.SWIFT:
        exe = _swift_product_name(root)
        if exe == "App":
            warn("未从 Package.swift 解析到 .executable(name:)，Swift 模板按 App 处理，请确认产物名")
        return content.replace("{swift_exe}", exe)
    if ptype == ProjectType.HASKELL:
        exe = _haskell_exe_name(root)
        if exe == "app":
            warn("未从 package.yaml / *.cabal 解析到可执行名，Haskell 模板按 app 处理，请确认")
        return content.replace("{hs_exe}", exe)
    if ptype == ProjectType.GO:
        names = _go_cmd_names(root)
        if len(names) > 1:
            warn(f"cmd/ 下有 {len(names)} 个 main 包（{', '.join(names)}），模板只构建 {names[0]}，其余请自写 Dockerfile")
        return content.replace("{gotarget}", f"./cmd/{names[0]}" if names else ".")
    if ptype == ProjectType.FASTAPI:
        target = _fastapi_target(root)
        if target == "main:app" and not (root / "main.py").exists():
            warn("未定位到 FastAPI 实例（xxx = FastAPI(...)），CMD 用占位 main:app，请手动确认")
        return content.replace("{app_target}", target)
    if ptype == ProjectType.RUBY and (root / "config.ru").exists():
        # Rack 应用（Rails / Sinatra）不能 ruby app.rb 启动
        return content.replace(
            'CMD ["ruby", "app.rb"]',
            f'CMD ["bundle", "exec", "puma", "-b", "tcp://0.0.0.0:{port}"]',
        )
    return content


def prepare_dockerfile(root: Path, ptype: str, port: int, log: Optional[Callable[[str], None]] = None) -> None:
    """在项目目录生成 Dockerfile 和 .dockerignore（调用方应传入构建用的临时副本目录）。

    - 项目已有 Dockerfile：保留不覆盖，只补 .dockerignore
    - 项目已有 .dockerignore：保留用户自己的，不覆盖
    - 内置模板可被 templates/<ptype>.dockerfile 自定义模板覆盖（支持 {port} 占位符）
    """
    # 已有 Dockerfile：尊重用户
    if ptype == ProjectType.CUSTOM:
        if log:
            log("[detect] 项目自带 Dockerfile，直接复用，不覆盖")
        _write_dockerignore(root, log)
        return

    override = _load_template_override(ptype)
    if override is not None:
        tpl = override
        if log:
            log(f"[detect] 使用自定义模板覆盖内置 {ptype} 模板")
    else:
        tpl = DOCKERFILES.get(ptype)
    if tpl:
        # 用 replace 而非 str.format：模板中可安全出现 {} 花括号（如 Rust 的 fn main() {}）
        content = tpl.replace("{port}", str(port))
    else:
        content = f"FROM alpine:3.19\nWORKDIR /app\nCOPY . .\nEXPOSE {port}\nCMD [\"sh\"]\n"

    # 把模板里写死的入口名换成项目真实入口（csproj / cargo bin / cmake target / julia 入口 / rack 启动）
    content = _apply_language_overrides(content, root, ptype, port, log=log)

    # Django 专项：解析 wsgi 模块名（xxx/wsgi.py → xxx.wsgi）
    if ptype == ProjectType.DJANGO:
        wsgi_module = None
        for p in root.rglob("wsgi.py"):
            rel = p.relative_to(root)
            parts = list(rel.parts)[:-1]  # 去掉 wsgi.py
            if parts:
                wsgi_module = ".".join(parts) + ".wsgi"
                break
        if not wsgi_module:
            wsgi_module = "project.wsgi"
            if log:
                log(f"[warn] 未找到 wsgi.py，Django CMD 将使用占位模块名 {wsgi_module}，请手动修改")
        content = content.replace("{wsgi_module}", wsgi_module)

    # Python 家族：没有 requirements.txt（pyproject.toml / setup.py / Pipfile 项目）时，
    # 依赖阶段改为整包构建，避免 COPY requirements.txt 直接失败
    if ptype in (ProjectType.PYTHON, ProjectType.DJANGO, ProjectType.FASTAPI) \
            and not (root / "requirements.txt").exists():
        builder_variants = [
            ("COPY requirements.txt .\nRUN --mount=type=cache,target=/root/.cache/pip \\\n pip wheel --no-cache-dir --wheel-dir /wheels -r requirements.txt",
             "COPY . .\nRUN --mount=type=cache,target=/root/.cache/pip \\\n pip wheel --no-cache-dir --wheel-dir /wheels ."),
            ("COPY requirements.txt .\nRUN pip wheel --no-cache-dir --wheel-dir /wheels -r requirements.txt",
             "COPY . .\nRUN pip wheel --no-cache-dir --wheel-dir /wheels ."),
        ]
        runner_old = ("COPY --from=builder /wheels /wheels\n"
                      "COPY requirements.txt .\n"
                      "RUN pip install --no-cache-dir --no-index --find-links=/wheels -r requirements.txt \\\n"
                      " && rm -rf /wheels\n"
                      "COPY . .")
        runner_new = ("COPY --from=builder /wheels /wheels\n"
                      "COPY . .\n"
                      "RUN pip install --no-cache-dir --no-index --find-links=/wheels . \\\n"
                      " && rm -rf /wheels")
        replaced = False
        for old, new in builder_variants:
            if old in content:
                content = content.replace(old, new)
                replaced = True
                break
        if replaced and runner_old in content:
            content = content.replace(runner_old, runner_new)
            if log:
                log("[detect] 未找到 requirements.txt，已切换为 pyproject/setup.py 整包构建模式")
        elif log:
            log("[warn] 未找到 requirements.txt，请确认项目依赖声明方式（支持 requirements.txt / pyproject.toml / setup.py）")

    start_file, is_dist = detect_start_file(root, ptype)
    if start_file:
        if ptype == ProjectType.NODE:
            # 入口已在 _apply_language_overrides 里统一替换为 _node_entry 的结果
            if not is_dist:
                content = content.replace("RUN npm run build --if-present\n", "")
                content = content.replace("COPY --from=builder /app/dist ./dist\n", "COPY --from=builder /app .\n")
                content = content.replace("COPY --from=builder /app/node_modules ./node_modules\n", "")
        elif ptype == ProjectType.PYTHON:
            content = content.replace('["python", "app.py"]', f'["python", "{start_file}"]')
        elif ptype == ProjectType.RUBY:
            content = content.replace('["ruby", "app.rb"]', f'["ruby", "{start_file}"]')
        elif ptype == ProjectType.DENO:
            content = content.replace('"main.ts"', f'"{start_file}"')

    (root / "Dockerfile").write_text(content, encoding="utf-8", newline="\n")
    _write_dockerignore(root, log)


# ---------- Git clone ----------

# ---------- Dockerfile 预览 / 自定义模板 / monorepo 子目录 ----------

def _save_templates_dir() -> Path:
    """自定义模板的落盘目录：DOCKER_PACK_TEMPLATES > exe 同级 templates > 模块同级 templates。"""
    import sys
    env_dir = os.environ.get("DOCKER_PACK_TEMPLATES")
    if env_dir:
        return Path(env_dir)
    if getattr(sys, "frozen", False):
        return Path(sys.argv[0]).resolve().parent / "templates"
    return Path(__file__).resolve().parent / "templates"


def preview_dockerfile(source_dir: Path, port: int, subdir: str = "") -> tuple:
    """只生成不构建：返回 (项目类型, Dockerfile 文本, 生成日志列表)。

    和 build_and_export 走同一条路径（临时副本 → 识别 → 生成），
    所以预览看到的就是真正会拿去 build 的内容。源码目录不被写入。
    """
    source_dir = Path(source_dir)
    if subdir.strip():
        sub = source_dir / subdir.strip().strip("/\\")
        if not sub.is_dir():
            raise RuntimeError(f"子目录不存在: {subdir}（相对源码根目录）")
        source_dir = sub
    build_dir = _make_build_copy(source_dir)
    logs: list = []
    try:
        ptype = detect_project_type(build_dir)
        logs.append(f"[detect] 项目类型: {ptype}")
        prepare_dockerfile(build_dir, ptype, int(port), log=logs.append)
        text = (build_dir / "Dockerfile").read_text(encoding="utf-8")
        return ptype, text, logs
    finally:
        shutil.rmtree(build_dir, ignore_errors=True)


def save_template_override(ptype: str, content: str) -> Path:
    """把编辑后的 Dockerfile 存为自定义模板 templates/<ptype>.dockerfile。

    存下之后，同一类型的项目下次构建会优先用它覆盖内置模板（_load_template_override 的既有机制）。
    """
    if ptype not in DOCKERFILES:
        raise ValueError(f"不支持的项目类型，无法另存为模板: {ptype}")
    if "FROM " not in content:
        raise ValueError("内容里没有 FROM，不像是有效的 Dockerfile")
    d = _save_templates_dir()
    d.mkdir(parents=True, exist_ok=True)
    fp = d / f"{ptype}.dockerfile"
    fp.write_text(content.rstrip("\n") + "\n", encoding="utf-8", newline="\n")
    return fp


def remove_template_override(ptype: str) -> bool:
    """删掉自定义模板，恢复使用内置模板。返回是否真的删掉了文件。"""
    import sys
    dirs = []
    env_dir = os.environ.get("DOCKER_PACK_TEMPLATES")
    if env_dir:
        dirs.append(Path(env_dir))
    dirs.append(Path(sys.argv[0]).resolve().parent / "templates")
    dirs.append(Path(__file__).resolve().parent / "templates")
    removed = False
    for d in dirs:
        fp = d / f"{ptype}.dockerfile"
        try:
            if fp.is_file():
                fp.unlink()
                removed = True
        except OSError:
            continue
    return removed


_MONOREPO_MARKERS = (
    "package.json", "pnpm-workspace.yaml", "pom.xml", "build.gradle", "build.gradle.kts",
    "go.mod", "requirements.txt", "pyproject.toml", "Cargo.toml", "composer.json",
    "Gemfile", "mix.exs", "pubspec.yaml", "CMakeLists.txt", "stack.yaml",
)
_MONOREPO_SKIP = {
    "node_modules", ".git", ".venv", "venv", "__pycache__", "dist", "build", "target",
    "vendor", ".next", ".nuxt", "coverage", "out", ".idea", ".vscode", "tmp", "logs",
}


def find_monorepo_subdirs(root: Path, max_depth: int = 3) -> list:
    """扫描 monorepo 里可以单独构建的子目录（深度 ≤ max_depth，含项目标识文件）。

    返回相对路径（posix，字典序）；不包含根目录自身。跳过 node_modules/.git 等目录。
    """
    root = Path(root)
    found: list = []

    def walk(d: Path, depth: int) -> None:
        if depth > max_depth:
            return
        try:
            entries = sorted(d.iterdir())
        except OSError:
            return
        for e in entries:
            if not e.is_dir() or e.name in _MONOREPO_SKIP or e.name.startswith("."):
                continue
            hit = any((e / m).exists() for m in _MONOREPO_MARKERS) or any(e.glob("*.csproj"))
            if hit:
                found.append(e.relative_to(root).as_posix())
            walk(e, depth + 1)

    walk(root, 1)
    return found


def path_inside(child, parent) -> bool:
    """判断 child 是否真的位于 parent 目录内。

    不能用字符串前缀比较：`/data-evil` 会通过 `/data` 的 startswith 检查，
    zip-slip 防护和 Web 版路径白名单都踩过这个坑。
    """
    try:
        c = Path(child).resolve()
        p = Path(parent).resolve()
    except (OSError, RuntimeError):
        return False
    return c == p or p in c.parents


def is_git_url(s: str) -> bool:
    s = s.strip()
    return s.startswith("http://") or s.startswith("https://") or s.startswith("git@") or s.endswith(".git")


def git_clone(url: str, dest: Path, log: Callable[[str], None], branch: str = "") -> Path:
    """clone 仓库到 dest，返回项目根目录（可能是 dest 本身或其子目录）。branch 可指定分支/标签。"""
    cmd = ["git", "clone", "--depth", "1"]
    if branch.strip():
        cmd += ["--branch", branch.strip()]
    cmd += [url, str(dest)]
    log(f"[git] 正在克隆 {url} ..." + (f"（分支/标签: {branch.strip()}）" if branch.strip() else ""))
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
    )
    assert proc.stdout is not None
    for line in proc.stdout:
        log("[git] " + line.rstrip())
    proc.wait()
    if proc.returncode != 0:
        raise RuntimeError(f"git clone 失败，退出码 {proc.returncode}")

    entries = [e for e in dest.iterdir() if not e.name.startswith(".")]
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return dest


# ---------- Docker 构建 ----------

STEP_RE = re.compile(r"Step\s+(\d+)/(\d+)\s*:")
# BuildKit 输出格式：`#5 [2/7] COPY package*.json ./`
BK_STEP_RE = re.compile(r"#\d+\s+\[(\d+)/(\d+)\]")


class BuildCancelled(Exception):
    """用户取消构建时抛出"""


def generate_compose(
    image_name: str,
    tag: str,
    port: int,
    include_mysql: bool = False,
    include_redis: bool = False,
    db_password: str = "change-me",
) -> str:
    """生成 docker-compose.yml 文本（app 服务 + 可选 MySQL/Redis）"""
    full_tag = f"{image_name}:{tag}"

    # 先汇总 app 服务的环境变量与依赖，避免生成重复的 YAML 键（后者会覆盖前者导致配置丢失）
    app_env = ["      - TZ=Asia/Shanghai"]
    app_depends: list[str] = []
    if include_mysql:
        app_depends.append("mysql")
        app_env += [
            "      - DB_HOST=mysql",
            "      - DB_PORT=3306",
            "      - DB_NAME=app",
            "      - DB_USER=root",
            f"      - DB_PASSWORD={db_password}",
        ]
    if include_redis:
        app_depends.append("redis")
        app_env += [
            "      - REDIS_HOST=redis",
            "      - REDIS_PORT=6379",
        ]

    # Compose v2 已不需要 version 字段（保留只会收到 obsolete 警告）
    lines = [
        "services:",
        "  app:",
        f"    image: {full_tag}",
        f"    container_name: {image_name.replace('/', '-')}",
        "    restart: unless-stopped",
        "    ports:",
        f'      - "{port}:{port}"',
        "    environment:",
        *app_env,
    ]
    if app_depends:
        # 仅写服务名只保证启动顺序，不保证 DB 已就绪；service_healthy 才会等健康检查通过
        lines.append("    depends_on:")
        for d in app_depends:
            lines += [f"      {d}:", "        condition: service_healthy"]
    lines += ["    # volumes:", "    #   - app-data:/data"]
    if include_mysql:
        lines += [
            "",
            "  mysql:",
            "    image: mysql:8.0",
            "    restart: unless-stopped",
            "    environment:",
            "      - MYSQL_ROOT_PASSWORD=" + db_password,
            "      - MYSQL_DATABASE=app",
            "    # mysqladmin 是镜像自带工具，不需要额外安装",
            "    healthcheck:",
            f'      test: ["CMD", "mysqladmin", "ping", "-h", "127.0.0.1", "-p{db_password}"]',
            "      interval: 10s",
            "      timeout: 5s",
            "      retries: 10",
            "      start_period: 30s",
            "    volumes:",
            "      - mysql-data:/var/lib/mysql",
            "    ports:",
            '      - "3306:3306"',
        ]
    if include_redis:
        lines += [
            "",
            "  redis:",
            "    image: redis:7-alpine",
            "    restart: unless-stopped",
            "    healthcheck:",
            '      test: ["CMD", "redis-cli", "ping"]',
            "      interval: 10s",
            "      timeout: 5s",
            "      retries: 10",
            "    volumes:",
            "      - redis-data:/data",
            "    ports:",
            '      - "6379:6379"',
        ]
    lines += ["", "volumes:"]
    if include_mysql:
        lines += ["  mysql-data:"]
    if include_redis:
        lines += ["  redis-data:"]
    if not (include_mysql or include_redis):
        lines += ["  # app-data:"]
    return "\n".join(lines) + "\n"


def _maybe_compress(path: Path, compress: bool, log: Callable[[str], None],
                    should_cancel: Optional[Callable[[], bool]]) -> Path:
    """可选把 tar 压成 .tar.gz（4MB 分块，每块检查一次取消）。返回最终路径。"""
    if not compress:
        return path
    if should_cancel and should_cancel():
        raise BuildCancelled()
    gz_path = path.with_name(path.name + ".gz")
    log(f"[save] 压缩为 {gz_path.name} ...")
    try:
        with open(path, "rb") as f_in, gzip.open(gz_path, "wb", compresslevel=6) as f_out:
            while True:
                if should_cancel and should_cancel():
                    raise BuildCancelled()
                chunk = f_in.read(4 * 1024 * 1024)
                if not chunk:
                    break
                f_out.write(chunk)
    except BuildCancelled:
        gz_path.unlink(missing_ok=True)
        raise
    path.unlink()
    return gz_path


def _report_image_size(image_tag: str, log: Callable[[str], None]) -> None:
    """构建完报告镜像体积与层数；超过 1 GB 给一句排查提示。任何失败都静默，不影响构建结果。"""
    try:
        proc = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{.Size}} {{len .RootFS.Layers}}", image_tag],
            capture_output=True, text=True, timeout=30,
        )
    except Exception:
        return
    if proc.returncode != 0:
        return
    parts = proc.stdout.strip().split()
    if len(parts) < 2:
        return
    try:
        size, layers = int(parts[0]), int(parts[1])
    except ValueError:
        return
    log(f"[size] 镜像 {image_tag}: {size / 1024 / 1024:.1f} MB，{layers} 层")
    if size > 1024 * 1024 * 1024:
        log("[hint] 镜像超过 1 GB：检查 .dockerignore 是否把大文件带进了构建上下文，或改用多阶段构建只保留运行所需")


def build_and_export(
    source_dir: Path,
    image_name: str,
    tag: str,
    port: int,
    platforms: list[str],
    output_tar: Path,
    log: Callable[[str], None],
    progress: Callable[[float, str], None],
    push_registry: str = "",      # 例如 registry.cn-hangzhou.aliyuncs.com/your-ns
    push: bool = False,
    build_args: Optional[dict[str, str]] = None,        # 额外构建参数
    subdir: str = "",                                   # monorepo 子目录（相对源码根目录）
    compress: bool = False,                             # 导出后压缩为 .tar.gz
    should_cancel: Optional[Callable[[], bool]] = None,  # 返回 True 表示用户请求取消
    self_check: bool = True,                            # 构建后是否 docker run 自检（跑不可信代码时应关闭）
) -> list:
    """
    构建镜像并导出为 tar 文件，返回最终产物路径。
    - 在用户源码的临时副本中构建，不修改项目目录
    - 单架构：docker build → docker save → (可选) 压缩 → (可选) docker push
    - 多架构：逐平台 buildx build --load → docker save → 每平台一个 tar（均可 docker load）
    返回导出产物路径列表（单架构就是 1 个元素）。
    """
    try:
        docker_preflight()

        # monorepo：只构建指定子目录
        if subdir.strip():
            sub = source_dir / subdir.strip().strip("/\\")
            if not sub.is_dir():
                raise RuntimeError(f"子目录不存在: {subdir}（相对源码根目录）")
            source_dir = sub

        # 在源码的临时副本中构建：绝不往用户项目里写 Dockerfile / .dockerignore，构建完自动清理
        build_dir = _make_build_copy(source_dir)
        log(f"[info] 构建上下文已准备在临时目录（源码目录不会被修改）: {build_dir}")
        try:
            ptype = detect_project_type(build_dir)
            log(f"[detect] 项目类型: {ptype}")
            prepare_dockerfile(build_dir, ptype, port, log=log)
            log(f"[detect] Dockerfile / .dockerignore 就绪")

            multi_arch = len(platforms) > 1
            if push_registry:
                push_registry = push_registry.rstrip("/")
            full_tag = f"{image_name}:{tag}"
            push_tag = f"{push_registry}/{full_tag}" if push_registry else full_tag

            build_arg_flags: list[str] = []
            for k, v in (build_args or {}).items():
                build_arg_flags += ["--build-arg", f"{k}={v}"]

            outputs: list = []
            if multi_arch:
                # 旧实现用 buildx --output type=oci 出单个文件，不能 docker load，目标机器拿到也导不进去。
                # 现在逐平台 buildx build --load（进本地仓库）再 docker save，每个 tar 都能直接 docker load。
                log(f"[buildx] 多架构构建: {', '.join(platforms)}（逐平台导出可 docker load 的 tar）")
                for platform in platforms:
                    if should_cancel and should_cancel():
                        raise BuildCancelled()
                    arch = platform.replace("/", "-")
                    out_p = output_tar.with_name(f"{output_tar.stem}-{arch}.tar")
                    out_p.unlink(missing_ok=True)
                    log(f"[buildx] 构建 {platform} ...")
                    cmd = ["docker", "buildx", "build", "--platform", platform, "--load",
                           "-t", full_tag, *build_arg_flags, str(build_dir)]
                    _run_streaming(cmd, build_dir, log, progress, multi_arch=False,
                                   should_cancel=should_cancel)
                    if should_cancel and should_cancel():
                        raise BuildCancelled()
                    log(f"[save] 导出 {platform} 镜像到 {out_p}")
                    _run_to_file(["docker", "save", "-o", str(out_p), full_tag],
                                 out_p, log, should_cancel)
                    _report_image_size(full_tag, log)
                    outputs.append(_maybe_compress(out_p, compress, log, should_cancel))
                log(f"[save] 多架构共导出 {len(outputs)} 个文件，均可用 docker load -i 导入对应架构的机器")
                log("[hint] 这些是各平台独立镜像，不是 manifest 列表；要单条多架构镜像请用 docker buildx build --push 推送仓库")
            else:
                platform = platforms[0]
                log(f"[build] 单架构构建: {platform}")
                cmd = ["docker", "build", "--platform", platform, "-t", full_tag,
                       *build_arg_flags, str(build_dir)]
                _run_streaming(cmd, build_dir, log, progress, multi_arch=False, should_cancel=should_cancel)
                if should_cancel and should_cancel():
                    raise BuildCancelled()
                log(f"[save] 导出镜像到 {output_tar}")
                _run_to_file(["docker", "save", "-o", str(output_tar), full_tag],
                             output_tar, log, should_cancel)
                _report_image_size(full_tag, log)
                # 可选：压缩为 .tar.gz，方便传输与保存
                output_tar = _maybe_compress(output_tar, compress, log, should_cancel)
                outputs.append(output_tar)
                # 单架构镜像已进入本地仓库，可以做运行自检
                if self_check:
                    _self_check(full_tag, port, log)
                else:
                    log("[check] 已按配置跳过构建后自检（不自检时不会在构建机运行该镜像）")

            # 可选推送（仅单架构：docker push 推不了多平台 manifest 列表）
            if push:
                if multi_arch:
                    log("[push] 多架构产物是各平台独立镜像，本工具的 push 只推单架构；多架构推送请用 docker buildx build --push")
                else:
                    if not push_registry:
                        raise RuntimeError("请填写镜像仓库地址（如 registry.cn-hangzhou.aliyuncs.com/your-ns）后再推送")
                    if should_cancel and should_cancel():
                        raise BuildCancelled()
                    log(f"[push] 推送镜像: {push_tag}")
                    try:
                        _run_streaming(["docker", "push", push_tag], build_dir, log, progress,
                                       multi_arch=True, should_cancel=should_cancel,
                                       report_progress=False)
                    except RuntimeError as e:
                        raise RuntimeError(f"docker push 失败（请先 docker login）: {e}") from e
                    log(f"[push] ✓ 推送完成: {push_tag}")

            total_mb = 0.0
            for op in outputs:
                size_mb = op.stat().st_size / 1024 / 1024 if op.exists() else 0.0
                total_mb += size_mb
                log(f"[done] 镜像已导出: {op} ({size_mb:.1f} MB)")
            if len(outputs) > 1:
                log(f"[done] 共 {len(outputs)} 个产物，合计 {total_mb:.1f} MB")
            return outputs
        finally:
            shutil.rmtree(build_dir, ignore_errors=True)
    except BuildCancelled:
        raise
    except RuntimeError as e:
        # 常见英文报错翻译成中文提示，降低小白排障成本
        raise RuntimeError(friendly_error(str(e))) from e


def _has_npm_build_script(source_dir: Path) -> bool:
    """package.json 里有没有 build 脚本（没有就说明 dist/ 可能是提交进仓库的成品）。"""
    try:
        import json
        data = json.loads((source_dir / "package.json").read_text(encoding="utf-8", errors="ignore"))
        return bool((data.get("scripts") or {}).get("build"))
    except Exception:
        # 解析不了就按「有构建脚本」处理，保持原来的排除策略
        return True


def _make_build_copy(source_dir: Path, extra_keep: Optional[set] = None) -> Path:
    """把源码复制到临时目录作为构建上下文，绝不修改用户项目目录。

    复制时排除体积大、构建时会重新生成的目录（.git / node_modules / 各语言构建产物等）。
    但「提交进仓库的成品」不能无脑排除，否则构建上下文里直接缺文件：
      - package.json 没有 build 脚本、却带 dist/ 的前端/Node 项目
      - 带 vendor/modules.txt 的 Go 项目（依赖已 vendor 进仓库）
    需要额外保留的目录可用环境变量 DOCKER_PACK_KEEP_DIRS=dist,vendor 追加。
    """
    ignored = {".git", ".svn", ".hg", "node_modules", "__pycache__", ".venv", "venv",
               "env", "dist", "build", "target", "vendor", ".gradle", ".idea",
               ".vscode", "bin", "obj", ".next", "out", ".dart_tool"}
    keep: set[str] = _dirs_to_keep(source_dir) | (extra_keep or set())
    ignored -= keep

    dest = Path(tempfile.mkdtemp(prefix="docker_pack_build_"))
    shutil.copytree(source_dir, dest, dirs_exist_ok=True,
                    ignore=lambda d, names: [n for n in names if n in ignored])
    return dest


def cleanup_old_outputs(out_dir: Path, keep: int = 20) -> None:
    """产物目录自动清理：只保留最近 keep 个 tar/tar.gz，删除更早的，避免无限占盘。"""
    try:
        out_dir = Path(out_dir)
        if not out_dir.is_dir():
            return
        files = [p for p in out_dir.glob("*.tar*") if p.is_file()]
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for p in files[keep:]:
            p.unlink(missing_ok=True)
    except Exception:
        pass


def _self_check(image_tag: str, port: int, log: Callable[[str], None]) -> None:
    """
    构建后自检：docker run 启动容器，探测端口是否可达，最后自动清理。
    任何失败都不影响产物导出，只打日志提醒。
    """
    import random
    container = f"packcheck_{os.getpid()}_{int(time.time())}"
    log(f"[check] 自检：启动容器 {container} 验证镜像可运行...")
    rc = subprocess.run(
        ["docker", "run", "-d", "--name", container, "-p", f"127.0.0.1::{port}", image_tag],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
    )
    if rc.returncode != 0:
        log(f"[check] ⚠ 容器启动失败（{rc.stdout.strip()}），跳过自检，不影响产物")
        return

    # 查询实际映射的宿主机端口
    host_port = None
    out = subprocess.run(
        ["docker", "port", container],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
    )
    m = re.search(r"127\.0\.0\.1:(\d+)", out.stdout)
    if m:
        host_port = int(m.group(1))

    # 轮询最多 30 秒：容器存活 + 端口可达
    alive = False
    reachable = False
    last_logs = ""
    for _ in range(15):
        time.sleep(2)
        insp = subprocess.run(
            ["docker", "inspect", "--format", "{{.State.Running}}", container],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
        )
        alive = insp.stdout.strip() == "true"
        if not alive:
            logs = subprocess.run(
                ["docker", "logs", "--tail", "25", container],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
            ).stdout
            last_logs = logs[-1200:]
            break
        if host_port:
            try:
                with socket.create_connection(("127.0.0.1", host_port), timeout=2):
                    reachable = True
                    break
            except OSError:
                pass

    if reachable:
        log(f"[check] ✓ 自检通过：容器正常运行，端口 {host_port} 可访问")
    elif alive:
        log(f"[check] △ 容器存活但端口 {host_port or port} 暂不可达（服务可能启动较慢），请以实际运行为准")
    else:
        log(f"[check] ✗ 自检失败：容器提前退出，最近日志：\n{last_logs}")

    subprocess.run(["docker", "rm", "-f", container],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    log(f"[check] 自检容器已清理")


def _run_to_file(
    cmd: list,
    out_path: Path,
    log: Callable[[str], None],
    should_cancel: Optional[Callable[[], bool]] = None,
) -> None:
    """把命令输出写进文件（docker save 用），并支持中途取消。

    docker save 大镜像要几十秒到几分钟，原来的 subprocess.run 是阻塞的，
    用户点「取消构建」后只能干等，这里改成轮询 + kill。
    注意：stderr 不能接 PIPE（不读会写满管道卡死子进程），这里落到临时文件再回读。
    """
    log("$ " + " ".join(cmd))
    err_path = out_path.with_name(out_path.name + ".err")
    with open(out_path, "wb") as f_out, open(err_path, "wb") as f_err:
        proc = subprocess.Popen(cmd, stdout=f_out, stderr=f_err)
        while proc.poll() is None:
            if should_cancel and should_cancel():
                proc.kill()
                proc.wait()
                out_path.unlink(missing_ok=True)
                err_path.unlink(missing_ok=True)
                raise BuildCancelled()
            time.sleep(0.2)
    try:
        err = err_path.read_text(encoding="utf-8", errors="replace")[-2000:]
    finally:
        err_path.unlink(missing_ok=True)
    if proc.returncode != 0:
        out_path.unlink(missing_ok=True)
        raise RuntimeError(f"docker save 失败，退出码 {proc.returncode}: {err}")


def _run_streaming(
    cmd: list,
    cwd: Path,
    log: Callable[[str], None],
    progress: Callable[[float, str], None],
    multi_arch: bool,
    should_cancel: Optional[Callable[[], bool]] = None,
    report_progress: bool = True,
) -> None:
    log("$ " + " ".join(cmd))
    proc = subprocess.Popen(
        cmd, cwd=str(cwd),
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
        bufsize=1,
    )
    assert proc.stdout is not None

    # 用独立线程读子进程输出，主循环才有机会响应取消请求
    out_queue: "queue.Queue[Optional[str]]" = queue.Queue()

    def _reader():
        for line in proc.stdout:
            out_queue.put(line)
        out_queue.put(None)

    threading.Thread(target=_reader, daemon=True).start()

    tail: list[str] = []
    current, total = 0, 1
    cancelled = False
    while True:
        try:
            line = out_queue.get(timeout=0.2)
        except queue.Empty:
            if should_cancel and should_cancel():
                cancelled = True
                break
            continue
        if line is None:  # 子进程输出结束
            break
        line = line.rstrip()
        if not line:
            continue
        log(line)
        tail = (tail + [line])[-20:]
        # 同时兼容旧版 `Step n/m:` 与 BuildKit `#N [n/m]` 两种输出格式
        m = STEP_RE.search(line) or BK_STEP_RE.search(line)
        if m and report_progress:
            current, total = int(m.group(1)), int(m.group(2))
            pct = current / total if total else 0
            progress(pct, f"Step {current}/{total}")
    if cancelled:
        proc.kill()
        proc.wait()
        raise BuildCancelled()
    proc.wait()
    if proc.returncode != 0:
        detail = ("；最后输出: " + " | ".join(tail)) if tail else ""
        raise RuntimeError(f"命令执行失败，退出码 {proc.returncode}（详见上方日志）{detail}")
    if report_progress and not multi_arch:
        progress(1.0, "完成")
