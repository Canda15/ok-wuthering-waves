"""生成已安装的 Windows 便携包，使用同一部署提交验收和发布。"""

import argparse
from contextlib import contextmanager
import hashlib
from importlib import metadata
import json
import os
import re
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import zipfile


ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "https://github.com/Canda15/nono-update.git"
ARCHIVE = "NoNo-win32-portable.zip"


def process_environment(command, env=None):
    if env is None:
        env = dict(os.environ, PYTHONUTF8="1")
    if str(command[0]).lower().endswith("nono.exe"):
        # 安装与包内验收只写隔离目录，在当前权限下运行，避免构建工具弹出 UAC 对话框。
        env = dict(env, __COMPAT_LAYER="RunAsInvoker")
        for key in ("VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH", "PIP_TARGET", "PIP_PREFIX"):
            env.pop(key, None)
    return env


def run(command, cwd, *, capture=False, timeout=1800, env=None):
    process = subprocess.run(command, cwd=cwd, check=True, capture_output=capture, timeout=timeout,
                             env=process_environment(command, env), encoding="utf-8", errors="replace",
                             creationflags=subprocess.CREATE_NO_WINDOW)
    return process.stdout.strip() if capture else None


def git(root, *arguments):
    # 打包会在源码树下创建多个独立仓库，残缺的子仓库不能回退到上级源码库。
    env = dict(os.environ, GIT_CEILING_DIRECTORIES=str(root.resolve().parent), PYTHONUTF8="1")
    return run(["git", "-c", "core.autocrlf=false", "-c", "core.longpaths=true",
                "-c", "user.name=NoNo", "-c", "user.email=build@users.noreply.github.com",
                *arguments], root, capture=True, env=env)


def bare_git(repository, *arguments):
    if (not (repository / "HEAD").is_file() or not (repository / "refs").is_dir()
            or not (repository / "objects").is_dir()):
        raise ValueError(f"便携包的裸仓库不完整：{repository}")
    option = "--git-dir=" + str(repository.resolve())
    if git(repository, option, "rev-parse", "--is-bare-repository") != "true":
        raise ValueError(f"便携更新目录不是裸仓库：{repository}")
    return git(repository, option, *arguments)


def source_git_state():
    git_dir = Path(git(ROOT, "rev-parse", "--absolute-git-dir"))
    return ((git_dir / "config").read_bytes(), (git_dir / "HEAD").read_bytes(), git(ROOT, "show-ref"),
            git(ROOT, "status", "--porcelain"))


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def release_notes(tag):
    from selfhost.versioning import unbranded_tag
    upstream = read_json(ROOT / ".github/nono-upstream.json")["tag"]
    if unbranded_tag(tag) != upstream:
        raise ValueError(f"发行标签 {tag} 与本次实际集成的上游 {upstream} 不符")
    sys.path.insert(0, str(ROOT / ".github/scripts"))
    from generate_release_notes import read_changelog_section
    changelog = ROOT / "CHANGELOG.zh-CN.md"
    notes = read_changelog_section(changelog, tag) or read_changelog_section(changelog, upstream)
    if not notes:
        raise ValueError(f"更新说明缺少 {tag} 或 {upstream} 的正文")
    return notes + "\n"


