"""Plan and execute Field builds on the current machine without a GUI."""

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

from .local_build import (HOST, HOST_MSVC, Msvc, BuildRequest, PRODUCTS, application_argv, build_cmake, capabilities, csv,
                          detect_msys, distribution_plan, profile_paths, read_json)
from .local_cuda import resolve_cuda
from .local_msvc import installations
from .local_runner import run_worker, shell_command, write_plan
from .local_sources import find_sources, git_candidates


def execute_argv(plan, *, quiet=False):
    return application_argv("execute", str(plan), *(["--quiet"] if quiet else []))


def execution_command(plan):
    command = shell_command(execute_argv(plan))
    return command + " | Out-Host" if os.name == "nt" and getattr(sys, "frozen", False) else command


def new_run(output):
    return output / f"run-{datetime.now():%Y%m%d-%H%M%S}-{uuid4().hex[:6]}"


def plan_options(parser):
    parser.add_argument("--workspace", type=Path, default=Path.cwd(), help="Directory holding the Field repositories.")
    parser.add_argument("--product", choices=PRODUCTS, required=True)
    parser.add_argument("--source-dir", type=Path, help="Override the selected product's source directory.")
    parser.add_argument("--components", required=True, help="Comma-separated components, for example cpp,cli.")
    parser.add_argument("--models", default="all")
    parser.add_argument("--linkage", help="For example shared or static,shared.")
    parser.add_argument("--config", default="Release", choices=("Release", "Debug", "RelWithDebInfo", "MinSizeRel"))
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--toolchain", choices=("ucrt64", "msvc", "linux"))
    parser.add_argument("--visual-studio", type=Path)
    parser.add_argument("--device", choices=("cpu", "cuda"))
    parser.add_argument("--work", type=Path, default=Path.cwd() / ".release-work")
    parser.add_argument("--output", type=Path, default=Path.cwd() / "dist")
    for name in ("msys", "build-dir", "prefix", "sdk-prefix", "cuda-root", "dependency-prefix",
                 "python", "node-deps-root", "matlab", "offline-deps", "doc-python", "figures-dir"):
        parser.add_argument("--" + name, type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--build-only", action="store_true", help="Compile and install without packaging.")
    mode.add_argument("--package-only", action="store_true", help="Reuse an already-built configuration.")
    parser.add_argument("--package-docs", action="store_true")
    parser.add_argument("--bundle", choices=("matlab", "python", "matlab+python"), default="")


def select_toolchain(name=None, msys=None, visual_studio=None):
    if name == "msvc":
        if os.name != "nt":
            raise ValueError("MSVC 仅适用于 Windows。")
        choices = [Path(visual_studio).expanduser().resolve()] if visual_studio else installations()
        if len(choices) != 1:
            raise ValueError("请选择一个可用的 Visual Studio x64 安装。")
        return Msvc(choices[0])
    if os.name != "nt":
        if msys or name == "ucrt64":
            raise ValueError("MSYS2 UCRT64 仅适用于 Windows。")
        return None
    if name == "linux":
        raise ValueError("请在 Linux 目标机上生成该计划。")
    choices = [Path(msys).expanduser().resolve()] if msys else detect_msys()
    if len(choices) > 1:
        raise ValueError("检测到多个 MSYS2 安装，请指定 --msys。")
    return choices[0] if choices else None


def path(value):
    # Preserve the identity of Python virtualenv interpreter symlinks.
    return Path(value).expanduser().absolute() if value else None


def make_request(args, source, toolchain, work):
    if args.jobs < 1:
        raise ValueError("--jobs 必须大于零。")
    if args.build_only and (args.bundle or args.package_docs):
        raise ValueError("完整分发包及 API 文档需要启用打包。")
    components, models = csv(args.components), csv(args.models)
    linkage = csv(args.linkage or ("none" if args.product == "toolbox" else "shared"))
    if args.device == "cpu" and args.cuda_root:
        raise ValueError("--cuda-root 需要 CUDA 目标。")
    cuda = args.device == "cuda" or bool(args.cuda_root)
    root = path(args.cuda_root)
    if cuda and not args.package_only:
        cmake = build_cmake(toolchain)
        gpu_models = set(csv(capabilities(cmake, source).get("cuda_models", "")))
        if not gpu_models or ("all" not in models and not gpu_models.intersection(models)):
            raise ValueError(f"所选模型未声明 CUDA 后端：{', '.join(models)}")
        root = Path(resolve_cuda(source, work, cmake, root)["root"])
    if isinstance(toolchain, Msvc):
        work /= "msvc"
    build, prefix = profile_paths(work, args.product, components, models, cuda, args.config)
    return BuildRequest(args.product, source, components, models, linkage,
                           path(args.build_dir) or build, path(args.prefix) or prefix,
                           configuration=args.config, jobs=args.jobs, package_only=args.package_only,
                           package_docs=args.package_docs, package=not args.build_only, bundle=args.bundle,
                           sdk=path(args.sdk_prefix), python=path(args.python), matlab=path(args.matlab),
                           cuda=(root or build) if cuda else None, offline=path(args.offline_deps),
                           node_deps=path(args.node_deps_root), dependencies=path(args.dependency_prefix),
                           custom_prefix=bool(args.prefix), host=HOST_MSVC if isinstance(toolchain, Msvc) else HOST,
                           custom_build=bool(args.build_dir))


def make_plan(args):
    toolchain = select_toolchain(args.toolchain, args.msys, args.visual_studio)
    workspace, work, output = (path.expanduser().resolve() for path in (args.workspace, args.work, args.output))
    explicit = {args.product: args.source_dir.expanduser().resolve()} if args.source_dir else {}
    sources = {role: source.path for role, source in find_sources(workspace, explicit, {}).items()
               if source.status == "ready"}
    if args.product not in sources:
        raise ValueError(f"找不到 {PRODUCTS[args.product]} 源码，请指定 --workspace 或 --source-dir。")
    request = make_request(args, sources[args.product], toolchain, work)
    if isinstance(toolchain, Msvc):
        work /= "msvc"
    run = new_run(output)
    doc_python = path(args.doc_python) or (None if getattr(sys, "frozen", False) else Path(sys.executable))
    tasks = distribution_plan(toolchain, [request], run, work, sources, doc_python=doc_python,
                              figures=path(args.figures_dir))
    git = git_candidates()
    return write_plan(run, tasks, git[0] if git else None), tasks


def main(argv=None):
    parser = argparse.ArgumentParser(prog="openocean-release local", description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    plan_options(commands.add_parser("plan", help="Save a plan and print terminal commands."))
    plan_options(commands.add_parser("build", help="Plan, build, install and optionally package."))
    execute = commands.add_parser("execute", help="Execute a saved local plan.")
    execute.add_argument("plan", type=Path)
    execute.add_argument("--quiet", action="store_true", help=argparse.SUPPRESS)
    execute.add_argument("--server-worker", action="store_true", help=argparse.SUPPRESS)
    execute.add_argument("--resume", action="store_true", help="Reconnect to an interrupted Linux-host run.")
    inspect = commands.add_parser("inspect", help="Read the target's available tools and product options.")
    inspect.add_argument("--workspace", type=Path, required=True)
    inspect.add_argument("--work", type=Path, required=True)
    inspect.add_argument("--toolchain", choices=("ucrt64", "msvc", "linux"))
    inspect.add_argument("--msys", type=Path)
    inspect.add_argument("--visual-studio", type=Path)
    inspect.add_argument("--json", action="store_true", help="Emit the machine-readable target report.")
    cuda = commands.add_parser("prepare-cuda", help="Install the CUDA development components into Release's private directory.")
    cuda.add_argument("--workspace", type=Path, default=Path.cwd())
    cuda.add_argument("--work", type=Path, default=Path.cwd() / ".release-work")
    cuda.add_argument("--source-dir", type=Path, help="Select the source directory of a CUDA-capable product.")
    cuda.add_argument("--toolchain", choices=("ucrt64", "msvc", "linux"))
    cuda.add_argument("--msys", type=Path)
    cuda.add_argument("--visual-studio", type=Path)
    server = commands.add_parser("server", help=argparse.SUPPRESS)
    server.add_argument("operation", choices=("inspect", "prepare", "start", "status", "download", "cancel",
                                               "python-plan", "python-install", "cuda-install", "verify-package"))
    server.add_argument("operands", nargs="*")
    batch = commands.add_parser("batch", help="Plan a distribution with one or more local, SSH or WSL targets.")
    batch.add_argument("configuration", type=Path)
    batch.add_argument("--execute", action="store_true")
    batch.add_argument("--install-python-deps", action="store_true",
                       help="Approve Python environment preparation for the selected targets.")
    organize = commands.add_parser("organize", help="Preview or assemble a release from package manifests.")
    organize.add_argument("--manifest", type=Path, action="append", required=True)
    organize.add_argument("--version", required=True)
    organize.add_argument("--output", type=Path, required=True)
    organize.add_argument("--layout", choices=("separate", "bundle", "matlab"), default="separate")
    organize.add_argument("--workspace", type=Path, help="Documentation source workspace for the MATLAB delivery.")
    organize.add_argument("--toolbox-source", type=Path, help="Override the Toolbox source for the MATLAB delivery.")
    organize.add_argument("--doc-python", type=Path, help="Interpreter for the MATLAB documentation generator.")
    organize.add_argument("--figures-dir", type=Path, help="Local MATLAB results and figures for the manual.")
    organize.add_argument("--include", action="append", help="Include a preview ID. Repeat for multiple entries.")
    organize.add_argument("--docs", action="store_true", help="Generate one offline manual for the selected packages.")
    organize.add_argument("--verify", choices=("selected", "all"), default="", help="Run the selected delivery checks.")
    organize.add_argument("--special", action="append", default=[], help="Include an applicable model feature check.")
    organize.add_argument("--validation-output", type=Path, help="Keep validation results here even if delivery is paused.")
    organize.add_argument("--execute", action="store_true")
    fetch = commands.add_parser("fetch", help="Download a selected package from a completed SSH run.")
    fetch.add_argument("plan", type=Path)
    fetch.add_argument("task")
    fetch.add_argument("path")
    msvc = commands.add_parser("msvc-product", help=argparse.SUPPRESS)
    msvc.add_argument("request")
    msvc.add_argument("output", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.action == "organize":
            from .local_distribution import assemble_distribution, load_artifacts, plan_distribution

            artifacts = load_artifacts(args.manifest)
            selected = args.include if args.include is not None else [item.id for item in artifacts if not item.covers]
            plan = plan_distribution(artifacts, selected, args.version, args.output, args.layout,
                                     workspace=args.workspace, toolbox=args.toolbox_source,
                                     doc_python=args.doc_python, figures=args.figures_dir, docs=args.docs,
                                     validation=args.verify, specials=args.special, work=args.validation_output)
            print(plan.destination)
            included = {row.item.id for row in plan.entries}
            for row in plan.entries:
                print(f"{row.item.id}\t{row.status}\t{row.path}")
            for item in artifacts:
                if item.id not in included:
                    print(f"{item.id}\t未选\t{item.original}")
            if plan.generate_docs:
                print("离线文档\t生成\tdocs/OpenOcean-Field-Toolbox-docs.zip")
            if plan.validation:
                from .local_validation import preview_delivery_validation
                for task in preview_delivery_validation(plan, plan.entries):
                    print(f"{task['id']}\t{task['status']}\t{task.get('reason', '')}")
            if plan.archive_name:
                print(plan.destination / plan.archive_name)
            if args.execute:
                assemble_distribution(plan)
                print(plan.destination / "manifest.json")
            return 0 if plan.ready else 2
        if args.action == "execute":
            return run_worker(args.plan, terminal=not args.quiet, server_worker=args.server_worker, resume=args.resume)
        if args.action == "server":
            from .local_ssh import serve
            result = serve(args.operation, args.operands)
            if result is not None:
                print(json.dumps(result, ensure_ascii=True, default=str), flush=True)
            return 0
        if args.action == "prepare-cuda":
            from .local_targets import prepare_target_cuda

            print(json.dumps(prepare_target_cuda(vars(args), args.source_dir), ensure_ascii=True), flush=True)
            return 0
        if args.action == "inspect":
            from .local_targets import inspect_target
            result = inspect_target(vars(args))
            if args.json:
                print(json.dumps(result, ensure_ascii=True, default=str))
            else:
                print(result["host"], result["workspace"])
                for name, tool in result["tools"].items():
                    print(name, tool["version"], tool["path"])
                for role, source in result["roles"].items():
                    print(role, source["status"], source["path"])
                    for component, reason in source.get("errors", {}).items():
                        if reason:
                            print(" ", component, reason)
            return 0
        if args.action == "batch":
            from .local_batch import apply_python_plans, prepare_batch, python_plans

            document = read_json(args.configuration)
            plans = python_plans(document)
            for target, setup in plans.items():
                if setup["status"] == "install":
                    print(target, json.dumps(setup, ensure_ascii=False), flush=True)
            document = apply_python_plans(document, plans, install=args.install_python_deps,
                                          activity=lambda stage, message: print(f"[{stage}] {message}", flush=True))
            plan, tasks = prepare_batch(document)
            print(f"Plan  {plan}\n{execution_command(plan)}", flush=True)
            return run_worker(plan, terminal=True) if args.execute else 0
        if args.action == "fetch":
            from .local_ssh import fetch_package
            print(fetch_package(args.plan, args.task, args.path))
            return 0
        if args.action == "msvc-product":
            from .local_msvc import compile_product
            return compile_product(json.loads(args.request), args.output)
        plan, tasks = make_plan(args)
        print(f"Plan  {plan}", flush=True)
        if args.action == "plan":
            print(execution_command(plan))
            for task in tasks:
                print(f"{task['name']}  ·  {shell_command(task['command'])}")
            return 0
        return run_worker(plan, terminal=True)
    except (KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"openocean-release local: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
