"""SSH and WSL transports and target-side controls for detached Release runs."""

import base64
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time

from .local_build import BUNDLE_MODELS, external_options, read_json, save_json


TERMINAL = {"succeeded", "failed", "cancelled", "skipped"}


class Disconnected(OSError):
    pass


def aliases():
    config = Path.home() / ".ssh/config"
    if not config.is_file():
        return []
    return list(dict.fromkeys(word for line in config.read_text(encoding="utf-8", errors="replace").splitlines()
                              if (parts := line.split("#", 1)[0].split()) and parts[0].lower() == "host"
                              for word in parts[1:] if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", word)))


def wsl_distributions():
    if os.name != "nt" or not (wsl := shutil.which("wsl.exe")):
        return []
    try:
        result = subprocess.run([wsl, "--list", "--quiet"], capture_output=True, timeout=5,
                                **external_options())
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode:
        return []
    encoding = "utf-16-le" if b"\x00" in result.stdout else "utf-8"
    names = result.stdout.decode(encoding, errors="replace").lstrip("\ufeff").splitlines()
    return [name.strip() for name in names if name.strip()]


def endpoint(config):
    if config.get("mode") == "wsl":
        distro = config.get("distribution", "").strip()
        if os.name != "nt" or not shutil.which("wsl.exe"):
            raise ValueError("找不到本机 WSL。")
        if not distro or distro.startswith("-") or any(ord(char) < 32 for char in distro):
            raise ValueError("请选择本机 WSL 发行版。")
        return distro, [], f"WSL · {distro}"
    if config.get("mode") == "direct" or not config.get("alias"):
        address = config.get("address", "").strip()
        if address.startswith("[") and address.endswith("]"):
            address = address[1:-1]
        try:
            ipaddress.ip_address(address)
        except ValueError:
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", address):
                raise ValueError("请输入有效的 IP 地址或主机名。") from None
        if not re.fullmatch(r"[A-Za-z0-9_.:%-]+", address):
            raise ValueError("IP 地址包含不支持的字符。")
        user = config.get("user", "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@\\-]*", user):
            raise ValueError("请输入 SSH 用户名。")
        try:
            port = int(config.get("port", 22))
        except (TypeError, ValueError):
            raise ValueError("SSH 端口必须在 1 到 65535 之间。") from None
        if not 1 <= port <= 65535:
            raise ValueError("SSH 端口必须在 1 到 65535 之间。")
        display = f"[{address}]" if ":" in address else address
        return address, ["-l", user, "-p", str(port)], f"{user}@{display}:{port}"
    alias = config["alias"].strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", alias):
        raise ValueError("请选择有效的 SSH 主机别名。")
    return alias, [], alias


# Run before a Release installation has been selected. Scan the login directory
# and nearby workspaces only, leaving explicit paths in control.
DISCOVER_HOST = r"""
import itertools, json, platform, shutil, sys
from pathlib import Path
config, products = json.loads(sys.argv[1]), json.loads(sys.argv[2])
home = Path.home()
cwd = Path.cwd()
fallback = home / "openocean"
workspace = Path(config["workspace"]).expanduser().resolve() if config.get("workspace") else None
release = Path(config["release"]).expanduser().resolve() if config.get("release") else None
roots = [workspace, release.parent if release else None, cwd, cwd.parent, fallback / "sources", home,
         *(home / name for name in ("projects", "src", "workspace", "workspaces", "repos", "code"))]
skip = set(products) | {"OpenOcean-Release", "build", "dist", "install", "node_modules", "work"}
frontier = [home]
for depth in range(3):
    children = []
    for parent in frontier:
        try:
            children.extend(path for path in itertools.islice(sorted(parent.iterdir()), 96)
                            if not path.name.startswith(".") and path.name not in skip
                            and not path.is_symlink() and path.is_dir())
        except OSError:
            continue
        if len(children) >= 160:
            break
    frontier = children[:160]
    roots.extend(frontier)
roots = list(dict.fromkeys(path for path in roots if path is not None))
def count(path):
    return sum((path / name / "build.sh").is_file() and
               (path / name / "cmake/query.cmake").is_file() for name in products)
ranked = [(path, count(path)) for path in roots]
workspaces = [path for path, n in sorted(ranked, key=lambda row: -row[1]) if n]
workspace = workspace or next(iter(workspaces), fallback / "sources")
choices = [workspace / "OpenOcean-Release", workspace.parent / "OpenOcean-Release",
           *(path / "OpenOcean-Release" for path in roots)]
releases = list(dict.fromkeys(path for path in choices
                             if (path / "main.py").is_file() and (path / "openocean_release/local_ssh.py").is_file()))
release = release or next(iter(releases), workspace / "OpenOcean-Release")
work = (str(Path(config["work"]).expanduser().resolve()) if config.get("work") else
        str(workspace / "work" if (workspace / "work").is_dir() else fallback / "work"))
print(json.dumps(dict(hostname=platform.node(), system=platform.system(), architecture=platform.machine(),
    workspace=str(workspace), release=str(release), work=str(work), workspaces=list(map(str, workspaces)),
    releases=list(map(str, releases)), release_ready=(release / "main.py").is_file(),
    tools={name: shutil.which(name) for name in ("git", "cmake", "ninja", "gcc", "g++")},
    interpreter=sys.executable), ensure_ascii=True))
"""


class LinuxTarget:
    def __init__(self, config):
        self.destination, self.options, self.label = endpoint(config)
        self.wsl = config.get("mode") == "wsl"
        if not self.wsl and config.get("identity"):
            key = Path(config["identity"]).expanduser()
            if not key.is_file():
                raise ValueError(f"找不到指定的 SSH 私钥文件：{key}")
            self.options.extend(("-i", str(key.resolve())))
        self.release = PurePosixPath(config["release"])
        if not self.release.is_absolute() or ".." in self.release.parts:
            raise ValueError("请输入 Linux 主机上 Release 的绝对目录。")
        self.python = config.get("ssh_python") or "python3"
        if not self.wsl and not shutil.which("ssh"):
            raise ValueError("找不到 Windows OpenSSH 客户端。")

    def argv(self, command):
        if self.wsl:
            return ["wsl.exe", "--distribution", self.destination, "--exec", *map(str, command)]
        return ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                "-o", "ConnectTimeout=6", "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2",
                *self.options, "--", self.destination, shlex.join(map(str, command))]

    def invoke(self, command, **kwargs):
        result = subprocess.run(self.argv(command), stderr=subprocess.PIPE, **external_options(), **kwargs)
        if result.returncode:
            encoding = "utf-16-le" if self.wsl and b"\x00" in result.stderr else "utf-8"
            error = result.stderr.decode(encoding, errors="replace").strip()
            if result.returncode == 255 and not self.wsl:
                raise Disconnected(error or f"SSH 连接中断：{self.label}")
            raise ValueError(error or f"{self.label} 返回退出码 {result.returncode}")
        return result.stdout

    def discover(self, fields):
        from .local_build import PRODUCTS

        configuration = [json.dumps(fields, ensure_ascii=False), json.dumps(list(PRODUCTS.values()))]
        raw = self.invoke([self.python, "-B", "-c", DISCOVER_HOST, *configuration], stdout=subprocess.PIPE,
                          stdin=subprocess.DEVNULL, timeout=20)
        return json.loads(raw)

    def call(self, operation, *args, document=None, timeout=120):
        payload = json.dumps(document, ensure_ascii=False).encode("utf-8") if document is not None else b""
        raw = self.invoke([self.python, "-B", self.release / "main.py", "local", "server",
                           operation, *args], input=payload, stdout=subprocess.PIPE, timeout=timeout)
        return json.loads(raw)

    def upload(self, source, destination, entry):
        from .local_snapshot import EXTRACT_SNAPSHOT, write_snapshot

        with tempfile.TemporaryFile() as archive:
            write_snapshot(source, archive)
            archive.seek(0)
            self.invoke([self.python, "-B", "-c", EXTRACT_SNAPSHOT, destination, entry],
                        stdin=archive, stdout=subprocess.DEVNULL, timeout=420)

    def download(self, plan, artifact, destination):
        if destination.is_file() and destination.stat().st_size == artifact["size"]:
            return
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".download-", delete=False) as stream:
            temporary = Path(stream.name)
            try:
                self.invoke([self.python, "-B", self.release / "main.py", "local", "server", "download",
                             plan, artifact["path"]], stdout=stream, timeout=1800)
                stream.close()
                if temporary.stat().st_size != artifact["size"]:
                    raise ValueError(f"下载字节数和分发清单不符：{destination.name}")
                temporary.replace(destination)
            finally:
                stream.close()
                temporary.unlink(missing_ok=True)