def prepare_snapshot(snapshot, tag, release_history=False):
    if snapshot.exists():
        raise FileExistsError(snapshot)
    snapshot.mkdir(parents=True)
    git(snapshot, "init", "--initial-branch=master")
    source_commit = git(ROOT, "rev-parse", "HEAD")
    source_metadata = {"schema_version": 1, "release_tag": tag, "source_commit": source_commit}
    paths = (ROOT / "deploy.txt").read_text(encoding="utf-8").splitlines()
    generated = {"ok", "pyappify", "selfhost/NoNo.exe"}
    sources = [path for path in paths if path and path not in generated]
    dirty = git(ROOT, "status", "--porcelain", "--", *sources, "selfhost", "launcher", "deploy.txt",
                "scripts/build_runtime.ps1", "scripts/build_launcher.ps1", "scripts/portable.py",
                ".github/nono-upstream.json", ".github/scripts/generate_release_notes.py")
    if dirty:
        raise ValueError(f"部署源码或构建入口含未提交内容，无法将制品对应到 {source_commit}：\n{dirty}")
    parent = None
    if release_history:
        # 镜像的部署提交与源码提交不同，重跑时根据来源记录复用既有标签。
        refs = git(snapshot, "ls-remote", "--refs", ORIGIN, f"refs/tags/{tag}")
        if refs:
            git(snapshot, "fetch", "--no-tags", "--depth=1", ORIGIN, f"refs/tags/{tag}:refs/tags/{tag}")
            git(snapshot, "switch", "--detach", tag)
            if read_json(snapshot / "selfhost/build-source.json") != source_metadata:
                raise ValueError(f"镜像上的 {tag} 已由其它源码发布")
            return
        git(snapshot, "fetch", "--no-tags", "--depth=1", "--filter=blob:none", ORIGIN, "refs/heads/main")
        parent = git(snapshot, "rev-parse", "FETCH_HEAD")
    # 从提交对象提取部署白名单，避免候选打包期间工作区同时发生修改。
    with tempfile.TemporaryFile() as source_zip:
        subprocess.run(["git", "archive", "--format=zip", source_commit, "--", *sources], cwd=ROOT,
                       check=True, stdout=source_zip)
        source_zip.seek(0)
        with zipfile.ZipFile(source_zip) as archived:
            archived.extractall(snapshot)
    (snapshot / "selfhost").mkdir(exist_ok=True)
    shutil.copyfile(ROOT / "selfhost/NoNo.exe", snapshot / "selfhost/NoNo.exe")
    write_json(snapshot / "selfhost/build-source.json", source_metadata)

    # 只从本次锁定的环境复制依赖，框架文件从已安装发行包 RECORD 取出。
    lockfile = (snapshot / "requirements.txt").read_text(encoding="utf-8")
    for package, module in (("ok-script", "ok"), ("pyappify", "pyappify")):
        versions = re.findall(r"(?im)^" + package + r"(?:\[[^\]]+\])?==([^\s;]+)", lockfile)
        dist = metadata.distribution(package)
        if versions != [dist.version]:
            raise ValueError(f"{package} 的安装版本 {dist.version} 与依赖锁 {versions} 不符")
        for record in dist.files or ():
            if record.parts[0] != module or "__pycache__" in record.parts or record.suffix == ".pyc":
                continue
            file = snapshot / record
            file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(dist.locate_file(record), file)
    run([sys.executable, "-I", "-B", "-m", "ok.update.inline_ok_requirements", "--tag", tag], snapshot)
    shutil.copyfile(ROOT / "selfhost/versioning.py", snapshot / "pyappify/nono_versioning.py")
    git(snapshot, "apply", "--whitespace=nowarn", str(ROOT / "launcher/pyappify-python.patch"))
    # 官方 helper 会处理快照内的 requirements 与版本号；部署清单只供构建使用。
    manifest = snapshot / "deploy.txt"
    manifest.unlink(missing_ok=True)
    git(snapshot, "add", "-f", "--all")
    tree = git(snapshot, "write-tree")
    parents = ["-p", parent] if parent else []
    commit = git(snapshot, "commit-tree", tree, *parents, "-m", f"feat: 发布 {tag} 的部署快照")
    git(snapshot, "update-ref", "HEAD", commit)
    git(snapshot, "tag", tag)


def profile_for_local(path, mirror):
    content = (ROOT / "pyappify.yml").read_text(encoding="utf-8")
    if content.count(ORIGIN) != 1:
        raise ValueError("便携包必须配置自己的唯一更新源")
    # 文件协议仅用于首次安装；Git 协议验收沿用正式频道的浅拉取设置。
    content = content.replace(ORIGIN, mirror)
    if mirror.startswith("file://"):
        content = content.replace("keep_releases: 30", "keep_releases: null")
    path.write_text(content, encoding="utf-8")


