<div align="center">

# 🐳 Docker Pack GUI

**一键将项目源码打包成 Docker 镜像的可视化工具 — 双击即用，无需安装任何依赖环境**

作者：y50008 ｜ 开源地址：https://github.com/y50008/docker-pack

![Version](https://img.shields.io/badge/version-1.8.0-blue)
![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-green)
![Docker](https://img.shields.io/badge/docker-required-2496ED)
![Framework](https://img.shields.io/badge/支持框架-23种-orange)
![CI](https://img.shields.io/badge/CI-pytest%20%2F%20GitHub%20Actions-brightgreen)

</div>

---

## 📖 项目简介

Docker Pack GUI 是一款 **Windows 桌面端**的 Docker 镜像打包工具。**下载 exe 后双击即可打开，不需要安装 Python、不需要配置任何环境**（工具已把所有运行文件打包进 exe）。

你只需要选择项目源码目录（或输入 Git 仓库地址），点击「开始打包」，工具会自动：

1. **识别项目语言/框架**（支持 23 种内置模板，见下文）
2. **自动生成多阶段 Dockerfile**（国内镜像源加速，依赖缓存复用）
3. **调用 Docker 构建镜像**（单架构 / 多架构可选，实时解析 BuildKit 进度）
4. **导出为 `.tar`（或 `.tar.gz`）文件**供你下载保存
5. **可选**：构建后自检、一键生成 docker-compose.yml、推送到镜像仓库

> 无需手写 Dockerfile，无需记 docker build 命令，常见项目开箱即用；小众框架的入口名可能仍需按生成文件里的注释微调一行。

### 🔧 v1.8 新增（预览编辑模板 + pnpm/yarn + 多架构可导入 + 体积报告 + monorepo 发现 + Web 任务持久化）

- **Dockerfile 预览 / 编辑 / 另存为模板**：桌面版和 Web 版都新增「预览 Dockerfile」——只识别项目并生成 Dockerfile、不执行构建（与真实构建走同一条临时副本路径，不会往源码目录写文件），识别结果和生成日志一并显示。可直接在文本框里修改，点「另存为自定义模板」存成该类型的模板（`templates/<类型>.dockerfile`，桌面版在 exe 同级 `templates/`，也可用环境变量 `DOCKER_PACK_TEMPLATES` 指定目录），下次同类型项目优先使用；「恢复内置模板」随时还原。保存时校验类型合法且内容含 `FROM `
- **pnpm / yarn 原生模板**：Node / Next.js / Vite 模板的安装与裁剪段改为占位符，按 `pnpm-lock.yaml` > `yarn.lock` > `package.json` 的 `packageManager` 字段 > npm 自动选包管理器。pnpm：`corepack enable` + `pnpm install --frozen-lockfile` + `pnpm prune --prod`；yarn：`yarn install --immutable || yarn install --frozen-lockfile` + `yarn install --production --ignore-scripts`。`COPY` 只列仓里真实存在的 lock 文件，不会因通配不到导致构建失败；`NPM_REGISTRY` 同样作用于 pnpm/yarn
- **多架构逐平台导出可 `docker load` 的 tar**：旧实现多架构用 `buildx --output type=oci` 出单个 OCI 归档，不能 `docker load`。现在逐平台 `buildx build --platform <平台> --load` 进入本地仓库再 `docker save`，每个平台产出一个 `<原文件名>-linux-amd64.tar` 这类文件（勾选压缩则 `.tar.gz`），拷到对应架构机器 `docker load -i` 即可。桌面版点「下载镜像文件」会选一个目录一次保存全部产物；Web 版构建完成后逐个列出下载链接（`/api/download/<job_id>?index=N`）
- **镜像体积 / 层数报告**：导出后读取 `docker image inspect`，日志里输出 `[size] 镜像 xxx: 512.3 MB，9 层`；超过 1 GB 追加 `[hint]` 提示检查 `.dockerignore` 是否把大文件带进了上下文，或改用多阶段构建
- **monorepo 子目录自动发现**：扫描源码根目录 3 层内带项目标识文件（`package.json`、`pom.xml`、`build.gradle`、`go.mod`、`Cargo.toml`、`requirements.txt`、`pyproject.toml`、`*.csproj` 等）的子目录并跳过 `node_modules` / `.git`。桌面版选目录后自动填进「子目录」下拉框（仍可手填），Web 版在 `/api/upload`、`/api/preview` 响应里返回 `subdirs`。上传的 zip 若只有一个顶层文件夹，直接把它作为项目根目录
- **Web 任务表持久化**：任务状态原子写入 `DPW_DATA_DIR/jobs.json`，服务重启后已完成的任务、日志（每任务保留最后 200 行）和产物下载都还在；重启时仍在排队/运行的任务会被标记为失败「服务重启，任务已中断」，不会永远卡在构建中

### 🔧 v1.7 修复与新增（非 root 运行 + 健康检查 + 依赖可复现）

**修复**

- **`(npm ci || npm install)` 掩盖 lockfile 不一致**：`npm ci` 失败就静默退回 `npm install`，装出来的依赖树和 lockfile 对不上，本地能跑、镜像里报错最难查。现在有 `package-lock.json` 就严格 `npm ci`（不一致直接报错）；检测到 `pnpm-lock.yaml` / `yarn.lock` 会明确警告 npm 装不出同样依赖树；只有完全没有 lockfile 才退回 `npm install` 并提示不可复现
- **Node 入口写死 `dist/index.js`**：纯 JS 项目（入口 `index.js` / `server.js`）或 `package.json` 里写了 `main` 的项目，旧模板启动即 `MODULE_NOT_FOUND`。新增 `_node_entry()`：`main` 优先，其次复用入口探测，有 build 脚本时才兜底 `dist/index.js`
- **运行阶段普遍以 root 运行**：Node / Next.js 改用镜像自带的 `node` 用户并 `COPY --chown`；Python / Django / FastAPI / Maven / Gradle / Go / Rust / C++ 各自建 `app` 用户。静态站、Vite、Flutter、PHP 保持镜像默认用户（nginx / Apache 要绑定端口和写 pid，不硬切）
- **compose 只保证启动顺序、不保证 DB 就绪**：`depends_on` 改为 `condition: service_healthy`，MySQL / Redis 补上健康检查（`mysqladmin ping` / `redis-cli ping`，都是镜像自带工具）；同时移除 Compose v2 已废弃的 `version` 字段
- **v1.6 引入的回归**：给 pip 安装行插入建用户命令时打断了 pyproject 整包构建模式的锚文本替换，已把建用户移到独立 `RUN`，该模式恢复并有测试守着

**新增功能**

- **镜像健康检查**：Node / Next 用 `node -e` 的 `net` 模块，Python 系用 `socket`，Go / Rust / Java 系 / Ruby / Deno / Elixir / 静态站等 alpine 镜像用 busybox 自带 `nc`，PHP 用 `php -r`。**探活语义是「TCP 端口可连」，不判断 HTTP 状态码**——避免只有 `/api` 路由的服务因为根路径 404 被误判为不健康。Julia / Swift 的 debian slim 镜像里没有 `nc`/`curl`，默认不加；需要 HTTP 语义（如 `/health` 返回 200）请用 `templates/` 自定义模板
- **已有 `.dockerignore` 的敏感文件防泄露**：很多项目的 `.dockerignore` 只写了 `node_modules`，`.git` 和 `.env` 会被 `COPY . .` 带进镜像，push 到仓库等于公开密钥。现在会在**文件末尾追加** `.git` / `.env` / `.env.*` / `.ssh` / `id_rsa` / `*.pem` / `*.key`，不改动你已有的任何一行；可用 `DOCKER_PACK_DOCKERIGNORE_APPEND=0` 关闭
- **Rust crates 源可覆盖**：新增 `CARGO_REGISTRY_INDEX` 构建参数（默认空 = 官方源），并先 `mkdir -p /usr/local/cargo` 再写 `config.toml`，避免早期镜像因目录不存在而失败

可用构建参数（都有默认值，不传就是国内源或官方源）：

| 参数 | 默认值 | 作用 |
|---|---|---|
| `NPM_REGISTRY` | `https://registry.npmmirror.com` | Node / Next.js / Vite 的 npm 源 |
| `PIP_INDEX_URL` | `https://pypi.tuna.tsinghua.edu.cn/simple` | Python / Django / FastAPI 的 pip 源 |
| `GOPROXY` | `https://goproxy.cn,direct` | Go module 代理 |
| `CARGO_REGISTRY_INDEX` | 空（crates.io 官方源） | Rust registry，国内可填 `sparse+https://mirrors.tuna.tsinghua.edu.cn/crates.io-index/` |

环境变量补充：

| 变量 | 默认 | 作用 |
|---|---|---|
| `DOCKER_PACK_DOCKERIGNORE_APPEND` | `1` | 是否在已有 `.dockerignore` 末尾补敏感文件排除项 |

### 🔧 v1.6 修复（端口对齐 + 入口识别补完 + 镜像源可覆盖）

- **`.dockerignore` 把保留目录又排除掉**（v1.5 遗留 bug）：构建副本里留了 `dist/`，但生成的 `.dockerignore` 仍写着 `dist`，Docker 会先按它过滤上下文，等于白留。现在两边共用同一份保留清单
- **Flutter 端口对不上**：和静态站同一个毛病——nginx 只听 80，`EXPOSE` 却是自定义端口。已补 `listen {port}` + SPA 回退
- **Next.js / Spring Boot / Phoenix 端口对齐**：这三个框架有默认端口（3000 / 8080 / 4000），与界面填的端口不一致时容器外访问不到。现在分别注入 `ENV PORT` / `ENV SERVER_PORT` / `ENV PORT`
- **Spring Boot（Maven）多模块项目必失败**：原来只 `COPY src ./src`，子模块源码进不去；改成整包复制
- **选错 jar**：Maven / Gradle 原来按字典序 `head -1` 取 jar（`*-plain.jar`、聚合 pom 的空壳 jar 都可能被选中）。现在优先挑 manifest 带 `Main-Class` 的，退化到体积最大的
- **.NET 多工程挑错启动项**：改为按 `<OutputType>Exe</OutputType>` 优先、测试工程降权、同分取层级更浅的
- **Go `cmd/` 布局编译错目标**：`go build .` 在 `cmd/api/main.go` 布局下不产出可执行文件，现在自动改成 `./cmd/api`（多个 main 包会在日志里提示只构建第一个）
- **FastAPI 入口写死**：`main:app` 在 `app/main.py` 布局下起不来，现在扫描 `xxx = FastAPI(` 自动拼 `app.main:app`
- **Swift / Haskell 入口名自动识别**：分别取 `Package.swift` 的 `.executable(name:)`、`package.yaml` 的 `executables:` / `*.cabal` 的 `executable`
- **Deno 2 兼容**：`deno cache` 在 Deno 2 已移除，改成 `deno check`（失败不阻断）
- **国内镜像源可覆盖**：npm / pip / Go 代理改成 `ARG` + 默认国内源，海外构建加 `--build-arg NPM_REGISTRY=https://registry.npmjs.org` 即可

构建参数的完整清单见上方 v1.7 一节的表格（v1.7 又加了 `CARGO_REGISTRY_INDEX`）。

### 🔧 v1.5 修复（模板正确性 + Web 安全）

- **静态站 / PHP 端口对不上**：nginx、Apache 默认监听 80，旧版只改了 `EXPOSE`，填 8080 时容器里没人监听。现在会把监听端口一起改掉
- **PHP 目录错了**：代码原来落在 `/app`，Apache 站点根目录却是 `/var/www/html`（打开就是 404），已改正
- **普通 Gradle 项目必失败**：旧模板写死 `gradle bootJar`，非 Spring Boot 项目没有这个 task。现在按 `build.gradle` 里有没有 `org.springframework.boot` 分流
- **.NET / Rust / C++ / Julia 入口名不再写死**：分别从 `.csproj`（AssemblyName）、`Cargo.toml`（`[[bin]]` / package name）、`CMakeLists.txt`（`add_executable`）、项目里的 `.jl` 自动识别
- **.NET 支持 `src/App/App.csproj` 布局**：以前只看根目录的 csproj，会把这类项目识别成 unknown
- **Node / Next.js 依赖裁剪生效**：旧模板运行阶段 `npm ci --omit=dev` 后又把带 devDependencies 的 `node_modules` 覆盖回来，等于白裁。改成构建阶段 `npm prune --omit=dev` 一次到位，镜像更小
- **Ruby**：`bundle install jobs=4` 补上 `--`；有 `config.ru` 的 Rack 应用改用 `bundle exec puma` 启动
- **Haskell / Julia / Elixir 少文件即失败**：`COPY stack.yaml package.yaml *.cabal`、`COPY Project.toml Manifest.toml`、`COPY mix.exs mix.lock` 在文件缺失时直接报错，已改成容错写法
- **不再误删已提交的产物**：没有 `build` 脚本却带 `dist/` 的 Node 项目、带 `vendor/modules.txt` 的 Go 项目，构建副本会保留；也可用 `DOCKER_PACK_KEEP_DIRS=dist,vendor` 自行追加
- **取消能真正中断**：`docker save` / 压缩 / `docker push` 阶段以前点了取消还得干等，现在都会响应
- **Web 版安全**：路径白名单与 zip-slip 判定改用真实路径（`/data-evil` 再也骗不过 `/data`）、zip 体积/条目/解压总量限额、并发构建上限、令牌常量时间比较（`?token=` 只留给下载链接）、默认关闭构建后自检（不在构建机上跑不可信镜像）

### ✨ v1.4 新功能

- **随时取消构建**：构建过程中可点「取消构建」，立即终止构建进程，不再只能关程序
- **登录镜像仓库**：界面上直接完成 `docker login`，无需切到命令行
- **Git 分支/标签**：克隆仓库时可指定分支或 tag
- **monorepo 子目录**：只构建仓库中的指定子目录
- **构建参数注入**：支持每行一个 `KEY=VALUE`，自动传给 `docker build --build-arg`
- **导出压缩**：一键压缩为 `.tar.gz`，体积更小、传输更方便
- **产物目录可配置 + 自动清理**：产物保存位置自选，默认只保留最近 20 个归档
- **自定义 Dockerfile 模板**：可用 `templates/<类型>.dockerfile` 或 `DOCKER_PACK_TEMPLATES` 环境变量覆盖内置模板
- **输入校验 + 错误中文化**：镜像名/标签/端口即时校验；守护进程未启动、磁盘不足、端口占用、网络超时等常见英文报错自动翻译成中文提示，并在构建前做 Docker 环境体检
- **Web 版安全加固**：访问令牌鉴权、服务器路径白名单、zip 上传解压、功能与桌面版对齐，内置生产级 WSGI 服务器（waitress）

![工具界面示意图](docs/screenshot.png)

---

## 🚀 快速开始（3 步上手）

### 第 1 步：下载并双击运行

- 下载 [Releases](../../releases) 页面中的 `DockerPack.exe`
- **双击运行，无需安装**——exe 已内置完整运行环境（Python + tkinter 界面库全部打包在文件里）
- 杀毒软件若提示，选择信任即可（PyInstaller 打包的程序首次运行常见此提示）

### 第 2 步：选择源码

| 方式 | 操作 |
|---|---|
| 📁 本地目录 | 点「浏览...」选择项目文件夹，工具会自动把目录名填成镜像名 |
| 🌐 项目地址 | 粘贴 GitHub / Gitee / 自建 Git 仓库的 HTTPS 或 SSH 地址 |

### 第 3 步：开始打包

1. 填镜像名、标签（tag）、暴露端口（输入不合法会立即提示）
2. 勾选目标架构（默认 amd64；需要 ARM 服务器就勾 arm64）
3. （可选）在「部署选项」里勾选：生成 docker-compose.yml / 构建后推送 / 压缩为 .tar.gz，
   并按需填写分支、子目录、构建参数、产物目录
4. 点「开始打包」→ 看实时日志与进度条（BuildKit 进度也能正确显示）
5. 构建过程中可随时点「取消构建」；完成后点「下载打包好的镜像文件」，选择保存位置即可

---

## ⚙️ 环境要求

| 项目 | 要求 | 说明 |
|---|---|---|
| 操作系统 | Windows 10 / 11 | 工具本身无需安装任何 Python 环境 |
| Docker | 已安装并启动 [Docker Desktop](https://www.docker.com/products/docker-desktop/) | 打包动作由 Docker 执行，这是唯一依赖 |
| Git（可选） | 已安装 [Git](https://git-scm.com/) | 仅在输入 Git 仓库地址时需要 |
| 网络 | 能访问 Docker Hub / 国内镜像源 | 首次构建需拉取基础镜像 |

> ✅ **exe 双击即用**：Python、tkinter、Tcl/Tk 已全部打包进单个 exe（11MB），目标机器上无需安装任何开发环境。

---

## 🗂️ 支持的项目类型（23 种内置模板）

### 专项框架模板（自动识别 + 专属优化）

| 标志文件 | 识别为 | 专项优化 |
|---|---|---|
| `next.config.*` | **Next.js** | SSR 模式：`.next` 产物 + `npm start` |
| `manage.py` | **Django** | 自动 migrate + collectstatic + gunicorn，自动解析 wsgi 模块 |
| `requirements.txt` 含 fastapi + `main.py` | **FastAPI** | uvicorn 多 worker 启动 |
| `pom.xml` 含 spring-boot | **Spring Boot** | 非 root 用户运行 + JRE 21 |
| `vite.config.*` / `vue.config.js` / `svelte.config.js` | **Vite 前端 SPA** | node 构建 → nginx 托管（按所填端口监听） |
| `deno.json` / `deno.jsonc` | **Deno** | 自动识别入口 main.ts / mod.ts / server.ts |
| `mix.exs` | **Elixir / Phoenix** | mix 编译，Phoenix 走 `mix phx.server` |
| `stack.yaml` / `package.yaml` / `*.cabal` | **Haskell** | stack 构建 + 精简 debian 运行 |
| `Project.toml` | **Julia** | Pkg 实例化 + 自动挑入口 .jl |
| `Package.swift` | **Swift** | swift build release |

### 通用类型（按标志文件识别）

| 标志文件 | 识别为 | 基础镜像策略 |
|---|---|---|
| `Dockerfile`（已有） | 项目自带 | **直接复用，不覆盖** |
| `package.json` | Node.js（含 TS/React/Vue） | node:20-alpine 多阶段 |
| `requirements.txt` / `pyproject.toml` | Python | python:3.11-slim 多阶段 |
| `pom.xml` | Java Maven | maven:3.9 + JRE 21 |
| `build.gradle(.kts)` | Java Gradle / Spring Boot | gradle:8 + JRE 21 |
| `go.mod` | Go | golang:1.22 + alpine |
| `*.csproj` / `*.sln` | .NET | dotnet/sdk:8 + aspnet:8 |
| `composer.json` | PHP | composer:2 + php:8.3-apache |
| `Gemfile` | Ruby | ruby:3.2-alpine |
| `Cargo.toml` | Rust | rust:1.77-alpine + musl |
| `CMakeLists.txt` | C/C++ | gcc:13 + cmake |
| `pubspec.yaml` | Flutter Web | Flutter SDK + nginx |
| `index.html`（兜底） | 静态网站 | nginx:alpine |

> 💡 **智能兼容**：如果项目根目录已有 Dockerfile，工具直接使用它，不覆盖你写好的配置。
>
> 🧹 **零污染**：构建在源码的临时副本中进行，不会往你的项目目录写入 Dockerfile / .dockerignore；项目已有 `.dockerignore` 时也会原样保留。
>
> 🔧 少数小众模板（Haskell/Swift 等）的入口文件名若与项目不同，生成的 Dockerfile 末尾有注释提示，按注释修改即可。

---

## 🏗️ 目标架构说明

| 架构 | 适用场景 |
|---|---|
| `linux/amd64` | 普通 PC、绝大多数云服务器（x86_64）✅ 默认 |
| `linux/arm64` | AWS Graviton、Apple M 系列、阿里云 ARM、树莓派 5 |
| `linux/arm/v7` | 32 位 ARM：树莓派 3/4 老系统、IoT 设备 |
| `linux/riscv64` | RISC-V 开发板、边缘计算 |
| **全部** | 一次打 4 种架构（QEMU 模拟，较慢） |

> ⚠️ 在 Windows 上打 ARM 架构镜像会走 QEMU 模拟，速度比原生 amd64 慢 5-10 倍，属于正常现象。

---

## 🧩 部署选项

### 一键生成 docker-compose.yml

勾选「生成 docker-compose.yml」，打包完成自动产出编排文件，可选附带 **MySQL 8** / **Redis 7**：

```yaml
version: "3.8"
services:
  app:
    image: my-app:latest
    container_name: my-app
    restart: unless-stopped
    ports:
      - "8080:8080"
  mysql:
    image: mysql:8.0
    environment:
      MYSQL_ROOT_PASSWORD: change-me
  redis:
    image: redis:7-alpine
volumes:
  mysql-data:
  redis-data:
```

部署时只需一条命令：`docker compose up -d`。

### 镜像推送

勾选「构建后推送镜像」+ 填写仓库地址，打包完自动 `docker push`：

| 目标 | 仓库地址示例 |
|---|---|
| Docker Hub | `你的用户名` |
| 阿里云 ACR | `registry.cn-hangzhou.aliyuncs.com/命名空间` |
| 腾讯云 CCR | `ccr.ccs.tencentcloud.com/命名空间` |

> 推送前点界面上的「登录镜像仓库」按钮，按提示填仓库地址、用户名、密码/令牌即可完成 `docker login`，无需切命令行；推送仅支持单架构构建。

### 取消构建 / 分支 / 子目录 / 构建参数 / 压缩

- **取消构建**：多架构 QEMU 构建可能持续几十分钟，点「取消构建」会立即终止 docker 构建进程，构建用的临时目录也会自动清理
- **分支/标签**：Git 模式下可填分支或 tag（等价于 `git clone --branch <名称>`）
- **子目录**：monorepo 项目可填相对源码根目录的子目录，只构建该子目录；桌面版选目录后会自动扫描子项目填进下拉框
- **预览 Dockerfile**：不构建，只生成 Dockerfile 供查看和修改，可另存为自定义模板（见 v1.8 一节）
- **构建参数**：部署选项里每行写一个 `KEY=VALUE`，会作为 `--build-arg` 传入
- **压缩**：勾选「压缩为 .tar.gz」，导出后自动 gzip 压缩；`.tar.gz` 同样可用 `docker load -i` 导入
- **产物目录**：可自选 tar 保存目录，默认在系统临时目录 `docker_pack_out`；每次构建后自动清理，只保留最近 20 个归档

### 错误中文化与环境体检

点「开始打包」后会先做 Docker 环境体检（`docker` 命令存在 + 守护进程正在运行）。构建中遇到守护进程未启动、磁盘不足、端口占用、网络拉取超时、推送未授权等常见错误，会自动翻译成中文提示并附原始错误，不用再对着英文日志排查。

### 自定义 Dockerfile 模板

内置模板不满足时，无需改代码：在程序（exe / 脚本）同级的 `templates/` 目录放一个 `<类型标识>.dockerfile`（例如 `nodejs.dockerfile`），或设置环境变量 `DOCKER_PACK_TEMPLATES` 指向模板目录，即会用你的模板覆盖内置模板。模板中用 `{port}` 占位暴露端口。

### 历史记录

每次打包自动记录（时间、镜像、端口、架构、来源、分支、子目录、构建参数、是否压缩、状态），存于 `%APPDATA%\DockerPack\history.json`。在「历史记录」页选中一条，点「用选中记录重新打包」即可回填全部配置重新构建。

### 构建加速

Node / Python / Maven / Gradle / Go 模板内置 **BuildKit 依赖缓存挂载**，依赖层跨构建复用，二次打包大幅提速。需 Docker 20.10+（Docker Desktop 默认支持）。

---

## 🩺 构建后自检

单架构构建完成后自动：启动容器 → 轮询 30 秒 → 探测端口 → 自动清理。日志显示 `✓ 自检通过` / `△ 端口暂不可达` / `✗ 容器提前退出（附日志）`。**自检失败不影响 tar 导出**。

---

## 📦 产物使用

打包完成得到 `.tar` 文件，在目标服务器上导入：

```bash
# 导入镜像
docker load -i my-app_v1.0.tar

# 查看镜像
docker images

# 运行容器（端口映射要与填的端口一致）
docker run -d -p 8080:8080 my-app:v1.0

# 浏览器访问
http://服务器IP:8080
```

---

## ❓ 常见问题

| 问题 | 解决方法 |
|---|---|
| 双击 exe 无反应 | 右键 → 以管理员身份运行；或检查杀毒软件隔离区 |
| 提示未检测到 docker | 安装并启动 Docker Desktop |
| 打 ARM 架构很慢 | QEMU 模拟正常现象，建议在 ARM 机器上直接构建 |
| 多架构无法推送 | 多架构产物是各平台独立镜像，工具内的推送只推单架构；需要多架构 manifest 请推仓库后用 `docker buildx build --push` |
| 多架构 tar | v1.8 起逐平台导出 `<文件名>-linux-amd64.tar` 等多个 tar，均可直接 `docker load -i`；它们不是 manifest 列表，每个 tar 只含对应架构的镜像 |
| git clone 失败 | 检查网络；私有仓库需提前配置好 Git 凭据 |

---

## 🌍 Web 部署版

工具本身可 Docker 化部署，浏览器访问、多人共用：

```bash
# 在项目根目录构建（Dockerfile 位于 web/ 下，COPY 路径以项目根为上下文）
docker build -f web/Dockerfile -t docker-pack-web .
docker run -d -p 8000:8000 \
    -e DPW_TOKEN=设置一个访问令牌 \
    -v /var/run/docker.sock:/var/run/docker.sock \
    -v /data/docker-pack-web:/data \
    docker-pack-web
```

浏览器访问 `http://服务器IP:8000`，首次进入在页面顶部填写并保存令牌（存在浏览器 localStorage 中），功能与桌面版一致（compose / 推送 / 分支 / 子目录 / 构建参数 / 压缩 / 取消 / Dockerfile 预览与另存模板 / 多架构分平台下载），任务状态持久化在 `DPW_DATA_DIR/jobs.json`，重启后仍可查看和下载已完成的任务。

安全与使用说明：

| 环境变量 | 作用 |
|---|---|
| `DPW_TOKEN` | 访问令牌；设置后所有 `/api` 接口都要求 `Authorization: Bearer <令牌>`，**多人部署必须设置** |
| `DPW_ALLOW_LOCAL_PATH` | 设为 `1` 才允许以服务器上的任意目录作为构建上下文；默认只允许 `DPW_DATA_DIR` 内的路径 |
| `DPW_DATA_DIR` | 产物与上传 zip 的解压根目录，默认 `/data` |
| `DPW_MAX_UPLOAD_MB` | 单个 zip 上传上限，默认 512 |
| `DPW_MAX_UNZIP_MB` | zip 解压后总大小上限，默认 2048 |
| `DPW_MAX_ZIP_FILES` | zip 内文件数上限，默认 20000 |
| `DPW_MAX_CONCURRENT` | 同时进行的构建数上限，默认 2，超出的请求返回 429 |
| `DPW_SELF_CHECK` | 设为 `1` 才在构建后 `docker run` 自检；默认关闭（自检等于在构建机上运行该镜像） |
| `PORT` | 监听端口，默认 8000 |

- **zip 上传**：不想开放服务器路径时，直接在页面选择本地 `.zip` 上传，服务端自动解压（带 zip-slip 路径防护 + 体积/条目限额）后构建
- **生产服务器**：安装了 waitress 时自动使用多线程 WSGI 服务（`threads=8`），未安装则回退 Flask 内置服务器
- 未设置 `DPW_TOKEN` 时启动日志会打印明确警告

> ⚠️ **安全边界**：本服务挂载了 `docker.sock`，又能构建任意仓库/上传的代码，等价于把访问者的权限提升到宿主机 root。请只在内网或本机使用；对外提供服务前至少要做到：设置 `DPW_TOKEN`、不设 `DPW_ALLOW_LOCAL_PATH=1`、不关防火墙和反向代理鉴权。

---

## 🛠️ 从源码构建

```bash
git clone https://github.com/y50008/docker-pack.git
cd docker-pack

# 直接运行（开发用）
python pack_gui.py

# 运行测试（不依赖 docker，纯逻辑回归；GitHub Actions 会在
# ubuntu / windows 双平台自动执行）
pip install pytest
python -m pytest tests/ -v

# 打包成 exe（需 Python 3.10+）
pip install pyinstaller
# 单文件版（启动稍慢、易被杀毒软件误报）
pyinstaller --onefile --windowed --name DockerPack --collect-all tkinter pack_gui.py
# 目录版（推荐：启动更快、误报更少，把整个 dist/DockerPack 目录分发即可）
pyinstaller --onedir --windowed --name DockerPack --collect-all tkinter pack_gui.py
```

> ⚠️ `--collect-all tkinter` 必须带上，否则 exe 会因缺少 Tcl/Tk 脚本库报 `No module named 'tkinter'`。
> 推荐用完整版 Python 打包（非精简发行版），确保 tkinter 脚本文件齐全。
> 单文件 `--onefile` 启动慢且更容易触发杀软误报，正式分发建议用 `--onedir` 目录版（或对 exe 做代码签名）。

---

## 📁 项目结构

```
docker-pack/
├── pack_gui.py      # tkinter GUI 主程序（exe 版界面）
├── core.py          # 核心逻辑：类型检测、Dockerfile 生成、构建/自检/compose/推送/校验/取消
├── web_app.py       # Web 版后端（Flask API + 令牌鉴权 + zip 上传，复用 core.py）
├── templates/
│   └── index.html   # Web 版前端页面（也可放 <类型>.dockerfile 自定义模板）
├── web/
│   ├── Dockerfile   # Web 版自身镜像
│   └── requirements.txt
├── tests/
│   ├── conftest.py  # pytest 路径配置
│   └── test_core.py # 纯逻辑回归测试（156 项，不依赖 docker）
├── .github/
│   └── workflows/
│       └── ci.yml   # GitHub Actions：Windows / Ubuntu 双平台跑 pytest
├── docs/
│   └── screenshot.png
├── README.md
└── dist/
    └── DockerPack.exe   # 双击即用的可执行程序
```

---

## 📝 License

本项目仅供学习交流使用，转载请注明出处。

作者：**y50008**