def safe_member(root, relative):
    name = PurePosixPath(relative)
    if (name.is_absolute() or ".." in name.parts or "\\" in relative or not name.parts
            or PureWindowsPath(relative).drive or (os.name == "nt" and ":" in relative)):
        raise ValueError(f"无效产物路径：{relative}")
    path = (root / Path(*name.parts)).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError(f"产物路径越界：{relative}")
    return path


def package_entry(root, task):
    from .local_build import published_doc_product
    from .local_distribution import describe_artifact
    from .local_windows import fs_path

    output = Path(task["output"])
    physical = fs_path(output)
    paths = list(physical.glob(f"{task['host']}/*/manifest.json"))
    if len(paths) != 1:
        raise ValueError(f"缺少唯一的分发清单：{output}")
    manifest = paths[0]
    data = read_json(manifest)
    if data["host"] != task["host"]:
        raise ValueError(f"分发清单的平台不符：{manifest}")
    files = []
    for row in data["packages"]:
        path = fs_path(safe_member(manifest.parent, row["path"]))
        if not path.is_file() or path.stat().st_size != row["size"]:
            raise ValueError(f"已登记产物缺失或大小不符：{path}")
        metadata = describe_artifact(row["path"], {**data, "role": task["role"]})
        metadata.update({key: row[key] for key in metadata if key in row})
        files.append({**metadata, "path": (output / path.relative_to(physical)).relative_to(root).as_posix(),
                      "size": row["size"]})
    entry = dict(task=task["name"], role=task["role"], host=data["host"], scope=published_doc_product(task),
                 manifest=(output / manifest.relative_to(physical)).relative_to(root).as_posix(), packages=files,
                 documents=task.get("package_docs", False), package_only=task.get("package_only", False),
                 source=task.get("source_snapshot"), revisions=sorted({row["revision"] for row in data["builds"]}))
    if integration := task.get("integration"):
        sdk = Path(task["sdk"]) if task.get("sdk") else None
        if sdk and (sdk / "shared/.openocean-build").is_dir():
            sdk /= "shared"
        inputs = ([read_json(sdk / ".openocean-build" / f"{role}.dist.json") for role in ("core", *BUNDLE_MODELS)]
                  if sdk and task["selection"]["bundle"] else [])
        entry["integration"] = integration
        entry["inputs"] = [dict(role=row["role"], version=row["version"], revision=row["revision"],
                                prefix=row["prefix"]) for row in inputs]
    return entry