def setup(folder, tag):
    # 与官方完整包相同，实际调用启动器安装、更新依赖与应用状态。
    try:
        run([str(folder / "NoNo.exe"), "-c", "setup", "-p", "China", "--setup-version", tag], folder, capture=True)
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"启动器退出码 {error.returncode}：{(error.stderr or error.stdout)[-2200:]}") from error
    app = folder / "data/apps/NoNo"
    state = read_json(app / "app.json")
    if not state["installed"] or state["current_version"] != tag:
        raise RuntimeError(f"启动器没有安装目标版本 {tag}")
    if bare_git(app / "repo", "rev-parse", "HEAD") != bare_git(app / "repo", "rev-parse", tag + "^{commit}"):
        raise RuntimeError("安装状态与实际 Git 检出不一致")
    return app


def probe(app):
    work = app / "working"
    exe = work / "selfhost/NoNo.exe"
    # 通过 Windows 查询当前进程映像，同时验证部署包与固定用户目录。
    code = """import ctypes, json, os, pathlib, sys
import cv2, openvino, PySide6.QtCore, ok, pyappify
from config import basic_config_option, config
from src.gui.CharacterCodeTab import CharacterCodeTab
from src.char.CustomCharLoader import load_team_char_class
from src.nono.input_modes import NonoInteraction, PostMessageTestInteraction
from src.task.ManualRedeemCodeTask import ManualRedeemCodeTask
from src.task.RedeemCodeTask import RedeemCodeTask
from src.task.redeem_codes import codes_active
from ok.ui.qt.child_session.child_session_tab import ChildSessionTab
from ok.util.config import Config
from ok.util.GlobalConfig import (CREATE_DESKTOP_SHORTCUT, CREATE_START_MENU_SHORTCUT,
                                  GlobalConfig, register_basic_options, shortcut_supported)
from ok.util.shortcut import create_app_shortcut
from pyappify.versions import is_release_version, sort_version_tags
# NoNo 沿用 Git 更新，不能被上游的便携启动器迁移误判为清单安装。
assert not pyappify.is_package_install() and pyappify.install_portable_launcher() is False
assert not hasattr(pyappify, 'create_shortcut') and not hasattr(pyappify, 'refresh_shortcuts')
assert not shortcut_supported()
assert create_app_shortcut({CREATE_DESKTOP_SHORTCUT: True, CREATE_START_MENU_SHORTCUT: True}) is None
assert pathlib.Path(config['config_folder']).is_relative_to(os.environ['NONO_USER_DATA_ROOT'])
Config.config_folder = config['config_folder']
global_config = GlobalConfig(config['global_configs'])
register_basic_options(global_config, enable_blur=True)
for key in (CREATE_DESKTOP_SHORTCUT, CREATE_START_MENU_SHORTCUT):
    assert global_config.config_options[basic_config_option.name].config_type[key]['hidden']
assert config['windows']['interaction'] == [NonoInteraction, PostMessageTestInteraction]
assert ['src.gui.CharacterCodeTab', 'CharacterCodeTab'] in config['custom_tabs']
assert ['src.task.ManualRedeemCodeTask', 'ManualRedeemCodeTask'] in config['onetime_tasks']
assert (['src.task.RedeemCodeTask', 'RedeemCodeTask'] in config['onetime_tasks']) == codes_active()
assert config['child_session'] and config['browser']
s = ctypes.create_unicode_buffer(32768)
ctypes.windll.kernel32.GetModuleFileNameW(None, s, len(s))
assert is_release_version('v3.8.18-xmod') and not is_release_version('v3.8.18-beta.1-xmod')
assert sort_version_tags(['v3.8.18-xmod.2', 'v3.8.18-xmod.10'])[0].endswith('.10')
modules = [ok, pyappify, sys.modules[CharacterCodeTab.__module__],
           sys.modules[ManualRedeemCodeTask.__module__], sys.modules[RedeemCodeTask.__module__],
           sys.modules[codes_active.__module__],
           sys.modules[NonoInteraction.__module__], sys.modules[ChildSessionTab.__module__]]
print(json.dumps([s.value, sys.executable, sys.prefix, os.environ['NONO_USER_DATA_ROOT'], *[m.__file__ for m in modules]]))"""
    result = json.loads(run([str(exe), "-c", code], work, capture=True).splitlines()[-1])
    image, executable, prefix, user_root, *modules = map(Path, result)
    if (image != exe or executable != exe or prefix != app / "python" or user_root != app / "user-data"
            or any(not module.is_relative_to(work) for module in modules)):
        raise RuntimeError(f"实际业务进程、运行时或用户目录错误 {result}")
    return user_root


