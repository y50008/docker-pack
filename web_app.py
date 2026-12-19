#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
web_app.py — Docker Pack Web 版 v2
复用 core.py 的打包逻辑，通过网页界面操作，功能与桌面版对齐。

安全相关环境变量：
    DPW_TOKEN             访问令牌；设置后所有 /api 接口都要求 Bearer 令牌（强烈建议设置）
    DPW_ALLOW_LOCAL_PATH  =1 时允许构建服务器上的任意目录；默认只允许 DPW_DATA_DIR 内的路径
    DPW_DATA_DIR          产物 / 上传 zip 的解压根目录（默认 /data）
    PORT                  监听端口（默认 8000）
    DPW_MAX_UPLOAD_MB     单个 zip 上传上限（MB，默认 512）
    DPW_MAX_UNZIP_MB      zip 解压后总大小上限（MB，默认 2048）
    DPW_MAX_ZIP_FILES     zip 内文件数上限（默认 20000）
    DPW_MAX_CONCURRENT    并发构建上限（默认 2）
    DPW_SELF_CHECK        =1 才在构建后 docker run 自检（默认关闭）

部署方式（推荐，挂载 docker.sock；在项目根目录构建）：
    docker build -f web/Dockerfile -t docker-pack-web .
    docker run -d -p 8000:8000 \
        -e DPW_TOKEN=你的访问令牌 \
        -v /var/run/docker.sock:/var/run/docker.sock \
        -v /data/docker-pack-web:/data \
        docker-pack-web

