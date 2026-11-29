"""Read the source repository's public build menu description."""

from .local_build import capabilities, csv, query, read_json


def read_asset(root, role, cmake=None):
    path = root / "asset.json"
    if not path.is_file():
        if cmake is None:
            raise ValueError(f"旧版源码缺少 {path.name}，请选择 UCRT64 CMake 查询能力。")
        caps = capabilities(cmake, root)
        components = {}
        for name in csv(caps["components"]):
            kinds = []
            for kind in csv(caps["linkages"]):
                if kind == "none" or name == "wasm":
                    continue
                try:
                    query(cmake, root, "plan", {"OO_REQUEST_COMPONENTS": name, "OO_REQUEST_MODELS": "all",
                                                "OO_REQUEST_LINKAGE": kind})
                except ValueError:
                    continue
                kinds.append(kind)
            components[name] = {"languages": { "cpp": ["cpp"], "c": ["c"], "fieldcore": ["cpp"],
                                               "python": ["python"], "matlab": ["matlab"],
                                               "wasm": ["javascript", "typescript"]}.get(name, []),
                                "linkages": kinds}
        models = [name for name in csv(caps["models"]) if name != "none"]
        data = dict(role=caps["role"], languages=sorted({lang for item in components.values() for lang in item["languages"]}),
                    components=components, models=models, backends=dict(cpu=models, gpu=list(csv(caps["cuda_models"]))),
                    linkages=[kind for kind in csv(caps["linkages"]) if kind != "none"],
                    wasmModels=list(csv(caps["wasm_models"])))
    else:
        data = read_json(path)
        validate_asset(data)
        if cmake:
            caps = capabilities(cmake, root)
            actual = {"components": tuple(data["components"]), "models": tuple(data["models"]) or ("none",),
                      "linkages": tuple(data["linkages"]) or ("none",), "cuda_models": tuple(data["backends"]["gpu"]),
                      "wasm_models": tuple(data["wasmModels"])}
            if caps["role"] != role or any(set(csv(caps[key])) != set(values) for key, values in actual.items()):
                raise ValueError(f"{path} 与源码构建能力不符，请更新 asset.json。")
    if data["role"] != role:
        raise ValueError(f"目录中实际库为 {data['role']}，当前需要 {role}。")
    return data


def validate_asset(data):
    def names(values):
        return isinstance(values, list) and all(isinstance(value, str) and value for value in values)

    try:
        components = data["components"]
        valid = isinstance(data["role"], str) and isinstance(components, dict) and bool(components)
        valid &= all(names(data[key]) for key in ("languages", "linkages", "models", "wasmModels"))
        valid &= all(names(data["backends"][key]) and set(data["backends"][key]) <= set(data["models"])
                     for key in ("cpu", "gpu"))
        valid &= set(data["wasmModels"]) <= set(data["models"])
        valid &= all(set(info["languages"]) <= set(data["languages"]) and names(info["languages"])
                     and set(info["linkages"]) <= set(data["linkages"]) and names(info["linkages"])
                     for info in components.values())
    except (KeyError, TypeError):
        valid = False
    if not valid:
        raise ValueError("asset.json 的语言、组件、模型、链接类型或后端声明无效。")