def shortcut_state():
    import ctypes
    paths = []
    for folder in (0x10, 0x1A):  # 桌面、漫游应用数据；与启动器使用的 Windows 目录一致。
        buffer = ctypes.create_unicode_buffer(32768)
        if ctypes.windll.shell32.SHGetFolderPathW(None, folder, None, 0, buffer) != 0:
            raise RuntimeError("无法取得快捷方式验收目录")
        directory = Path(buffer.value)
        if folder == 0x1A:
            directory /= "Microsoft/Windows/Start Menu/Programs"
        paths.extend(directory.glob("NoNo*.lnk"))
    return {str(path): (path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest()) for path in paths}


def verify_launcher(folder, expected_version):
    import ctypes
    import psutil
    from ctypes import wintypes
    find_window = ctypes.windll.user32.FindWindowW
    find_window.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    find_window.restype = wintypes.HWND
    if find_window("com.canda15.nono-sic", "com.canda15.nono-siw"):
        raise RuntimeError("已有 NoNo 启动器正在运行，不能隔离验收更新入口")
    app = folder / "data/apps/NoNo"
    main = app / "working/main.py"
    original = main.read_bytes()
    state_path = app / "app.json"
    original_state = state_path.read_bytes()
    report = app / "launcher-probe.json"
    stop = app / "launcher-probe-stop"
    report.unlink(missing_ok=True)
    stop.unlink(missing_ok=True)
    # 临时替换解压验收副本的业务脚本，实际入口、原生宿主和启动环境全部保持真实路径。
    code = '''import ctypes, json, os, pathlib, sys, time, traceback
result = {"version": os.environ.get("PYAPPIFY_VERSION"), "executable": sys.executable,
          "launcher": os.environ.get("PYAPPIFY_EXECUTABLE")}
image = ctypes.create_unicode_buffer(32768)
ctypes.windll.kernel32.GetModuleFileNameW(None, image, len(image))
result["image"] = image.value
try:
    import pyappify
    result["versions"] = pyappify.get_version_list(timeout=60)
except Exception:
    result["error"] = traceback.format_exc()
report = pathlib.Path("../launcher-probe.json")
temporary = report.with_suffix(".tmp")
temporary.write_text(json.dumps(result), encoding="utf-8")
temporary.replace(report)
deadline = time.monotonic() + 120
while not pathlib.Path("../launcher-probe-stop").exists() and time.monotonic() < deadline:
    time.sleep(0.1)
'''
    before = shortcut_state()
    process = None
    try:
        main.write_text(code, encoding="utf-8")
        state = read_json(state_path)
        state.update(auto_start=True, update_method="MANUAL_UPDATE", running=False)
        write_json(state_path, state)
        command = [str(folder / "NoNo.exe")]
        # 防止外层测试环境伪造版本或启用 PyAppify 的模拟版本列表。
        env = {key: value for key, value in os.environ.items() if not key.startswith("PYAPPIFY_")}
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        with (folder / "launcher-probe.log").open("w", encoding="utf-8") as log:
            process = subprocess.Popen(command, cwd=folder, env=process_environment(command, env),
                                       stdout=log, stderr=log, startupinfo=startup,
                                       creationflags=subprocess.CREATE_NO_WINDOW)
            deadline = time.monotonic() + 90
            # 上游启动监测最多等待 10 秒；让监测后的快捷方式阶段也有机会执行。
            monitored = None
            while time.monotonic() < deadline:
                if report.exists():
                    if monitored is None:
                        monitored = time.monotonic() + 12
                    if time.monotonic() >= monitored:
                        break
                if process.poll() is not None:
                    raise RuntimeError(f"启动器在验收完成前退出：{process.returncode}")
                time.sleep(0.2)
            else:
                raise RuntimeError(f"启动器更新入口验收超时，日志：{folder / 'launcher-probe.log'}")
        result = read_json(report)
        exe = app / "working/selfhost/NoNo.exe"
        if (result.get("error") or result["version"] != "1.2.8"
                or Path(result["launcher"]) != folder / "NoNo.exe"
                or Path(result["executable"]) != exe or Path(result["image"]) != exe
                or expected_version not in [entry["version"] for entry in result.get("versions", [])]):
            raise RuntimeError(f"实际启动器环境或更新入口错误：{result}")
        if shortcut_state() != before:
            raise RuntimeError("启动器创建或修改了用户快捷方式")
        print(f"已验证启动器 {result['version']} 的实际更新入口及快捷方式：{expected_version}", flush=True)
    finally:
        stop.touch()
        try:
            if process is not None and process.poll() is None:
                children = psutil.Process(process.pid).children(recursive=True)
                process.terminate()
                process.wait(timeout=10)
                for child in children:
                    try:
                        child.terminate()
                    except psutil.NoSuchProcess:
                        pass
                psutil.wait_procs(children, timeout=10)
        finally:
            main.write_bytes(original)
            state_path.write_bytes(original_state)
            stop.unlink(missing_ok=True)


