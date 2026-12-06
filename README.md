# OpenOcean Release

源码库各自运行 CI；这个仓库负责把指定源码 SHA 编译成包、在 ci_server 封存，并按需公开发布。日常操作在任意已获仓库权限的账户下进行，不必在这台电脑上编译，也不用修改 YAML 或提交一次性配置。

## 日常操作

首次使用先在仓库目录执行 `python3 -m pip install -r requirements.txt`；本机只需 Python、PyYAML 和 GitHub CLI。

```bash
gh auth login                      # 每位操作者只需登录自己的 GitHub 账户
python3 main.py init               # 首次生成 Git 忽略的全量公开发布示例 release.local.py
# 在 IDE 中编辑 release.local.py
python3 main.py plan               # 只显示计划，无需 runner.yaml、token 或服务器连接
python3 main.py submit preview     # 先设置 publish(False)；可反复预览
python3 main.py submit release     # 正式封存；publish(True) 时公开发布
```

`release.local.example.py` 是完整的全量编译、全量公开发布案例：列出全部七个库的 ref，选择六库的 Linux/Windows 原生包、双平台 Python 包和 Windows MATLAB 包，并显式设置 `publish(True)`。通过 `init` 复制后，按注释修改即可；只预览或只封存时，把它改成 `publish(False)`。

`release.local.py` 使用 [`Model`、`Platform` 和 `ReleasePlan`](release.local.example.py)。下面是局部编译、不公开发布的例子：

```python
from openocean_release.plan import Model, Platform, ReleasePlan

plan = ReleasePlan()
plan.ref(Model.PE, "my-branch-or-exact-sha")
plan.native(Model.PE, platforms=(Platform.WINDOWS,))
plan.version("auto")
plan.notes("# PE update\n\n说明改动和测试结果。")
plan.publish(False)
```

`ref()` 可以调用多次，为任意一个或多个库选择 ref。未指定的库沿用仓库内固定 SHA。`native()` 选择单库或多库原生包（Windows WI 构建还需 Toolbox 中的 Eigen 定位脚本）；`python()` 和 `matlab()` 选择集成包，自动包含全部七个源码库。正式 MATLAB 包完整重编。`plan.build(False)` 只用于以后公开已经封存的版本：

```python
plan = ReleasePlan().existing_release("2026.9.26.1").publish(True)
```

提交的 Actions 参数只含 ref、产物选择、版本、发布文字及公开开关。`submit` 使用当前用户的 `gh` 登录；每次发布无需修改 YAML 或创建配置 commit。计划及发布文字会出现在工作流输入中，切勿把凭据写进去。

## 找到构建结果

### Windows 本地发布工具

解压 Windows 便携包后双击 `OpenOcean-Release.exe`。从源码可执行 `python main.py gui`，需要先安装 `.[gui]`。

