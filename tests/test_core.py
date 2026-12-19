# -*- coding: utf-8 -*-
"""core.py 的 pytest 回归测试套件（不依赖 docker，只验证纯逻辑）。

合并了原根目录 test_frameworks.py / test_frameworks2.py / test_upgrades.py /
test_p0_fixes.py 的全部检查，并新增 v1.4 功能的校验：
输入校验、错误中文化、自定义模板覆盖、产物自动清理。
"""
import os
import shutil
from pathlib import Path

import pytest

import core


# ---------- 辅助 ----------

def mkproj(root, **files):
    """在 root 下按 {相对路径: 内容} 造一个临时项目。"""
    for name, content in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return root


# ---------- 一、项目类型识别 ----------

@pytest.mark.parametrize("files,expected", [
    ({"package.json": "{}", "next.config.js": "module.exports={}", "src/index.js": "x"},
     core.ProjectType.NEXTJS),
    ({"manage.py": "x", "requirements.txt": "django", "app/wsgi.py": "x"},
     core.ProjectType.DJANGO),
    ({"requirements.txt": "fastapi\nuvicorn", "main.py": "app = FastAPI()"},
     core.ProjectType.FASTAPI),
    ({"pom.xml": "<project>spring-boot-starter-parent</project>",
      "src/main/java/A.java": "x"},
     core.ProjectType.SPRING_BOOT),
    ({"requirements.txt": "flask", "app.py": "x"}, core.ProjectType.PYTHON),
    ({"pom.xml": "<project>maven</project>"}, core.ProjectType.MAVEN),
    ({"package.json": "{}", "index.js": "x"}, core.ProjectType.NODE),
    ({"Dockerfile": "FROM alpine"}, core.ProjectType.CUSTOM),
    ({"vite.config.ts": "{}"}, core.ProjectType.VITE),
    ({"vue.config.js": "{}"}, core.ProjectType.VITE),
    ({"svelte.config.js": "{}"}, core.ProjectType.VITE),
    ({"deno.json": "{}"}, core.ProjectType.DENO),
    ({"mix.exs": "x"}, core.ProjectType.ELIXIR),
    ({"stack.yaml": "x"}, core.ProjectType.HASKELL),
    ({"package.yaml": "x"}, core.ProjectType.HASKELL),
    ({"Project.toml": "x"}, core.ProjectType.JULIA),
    ({"Package.swift": "x"}, core.ProjectType.SWIFT),
])
def test_detect_project_type(tmp_path, files, expected):
    mkproj(tmp_path, **files)
    assert core.detect_project_type(tmp_path) == expected


def test_detect_priority(tmp_path):
    """专项框架识别优先级回归。"""
    # next.config 必须先于 package.json
    mkproj(tmp_path, **{"package.json": "{}", "next.config.js": "x"})
    assert core.detect_project_type(tmp_path) == core.ProjectType.NEXTJS
    # 普通 node 项目不被 Vite 误判
    for f in list(tmp_path.glob("*")):
        f.unlink()
    (tmp_path / "package.json").write_text("{}")
    assert core.detect_project_type(tmp_path) == core.ProjectType.NODE


# ---------- 二、模板生成与入口替换 ----------

def test_new_types_dockerfile_generated(tmp_path):
    """新增专项类型都能生成含 FROM 的 Dockerfile 和 .dockerignore。"""
    cases = [
        (core.ProjectType.VITE, "vite.config.ts", "package.json"),
        (core.ProjectType.DENO, "deno.json", "main.ts"),
        (core.ProjectType.ELIXIR, "mix.exs", None),
        (core.ProjectType.HASKELL, "stack.yaml", None),
        (core.ProjectType.JULIA, "Project.toml", None),
        (core.ProjectType.SWIFT, "Package.swift", None),
    ]
    for ptype, marker, extra in cases:
        d = tmp_path / ptype
        d.mkdir()
        files = {marker: "x"}
        if extra:
            files[extra] = "x"
        mkproj(d, **files)
        core.prepare_dockerfile(d, ptype, 8080)
        df = (d / "Dockerfile").read_text(encoding="utf-8")
        assert "FROM" in df
        assert (d / ".dockerignore").exists()


def test_deno_entry_replaced(tmp_path):
    mkproj(tmp_path, **{"deno.json": "{}", "server.ts": "x"})
    core.prepare_dockerfile(tmp_path, core.ProjectType.DENO, 8080)
    assert '"server.ts"' in (tmp_path / "Dockerfile").read_text(encoding="utf-8")


def test_django_wsgi_module_resolved(tmp_path):
    mkproj(tmp_path, **{"manage.py": "x", "myproject/wsgi.py": "x",
                        "requirements.txt": "django"})
    core.prepare_dockerfile(tmp_path, core.ProjectType.DJANGO, 8000)
    content = (tmp_path / "Dockerfile").read_text(encoding="utf-8")
    assert "myproject.wsgi" in content
    assert "gunicorn" in content


def test_buildkit_cache_mounts_present():
    """各语言模板保留 BuildKit 缓存挂载（国内加速）。"""
    # v1.8：Node 系的 npm 安装段改成 {node_install} 占位（按包管理器渲染），缓存挂载在渲染结果里查
    assert "--mount=type=cache,target=/root/.npm" in core._NPM_INSTALL_RUN
    assert "--mount=type=cache,target=/root/.npm" in core._PNPM_INSTALL_RUN
    assert "--mount=type=cache,target=/root/.npm" in core._YARN_INSTALL_RUN
    assert "--mount=type=cache,target=/root/.cache/pip" in core.DOCKERFILES[core.ProjectType.PYTHON]
    assert "--mount=type=cache,target=/root/.m2" in core.DOCKERFILES[core.ProjectType.MAVEN]
    assert "--mount=type=cache,target=/root/.gradle" in core.DOCKERFILES[core.ProjectType.GRADLE]
    assert "--mount=type=cache,target=/go/pkg/mod" in core.DOCKERFILES[core.ProjectType.GO]


# ---------- 三、P0 修复回归 ----------

def test_flutter_template_valid(tmp_path):
    mkproj(tmp_path, **{"pubspec.yaml": "name: demo"})
    core.prepare_dockerfile(tmp_path, core.ProjectType.FLUTTER, 8080)
    df = (tmp_path / "Dockerfile").read_text(encoding="utf-8")
    first = next(l for l in df.splitlines() if l.strip() and not l.strip().startswith("#"))
    assert first.startswith("FROM")
    assert not any(l.startswith("--") for l in df.splitlines())
    assert "COPY pubspec.* ./" in df