def pack(snapshot, folder, tag, output):
    folder.mkdir()
    shutil.copyfile(ROOT / "build/launcher-dist/NoNo.exe", folder / "NoNo.exe")
    # setup 在安装依赖后会从 working 再读取一次来源；安装镜像也必须指向本机。
    seed = folder.parent / "setup-mirror"
    git(folder.parent, "clone", "--quiet", "--depth=1", "--branch", tag, snapshot.as_uri(), str(seed))
    profile_for_local(seed / "pyappify.yml", seed.as_uri())
    git(seed, "add", "pyappify.yml")
    git(seed, "commit", "-m", "other: 使用本地便携包安装镜像")
    git(seed, "tag", "--force", tag)
    profile_for_local(folder / "pyappify.yml", seed.as_uri())
    app = setup(folder, tag)
    probe(app)
    # 安装镜像的唯一替换是本地更新地址；交付使用原始部署提交与正式配置。
    (app / "repo").rename(folder.parent / "setup-repo")
    git(folder, "clone", "--quiet", "--bare", "--depth=1", "--branch", tag, snapshot.as_uri(), str(app / "repo"))
    bare_git(app / "repo", "remote", "set-url", "origin", ORIGIN)
    shutil.copyfile(ROOT / "pyappify.yml", folder / "pyappify.yml")
    shutil.copyfile(snapshot / "pyappify.yml", app / "working/pyappify.yml")
    git(snapshot, "--work-tree", str(app / "working"), "diff", "--exit-code", tag, "--")
    if bare_git(app / "repo", "rev-parse", "HEAD") != git(snapshot, "rev-parse", f"{tag}^{{commit}}"):
        raise RuntimeError("打包的更新锚点与部署提交不符")
    state = read_json(app / "app.json")
    for profile in state["profiles"]:
        profile["git_url"] = ORIGIN
    state["keep_releases"] = 30
    write_json(app / "app.json", state)
    output.mkdir(parents=True, exist_ok=True)
    archive = output / ARCHIVE
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=3) as target:
        for entry in (folder / "NoNo.exe", folder / "pyappify.yml", app / "app.json", app / "working",
                      app / "python", app / "repo"):
            files = entry.rglob("*") if entry.is_dir() else (entry,)
            for file in files:
                # ZIP 必须包含空目录。Git 即使使用 packed-refs，也要求 refs/ 存在。
                if ("__pycache__" not in file.parts and file.suffix != ".pyc"
                        and file.name != ".pip_update_needed.tmp"):
                    target.write(file, file.relative_to(folder))
    with archive.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    (output / "NoNo-win32-sha256.txt").write_text(f"{digest}  {ARCHIVE}\n", encoding="utf-8")
    return archive