def completed_packages(root, plan, summary):
    succeeded = {item["name"]: item for item in summary.get("tasks", ()) if item["status"] == "succeeded"}
    return [package_entry(root, {**task, "source_snapshot": succeeded[task["name"]].get("source_snapshot",
                                                                                      task.get("source_snapshot"))})
            for task in plan["tasks"]
            if task["kind"] == "package" and task["name"] in succeeded]


def running_pid(root):
    metadata = root / ".worker.json"
    if not metadata.is_file():
        return None
    data = read_json(metadata)
    pid = int(data["pid"])
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rpartition(") ")[2].split()
        return pid if fields[0] != "Z" and fields[19] == data["started"] else None
    except (IndexError, OSError):
        return None


def serve(action, args):
    from .local_build import application_argv
    from .local_runner import write_plan
    from .local_sources import git_candidates
    from .local_targets import inspect_target, prepare_target_cuda, requests_for_target

    if not sys.platform.startswith("linux"):
        raise ValueError("远端 Release 服务入口需要 Linux。")
    if action == "inspect":
        return inspect_target(json.load(sys.stdin))
    if action == "cuda-install":
        return prepare_target_cuda(json.load(sys.stdin))
    if action in ("python-plan", "python-install"):
        from .local_python import install_environment, target_plan

        document = json.load(sys.stdin)
        if action == "python-plan":
            return target_plan(document)
        return install_environment(document["build"], document["plan"])
    if action == "prepare":
        document = json.load(sys.stdin)
        run = Path(args[0]).expanduser().resolve()
        tasks, _ = requests_for_target(document, run)
        git = git_candidates()
        return {"plan": str(write_plan(run, tasks, git[0] if git else None)), "tasks": tasks}
    plan_path = Path(args[0]).resolve()
    root = plan_path.parent
    plan = read_json(plan_path)
    summary_path = root / "run.json"
    if action == "start":
        claim = root / ".launch"
        try:
            claim.touch(exist_ok=False)
        except FileExistsError:
            return {"plan": str(plan_path), "started": False}
        if (root / ".started").exists():
            return {"plan": str(plan_path), "started": False}
        try:
            with (root / "worker.log").open("ab") as log:
                process = subprocess.Popen(application_argv("execute", str(plan_path), "--server-worker"),
                                           start_new_session=True, stdin=subprocess.DEVNULL,
                                           stdout=log, stderr=subprocess.STDOUT, **external_options())
            fields = Path(f"/proc/{process.pid}/stat").read_text().rpartition(") ")[2].split()
            save_json(root / ".worker.json", {"pid": process.pid, "started": fields[19]})
        except (OSError, IndexError):
            if not (root / ".started").exists():
                claim.unlink(missing_ok=True)
                raise
        return {"plan": str(plan_path), "started": True}
    summary = read_json(summary_path) if summary_path.is_file() else {"status": "waiting", "tasks": []}
    if action == "cancel":
        if pid := running_pid(root):
            (root / ".cancel").touch()
            if (root / ".started").exists():
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        return {"status": summary["status"]}
    if action == "status":
        log_path = root / "build.log"
        offset = int(args[1])
        if offset < 0:
            raise ValueError("日志偏移量必须为非负整数。")
        chunk = b""
        if log_path.is_file():
            with log_path.open("rb") as stream:
                stream.seek(offset)
                chunk = stream.read(256 * 1024)
        status = summary["status"]
        if status not in TERMINAL and (root / ".worker.json").is_file() and not running_pid(root):
            summary["status"] = "cancelled" if (root / ".cancel").exists() else "failed"
            if (root / "worker.log").is_file() and not chunk:
                chunk = (root / "worker.log").read_bytes()[-4000:]
        return {"run": summary, "offset": offset + len(chunk), "log": base64.b64encode(chunk).decode("ascii"),
                "more": log_path.is_file() and offset + len(chunk) < log_path.stat().st_size,
                "packages": completed_packages(root, plan, summary) if summary["status"] in TERMINAL else []}
    if action == "verify-package":
        request = json.load(sys.stdin)
        rows = {row["path"]: row for package in completed_packages(root, plan, summary) for row in package["packages"]}
        recorded = rows.get(args[1])
        if recorded is None or recorded["size"] != request["size"]:
            raise ValueError("验收文件与已完成的远端发布记录不符")
        source = Path(args[2]).resolve()
        runner = source / "tools/release_case.py"
        if not runner.is_file():
            return {"status": "missing-dependency", "reason": "远端缺少配套的 Toolbox 算例源码。"}
        package = safe_member(root, args[1])
        if not package.is_file() or package.stat().st_size != recorded["size"]:
            raise ValueError("远端产物已缺失或与清单不符")
        work = Path(tempfile.mkdtemp(prefix="verify-", dir=root))
        task = {**request["task"], "artifact": str(package)}
        if dependency := request.get("core_sdk"):
            sdk = safe_member(root, dependency)
            if dependency not in rows or not sdk.is_file() or sdk.stat().st_size != rows[dependency]["size"]:
                raise ValueError("远端 FieldCore SDK 与原发布记录不符")
            task["core_sdk"] = str(sdk)
        if "frozen_input" in task:
            snapshot = work / "input.json"
            save_json(snapshot, task.pop("frozen_input"))
            task["snapshot"] = str(snapshot)
        invocation = work / "request.json"
        save_json(invocation, task)
        process = subprocess.run([sys.executable, "-B", "-X", "utf8", str(runner), "run", str(invocation),
                                  "--output", str(work / "result")],
                                 cwd=source, capture_output=True, text=True, encoding="utf-8", errors="replace")
        log = process.stdout + process.stderr
        (work / "validation.log").write_text(log, encoding="utf-8")
        return {"status": {0: "passed", 3: "missing-dependency"}.get(process.returncode, "failed"),
                "reason": process.stderr[-2000:], "log": log[-16000:], "remote_report": str(work)}
    if action == "download":
        allowed = {row["path"] for item in completed_packages(root, plan, summary) for row in item["packages"]}
        if args[1] not in allowed:
            raise ValueError(f"文件未登记为本次成功产物：{args[1]}")
        with safe_member(root, args[1]).open("rb") as stream:
            shutil.copyfileobj(stream, sys.stdout.buffer, 1024 * 1024)
        return None
    raise ValueError(f"未知远端操作：{action}")