def test_rust_template_braces_and_wildcard(tmp_path):
    mkproj(tmp_path, **{"Cargo.toml": "[package]\nname='x'"})
    core.prepare_dockerfile(tmp_path, core.ProjectType.RUST, 8080)
    df = (tmp_path / "Dockerfile").read_text(encoding="utf-8")
    # 旧版 str.format 会被 fn main() {} 的花括号炸掉，replace 渲染则安全
    assert "FROM" in df
    assert "COPY Cargo.* ./" in df
    assert "fn main() {}" in df


@pytest.mark.parametrize("extra,ptype", [
    ({"package.json": "{}"}, core.ProjectType.NODE),
    ({"package.json": "{}", "next.config.js": "module.exports={}"}, core.ProjectType.NEXTJS),
])
def test_node_runner_prunes_dev_deps(tmp_path, extra, ptype):
    """运行阶段不再二次 npm ci 再覆盖 node_modules（旧模板裁剪等于白做），改成构建阶段 prune 一次。"""
    mkproj(tmp_path, **extra)
    core.prepare_dockerfile(tmp_path, ptype, 8080)
    df = (tmp_path / "Dockerfile").read_text(encoding="utf-8")
    assert "npm prune --omit=dev" in df
    assert "COPY --from=builder /app/node_modules" not in df
    # v1.7：有 lockfile 就严格 npm ci，不再用 || npm install 掩盖 lockfile 与 package.json 不一致
    assert "(npm ci || npm install)" not in df
    assert "if [ -f package-lock.json ]; then npm ci;" in df
    assert "else" in df and "npm install" in df  # 没有 lockfile 时才回退 npm install


@pytest.mark.parametrize("marker,ptype,needle", [
    ("go.mod", core.ProjectType.GO, "COPY go.* ./"),
    ("Gemfile", core.ProjectType.RUBY, "COPY Gemfile* ./"),
    ("composer.json", core.ProjectType.PHP, "COPY composer.* ./"),
])
def test_lockfile_wildcard_copy(tmp_path, marker, ptype, needle):
    mkproj(tmp_path, **{marker: "x"})
    core.prepare_dockerfile(tmp_path, ptype, 8080)
    assert needle in (tmp_path / "Dockerfile").read_text(encoding="utf-8")


def test_python_pyproject_whole_build(tmp_path):
    """无 requirements.txt 的 pyproject 项目切换为整包构建模式。"""
    mkproj(tmp_path, **{"pyproject.toml": "[project]\nname='x'", "main.py": "print(1)"})
    core.prepare_dockerfile(tmp_path, core.ProjectType.PYTHON, 8080)
    df = (tmp_path / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY requirements.txt" not in df
    assert "pip wheel --no-cache-dir --wheel-dir /wheels ." in df


def test_python_requirements_keeps_cache(tmp_path):
    """有 requirements.txt 的项目保持依赖缓存优化模板。"""
    mkproj(tmp_path, **{"requirements.txt": "flask", "app.py": "print(1)"})
    core.prepare_dockerfile(tmp_path, core.ProjectType.PYTHON, 8080)
    df = (tmp_path / "Dockerfile").read_text(encoding="utf-8")
    assert "pip wheel --no-cache-dir --wheel-dir /wheels -r requirements.txt" in df


def test_vite_nginx_user_port(tmp_path):
    mkproj(tmp_path, **{"vite.config.ts": "export default {}"})
    core.prepare_dockerfile(tmp_path, core.ProjectType.VITE, 9090)
    df = (tmp_path / "Dockerfile").read_text(encoding="utf-8")
    assert "listen 9090;" in df
    assert "EXPOSE 9090" in df


def test_compose_no_duplicate_keys():
    text = core.generate_compose("my-app", "v1", 8080, include_mysql=True, include_redis=True)
    # 按行首两空格的服务定义切分（"      mysql:" 也含 "  mysql:"，直接 split 会在 depends_on 处截断）
    app_part = text.split("\n  mysql:")[0] if "\n  mysql:" in text else text
    assert app_part.count("    environment:") == 1
    assert app_part.count("    depends_on:") == 1
    # v1.7：depends_on 改为等 DB 健康检查通过（原来只保证启动顺序，应用常在 DB 就绪前崩溃）
    assert "      mysql:" in app_part
    assert "      redis:" in app_part
    assert app_part.count("condition: service_healthy") == 2
    assert "DB_USER=root" in text


def test_build_copy_zero_pollution(tmp_path):
    """构建在临时副本中进行：源码目录零写入，用户 .dockerignore 保留。"""
    src = tmp_path / "src"
    mkproj(src, **{"index.js": "console.log(1)", ".dockerignore": "my-custom-rule",
                   "package.json": "{}"})
    bd = core._make_build_copy(src)
    try:
        core.prepare_dockerfile(bd, core.detect_project_type(bd), 8080)
        assert not (src / "Dockerfile").exists()
        assert (src / ".dockerignore").read_text(encoding="utf-8") == "my-custom-rule"
        # 用户自己的规则原样保留；v1.7 起会在副本末尾追加敏感文件排除项，源码目录不受影响
        bd_ign = (bd / ".dockerignore").read_text(encoding="utf-8")
        assert bd_ign.startswith("my-custom-rule")
        assert ".env" in bd_ign and ".git" in bd_ign
        assert (bd / "Dockerfile").exists()
    finally:
        # 清理 _make_build_copy 在系统临时目录创建的构建副本，避免测试残留
        shutil.rmtree(bd, ignore_errors=True)


# ---------- 四、compose 生成 ----------

def test_compose_basic():
    c = core.generate_compose("my-app", "v1.0", 8080)
    assert "image: my-app:v1.0" in c
    assert "8080:8080" in c
    # Compose v2 已废弃 version 字段
    assert "version:" not in c


def test_compose_mysql_redis():
    c = core.generate_compose("my-app", "v1.0", 8080,
                              include_mysql=True, include_redis=True, db_password="abc123")
    assert "mysql:8.0" in c
    assert "redis:7-alpine" in c
    assert "MYSQL_ROOT_PASSWORD=abc123" in c
    assert "depends_on" in c
    assert "mysql-data:" in c
    assert "redis-data:" in c


# ---------- 五、输入校验 ----------

@pytest.mark.parametrize("name,ok", [
    ("my-app", True),
    ("registry.example.com/ns/my-app", True),
    ("my_app", True),
    ("MyApp", False),            # 大写
    ("my app", False),           # 空格
    ("", False),                 # 空
    ("-leading-dash", False),    # 非法开头
])
def test_validate_image_name(name, ok):
    err = core.validate_image_name(name)
    assert (err == "") is ok


@pytest.mark.parametrize("tag,ok", [
    ("latest", True),
    ("v1.0.0", True),
    ("v1_0", True),
    ("", False),
    ("-bad", False),
    (".bad", False),
])
def test_validate_tag(tag, ok):
    err = core.validate_tag(tag)
    assert (err == "") is ok


@pytest.mark.parametrize("port,ok", [
    ("8080", True),
    ("443", True),
    ("1", True),
    ("65535", True),
    ("abc", False),
    ("0", False),
    ("70000", False),
    ("", False),
])
def test_validate_port(port, ok):
    err = core.validate_port(port)
    assert (err == "") is ok


def test_validate_build_args_ok():
    args, err = core.validate_build_args("A=1\nB=2\n# 注释\n\n")
    assert err == ""
    assert args == {"A": "1", "B": "2"}


def test_validate_build_args_empty():
    args, err = core.validate_build_args("")
    assert err == "" and args == {}


def test_validate_build_args_bad_line():
    args, err = core.validate_build_args("NO_EQUAL_SIGN")
    assert err and args == {}


# ---------- 六、错误中文化 ----------

@pytest.mark.parametrize("raw,needle", [
    ("error during connect: open //./pipe/docker_engine", "Docker Desktop"),
    ("Cannot connect to the Docker daemon at unix:///var/run/docker.sock", "Docker"),
    ("no space left on device", "磁盘"),
    ("port is already allocated", "端口被占用"),
    ("Head https://registry-1.docker.io/...: dial tcp: i/o timeout", "网络超时"),
    ("denied: requested access to the resource is denied", "docker login"),
    ("failed to solve: process \"/bin/sh -c xxx\" did not complete", "构建失败"),
])
def test_friendly_error_mapped(raw, needle):
    assert needle in core.friendly_error(raw)


def test_friendly_error_unknown_passthrough():
    raw = "some totally unknown and weird error xyz"
    assert core.friendly_error(raw) == raw


# ---------- 七、自定义模板覆盖 ----------

def test_template_override_via_env(monkeypatch, tmp_path):
    tpl_dir = tmp_path / "mytemplates"
    tpl_dir.mkdir()
    (tpl_dir / "nodejs.dockerfile").write_text(
        "FROM alpine:3.19\n# CUSTOM OVERRIDE\nEXPOSE {port}\n", encoding="utf-8")
    monkeypatch.setenv("DOCKER_PACK_TEMPLATES", str(tpl_dir))

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "package.json").write_text("{}", encoding="utf-8")
    core.prepare_dockerfile(proj, core.ProjectType.NODE, 9001)
    df = (proj / "Dockerfile").read_text(encoding="utf-8")
    assert "CUSTOM OVERRIDE" in df
    assert "FROM node:20-alpine" not in df  # 内置模板未被使用
    assert "EXPOSE 9001" in df