@contextmanager
def serve_update_mirror(mirror):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    # 直接启动监听进程，避免 Windows 的 git.exe 包装进程退出后遗留 daemon。
    exec_path = git(mirror, "--exec-path")
    if not exec_path:
        raise RuntimeError("无法找到 Git 的服务端程序")
    executable = Path(exec_path) / "git-daemon.exe"
    repository = mirror / ".git"
    command = [executable.as_posix(), "--export-all", "--strict-paths", "--reuseaddr", "--listen=127.0.0.1",
               f"--port={port}", f"--base-path={mirror.parent.as_posix()}", repository.as_posix()]
    log_path = mirror.parent / "update-mirror.log"
    with log_path.open("wb") as log:
        process = subprocess.Popen(command, cwd=mirror, stdout=log, stderr=log,
                                   creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise RuntimeError(f"本地更新镜像启动失败，日志：{log_path}")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                        break
                except OSError:
                    time.sleep(0.1)
            else:
                raise RuntimeError(f"本地更新镜像启动超时，日志：{log_path}")
            yield f"git://127.0.0.1:{port}/{mirror.name}/.git"
        finally:
            process.terminate()
            process.wait(timeout=10)


def verify_update(archive, snapshot, folder, tag):
    from selfhost.versioning import branded_tag, require_version_tag, unbranded_tag
    revision = require_version_tag(tag, branded=True).revision + 1
    candidate = branded_tag(unbranded_tag(tag), revision)
    folder.mkdir()
    with zipfile.ZipFile(archive) as package:
        package.extractall(folder)
    app = folder / "data/apps/NoNo"
    if bare_git(app / "repo", "rev-parse", f"{tag}^{{commit}}") != git(snapshot, "rev-parse", f"{tag}^{{commit}}"):
        raise RuntimeError("解压后的裸库未保留原始部署提交")
    user_root = probe(app)
    team = user_root / "configs/custom_teams/test/team.json"
    team.parent.mkdir(parents=True)
    write_json(team, {"name": "便携升级验证"})
    # 隔离镜像才建立这个测试版，正式部署工作树和正式 tag 都不作修改。
    mirror = folder.parent / "update-test-mirror"
    shutil.copytree(snapshot, mirror)
    if git(mirror, "rev-parse", "--is-shallow-repository") == "true":
        # 补齐服务端历史和旧 blob；单次 unshallow 仍可能留下部分克隆的缺失对象。
        git(mirror, "fetch", "--unshallow", "--no-tags", "--filter=blob:none", ORIGIN, "refs/heads/main")
        git(mirror, "fetch", "--refetch", "--no-tags", "--no-filter", ORIGIN, "refs/heads/main")
    with serve_update_mirror(mirror) as url:
        profile_for_local(mirror / "pyappify.yml", url)
        git(mirror, "add", "--all")
        git(mirror, "commit", "-m", "other: 验证便携更新")
        git(mirror, "tag", candidate)
        # 当前版本与下一版的来源都切至本次验收镜像，避免接触用户的生产频道。
        profile_for_local(folder / "pyappify.yml", url)
        profile_for_local(app / "working/pyappify.yml", url)
        state = read_json(app / "app.json")
        for profile in state["profiles"]:
            profile["git_url"] = url
        state["keep_releases"] = 30
        write_json(app / "app.json", state)
        bare_git(app / "repo", "remote", "set-url", "origin", url)
        verify_launcher(folder, candidate)
        setup(folder, candidate)
        probe(app)
        verify_launcher(folder, candidate)
        if read_json(team) != {"name": "便携升级验证"}:
            raise RuntimeError("升级未保留工坊用户配置")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    parser.add_argument("--release-history", action="store_true", help="读取正式镜像对应的发布历史")
    args = parser.parse_args()
    sys.path.insert(0, str(ROOT))
    from selfhost.versioning import require_version_tag
    require_version_tag(args.tag, branded=True)
    notes = release_notes(args.tag)
    build = ROOT / "build"
    build.mkdir(exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix="portable-", dir=build))
    snapshot = stage / "snapshot"
    print(f"构建目录 {stage}", flush=True)
    before = source_git_state()
    try:
        prepare_snapshot(snapshot, args.tag, args.release_history)
        archive = pack(snapshot, stage / "installed", args.tag, args.output)
        verify_update(archive, snapshot, stage / "unpacked", args.tag)
    finally:
        if source_git_state() != before:
            raise RuntimeError("构建期间源码仓库的引用、配置或工作区状态发生变化")
    (args.output / "snapshot-path.txt").write_text(str(snapshot), encoding="utf-8")
    (args.output / "release-notes.md").write_text(notes, encoding="utf-8")
    print(f"已验证完整便携包及隔离升级 {archive}", flush=True)


if __name__ == "__main__":
    main()