def follow(task, output, report, write_bytes, update_tasks):
    target = LinuxTarget(task["connection"])
    plan = task["remote_plan"]
    step = output / "ssh-state.json"
    state = read_json(step) if step.is_file() else {"offset": 0}
    try:
        target.call("start", plan)
        while True:
            update = target.call("status", plan, str(state["offset"]), timeout=20)
            write_bytes(base64.b64decode(update["log"]))
            state["offset"] = update["offset"]
            save_json(step, state)
            update_tasks(update["run"]["tasks"])
            if update["run"]["status"] in TERMINAL and not update["more"]:
                break
            time.sleep(0.7)
        for package in update["packages"]:
            package["remote"] = {"alias": target.label, "plan": plan,
                                 "transport": "wsl" if task["connection"].get("mode") == "wsl" else "ssh"}
            package["manifest_remote"] = package.pop("manifest")
            for row in package["packages"]:
                row["remote_path"] = row.pop("path")
                if task.get("download", True):
                    artifact = {"path": row["remote_path"], "size": row["size"]}
                    destination = safe_member(output, row["remote_path"])
                    target.download(plan, artifact, destination)
                    row["path"] = destination.relative_to(output.parent).as_posix()
        report(f"{target.label} · {update['run']['status']} · {plan}")
        return update["run"], update["packages"]
    except (Disconnected, subprocess.TimeoutExpired):
        raise Disconnected(f"服务器连接丢失，远端任务可继续。使用原计划重连：{plan}") from None