然后浏览器访问 http://服务器IP:8000
"""

import hmac
import json
import os
import shutil
import tempfile
import threading
import time
import uuid
import zipfile
from pathlib import Path
from functools import wraps

from flask import Flask, jsonify, request, send_file, render_template

import core

# 数据目录（产物 tar 的存放位置，建议挂载出来）
DATA_DIR = Path(os.environ.get("DPW_DATA_DIR", "/data"))
UPLOAD_DIR = DATA_DIR / "uploads"
DATA_DIR.mkdir(parents=True, exist_ok=True)
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

# 鉴权与路径白名单开关
AUTH_TOKEN = os.environ.get("DPW_TOKEN", "").strip()
ALLOW_LOCAL_PATH = os.environ.get("DPW_ALLOW_LOCAL_PATH", "") == "1"
MAX_JOBS = 50

# 资源与安全上限：Web 版是多人共用的入口，不能让它被一个大 zip 或一串并发构建拖死
MAX_ZIP_BYTES = int(os.environ.get("DPW_MAX_UPLOAD_MB", "512")) * 1024 * 1024
MAX_UNZIP_BYTES = int(os.environ.get("DPW_MAX_UNZIP_MB", "2048")) * 1024 * 1024
MAX_ZIP_MEMBERS = int(os.environ.get("DPW_MAX_ZIP_FILES", "20000"))
MAX_CONCURRENT_BUILDS = max(1, int(os.environ.get("DPW_MAX_CONCURRENT", "2")))
BUILD_SLOTS = threading.Semaphore(MAX_CONCURRENT_BUILDS)
# 构建后自检会在构建机上 docker run 刚打出来的镜像，等于执行仓库里的代码；
# Web 版默认关闭，确实需要时再设 DPW_SELF_CHECK=1
SELF_CHECK = os.environ.get("DPW_SELF_CHECK", "") == "1"

app = Flask(__name__)

# 任务表：job_id -> job dict。运行期在内存里，状态变化时落盘到 DATA_DIR/jobs.json，重启可恢复
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
JOBS_FILE = DATA_DIR / "jobs.json"
PERSIST_LOG_LINES = 200     # 落盘时每个任务只保留最后这么多行日志，避免 jobs.json 无限膨胀


def _job_snapshot(j: dict) -> dict:
    return {
        "status": j.get("status"),
        "progress": j.get("progress", 0.0),
        "message": j.get("message", ""),
        "tar": j.get("tar"),
        "tars": j.get("tars") or [],
        "compose": j.get("compose"),
        "error": j.get("error"),
        "logs": (j.get("logs") or [])[-PERSIST_LOG_LINES:],
    }


def persist_jobs() -> None:
    """把任务表原子写入 jobs.json（先写临时文件再 os.replace），失败不影响构建主流程。"""
    with JOBS_LOCK:
        data = {jid: _job_snapshot(j) for jid, j in JOBS.items()}
    try:
        tmp = JOBS_FILE.with_name(JOBS_FILE.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, JOBS_FILE)
    except OSError as e:
        print(f"[warn] 任务表写入失败: {e}")


def load_jobs() -> None:
    """启动时恢复上次的任务记录。上次还是 running/pending 的任务视为被重启中断，标成 error。"""
    if not JOBS_FILE.is_file():
        return
    try:
        data = json.loads(JOBS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    with JOBS_LOCK:
        for jid, j in data.items():
            if not isinstance(j, dict):
                continue
            if j.get("status") in ("running", "pending"):
                j["status"] = "error"
                j["error"] = "服务重启，任务已中断（重新提交即可）"
                j["message"] = "已中断"
            j.setdefault("logs", [])
            j.setdefault("progress", 0.0)
            j.setdefault("message", "")
            j.setdefault("cancel", False)
            j.setdefault("tars", [])
            JOBS[jid] = j


def require_token(fn):
    """访问令牌鉴权：默认只认 Authorization: Bearer <token>。

    ?token= 仅给浏览器直接下载用（allow_query=True），避免令牌散落在普通接口的 URL 和访问日志里。
    """
    allow_query = getattr(fn, "_allow_query_token", False)

    @wraps(fn)
    def wrapper(*a, **kw):
        if AUTH_TOKEN:
            auth = request.headers.get("Authorization", "")
            if hmac.compare_digest(auth, f"Bearer {AUTH_TOKEN}"):
                return fn(*a, **kw)
            if allow_query:
                token = request.args.get("token", "")
                if token and hmac.compare_digest(token, AUTH_TOKEN):
                    return fn(*a, **kw)
            return jsonify({"error": "unauthorized：访问令牌无效或缺失"}), 401
        return fn(*a, **kw)
    return wrapper


def allow_query_token(fn):
    """标记：这个接口允许用 ?token= 鉴权（只给下载链接用）。"""
    fn._allow_query_token = True
    return require_token(fn)


def new_job() -> str:
    job_id = uuid.uuid4().hex[:12]
    with JOBS_LOCK:
        # 任务表只保留最近 MAX_JOBS 个已结束任务，超出的连同产物文件一起清理
        done = [jid for jid, j in JOBS.items()
                if j["status"] in ("done", "error", "cancelled")]
        while len(JOBS) >= MAX_JOBS and done:
            old_id = done.pop(0)
            old = JOBS.pop(old_id, None)
            if old:
                for key in ("tar", "compose"):
                    p = old.get(key)
                    if p:
                        try:
                            Path(p).unlink(missing_ok=True)
                        except OSError:
                            pass
        JOBS[job_id] = {
            "status": "pending",        # pending / running / done / error / cancelled
            "logs": [],
            "progress": 0.0,
            "message": "等待开始...",
            "tar": None,
            "compose": None,
            "error": None,
            "cancel": False,
        }
    return job_id


def log_to(job_id: str, line: str):
    with JOBS_LOCK:
        j = JOBS.get(job_id)
        if j is not None:
            j["logs"].append(line)
            if len(j["logs"]) > 2000:
                j["logs"] = j["logs"][-2000:]


def progress_to(job_id: str, pct: float, msg: str):
    with JOBS_LOCK:
        j = JOBS.get(job_id)
        if j is not None:
            j["progress"] = round(pct, 3)
            j["message"] = msg


def build_worker(job_id: str, params: dict):
    log_to(job_id, "=== 任务已接收 ===")

    def should_cancel() -> bool:
        with JOBS_LOCK:
            return JOBS[job_id].get("cancel", False)

    try:
        source_type = params.get("source_type", "local")
        if source_type == "local":
            src = params.get("path", "")
            if not Path(src).is_dir():
                raise RuntimeError(f"本地目录不存在: {src}")
            source_dir = Path(src).resolve()
            log_to(job_id, f"[src] 本地目录: {source_dir}")
        else:
            url = params.get("url", "")
            if not core.is_git_url(url):
                raise RuntimeError("项目地址无效（需 https://... 或 git@...）")
            tmp = Path(tempfile.mkdtemp(prefix="dpw_src_"))
            try:
                source_dir = core.git_clone(
                    url, tmp, lambda s: log_to(job_id, s),
                    branch=params.get("branch", ""))
            except Exception as e:
                # git clone 的错误未经 core 翻译，这里补一层中文提示
                raise RuntimeError(core.friendly_error(str(e)))
            log_to(job_id, f"[src] 已克隆到: {source_dir}")

        name = params.get("name", "my-app").strip() or "my-app"
        tag = params.get("tag", "latest").strip() or "latest"
        try:
            port = int(params.get("port", 8080))
        except (TypeError, ValueError):
            raise RuntimeError("端口必须是数字")
        platforms = params.get("platforms") or ["linux/amd64"]
        if not platforms:
            platforms = ["linux/amd64"]

        build_args = params.get("build_args") or {}
        subdir = params.get("subdir", "")
        compress = bool(params.get("compress", False))

        out_tar = DATA_DIR / f"{name.replace('/', '_')}_{tag}_{job_id}.tar"
        if out_tar.exists():
            out_tar.unlink()

        with JOBS_LOCK:
            JOBS[job_id]["status"] = "running"
        persist_jobs()

        final_tars = core.build_and_export(
            source_dir=source_dir,
            image_name=name,
            tag=tag,
            port=port,
            platforms=platforms,
            output_tar=out_tar,
            log=lambda s: log_to(job_id, s),
            progress=lambda p, m: progress_to(job_id, p, m),
            push_registry=params.get("registry", ""),
            push=bool(params.get("push", False)),
            build_args=build_args,
            subdir=subdir,
            compress=compress,
            should_cancel=should_cancel,
            self_check=SELF_CHECK,
        )
        # 多架构会逐平台导出多个 tar；单架构就是一个元素的列表
        final_tar = final_tars[0]

        # 可选：生成 docker-compose.yml
        compose_path = None
        if params.get("gen_compose"):
            compose_text = core.generate_compose(
                name, tag, port,
                include_mysql=bool(params.get("compose_mysql")),
                include_redis=bool(params.get("compose_redis")),
                db_password=params.get("db_password") or "change-me",
            )
            base = final_tar.name
            if base.endswith(".tar.gz"):
                base = base[:-len(".tar.gz")]
            else:
                base = final_tar.stem
            compose_path = final_tar.with_name(base + ".compose.yml")
            compose_path.write_text(compose_text, encoding="utf-8", newline="\n")
            log_to(job_id, f"[compose] 已生成 {compose_path}")

        with JOBS_LOCK:
            j = JOBS[job_id]
            j["status"] = "done"
            j["tar"] = str(final_tar)
            j["tars"] = [str(p) for p in final_tars]
            j["compose"] = str(compose_path) if compose_path else None
            j["message"] = "构建完成"
        persist_jobs()
        log_to(job_id, f"=== 完成：{final_tar} ===")
    except core.BuildCancelled:
        log_to(job_id, "[cancel] 构建已取消")
        with JOBS_LOCK:
            j = JOBS.get(job_id)
            if j:
                j["status"] = "cancelled"
                j["message"] = "已取消"
        persist_jobs()
    except Exception as e:
        log_to(job_id, f"[ERROR] {e}")
        with JOBS_LOCK:
            j = JOBS.get(job_id)
            if j:
                j["status"] = "error"
                j["error"] = str(e)
                j["message"] = "构建失败"
        persist_jobs()
    finally:
        BUILD_SLOTS.release()


# ---------- 页面 ----------

@app.route("/")
def index():
    return render_template("index.html")


# ---------- API ----------

@app.route("/api/upload", methods=["POST"])
@require_token
def api_upload():
    """接收 zip 源码包，解压到上传目录，返回服务器路径供构建使用。

    限额（防 zip 炸弹 / 打满磁盘）：单包大小、解压后总大小、条目数都可配。
    """
    f = request.files.get("file")
    if not f or not f.filename or not f.filename.lower().endswith(".zip"):
        return jsonify({"error": "请上传 .zip 文件"}), 400
    dest = Path(tempfile.mkdtemp(prefix="dpw_upload_", dir=UPLOAD_DIR))
    zip_path = dest / "src.zip"

    # 边写边计数，超过上限立刻停，不把整个文件落到磁盘上再说
    written = 0
    with open(zip_path, "wb") as out:
        while True:
            chunk = f.stream.read(1024 * 1024)
            if not chunk:
                break
            written += len(chunk)
            if written > MAX_ZIP_BYTES:
                out.close()
                shutil.rmtree(dest, ignore_errors=True)
                return jsonify({"error": f"zip 超过上限 {MAX_ZIP_BYTES // (1024 * 1024)} MB"}), 413
            out.write(chunk)

    try:
        with zipfile.ZipFile(zip_path) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ZIP_MEMBERS:
                shutil.rmtree(dest, ignore_errors=True)
                return jsonify({"error": f"zip 内文件数超过上限 {MAX_ZIP_MEMBERS}"}), 400
            total = sum(i.file_size for i in infos)
            if total > MAX_UNZIP_BYTES:
                shutil.rmtree(dest, ignore_errors=True)
                return jsonify({"error": f"zip 解压后超过上限 {MAX_UNZIP_BYTES // (1024 * 1024)} MB"}), 400
            # zip-slip 防护：用真实路径判断，不能用字符串前缀（/data-evil 会骗过 /data）
            for info in infos:
                target = (dest / info.filename).resolve()
                if not core.path_inside(target, dest):
                    shutil.rmtree(dest, ignore_errors=True)
                    return jsonify({"error": "zip 内包含非法路径，已拒绝解压"}), 400
            zf.extractall(dest)
    except zipfile.BadZipFile:
        shutil.rmtree(dest, ignore_errors=True)
        return jsonify({"error": "zip 文件损坏"}), 400
    zip_path.unlink(missing_ok=True)
    # 常见 zip 只有一个顶层文件夹（macOS 还会带 __MACOSX）：直接把它当项目根，省得用户再填一层子目录
    entries = [p for p in dest.iterdir() if p.name != "__MACOSX"]
    if len(entries) == 1 and entries[0].is_dir():
        dest = entries[0]
    return jsonify({"path": str(dest), "subdirs": core.find_monorepo_subdirs(dest)})


@app.route("/api/preview", methods=["POST"])
@require_token
def api_preview():
    """只生成 Dockerfile 不构建，返回文本供前端预览 / 编辑 / 另存为模板。"""
    data = request.get_json(force=True, silent=True) or {}
    src = Path(data.get("path", "")).expanduser()
    if not src.is_dir():
        return jsonify({"error": f"本地目录不存在: {src}"}), 400
    if not ALLOW_LOCAL_PATH and not core.path_inside(src, DATA_DIR):
        return jsonify({"error": "为安全起见，服务器路径模式仅允许产物目录内的路径"}), 400
    port = data.get("port", 8080)
    err = core.validate_port(port)
    if err:
        return jsonify({"error": err}), 400
    try:
        ptype, text, logs = core.preview_dockerfile(src, int(port), data.get("subdir", ""))
    except RuntimeError as e:
        return jsonify({"error": core.friendly_error(str(e))}), 400
    except Exception as e:  # 生成失败不应该 500 白屏，返回可读信息
        return jsonify({"error": f"生成 Dockerfile 失败: {e}"}), 400
    return jsonify({"type": ptype, "dockerfile": text, "logs": logs,
                    "subdirs": core.find_monorepo_subdirs(src)})


@app.route("/api/template", methods=["POST"])
@require_token
def api_template():
    """把预览里改好的 Dockerfile 另存为自定义模板（覆盖内置模板），或重置回内置模板。"""
    data = request.get_json(force=True, silent=True) or {}
    ptype = data.get("type", "")
    if data.get("action") == "reset":
        return jsonify({"ok": True, "removed": core.remove_template_override(ptype)})
    try:
        fp = core.save_template_override(ptype, data.get("content", ""))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, "path": str(fp)})


@app.route("/api/build", methods=["POST"])
@require_token
def api_build():
    data = request.get_json(force=True)

    # 源码来源校验 + 路径白名单
    source_type = data.get("source_type", "local")
    if source_type == "local":
        src = Path(data.get("path", "")).expanduser()
        if not src.is_dir():
            return jsonify({"error": f"本地目录不存在: {src}"}), 400
        if not ALLOW_LOCAL_PATH and not core.path_inside(src, DATA_DIR):
            return jsonify({"error": "为安全起见，服务器路径模式仅允许产物目录内的路径；"
                                      "请使用 zip 上传，或设置环境变量 DPW_ALLOW_LOCAL_PATH=1"}), 400
    else:
        if not core.is_git_url(data.get("url", "")):
            return jsonify({"error": "项目地址无效（需 https://... 或 git@...）"}), 400

    # 输入校验
    name = (data.get("name") or "my-app").strip()
    tag = (data.get("tag") or "latest").strip()
    err = (core.validate_image_name(name)
           or core.validate_tag(tag)
           or core.validate_port(data.get("port", 8080)))
    if err:
        return jsonify({"error": err}), 400

    # 构建参数：前端可传对象，也可传 KEY=VALUE 文本
    ba = data.get("build_args")
    if isinstance(ba, str):
        ba, ba_err = core.validate_build_args(ba)
        if ba_err:
            return jsonify({"error": ba_err}), 400
        data["build_args"] = ba
    elif ba is None:
        data["build_args"] = {}

    # 并发上限：构建是重活（多架构更狠），同时跑几个由 DPW_MAX_CONCURRENT 控制
    if not BUILD_SLOTS.acquire(blocking=False):
        return jsonify({"error": f"当前已有 {MAX_CONCURRENT_BUILDS} 个构建在进行中，请稍后再试"}), 429

    job_id = new_job()
    persist_jobs()
    t = threading.Thread(target=build_worker, args=(job_id, data), daemon=True)
    try:
        t.start()
    except Exception:
        BUILD_SLOTS.release()
        raise
    return jsonify({"job_id": job_id})


@app.route("/api/cancel/<job_id>", methods=["POST"])
@require_token
def api_cancel(job_id: str):
    with JOBS_LOCK:
        j = JOBS.get(job_id)
        if j is None:
            return jsonify({"error": "job not found"}), 404
        j["cancel"] = True
    return jsonify({"ok": True})


@app.route("/api/status/<job_id>")
@require_token
def api_status(job_id: str):
    with JOBS_LOCK:
        j = JOBS.get(job_id)
        if j is None:
            return jsonify({"error": "job not found"}), 404
        return jsonify({
            "status": j["status"],
            "logs": j["logs"][-200:],          # 最近 200 行
            "progress": j["progress"],
            "message": j["message"],
            "error": j["error"],
            "has_tar": j["tar"] is not None,
            "tar_files": [Path(p).name for p in (j.get("tars") or ([j["tar"]] if j.get("tar") else []))],
            "has_compose": j.get("compose") is not None,
        })


@app.route("/api/download/<job_id>")
@allow_query_token
def api_download(job_id: str):
    """下载产物。多架构会有多个 tar，用 ?index=N 选第 N 个（默认 0）。"""
    try:
        idx = int(request.args.get("index", 0))
    except ValueError:
        idx = 0
    with JOBS_LOCK:
        j = JOBS.get(job_id)
        if j is None:
            return jsonify({"error": "文件不存在或未完成"}), 404
        files = j.get("tars") or ([j["tar"]] if j.get("tar") else [])
        if not files or idx < 0 or idx >= len(files) or not Path(files[idx]).exists():
            return jsonify({"error": "文件不存在或未完成"}), 404
        tar_path = files[idx]
    return send_file(tar_path, as_attachment=True,
                     download_name=Path(tar_path).name)


@app.route("/api/download-compose/<job_id>")
@allow_query_token
def api_download_compose(job_id: str):
    with JOBS_LOCK:
        j = JOBS.get(job_id)
        if j is None or not j.get("compose") or not Path(j["compose"]).exists():
            return jsonify({"error": "文件不存在或未完成"}), 404
        compose_path = j["compose"]
    return send_file(compose_path, as_attachment=True,
                     download_name="docker-compose.yml")


@app.route("/api/health")
def api_health():
    docker_ok = shutil.which("docker") is not None
    return jsonify({"ok": True, "docker_available": docker_ok,
                    "auth_enabled": bool(AUTH_TOKEN)})


load_jobs()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    print(f"Docker Pack Web 已启动: http://0.0.0.0:{port}")
    print(f"产物目录: {DATA_DIR}")
    if AUTH_TOKEN:
        print("已启用访问令牌鉴权（DPW_TOKEN）")
    else:
        print("警告：未设置 DPW_TOKEN，任何能访问本端口的人都能构建镜像！")
        print("      本服务挂载了 docker.sock，等价于把这些人的权限提到宿主机 root，务必只在内网/本机使用。")
    if ALLOW_LOCAL_PATH:
        print("警告：已开启 DPW_ALLOW_LOCAL_PATH=1，可构建服务器上任意目录，请确保已设置 DPW_TOKEN。")
    print(f"并发构建上限: {MAX_CONCURRENT_BUILDS}（DPW_MAX_CONCURRENT）")
    print(f"构建后自检: {'开启' if SELF_CHECK else '关闭'}（DPW_SELF_CHECK=1 可开启）")
    try:
        # 生产环境优先使用 waitress（多线程 WSGI 服务器），未安装则回退 Flask 内置服务器
        from waitress import serve
        serve(app, host="0.0.0.0", port=port, threads=8)
    except ImportError:
        app.run(host="0.0.0.0", port=port, threaded=True, debug=False)
