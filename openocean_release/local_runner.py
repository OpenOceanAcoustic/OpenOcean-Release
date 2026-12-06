"""Execute a local Release plan from the terminal or the desktop."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys

from .local_build import (HOST, external_options, listed_artifacts, published_doc_products, read_json,
                          release_doc_sources, save_json)
from .local_sources import checkout, source_identity
from .local_windows import fs_path, package_stage, publish_packages


def attach_job() -> None:
    """Let Windows clean up this worker's entire process tree when it exits."""
    if os.name != "nt":
        return
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", BasicLimits), ("IoInfo", ctypes.c_ulonglong * 6),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    handle = kernel.CreateJobObjectW(None, None)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    limits = ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    extended_limit_information = 9
    if not (kernel.SetInformationJobObject(handle, extended_limit_information, ctypes.byref(limits),
                                          ctypes.sizeof(limits))
            and kernel.AssignProcessToJobObject(handle, kernel.GetCurrentProcess())):
        error = ctypes.get_last_error()
        kernel.CloseHandle(handle)
        raise ctypes.WinError(error)
    # Keep the only handle open until the worker exits. Windows then closes it.


def write_log(stream, message):
    stream.write((message + "\n").encode("utf-8"))


def shell_command(argv):
    if os.name == "nt":
        return "& " + " ".join("'" + str(arg).replace("'", "''") + "'" for arg in argv)
    return shlex.join(str(arg) for arg in argv)


def write_plan(run: Path, tasks, git) -> Path:
    fs_path(run).mkdir(parents=True, exist_ok=True)
    if fs_path(run / ".started").exists():
        raise ValueError(f"此批次已启动，请生成新的计划：{run}")
    path = run / "plan.json"
    document = {"host": HOST, "tasks": tasks, "git": str(git) if git else ""}
    if fs_path(path).is_file():
        if read_json(path) != json.loads(json.dumps(document)):
            raise ValueError(f"该目录已有不同的执行计划：{path}")
    else:
        save_json(path, document)
    return path


def run_command(task, log, terminal):
    options = external_options(task["env"], task.get("path_prepend", ()))
    with subprocess.Popen(task["command"], cwd=task["cwd"], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE if terminal else log, stderr=subprocess.STDOUT,
                          start_new_session=os.name != "nt", **options) as process:
        try:
            if terminal:
                for line in process.stdout:
                    log.write(line)
                    sys.stdout.write(line.decode("utf-8", errors="replace"))
                    sys.stdout.flush()
            return process.wait()
        except KeyboardInterrupt:
            if os.name != "nt":
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            raise


@contextmanager
def execution_lock(path, reason):
    with fs_path(path).open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise ValueError(reason) from error
        yield


def run_worker(plan_file: Path, *, terminal=False, server_worker=False, resume=False) -> int:
    with ExitStack() as locks:
        locks.enter_context(execution_lock(plan_file.resolve().parent / ".worker-lock",
                                           "此批次已有正在运行的 Release 进程。"))
        plan = read_json(plan_file)
        for name in sorted({task["build_lock"] for task in plan["tasks"] if task.get("build_lock")}):
            lock = Path(name)
            lock.parent.mkdir(parents=True, exist_ok=True)
            locks.enter_context(execution_lock(lock, f"该 Windows 构建工作区已有任务在运行：{lock.parent}"))
        return _run_worker(plan_file, terminal, server_worker, resume, plan)