def fetch_package(plan_file, task_name, remote_path):
    root = plan_file.resolve().parent
    plan = read_json(plan_file)
    task = next((item for item in plan["tasks"] if item["name"] == task_name and item["kind"] == "ssh"), None)
    if task is None:
        raise ValueError(f"找不到 Linux 主机任务：{task_name}")
    summary = read_json(root / "run.json")
    entry = next((item for item in summary["tasks"] if item["name"] == task_name), None)
    if entry is None:
        raise ValueError(f"Linux 主机任务没有结果记录：{task_name}")
    rows = (row for item in entry.get("packages", ()) for row in item["packages"])
    artifact = next((row for row in rows if row["remote_path"] == remote_path), None)
    if artifact is None:
        raise ValueError(f"文件未登记为本批次的 Linux 产物：{remote_path}")
    destination = safe_member(root / task_name, remote_path)
    LinuxTarget(task["connection"]).download(task["remote_plan"], {"size": artifact["size"], "path": remote_path}, destination)
    artifact["path"] = destination.relative_to(root).as_posix()
    if artifact["path"] not in entry["artifacts"]:
        entry["artifacts"].append(artifact["path"])
    save_json(root / "run.json", summary)
    manifest = root / "manifest.json"
    if manifest.is_file():
        published = read_json(manifest)
        for package in published["packages"]:
            if package.get("remote", {}).get("plan") == task["remote_plan"]:
                for row in package["packages"]:
                    if row.get("remote_path") == remote_path:
                        row["path"] = artifact["path"]
        save_json(manifest, published)
    return destination