左侧图标栏切换「构建与打包」「发版整理」「离线文档」和「任务中心」。构建页顶部切换主机，左侧模型树负责勾选库与模型，右侧设置组件、Static／Shared 和 CUDA。预览和执行结果使用同一张产物表，日志留在任务中心。界面使用 [PySide6-Fluent-Widgets](https://github.com/zhiyiYo/PyQt-Fluent-Widgets/tree/PySide6)，许可证随便携包附带。对外分发适用[上游许可条款](https://qfluentwidgets.com/pages/about/#license)。

1. 在「构建与打包」勾选本机 UCRT64、本机 MSVC 或 Linux 主机。Linux 主机可选择 SSH 配置别名、IP 地址或主机名，或 Windows 上已安装的 WSL 发行版。SSH 使用本机 OpenSSH 的密钥或代理，首次连接需先信任服务器主机密钥。WSL 直接用 `wsl.exe` 执行，使用发行版默认用户和 Linux 路径。
2. 点「查询所选主机」。Release 读取系统、工具链、源码、Python、SDK 和登记产物。每台主机的「显示路径与依赖」默认展开，可以手动收起。需要指定本机库路径、选择远端分支或克隆缺失的库时，打开「本机源码与分支」。SSH 端缺源码或缺 Release 时，可确认后上传到独立目录。
3. 点「选择打包内容」。为每台主机选择库、模型、组件、链接方式，指定分发目录，再预览构建计划。仅选 RAMGeo Standalone 时只需 PE。选择 FieldCore 接入时，Release 先从 Core 源码构建所需的 FieldCore SDK，同配置沿用增量构建目录。
4. 「任务中心」的「过程日志」显示连接、环境检查和进度，「终端日志」显示编译、安装和打包的完整输出，「分发产物」可以打开文件或下载 Linux 包。批次目录中的 `workflow.log` 和 `build.log` 可分别查看。

在执行预览中可点「复制终端命令」。Release 保存本批的 `plan.json`，并复制 PowerShell 可直接执行的命令。「开始执行」也调用同一个 `local execute` 入口。每批有独立的输出目录，`run.json` 记录任务、源码与产物，`build.log` 保留完整日志。

在「分发目录」下可填本批的「分发版本号」，例如 `3.1.0`。产物归档到 `v3.1.0/run-…/`，同一版本的多批构建各用独立目录。版本号显示在预览与构建日志中，并写入 `manifest.json` 的 `release_version`。各库的 SDK、wheel 等仍沿用源码中的版本。留空时使用原来的批次目录。`local batch` 的配置也可指定 `release_version`。

### Field、Toolbox 与 Release

| 层 | 运行方式 |
|---|---|
| 模型库 / FieldCore | 构建、安装和输出基础包及清单。Standalone 可以直接计算。FieldCore 在计算时组织请求、批次和结果。 |
| Toolbox | 提供 MATLAB/Python 调用入口、公开算例和统一网页骨架。通用和特化算例均在 Toolbox 登记。 |
| Release | 从源码构建或导入基础包。按实际选中的文件限定文档、图件和验收，再组装正式版本目录或跨平台 ZIP。 |

模型 TUI 的产物可以单独使用，也可以在「发版整理」导入作为正式交付的输入。
离线文档和验收由 Release 选择。文档的配置与启动、模型与 API、算例和公共契约四个入口
在完整版与精简版中共用，包范围控制模型卡片、语言、下载和图件。

### 整理本地发版

在「发版整理」导入单库 TUI 或 Release 批次的 `manifest.json`，也可从「分发产物」点「加入发版整理」。填版本并预览后，可保持各包分开，或合成一个跨平台 ZIP。版本目录先分 `windows/` 和 `linux/`，再分 UCRT64、MSVC 或 Linux 编译器和架构，子目录区分 CLI、C、C++ 和 wheel。WASM 与共享离线文档各有独立入口。

```powershell
python main.py local organize --manifest "D:\RayMode\manifest.json" --manifest "D:\LinuxBatch\manifest.json" `
  --version 20261129.1.0.0 --output "D:\Releases" --layout bundle --execute
```

省略 `--execute` 即可预览。终端默认选择所有程序和 SDK 产物，用重复的 `--include <ID>` 指定部分产物或附加已有文档。新 C／C++ SDK 分包保留其依赖，旧联合 SDK 进入 `sdk/`。清单记录最终路径与原库版本。正式发布命令继续使用服务器封存的产物。

在整理预览勾选「生成匹配的离线文档」可为当前所选产物生成一份文档，命令行对应
--docs。验收默认关闭。使用 --verify selected 执行精选验收，--verify all 执行全量，
并用 --special pec 或 --special cuda 指定专项。必测项未通过时，最终目录不会发布，
基础包及 validation-v<版本>/run-*/report.json 继续保留。SSH／WSL 验收使用原始构建计划，
对应主机的 Toolkit、编译器和 Toolbox 算例源码需就绪。

#### MATLAB 专用交付

在「发版整理」导入含完整 `.mltbx` 的分发清单，勾选一个安装包，再选择「MATLAB 交付」。
Release 读取「离线文档」中设置的源码工作区、文档 Python 和可选图件目录。Toolbox 源码可在「本机源码与分支」中覆盖。
预览后执行，ZIP 内包含已有 `.mltbx` 和 MATLAB 专用离线文档。分发清单留在 ZIP 外。
文档保留十个模型的 MATLAB 算例、OOF 2.0 及 FieldCore 公共契约。图件目录有 PEC 记录时，文档附带 ARR 和 RAY。
该流程使用现有安装包，无需 MATLAB、Doxygen、模型编译或求解。

```powershell
python main.py local organize --manifest "D:\Toolbox\manifest.json" `
  --layout matlab --version 2026.12.5.1 --output "D:\Releases" `
  --workspace "D:\FieldSources" --figures-dir "D:\FieldResults\figures" --execute
```

有多个 `.mltbx` 时，用 `--include <ID>` 选择一个。
需要使用另一个 Toolbox 工作树时传入 `--toolbox-source`，便携版终端调用还可传入 `--doc-python`。

单台和多台主机使用同一个构建入口。克隆支持按名称选择远端分支，也可指定标签或提交。需要完整离线站点时，从「离线文档」选择 Python、Doxygen 和可选的图件目录。

MSVC 使用 x64 Visual Studio Build Tools 和官方 x64 CPython。原生 SDK、CLI、FieldCore 和独立 wheel 与 UCRT64 分开登记。完整 MATLAB 安装包与七库 Python 离线套件通过现有 UCRT64 入口交付。

所有 Field 库使用相同的构建流程。Release 从各库的能力声明读取可用模型和执行后端，按目标主机查询环境，再按所选组件调用本库构建入口。选择 CUDA 时，Release 调用该库的 `tools/cuda/sdk.cmake`，让模型库按自身构建规则验证 Toolkit。可通过界面的 CUDA 开发目录或 `--cuda-root` 覆盖路径。当前 RAM 和 RAMGeo 提供 CUDA，使用 NVRTC 从源码生成 PTX，Python 绑定依所选产物启用。

Field 库新增 CUDA 后端时，在 `cmake/query.cmake` 的 `capabilities` 中公开 `cuda_models`，存在 `asset.json` 时同步后端声明，并提供 `tools/cuda/sdk.cmake`。该脚本接收 `OO_CUDA_ROOT` 指定目录或 `OO_CUDA_SEARCH` 补充候选。指定目录时输出一个 JSON 对象，自动发现时输出数组。每个条目包含 `root` 和 `version`。`build.sh --cuda-root` 和 Release 使用同一探测入口。现有 Field 库补齐 CUDA 实现和此接口后，即可沿用 UCRT64、MSVC、SSH 和 WSL 的构建流程。

Windows 的构建和安装目录留空时，由 Release 在本机用户目录下分配短路径。UCRT64 和 MSVC 各有独立的构建记录，匹配的配置可以继续增量构建或仅打包。执行预览显示实际编译和安装目录。原生包和 wheel 在短路径暂存，完成后发布到所选分发目录。已有显式构建目录和安装目录仍可使用。如果 Windows 用户目录本身很深，可通过 `OPENOCEAN_SHORT_BUILD_ROOT` 指定一个可写的短目录。

Linux 作业由服务器保留。Windows 断线后可在「任务中心」的「终端日志」重连，也可打开旧的 `plan.json` 再重连。关闭自动下载时，从「分发产物」选择一个 Linux 包下载。本批次的 `manifest.json` 汇总已完成的包。启用 API 文档时，Toolbox 用通过源码核对的成功产物生成一次站点和 ZIP。

路径、分发版本号、克隆版本、产品勾选和构建参数自动保存在 EXE 同目录的 `config.json`。从源码启动时，文件位于 `main.py` 同目录。已有 Git 工作树以当前状态参与构建。克隆使用本机 Git 凭据。

Release 从各库根目录的 `asset.json` 读取语言、组件、模型、链接类型及 CPU／CUDA 能力。实际依赖和最终组合仍由本库 CMake 校验。功能所需工具缺失时，界面显示原因并禁用对应的新增选择。已经勾选的不可用选项保留，便于取消或补齐环境。MATLAB 接口 ZIP 和需要本机 MATLAB 的完整 `.mltbx` 分别检查。

自动查找工作区内的源码和已登记构建，以及本机 Git、MSYS2、Python、MATLAB 和 CUDA／Node 依赖。明确指定的路径优先。匹配的已登记构建只有一份时，「仅打包」直接复用构建与安装记录；多个候选可从下拉列表选择。

「仅打包」选择原构建目录和匹配的组件、模型及链接选项。该模式使用已有源码入口和登记产物，缺少任一项时提示具体路径。构建依赖安装到工作目录，分发目录只收录勾选的包。

### 准备 Python 构建环境

主机查询检测 Python 路径。预览构建计划时，只为选中的 Python 产物检查构建包，并合并实际需要从源码构建的 Core 或 provider 依赖。已有匹配环境直接复用。否则 Release 显示目标机、venv 路径、安装内容和来源，确认后创建环境并安装，再用原构建规则复查。新的 Python 路径保存到对应主机配置。「仅打包」使用原有产物及匹配解释器，跳过安装。

- **UCRT64** 使用选定 MSYS2 中的 Python。其原生 NumPy、Pydantic 和 matplotlib 用 MSYS2 包，缺项会列在确认页。venv 复用同一套 UCRT64 原生包，其他依赖用 pip。
- **MSVC** 使用官方 Windows x64 CPython。没有可用解释器且已安装 WinGet 时，可经确认安装用户级 Python 3.12。
- **SSH Linux** 在服务器工作目录创建 venv。服务器需要更新到同版 Release，可以通过「上传 SSH 源码」上传配套的 Release。目标机需提供 Python、venv 组件和所选绑定需要的开发文件。

需要新建 Python 环境时，Release 在所选主机保存本次的 `requirements.txt`，用该环境的 `pip install -r` 从 PyPI 安装匹配的包。批次 CLI 支持 `local batch <配置> --install-python-deps` 明确授权安装。单库构建继续使用现有 `build.sh --python <解释器>`。

### 随分发包附带 API 文档

在「选择打包内容」为需要说明书的产品勾选「附带 API 文档」。本批成功打包的对应产品共用一个 Toolbox 样式的站点，在批次目录下的 `docs/` 查找站点与 ZIP。导航、搜索、参数卡片、调用代码和下载文件沿用实际分发范围。比如 RAMGeo C++ Shared 对应 RAMGeo 的 C++ 示例与动态链接说明。

文档使用「离线文档」所选的 Python 和可选 `figures/` 目录。按需站点从各库的文本声明数据生成，无需 Doxygen。Release 在预览时可补齐 Toolbox 文档源码。「仅打包」从工作目录的 `documentation-cache/` 复用同范围站点。完整离线网站仍使用下节的独立入口。

### Windows 和 Linux 本地命令行

在目标机器上用 `local plan` 保存计划和预览终端命令，或用 `local build` 直接编译、安装和打包。两种方式都调用各库的 `build.sh`。下面的例子生成 RAMGeo 的原生 Shared SDK 和 CLI。

```bash
python3 main.py local plan --workspace /path/to/field-sources \
  --product pe --models ramgeo --components cpp,cli --linkage shared \
  --work ./release-work --output ./dist --jobs 4

python3 main.py local execute /path/to/run/plan.json
```

计划保存目标平台和本机路径，可执行一次。更换平台或重跑时重新生成计划。`local build --package-only` 可以复用同一 `--work` 中匹配的构建，或者用 `--build-dir` 和 `--prefix` 指向已登记产物。Linux 原生包为 `.tar.gz`，Windows UCRT64 原生包为 ZIP。完整 `.mltbx` 和七库 Python 离线包继续使用 Windows 分发规则。

在 Windows，`local build --toolchain msvc` 可选择 Visual Studio 构建，多个安装时用 `--visual-studio` 指定。用 `--device cuda` 自动查找开发文件，`--cuda-root` 可覆盖自动选择。在缺少开发文件的主机上，可以显式调用 `local prepare-cuda --workspace <源码目录> --work <构建目录>` 下载并验证所需组件。Windows 的隔离安装由 UCRT64 和 MSVC 共用，Linux 在指定的工作目录下安装。已有自动化可以继续指定 `--sdk-prefix`。 `local inspect --workspace <源码目录> --work <构建目录> --json` 返回当前目标的能力。多目标执行计划可在终端通过 `local execute <plan.json> --resume` 重连。

维护者在官方 Windows x64 CPython 3.11+ 虚拟环境安装本项目及 `.[desktop-build]` 后，运行 `python tools/package_desktop.py`，便携 ZIP 写到 `dist/desktop/`。可通过 `--output` 指定其他目录。服务器预览、封存和公开发布继续使用现有命令。

### 本地离线文档

Toolbox 的 `tests/acoustic/main.m` 在 MATLAB 实算或重绘完成时打印本机的 `figures/` 目录。将这个目录传给 Release：

```powershell
python main.py docs --workspace "E:\phD_sysu\xp_project" --figures-dir "E:\Field Results\run-001\figures" --output "E:\Field Packages"
```

`--figures-dir` 指向包含 `manifest.json` 的目录。保留该目录的内部结构即可移动到其他盘符。`--workspace` 下放五个模型库、Core 和 Toolbox，默认取 Release 的上一级目录。省略图件目录时生成无图版。完整离线包保存在输出目录的 `docs/OpenOcean-Field-Toolbox/full/`，无图版使用同级 `full-text/`。从相应目录的 `manifest.json` 找到站点入口和 ZIP。

安装可选依赖 `pip install ".[gui]"` 后，可用 `python main.py docs --gui` 选择同样的目录。这个命令在本机打包。公共 GitHub Release 只接受无图产物，包括检查嵌套的 MATLAB 安装包。图件包及其离线 ZIP 通过本地渠道分发。

### 服务器封存与公开发布

预览工作流接受开发分支，不创建 tag、不公开发布，也不上传 Actions artifact。运行摘要打印每个文件的**服务器绝对路径和 SHA256**。预览默认位于 `/mnt/repo/ci/previews/<Actions-run-id>/<release-id>/assets/`，超过 7 天的预览目录由下一次预览清理。文件仍需现有服务器权限获取。

正式封存位于 `/mnt/repo/ci/release/<release-id>/assets/`；摘要同样打印目录、文件名和校验和，封存目录不会被预览清理。`ReleasePlan()` 默认 `publish(False)`，完整示例显式开启了 `publish(True)`。只有 `submit release` 且显式 `publish(True)` 才创建公开 tag 和 GitHub Release。发布已有封存版本也使用正式工作流。旧版封存版本保持可发布。

正式封存前，工作流把本次依赖库的 ref 锁定为 SHA，核验各库在**相同 SHA** 上的 CI 成功，并核验启动者本人能读取这些私有库。Core 和 Toolbox 要求 `ci.yml`；RayMode、NormalMode、PE、WI、Couple 同时要求 `ci.yml` 与 `tests.yml`。CI 由源码库维护，Release 只查询结果。预览可在 CI 尚未完成时构建，但仍核验操作者源码读取权限。

当前默认固定的 NormalMode、PE 旧 SHA 没有这些 CI 运行记录；选择集成包时，需先让它们的目标 SHA 跑完源码库 CI，再在 `release.local.py` 指向该 SHA。门禁会在编译前列出缺少的仓库和工作流。

## 凭据、配置和权限

| 位置/角色 | 需要什么 | 用途 |
| --- | --- | --- |
| 普通发布者的电脑 | 自己的 `gh auth login`，对 Release 仓库的写权限和本次依赖私有源码库的读权限 | 提交任务；不需要手动 `export` token，也不需要 SSH 密钥或 `runner.yaml` |
| Release 仓库的 Actions Secret | `OOA_FIELD_READ_TOKEN` | ci_server 读取私有源码、查询源码库 CI 与操作者权限；本轮沿用由 `lyy-cn` 配置的凭据，其他操作者无需知道其值 |
| 正式公开发布的工作流 | 该次工作流自带的 `GITHUB_TOKEN`，`contents: write` | 仅在 `publish(True)` 时创建 tag 和公开 GitHub Release |
| ci_server 管理员 | `/home/ci_server/.config/openocean/runner.yaml` 及其中指向的服务器/Windows VM 路径和 SSH 文件 | 机器配置；仅机器路径变化时维护 |

**本机没有 `runner.yaml` 完全正常。**两个手动 Actions 工作流运行在 ci_server 的 self-hosted runner，默认读取其账户拥有的 `/home/ci_server/.config/openocean/runner.yaml`。只有这份服务器配置需要保留，管理员按 [字段说明](docs/runner-environment.md) 维护，普通发布者无需复制填写。凭据和机器配置不进入提交参数；运行摘要会显示产物的服务器路径。`OPENOCEAN_RUNNER_CONFIG` 仅供管理员在服务器上调整位置。

管理员负责保持 runner、Windows VM、固定 Docker 镜像、服务器配置和 Actions Secret 可用。普通发布者负责选择有成功 CI 的 ref、检查 `plan`、查看 Actions 摘要并凭现有服务器权限取包。源码仓库的 CI 配置由各源码库维护。

## 兼容入口和技术文档

仓库根目录不再提供 `release.yaml` 或 `runner.example.yaml`。计划由 Python 代码生成内部配置；默认 ref 与固定产物合同位于 [defaults.py](openocean_release/defaults.py)，日常只修改 `release.local.py`。

旧封存目录里的 `release-config.yaml`、`release-lock.yaml` 等记录继续读取和校验，发布旧封存版本不依赖已经删除的根目录文件。管理员的 `python3 main.py publish --release-id ...` 命令，以及自行提供旧 YAML 的高级构建入口仍保留。产物和校验规则见 [release contract](docs/release-contract.md)；服务器机器依赖见 [runner environment](docs/runner-environment.md)。