# ---------- 八、产物自动清理 ----------

def test_cleanup_old_outputs(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    for i in range(5):
        f = out / f"img{i}.tar"
        f.write_text("x")
        os.utime(f, (1000 + i, 1000 + i))
    gz = out / "img_gz.tar.gz"
    gz.write_text("x")
    os.utime(gz, (2000, 2000))

    core.cleanup_old_outputs(out, keep=3)
    assert sorted(p.name for p in out.glob("*.tar*")) == [
        "img3.tar", "img4.tar", "img_gz.tar.gz"]


def test_cleanup_old_outputs_missing_dir(tmp_path):
    # 目录不存在时静默返回，不抛异常
    core.cleanup_old_outputs(tmp_path / "nope", keep=2)


# ---------- 九、v1.5 修复回归 ----------

def test_static_listens_user_port(tmp_path):
    """静态站：nginx 默认监听 80，必须改成用户填的端口，否则 compose 的 port:port 打不通。"""
    mkproj(tmp_path, **{"index.html": "<h1>hi</h1>"})
    core.prepare_dockerfile(tmp_path, core.ProjectType.STATIC, 8088)
    df = (tmp_path / "Dockerfile").read_text(encoding="utf-8")
    assert "listen 8088;" in df
    assert "EXPOSE 8088" in df
    assert "try_files $uri $uri/ /index.html" in df


def test_php_docroot_and_port(tmp_path):
    """PHP：代码要落在 Apache 站点根目录 /var/www/html，且监听端口要跟 EXPOSE 一致。"""
    mkproj(tmp_path, **{"composer.json": "{}"})
    core.prepare_dockerfile(tmp_path, core.ProjectType.PHP, 8080)
    df = (tmp_path / "Dockerfile").read_text(encoding="utf-8")
    assert "WORKDIR /var/www/html" in df
    assert "COPY . ." in df
    assert "s/^Listen 80$/Listen 8080/" in df
    assert "EXPOSE 8080" in df


def test_gradle_plain_uses_build_not_bootjar(tmp_path):
    """普通 Gradle 项目没有 bootJar task，模板不能写死 bootJar。"""
    mkproj(tmp_path, **{"build.gradle": "plugins { id 'java' }",
                        "src/main/java/A.java": "class A {}"})
    assert core.detect_project_type(tmp_path) == core.ProjectType.GRADLE
    core.prepare_dockerfile(tmp_path, core.ProjectType.GRADLE, 8080)
    df = (tmp_path / "Dockerfile").read_text(encoding="utf-8")
    assert "gradle build -x test" in df
    assert "bootJar" not in df


def test_gradle_spring_boot_detected(tmp_path):
    mkproj(tmp_path, **{"build.gradle": "plugins { id 'org.springframework.boot' version '3.2.0' }"})
    assert core.detect_project_type(tmp_path) == core.ProjectType.SPRING_BOOT_GRADLE
    core.prepare_dockerfile(tmp_path, core.ProjectType.SPRING_BOOT_GRADLE, 8080)
    df = (tmp_path / "Dockerfile").read_text(encoding="utf-8")
    assert "gradle bootJar -x test" in df
    assert "USER spring" in df


def test_dotnet_assembly_from_csproj(tmp_path):
    """.NET：入口 dll 名取自 AssemblyName / csproj 文件名，不再写死 app.dll。"""
    mkproj(tmp_path, **{
        "src/Api/Api.csproj": "<Project><PropertyGroup><AssemblyName>MyApi</AssemblyName>"
                              "</PropertyGroup></Project>",
        "src/Api/Program.cs": "class P {}",
    })
    assert core.detect_project_type(tmp_path) == core.ProjectType.DOTNET
    core.prepare_dockerfile(tmp_path, core.ProjectType.DOTNET, 8080)
    df = (tmp_path / "Dockerfile").read_text(encoding="utf-8")
    assert 'dotnet restore "src/Api/Api.csproj"' in df
    assert '["dotnet", "MyApi.dll"]' in df
    assert "ASPNETCORE_URLS=http://+:8080" in df
    assert "{csproj}" not in df


def test_dotnet_csproj_stem_fallback(tmp_path):
    mkproj(tmp_path, **{"Demo.csproj": "<Project></Project>"})
    core.prepare_dockerfile(tmp_path, core.ProjectType.DOTNET, 8080)
    df = (tmp_path / "Dockerfile").read_text(encoding="utf-8")
    assert '["dotnet", "Demo.dll"]' in df


def test_rust_bin_name_from_cargo(tmp_path):
    """Rust 产物名来自 [[bin]] / [package] name，不是固定 app。"""
    mkproj(tmp_path, **{
        "Cargo.toml": "[package]\nname = \"demo\"\n\n[[bin]]\nname = \"cli\"\npath = \"src/main.rs\"\n",
        "src/main.rs": "fn main() {}",
    })
    core.prepare_dockerfile(tmp_path, core.ProjectType.RUST, 8080)
    df = (tmp_path / "Dockerfile").read_text(encoding="utf-8")
    assert "/app/target/release/cli" in df
    assert "{bin}" not in df


def test_rust_package_name_fallback(tmp_path):
    mkproj(tmp_path, **{"Cargo.toml": "[package]\nname = \"demo\"\n", "src/main.rs": "fn main() {}"})
    core.prepare_dockerfile(tmp_path, core.ProjectType.RUST, 8080)
    assert "/app/target/release/demo" in (tmp_path / "Dockerfile").read_text(encoding="utf-8")


def test_cpp_exe_name_from_cmake(tmp_path):
    mkproj(tmp_path, **{"CMakeLists.txt": "add_executable(myserver src/main.cpp)\n",
                        "src/main.cpp": "int main(){}"})
    core.prepare_dockerfile(tmp_path, core.ProjectType.CPP, 8080)
    df = (tmp_path / "Dockerfile").read_text(encoding="utf-8")
    assert "/app/build/myserver" in df
    assert "{exe}" not in df


def test_julia_entry_detected(tmp_path):
    mkproj(tmp_path, **{"Project.toml": "[deps]", "src/app.jl": "println(1)"})
    core.prepare_dockerfile(tmp_path, core.ProjectType.JULIA, 8080)
    df = (tmp_path / "Dockerfile").read_text(encoding="utf-8")
    assert '"src/app.jl"' in df
    # Manifest.toml 不一定存在，不能单独 COPY
    assert "COPY Project.toml Manifest.toml" not in df


def test_haskell_no_brittle_multi_copy(tmp_path):
    """Haskell：stack.yaml / package.yaml / *.cabal 三者缺一个，逐个 COPY 就会失败。"""
    mkproj(tmp_path, **{"stack.yaml": "resolver: lts-21.0"})
    core.prepare_dockerfile(tmp_path, core.ProjectType.HASKELL, 8080)
    df = (tmp_path / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY stack.yaml package.yaml *.cabal" not in df


def test_elixir_mix_copy_tolerant(tmp_path):
    """mix.lock 不一定会提交，COPY 要用通配符。"""
    mkproj(tmp_path, **{"mix.exs": "defmodule X do end"})
    core.prepare_dockerfile(tmp_path, core.ProjectType.ELIXIR, 8080)
    df = (tmp_path / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY mix.* ./" in df


def test_ruby_bundle_jobs_flag(tmp_path):
    """bundle install 的 jobs 参数必须带 --，否则会被当成包名。"""
    mkproj(tmp_path, **{"Gemfile": "source 'https://rubygems.org'"})
    core.prepare_dockerfile(tmp_path, core.ProjectType.RUBY, 8080)
    df = (tmp_path / "Dockerfile").read_text(encoding="utf-8")
    assert "bundle install --jobs=4 --retry=3" in df
    assert "bundle install jobs=4" not in df


def test_ruby_rack_app_uses_puma(tmp_path):
    """有 config.ru 的 Rack 应用不能 ruby app.rb 启动。"""
    mkproj(tmp_path, **{"Gemfile": "gem 'puma'", "config.ru": "run ->(env){[200,{},['ok']]}"})
    core.prepare_dockerfile(tmp_path, core.ProjectType.RUBY, 8080)
    df = (tmp_path / "Dockerfile").read_text(encoding="utf-8")
    assert "bundle\", \"exec\", \"puma\", \"-b\", \"tcp://0.0.0.0:8080" in df


def test_build_copy_keeps_committed_dist(tmp_path):
    """没有 build 脚本却带 dist/ 的项目，构建副本必须保留 dist，否则镜像里直接少文件。"""
    src = tmp_path / "src"
    mkproj(src, **{"package.json": '{"name":"demo","scripts":{"start":"node dist/index.js"}}',
                   "dist/index.js": "console.log(1)"})
    bd = core._make_build_copy(src)
    try:
        assert (bd / "dist" / "index.js").exists()
    finally:
        shutil.rmtree(bd, ignore_errors=True)


def test_build_copy_drops_built_dist(tmp_path):
    """有 build 脚本时 dist 仍按产物处理，不进构建上下文。"""
    src = tmp_path / "src"
    mkproj(src, **{"package.json": '{"name":"demo","scripts":{"build":"vite build"}}',
                   "dist/index.js": "console.log(1)"})
    bd = core._make_build_copy(src)
    try:
        assert not (bd / "dist").exists()
    finally:
        shutil.rmtree(bd, ignore_errors=True)


def test_build_copy_keeps_go_vendor(tmp_path):
    """go.mod + vendor/modules.txt = 依赖已 vendor 进仓库，不能剔掉。"""
    src = tmp_path / "src"
    mkproj(src, **{"go.mod": "module demo", "vendor/modules.txt": "x",
                   "vendor/github.com/x/y/y.go": "package y"})
    bd = core._make_build_copy(src)
    try:
        assert (bd / "vendor" / "modules.txt").exists()
    finally:
        shutil.rmtree(bd, ignore_errors=True)


def test_build_copy_keep_dirs_env(tmp_path, monkeypatch):
    """DOCKER_PACK_KEEP_DIRS 可以强制保留任意被默认排除的目录。"""
    src = tmp_path / "src"
    mkproj(src, **{"go.mod": "module demo", "build/keep.txt": "x"})
    monkeypatch.setenv("DOCKER_PACK_KEEP_DIRS", "build")
    bd = core._make_build_copy(src)
    try:
        assert (bd / "build" / "keep.txt").exists()
    finally:
        shutil.rmtree(bd, ignore_errors=True)


def test_path_inside(tmp_path):
    """路径包含判断不能用字符串前缀：/data-evil 不是 /data 的子目录。"""
    root = tmp_path / "data"
    root.mkdir()
    (root / "uploads").mkdir()
    assert core.path_inside(root / "uploads", root) is True
    assert core.path_inside(root, root) is True
    evil = tmp_path / "data-evil"
    evil.mkdir()
    assert core.path_inside(evil / "x.txt", root) is False
    assert core.path_inside(tmp_path / "datax", root) is False


# ---------- v1.6：.dockerignore 与保留目录、端口对齐、入口识别 ----------

def _gen(tmp_path, ptype, port=8080, **files):
    """造项目 → 生成 Dockerfile，返回 (Dockerfile 文本, .dockerignore 行列表)。"""
    mkproj(tmp_path, **files)
    core.prepare_dockerfile(tmp_path, ptype, port)
    dk = (tmp_path / "Dockerfile").read_text(encoding="utf-8")
    ign_p = tmp_path / ".dockerignore"
    ign = [l.strip() for l in ign_p.read_text(encoding="utf-8").splitlines()] if ign_p.exists() else []
    return dk, ign


def test_dockerignore_does_not_exclude_committed_dist(tmp_path):
    """保留 dist 时 .dockerignore 不能再写 dist，否则 Docker 先把上下文过滤掉，等于白留。"""
    dk, ign = _gen(tmp_path, core.ProjectType.NODE,
                   **{"package.json": '{"name":"demo","scripts":{"start":"node dist/index.js"}}',
                      "dist/index.js": "console.log(1)"})
    assert "dist" not in ign
    assert "CMD [\"node\", \"dist/index.js\"]" in dk


def test_dockerignore_excludes_built_dist(tmp_path):
    """有 build 脚本时 dist 是产物，仍然要被排除。"""
    _, ign = _gen(tmp_path, core.ProjectType.VITE,
                  **{"package.json": '{"name":"demo","scripts":{"build":"vite build"}}',
                     "dist/index.html": "x"})
    assert "dist" in ign


def test_dockerignore_does_not_exclude_go_vendor(tmp_path):
    _, ign = _gen(tmp_path, core.ProjectType.GO,
                  **{"go.mod": "module demo\n", "vendor/modules.txt": "x"})
    assert "vendor" not in ign


def test_flutter_nginx_listens_port(tmp_path):
    """Flutter 之前和静态站一样：nginx 只听 80 却 EXPOSE 自定义端口。"""
    dk, _ = _gen(tmp_path, core.ProjectType.FLUTTER, port=8081,
                 **{"pubspec.yaml": "name: demo"})
    assert "listen 8081;" in dk and "EXPOSE 8081" in dk


def test_next_sets_port_env(tmp_path):
    """next start 认 PORT，不设就固定 3000。"""
    dk, _ = _gen(tmp_path, core.ProjectType.NEXTJS, port=8081,
                 **{"package.json": '{"name":"d"}', "next.config.js": "module.exports={}"})
    assert "ENV PORT=8081" in dk


def test_spring_boot_aligns_server_port(tmp_path):
    dk, _ = _gen(tmp_path, core.ProjectType.SPRING_BOOT, port=8081,
                 **{"pom.xml": "<project>spring-boot-starter-parent</project>",
                    "src/main/java/A.java": "x"})
    assert "ENV SERVER_PORT=8081" in dk
    # 多模块项目源码在子目录，必须整包 COPY
    assert "COPY . ." in dk


def test_phoenix_sets_port_env(tmp_path):
    dk, _ = _gen(tmp_path, core.ProjectType.ELIXIR, port=8081, **{"mix.exs": "x"})
    assert "ENV PORT=8081" in dk


def test_go_builds_cmd_layout(tmp_path):
    """cmd/api/main.go 布局下 go build . 会编译错目标。"""
    dk, _ = _gen(tmp_path, core.ProjectType.GO,
                 **{"go.mod": "module demo\n", "cmd/api/main.go": "package main\nfunc main(){}"})
    assert "-o /app/server ./cmd/api" in dk


def test_go_root_layout_unchanged(tmp_path):
    dk, _ = _gen(tmp_path, core.ProjectType.GO,
                 **{"go.mod": "module demo\n", "main.go": "package main\nfunc main(){}"})
    assert "-o /app/server .\n" in dk


def test_fastapi_entry_from_app_package(tmp_path):
    """app/main.py 里定义 app 时，入口是 app.main:app 而不是 main:app。"""
    dk, _ = _gen(tmp_path, core.ProjectType.FASTAPI,
                 **{"requirements.txt": "fastapi\n",
                    "app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n"})
    assert "\"app.main:app\"" in dk


def test_fastapi_entry_default(tmp_path):
    dk, _ = _gen(tmp_path, core.ProjectType.FASTAPI,
                 **{"requirements.txt": "fastapi\n", "main.py": "app = FastAPI()"})
    assert "\"main:app\"" in dk


def test_swift_exec_name_from_package(tmp_path):
    dk, _ = _gen(tmp_path, core.ProjectType.SWIFT,
                 **{"Package.swift": 'Package(name:"x", products:[.executable(name:"MyTool", targets:["MyTool"])])'})
    assert ".build/release/MyTool" in dk and '"./MyTool"' in dk


def test_haskell_exec_name_from_package_yaml(tmp_path):
    dk, _ = _gen(tmp_path, core.ProjectType.HASKELL,
                 **{"package.yaml": "name: demo\nexecutables:\n  my-server:\n    main: Main.hs\n",
                    "stack.yaml": "resolver: lts-21"})
    assert 'CMD ["my-server"]' in dk


def test_haskell_exec_name_from_cabal(tmp_path):
    dk, _ = _gen(tmp_path, core.ProjectType.HASKELL,
                 **{"demo.cabal": "name: demo\nexecutable backend\n  main-is: Main.hs\n",
                    "stack.yaml": "resolver: lts-21"})
    assert 'CMD ["backend"]' in dk


def test_dotnet_prefers_exe_project(tmp_path):
    """多工程时优先 OutputType=Exe，不能随手挑到测试工程。"""
    dk, _ = _gen(tmp_path, core.ProjectType.DOTNET,
                 **{"src/Web/Web.csproj": "<Project><PropertyGroup><OutputType>Exe</OutputType></PropertyGroup></Project>",
                    "src/Web.Tests/Web.Tests.csproj": "<Project></Project>"})
    assert '"src/Web/Web.csproj"' in dk
    assert "Web.Tests" not in dk


def test_maven_prefers_jar_with_main_class(tmp_path):
    dk, _ = _gen(tmp_path, core.ProjectType.SPRING_BOOT,
                 **{"pom.xml": "<project/>", "src/main/java/A.java": "x"})
    assert "Main-Class" in dk and "ls -S" in dk


def test_gradle_picks_largest_jar(tmp_path):
    dk, _ = _gen(tmp_path, core.ProjectType.GRADLE,
                 **{"build.gradle": "plugins { id 'java' }"})
    assert "ls -S /app/libs/*.jar" in dk


def test_registries_are_build_args(tmp_path):
    """国内源要能用 --build-arg 覆盖，而不是写死在 RUN 里。"""
    node_dk, _ = _gen(tmp_path / "n", core.ProjectType.NODE, **{"package.json": '{"name":"d"}'})
    assert "ARG NPM_REGISTRY=" in node_dk and "npm config set registry $NPM_REGISTRY" in node_dk
    py_dk, _ = _gen(tmp_path / "p", core.ProjectType.PYTHON, **{"requirements.txt": "flask\n", "app.py": "x"})
    assert "ARG PIP_INDEX_URL=" in py_dk and "pip config set global.index-url $PIP_INDEX_URL" in py_dk


@pytest.mark.parametrize("ptype", [t for t in core.DOCKERFILES if t != core.ProjectType.CUSTOM])
def test_no_unresolved_placeholder(tmp_path, ptype):
    """任何内置模板渲染后都不许留下 {xxx} 占位符。"""
    core.prepare_dockerfile(tmp_path, ptype, 9090)
    dk = (tmp_path / "Dockerfile").read_text(encoding="utf-8")
    import re as _re
    left = _re.findall(r"\{[a-z_]+\}", dk)
    assert left == [], f"{ptype} 残留占位符 {left}"


# ---------- v1.7：非 root、健康检查、npm ci 严格模式、敏感文件防泄露、compose 就绪依赖 ----------

@pytest.mark.parametrize("ptype,files", [
    (core.ProjectType.NODE, {"package.json": "{}", "index.js": "x"}),
    (core.ProjectType.NEXTJS, {"package.json": "{}", "next.config.js": "module.exports={}"}),
    (core.ProjectType.PYTHON, {"requirements.txt": "flask\n", "app.py": "x"}),
    (core.ProjectType.FASTAPI, {"requirements.txt": "fastapi\n", "main.py": "app = FastAPI()"}),
    (core.ProjectType.DJANGO, {"manage.py": "x", "requirements.txt": "django\n", "app/wsgi.py": "x"}),
    (core.ProjectType.MAVEN, {"pom.xml": "<project/>"}),
    (core.ProjectType.GRADLE, {"build.gradle": "plugins { id 'java' }"}),
    (core.ProjectType.SPRING_BOOT, {"pom.xml": "<project>spring-boot</project>"}),
    (core.ProjectType.GO, {"go.mod": "module x\n", "main.go": "package main\nfunc main(){}"}),
    (core.ProjectType.RUST, {"Cargo.toml": '[package]\nname = "api"\n', "src/main.rs": "fn main(){}"}),
    (core.ProjectType.CPP, {"CMakeLists.txt": "add_executable(demo main.cpp)"}),
])
def test_runner_not_root(tmp_path, ptype, files):
    """Web/服务类模板运行阶段不能以 root 跑（Spring Boot 系此前已有，本轮补齐其余）。"""
    dk, _ = _gen(tmp_path, ptype, **files)
    assert "USER " in dk, f"{ptype} 缺少非 root 用户"
    # USER 必须出现在 CMD/ENTRYPOINT 之前，否则等于没切
    tail = dk.split("USER ")[-1]
    assert "CMD" in tail or "ENTRYPOINT" in tail


def test_static_php_keep_default_user(tmp_path):
    """nginx / Apache 需要绑定端口与写 pid，保持镜像默认用户，不硬塞 USER。"""
    dk, _ = _gen(tmp_path, core.ProjectType.STATIC, **{"index.html": "hi"})
    assert "USER " not in dk


def test_node_healthcheck_uses_node_not_curl(tmp_path):
    """node:alpine 没有 curl，健康检查必须用 node 自带的 net 模块。"""
    dk, _ = _gen(tmp_path, core.ProjectType.NODE, **{"package.json": "{}", "index.js": "x"})
    assert "HEALTHCHECK" in dk and "require('net').connect(8080" in dk
    assert "curl" not in dk


def test_python_healthcheck_uses_socket(tmp_path):
    dk, _ = _gen(tmp_path, core.ProjectType.FASTAPI,
                 **{"requirements.txt": "fastapi\n", "main.py": "app = FastAPI()"})
    assert "connect_ex(('127.0.0.1',8080))" in dk


def test_go_healthcheck_uses_busybox_nc(tmp_path):
    dk, _ = _gen(tmp_path, core.ProjectType.GO,
                 **{"go.mod": "module x\n", "main.go": "package main\nfunc main(){}"})
    assert "nc -z 127.0.0.1 8080" in dk


def test_no_healthcheck_where_tool_missing(tmp_path):
    """Julia / Swift 的 debian slim 镜像里没有 nc/curl，不硬加会失败的 HEALTHCHECK。"""
    for pt, files in ((core.ProjectType.JULIA, {"Project.toml": "x", "src/main.jl": "x"}),
                      (core.ProjectType.SWIFT, {"Package.swift": "x"})):
        d = tmp_path / pt
        dk, _ = _gen(d, pt, **files)
        assert "HEALTHCHECK" not in dk


def test_npm_ci_when_lockfile_present(tmp_path):
    dk, _ = _gen(tmp_path, core.ProjectType.NODE,
                 **{"package.json": "{}", "package-lock.json": "{}", "index.js": "x"})
    assert "if [ -f package-lock.json ]; then npm ci;" in dk
    assert "(npm ci || npm install)" not in dk


def test_node_entry_from_package_main(tmp_path):
    dk, _ = _gen(tmp_path, core.ProjectType.NODE,
                 **{"package.json": '{"main":"src/server.js"}', "src/server.js": "x"})
    assert 'CMD ["node", "src/server.js"]' in dk


def test_node_entry_dist_when_build_script(tmp_path):
    dk, _ = _gen(tmp_path, core.ProjectType.NODE,
                 **{"package.json": '{"scripts":{"build":"tsc"}}', "tsconfig.json": "{}"})
    assert 'CMD ["node", "dist/index.js"]' in dk


def test_node_entry_existing_file(tmp_path):
    dk, _ = _gen(tmp_path, core.ProjectType.NODE, **{"package.json": "{}", "server.js": "x"})
    assert 'CMD ["node", "server.js"]' in dk


def test_node_copy_chowned_for_node_user(tmp_path):
    """非 root 用户的文件必须 --chown，否则应用读自己目录都可能权限不足。"""
    dk, _ = _gen(tmp_path, core.ProjectType.NODE, **{"package.json": "{}", "index.js": "x"})
    assert "COPY --from=builder --chown=node:node /app ./" in dk


def test_existing_dockerignore_appends_sensitive(tmp_path):
    src = tmp_path / "src"
    mkproj(src, **{"index.js": "x", "package.json": "{}",
                   ".dockerignore": "node_modules\n"})
    core.prepare_dockerfile(src, core.ProjectType.NODE, 8080)
    text = (src / ".dockerignore").read_text(encoding="utf-8")
    assert text.startswith("node_modules")
    for rule in (".git", ".env", "*.pem", "*.key"):
        assert rule in text.splitlines()


def test_existing_dockerignore_not_duplicated(tmp_path):
    mkproj(tmp_path, **{"package.json": "{}", "index.js": "x",
                        ".dockerignore": ".git\n.env\n.env.*\n.ssh\nid_rsa\n*.pem\n*.key\n"})
    core.prepare_dockerfile(tmp_path, core.ProjectType.NODE, 8080)
    assert (tmp_path / ".dockerignore").read_text(encoding="utf-8").count(".git") == 1


def test_dockerignore_append_can_be_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCKER_PACK_DOCKERIGNORE_APPEND", "0")
    mkproj(tmp_path, **{"package.json": "{}", "index.js": "x", ".dockerignore": "node_modules\n"})
    core.prepare_dockerfile(tmp_path, core.ProjectType.NODE, 8080)
    assert (tmp_path / ".dockerignore").read_text(encoding="utf-8") == "node_modules\n"


def test_compose_waits_for_db_healthy():
    c = core.generate_compose("app", "v1", 8080, include_mysql=True, include_redis=True,
                              db_password="abc123")
    assert c.count("condition: service_healthy") == 2
    assert "mysqladmin" in c and "-pabc123" in c
    assert "redis-cli" in c
    # 生成的必须是合法 YAML
    yaml = pytest.importorskip("yaml")
    data = yaml.safe_load(c)
    assert data["services"]["app"]["depends_on"]["mysql"]["condition"] == "service_healthy"
    assert data["services"]["mysql"]["healthcheck"]["test"][-1] == "-pabc123"


# ---------- v1.8：包管理器模板 / 预览与模板覆盖 / monorepo / 多架构产物 ----------

def test_node_pm_detection_priority(tmp_path):
    (tmp_path / "package.json").write_text('{"packageManager":"pnpm@9.0.0"}', encoding="utf-8")
    assert core._node_pm(tmp_path) == "pnpm"           # packageManager 字段
    (tmp_path / "yarn.lock").write_text("", encoding="utf-8")
    assert core._node_pm(tmp_path) == "yarn"           # yarn.lock 胜过 packageManager
    (tmp_path / "pnpm-lock.yaml").write_text("", encoding="utf-8")
    assert core._node_pm(tmp_path) == "pnpm"           # pnpm-lock 最高


def test_pnpm_template_rendered(tmp_path):
    dk, _ = _gen(tmp_path, core.ProjectType.NODE,
                 **{"package.json": '{"scripts":{"start":"node index.js"}}',
                    "pnpm-lock.yaml": "lockfileVersion: '9.0'", "index.js": "x"})
    assert "corepack enable" in dk
    assert "pnpm install --frozen-lockfile" in dk
    assert "pnpm prune --prod" in dk
    assert "COPY package*.json pnpm-lock.yaml ./" in dk
    assert "RUN npm ci" not in dk
    assert "{" not in "".join(l for l in dk.splitlines() if l.startswith(("COPY", "RUN", "CMD")))


def test_yarn_template_rendered(tmp_path):
    dk, _ = _gen(tmp_path, core.ProjectType.NODE,
                 **{"package.json": '{"scripts":{"start":"node index.js"}}',
                    "yarn.lock": "", "index.js": "x"})
    assert "yarn install --immutable || yarn install --frozen-lockfile" in dk
    assert "yarn install --production" in dk
    assert "COPY package*.json yarn.lock ./" in dk
    assert "RUN npm ci" not in dk


def test_lock_files_only_include_existing(tmp_path):
    # packageManager 写 pnpm 但仓里没 pnpm-lock.yaml：COPY 不能引用不存在的文件，否则 COPY 直接失败
    files = core._node_lock_files(tmp_path, "pnpm")
    assert "pnpm-lock.yaml" not in files
    (tmp_path / "pnpm-lock.yaml").write_text("", encoding="utf-8")
    assert "pnpm-lock.yaml" in core._node_lock_files(tmp_path, "pnpm")


def test_preview_dockerfile_does_not_write_source(tmp_path):
    proj = mkproj(tmp_path / "proj", **{"package.json": '{"scripts":{"start":"node index.js"}}',
                                        "index.js": "x"})
    ptype, text, logs = core.preview_dockerfile(proj, 8080)
    assert ptype == "nodejs"
    assert text.startswith("FROM ") and 'CMD ["node", "index.js"]' in text
    assert logs and "[detect]" in logs[0]
    assert not (proj / "Dockerfile").exists() and not (proj / ".dockerignore").exists()


def test_preview_dockerfile_subdir(tmp_path):
    proj = mkproj(tmp_path / "mono",
                  **{"package.json": '{"workspaces":["packages/*"]}',
                     "packages/api/package.json": '{"scripts":{"start":"node server.js"}}',
                     "packages/api/server.js": "x"})
    ptype, text, _ = core.preview_dockerfile(proj, 3000, "packages/api")
    assert ptype == "nodejs" and 'CMD ["node", "server.js"]' in text
    with pytest.raises(RuntimeError):
        core.preview_dockerfile(proj, 3000, "packages/nope")


def test_template_override_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCKER_PACK_TEMPLATES", str(tmp_path / "tpl"))
    with pytest.raises(ValueError):
        core.save_template_override("no-such-type", "FROM alpine\n")
    with pytest.raises(ValueError):
        core.save_template_override("nodejs", "RUN echo hi\n")   # 没有 FROM
    proj = mkproj(tmp_path / "proj", **{"package.json": "{}", "index.js": "x"})
    fp = core.save_template_override("nodejs", "FROM node:20-alpine\nRUN echo CUSTOM-MARK\n")
    assert fp.exists() and fp.name == "nodejs.dockerfile"
    _, text, _ = core.preview_dockerfile(proj, 8080)
    assert "CUSTOM-MARK" in text
    assert core.remove_template_override("nodejs") is True
    assert core.remove_template_override("nodejs") is False
    _, text, _ = core.preview_dockerfile(proj, 8080)
    assert "CUSTOM-MARK" not in text and "FROM node" in text


def test_find_monorepo_subdirs(tmp_path):
    root = mkproj(tmp_path, **{
        "package.json": '{"workspaces":["packages/*"]}',
        "packages/api/package.json": "{}",
        "packages/web/package.json": "{}",
        "packages/web/next.config.js": "x",
        "services/go/go.mod": "module x",
        "node_modules/evil/package.json": "{}",
        ".hidden/package.json": "{}",
        "apps/desktop/App.csproj": "<Project/>",
    })
    assert core.find_monorepo_subdirs(root) == [
        "apps/desktop", "packages/api", "packages/web", "services/go"]


def test_report_image_size_logs_and_hint(monkeypatch):
    class R:
        returncode = 0
        stdout = "2147483648 14\n"
    monkeypatch.setattr(core.subprocess, "run", lambda *a, **k: R())
    logs = []
    core._report_image_size("app:v1", logs.append)
    assert any(l.startswith("[size] 镜像 app:v1: 2048.0 MB，14 层") for l in logs)
    assert any("[hint]" in l for l in logs)

    R.stdout = "104857600 5\n"
    logs2 = []
    core._report_image_size("app:v1", logs2.append)
    assert any("100.0 MB" in l for l in logs2) and not any("[hint]" in l for l in logs2)

    R.returncode = 1
    logs3 = []
    core._report_image_size("app:v1", logs3.append)   # 失败静默
    assert logs3 == []


def test_maybe_compress_and_cancel(tmp_path):
    p = tmp_path / "a.tar"; p.write_bytes(b"x" * 1000)
    assert core._maybe_compress(p, False, lambda s: None, None) == p
    out = core._maybe_compress(p, True, lambda s: None, None)
    assert out.name == "a.tar.gz" and out.exists() and not p.exists()
    p2 = tmp_path / "b.tar"; p2.write_bytes(b"x")
    with pytest.raises(core.BuildCancelled):
        core._maybe_compress(p2, True, lambda s: None, lambda: True)
    assert not (tmp_path / "b.tar.gz").exists() and p2.exists()


def _fake_docker(monkeypatch, calls):
    def fake_stream(cmd, cwd, log, progress, multi_arch, should_cancel=None, report_progress=True):
        calls.append(["stream", *cmd])
    def fake_save(cmd, out_path, log, should_cancel=None):
        calls.append(["save", *cmd]); Path(out_path).write_bytes(b"tar-data")
    monkeypatch.setattr(core, "docker_preflight", lambda: None)
    monkeypatch.setattr(core, "_run_streaming", fake_stream)
    monkeypatch.setattr(core, "_run_to_file", fake_save)
    monkeypatch.setattr(core, "_report_image_size", lambda tag, log: calls.append(["size", tag]))


def test_build_export_multi_arch_exports_per_platform_tar(tmp_path, monkeypatch):
    calls = []
    _fake_docker(monkeypatch, calls)
    proj = mkproj(tmp_path / "src", **{"package.json": '{"scripts":{"start":"node index.js"}}',
                                       "index.js": "x"})
    outs = core.build_and_export(
        proj, "app", "v1", 8080, ["linux/amd64", "linux/arm64"],
        tmp_path / "app_multi.tar", lambda s: None, lambda p, s: None, self_check=False)
    assert [Path(p).name for p in outs] == ["app_multi-linux-amd64.tar", "app_multi-linux-arm64.tar"]
    assert all(Path(p).exists() for p in outs)
    builds = [c for c in calls if c[0] == "stream"]
    assert len(builds) == 2
    assert builds[0][1:4] == ["docker", "buildx", "build"]
    assert builds[0][builds[0].index("--platform") + 1] == "linux/amd64"
    assert builds[1][builds[1].index("--platform") + 1] == "linux/arm64"
    assert "--load" in builds[0] and all("--output" not in c for c in builds)
    saves = [c for c in calls if c[0] == "save"]
    assert len(saves) == 2 and all(c[-1] == "app:v1" for c in saves)
    assert len([c for c in calls if c[0] == "size"]) == 2


def test_build_export_single_arch_returns_list_and_compresses(tmp_path, monkeypatch):
    calls = []
    _fake_docker(monkeypatch, calls)
    proj = mkproj(tmp_path / "src", **{"package.json": "{}", "index.js": "x"})
    outs = core.build_and_export(
        proj, "app", "v1", 8080, ["linux/amd64"],
        tmp_path / "app.tar", lambda s: None, lambda p, s: None, compress=True, self_check=False)
    assert len(outs) == 1 and Path(outs[0]).name == "app.tar.gz" and Path(outs[0]).exists()
    assert not (tmp_path / "app.tar").exists()
    builds = [c for c in calls if c[0] == "stream"]
    assert builds[0][1:3] == ["docker", "build"] and "--platform" in builds[0]
    assert not any("buildx" in c for c in builds[0])
