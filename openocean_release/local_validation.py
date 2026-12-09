"""Validate explicitly selected release artifacts and persist evidence before publication."""

import json
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory, mkdtemp

from .local_build import external_options
from .local_distribution import artifact_products
from .local_ssh import LinuxTarget, safe_member


def json_write(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def request(plan, rows):
    products = []
    for row in rows:
        if row.status != "就绪" or row.item.data["kind"] == "docs":
            continue
        product, = artifact_products((row.item.data,))
        products.append({**product, "artifact": str(row.item.source),
                         "artifact_id": row.item.id, "role": row.item.data["role"]})
    return {"mode": plan.validation, "specials": plan.specials, "products": products}


def invoke(plan, arguments):
    repositories, python, _ = plan.documentation
    toolbox = repositories["toolbox"]
    return subprocess.run([str(python), "-B", "-X", "utf8", str(toolbox / "tools/release_case.py"), *arguments],
                          cwd=toolbox, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          **external_options())


def preview_delivery_validation(plan, rows):
    with TemporaryDirectory(prefix="oo-validation-plan-") as directory:
        path = Path(directory) / "request.json"
        json_write(path, request(plan, rows))
        result = invoke(plan, ["plan", str(path)])
    if result.returncode:
        raise ValueError("无法生成验收计划。\n" + result.stderr.strip())
    return json.loads(result.stdout)


def collect_figures(directory, sources):
    if not sources:
        return None
    directory.mkdir()
    entries = {}
    features = {}
    def copy_member(root, member):
        source = safe_member(root, member)
        target = safe_member(directory, member)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)

    for root in sources:
        data = json.loads((root / "manifest.json").read_text(encoding="utf-8-sig"))
        for row in data["figures"]:
            key = row["case"], row["model"], row["kind"]
            if key in entries:
                continue
            for slot in ("input", "standalone", "fieldcore", "fieldcaseInput", "fieldcase"):
                if row.get(slot):
                    copy_member(root, row[slot])
            entries[key] = row
        for row in data.get("results", ()):
            if row["id"] in features:
                continue
            for key in ("input", "fieldcaseInput", "fieldcaseSource"):
                if row.get(key):
                    copy_member(root, row[key])
            for path in row["files"].values():
                copy_member(root, path)
            features[row["id"]] = row
    json_write(directory / "manifest.json", {"schema": "openocean.docs.figures/v1",
        "figures": list(entries.values()), "results": list(features.values())})
    return directory


def run_remote_validation(item, task, dependency):
    remote_plan = item.data.get("remote_plan")
    local_plan = item.manifest.parent / "plan.json"
    if not (remote_plan and item.remote and local_plan.is_file()):
        return {"status": "missing-dependency", "reason": "未找到原 Linux 构建计划，请在对应主机验收。"}
    plan = json.loads(local_plan.read_text(encoding="utf-8-sig"))
    source = next((node for node in plan["tasks"] if node.get("remote_plan") == remote_plan), None)
    if source is None:
        return {"status": "missing-dependency", "reason": "原构建计划缺少对应的 SSH／WSL 主机。"}
    target = LinuxTarget(source["connection"])
    workspace = source.get("validation_source") or str(target.release.parent / "OpenOcean-Field-Toolbox")
    public = {**task}
    if public.get("snapshot"):
        public["frozen_input"] = json.loads(Path(public.pop("snapshot")).read_text(encoding="utf-8"))
    if public.pop("core_sdk", ""):
        if dependency is None or dependency.data.get("remote_plan") != remote_plan or not dependency.remote:
            return {"status": "missing-dependency", "reason": "远端验收需要同一批次的 FieldCore SDK 成品。"}
    return target.call("verify-package", remote_plan, item.remote, workspace,
                       document={"task": public, "size": item.size,
                                 "core_sdk": dependency.remote if dependency else ""}, timeout=3600)


def run_delivery_validation(plan, rows):
    plan.work.mkdir(parents=True, exist_ok=True)
    root = Path(mkdtemp(prefix="run-", dir=plan.work))
    tasks = preview_delivery_validation(plan, rows)
    json_write(root / "plan.json", tasks)
    report = root / "report.json"
    evidence = {"schema": "openocean.release.validation/v1", "policy": plan.validation, "tasks": tasks}
    figures = []
    items = {row.item.id: row.item for row in rows}
    for index, task in enumerate(tasks, 1):
        if task["status"] != "planned":
            continue
        case_dir = root / f"{index:03d}-{re.sub(r'[^A-Za-z0-9_.-]', '_', task['id'])}"
        source = case_dir.with_suffix(".request.json")
        json_write(source, task)
        try:
            item = items.get(task.get("artifact_id"))
            if item and item.data.get("remote_plan"):
                result = run_remote_validation(item, task, items.get(task.get("core_sdk_id")))
                task.update({key: result[key] for key in ("status", "reason", "remote_report") if key in result})
                (root / f"{index:03d}.log").write_text(result.get("log", ""), encoding="utf-8")
                continue
            process = invoke(plan, ["run", str(source), "--output", str(case_dir)])
            (root / f"{index:03d}.log").write_text(process.stdout + process.stderr, encoding="utf-8")
            if process.returncode == 0:
                data = json.loads(process.stdout)
                if data.get("figures"):
                    figures.append(Path(data["figures"]).resolve())
                task["status"] = "passed"
            else:
                task["status"] = "missing-dependency" if process.returncode == 3 else "failed"
                task["reason"] = (process.stderr or process.stdout).strip()[-2500:]
        except (OSError, ValueError) as error:
            task["status"], task["reason"] = "failed", str(error)
        except KeyboardInterrupt:
            task["status"] = "cancelled"
            break
        finally:
            json_write(report, evidence)
    for task in tasks:
        if task["status"] == "planned":
            task["status"] = "not-run"
    json_write(report, evidence)
    html = report.with_suffix(".html")
    try:
        rendered = invoke(plan, ["report", str(report), "--output", str(html)])
        if rendered.returncode:
            (root / "report-render.log").write_text(rendered.stderr, encoding="utf-8")
    except OSError as error:
        (root / "report-render.log").write_text(str(error), encoding="utf-8")
    if not tasks or any(task["status"] != "passed" for task in tasks):
        raise ValueError(f"必测项未通过，已暂停正式交付。验收报告：{report}")
    return report, collect_figures(root / "figures", figures)