def _run_worker(plan_file, terminal, server_worker, resume, plan):
    from .local_batch import package_source, publish_batch
    from .local_ssh import Disconnected, LinuxTarget, endpoint, follow

    root = plan_file.resolve().parent
    if plan.get("host", HOST) != HOST:
        raise ValueError(f"计划适用于 {plan['host']}，当前平台为 {HOST}。请在当前平台重新生成。")
    if server_worker:
        def interrupt(_signal, _frame):
            raise KeyboardInterrupt
        signal.signal(signal.SIGTERM, interrupt)
    terminal = terminal and sys.stdout is not None
    summary = root / "run.json"
    if resume:
        result = read_json(summary)
        remote_names = {task["name"] for task in plan["tasks"] if task["kind"] == "ssh"}
        resume_names = {entry["name"] for entry in result["tasks"] if entry["name"] in remote_names
                        and entry["status"] in ("disconnected", "running")}
        if not resume_names:
            raise ValueError("此批次没有可重连的 Linux 主机任务。")
        for entry in result["tasks"]:
            if entry["name"] in resume_names or entry["name"] == "distribution":
                entry["status"] = "waiting"
        (root / ".cancel").unlink(missing_ok=True)
    else:
        try:
            fs_path(root / ".started").touch(exist_ok=False)
        except FileExistsError as error:
            raise ValueError(f"此批次已启动，请生成新的计划：{plan_file}") from error
        result = {"tasks": [{"name": task["name"], "status": "waiting", "artifacts": []}
                            for task in plan["tasks"]], "sources": {}}
    result["status"] = "running"
    by_name = {task["name"]: task for task in result["tasks"]}
    with fs_path(root / "build.log").open("ab", buffering=0) as log:
        def report(message):
            write_log(log, message)
            if terminal:
                print(message, flush=True)

        def write_bytes(chunk):
            log.write(chunk)
            if terminal and chunk:
                sys.stdout.write(chunk.decode("utf-8", errors="replace"))
                sys.stdout.flush()

        try:
            attach_job()
        except OSError as error:
            result["status"] = "failed"
            for entry in result["tasks"]:
                entry["status"] = "skipped"
            report(f"无法创建可取消的 Windows 进程组：{error}")
            save_json(summary, result)
            return 2
        git = Path(plan["git"]) if plan.get("git") else None
        for task in plan["tasks"]:
            if task["kind"] in ("package", "sdk") and "role" in task and task["role"] not in result["sources"]:
                result["sources"][task["role"]] = source_identity(Path(task["cwd"]), git)
        save_json(summary, result)
        for task in plan["tasks"]:
            entry = by_name[task["name"]]
            if entry["status"] != "waiting":
                continue
            failed = [name for name in task.get("requires", []) if by_name[name]["status"] != "succeeded"]
            if failed:
                entry["status"] = "skipped"
                report(f"跳过 {task['name']}，依赖失败：{', '.join(failed)}")
                save_json(summary, result)
                continue
            output = Path(task["output"]).resolve()
            staging = Path(task["staging_output"]) if task.get("staging_output") else None
            release_docs = task["kind"] == "release-docs"
            if release_docs:
                accepted = [item for item in plan["tasks"] if item["name"] in task["products"]
                            and by_name[item["name"]]["status"] == "succeeded"]
                if not accepted:
                    entry["status"] = "skipped"
                    report("没有成功打包且勾选文档的产品。")
                    save_json(summary, result)
                    continue
            entry["status"] = "running"
            save_json(summary, result)
            clone = task["kind"] == "clone"
            if clone:
                description = f"{task['url']} · {task['ref'] or '远端默认分支'} → {task['destination']}"
            elif task["kind"] == "ssh":
                description = f"{endpoint(task['connection'])[2]} · {task['remote_plan']}"
            elif task["kind"] == "batch-publish":
                description = "汇总成功产物"
                if version := task.get("release_version"):
                    description += f" · 分发版本号 {version}"
            elif task["kind"] == "sdk-stage":
                description = "复用配套安装记录 " + "、".join(Path(path).stem for path in task["records"])
            else:
                description = shell_command(task["command"])
            report(f"\n[{task['name']}] {description}")
            if not output.is_relative_to(root) or output == root:
                entry["status"] = "failed"
                report(f"输出超出当前批次：{output}")
                save_json(summary, result)
                continue
            created = False
            try:
                if (root / ".cancel").exists() and task["kind"] != "batch-publish":
                    raise KeyboardInterrupt
                if staging:
                    if fs_path(output).exists():
                        raise ValueError(f"分发目录已存在：{output}")
                    expected = (package_stage(output, Path(task["build_lock"]).parent.parent.parent)
                                if task.get("build_lock") else output.with_name(f".{output.name}-stage"))
                    if (not staging.is_absolute() or staging != expected
                            or staging.resolve() != staging):
                        raise ValueError(f"无效的 Windows 打包暂存目录：{staging}")
                    fs_path(output.parent).mkdir(parents=True, exist_ok=True)
                    staging.mkdir(parents=True, exist_ok=False)
                else:
                    fs_path(output).mkdir(parents=True, exist_ok=resume and task["kind"] in ("ssh", "batch-publish"))
                created = True
                if clone:
                    checkout(task, log)
                    result["sources"][task["role"]] = source_identity(Path(task["destination"]), Path(task["git"]))
                    entry["exit_code"] = 0
                elif task["kind"] == "ssh":
                    def update_tasks(remote_tasks):
                        if remote_tasks != entry.get("remote_tasks"):
                            entry["remote_tasks"] = remote_tasks
                            save_json(summary, result)

                    remote, entries = follow(task, output, report, write_bytes, update_tasks)
                    entry.update(status=remote["status"], packages=entries, remote_tasks=remote["tasks"],
                                 artifacts=[file["path"] for item in entries for file in item["packages"] if "path" in file])
                    save_json(summary, result)
                    continue
                elif task["kind"] == "batch-publish":
                    entry["artifacts"] = publish_batch(root, task, plan, result,
                                                       lambda node: run_command(node, log, terminal))
                    entry.update(exit_code=0, status="succeeded")
                    save_json(summary, result)
                    continue
                elif task["kind"] == "sdk-stage":
                    from .local_integration import stage_dependencies

                    prefix = Path(task["prefix"]).resolve()
                    expected = Path(task["build_lock"]).resolve().parent / "s"
                    if prefix.parent != expected or fs_path(prefix).exists():
                        raise ValueError(f"集成 SDK 暂存目录无效或已存在：{prefix}")
                    stage_dependencies(task["records"], prefix)
                    entry["exit_code"] = 0
                else:
                    if not task.get("package_only"):
                        package_source(task)
                    if release_docs:
                        products = [product for item in accepted for product in published_doc_products(item)]
                        repositories = {role: task["repositories"][role] for role in release_doc_sources(accepted)}
                        save_json(Path(task["scope"]), {"products": products, "repositories": repositories})
                    entry["exit_code"] = run_command(task, log, terminal)
                    if entry["exit_code"] == 0:
                        package_source(task, publish=True)
                        if task.get("package_only") and task.get("build"):
                            entry["source_snapshot"] = task.get("source_snapshot")
                        if staging:
                            publish_packages(staging, output, task["host"], task.get("integration", ()))
                            report(f"分发产物已发布到 {output}")
                            if staging.resolve() == staging:
                                shutil.rmtree(staging, ignore_errors=True)
                publishes = task["kind"] in ("package", "docs", "release-docs")
                files = listed_artifacts(root if release_docs else output, task.get("host", HOST)) if publishes else []
                entry["artifacts"] = [str(path.relative_to(root)) for path in files]
                entry["status"] = "succeeded" if entry["exit_code"] == 0 else "failed"
                if publishes and not files and entry["exit_code"] == 0:
                    raise ValueError("构建入口未发布产物清单。")
            except subprocess.CalledProcessError as error:
                entry["exit_code"] = error.returncode
                entry["status"] = "failed"
                report(f"Git 操作失败，退出代码 {error.returncode}。")
            except Disconnected as error:
                entry["status"] = "disconnected"
                report(str(error))
            except KeyboardInterrupt:
                if task["kind"] == "ssh":
                    try:
                        LinuxTarget(task["connection"]).call("cancel", task["remote_plan"], timeout=10)
                    except (OSError, ValueError, subprocess.SubprocessError) as error:
                        entry["status"] = "disconnected"
                        result["status"] = "disconnected"
                        save_json(summary, result)
                        report(f"无法确认远端是否取消：{error}")
                        return 2
                result["status"] = entry["status"] = "cancelled"
                for pending in result["tasks"]:
                    if pending["status"] == "waiting":
                        pending["status"] = "skipped"
                save_json(summary, result)
                report("批次已取消。")
                return 130
            except (OSError, ValueError, KeyError, TypeError) as error:
                entry["status"] = "failed"
                if task["kind"] == "batch-publish" and (root / "manifest.json").is_file():
                    entry["artifacts"] = ["manifest.json"]
                report(str(error))
            finally:
                if created and task["kind"] in ("docs", "release-docs"):
                    shutil.rmtree(output / ".site-stage", ignore_errors=True)
            report(f"[{task['name']}] {entry['status']} ({entry.get('exit_code', '—')})")
            save_json(summary, result)
    statuses = {row["status"] for row in result["tasks"]}
    result["status"] = ("disconnected" if "disconnected" in statuses else
                        "cancelled" if "cancelled" in statuses else
                        "succeeded" if statuses == {"succeeded"} else "failed")
    save_json(summary, result)
    return 0 if result["status"] == "succeeded" else 2
