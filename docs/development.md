# 开发与版本管理

## 安装与验证

在 Windows x64 的 PowerShell 中进入仓库根目录。开发解释器由 `.python-version` 指定，Python 和 Rust 依赖分别由 `uv.lock` 和 `Cargo.lock` 锁定。安装 Rust 1.88 或更新版本、rustfmt、Clippy 和宿主链接器。Windows x64 推荐 MSVC 工具链，使用 GNU 工具链时需让 GCC 与 dlltool 可用。`uv sync` 会通过 maturin 构建 PyO3 扩展，Rust 源码变化会触发重建。重建前退出正在使用此仓库扩展的桌面进程。

```powershell
. .\scripts\dev-env.ps1
uv sync --locked
$env:PYO3_PYTHON = (Resolve-Path .venv\Scripts\python.exe).Path
cargo fmt --all -- --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked
uv run --locked seekfolio
uv run --locked python -m seekfolio --check --data-dir .\data\check
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked pytest
uv build --no-sources
```

每个新的 PowerShell 会话先加载 `scripts/dev-env.ps1`。脚本只设置当前会话的路径，uv、受管 Python、Python 字节码和临时文件写到仓库的 `data/`。Ruff、pytest 和 jieba 也在该目录使用项目缓存。命令通过 Git 忽略的 `data/library/` 访问默认资料库。

`--check` 会初始化或检查数据库，并取得新旧版本的数据目录锁。检查正在使用的资料库前，先退出该目录对应的窗口和托盘进程；也可使用上例的独立 `--data-dir`。旧版资料库的路径与冲突处理见 [README](../README.md#从-filemind-升级)。

桌面测试默认使用 Qt 离屏平台，可在 Windows 交互会话中用原生插件复测。

```powershell
$env:QT_QPA_PLATFORM = 'windows'
uv run --locked pytest tests/test_window.py
```

`uv build` 在 `dist/` 生成源码包和 Python wheel。GitHub Actions 对发往 `main` 的变更运行 Windows 检查。更新依赖时提交 `pyproject.toml` 和 `uv.lock`，并使用锁文件重新验证。

## 构建 Windows 安装包

在 Windows x64 上准备 Inno Setup 7 的 `ISCC.exe`，并查看其[官方许可与下载说明](https://jrsoftware.org/inno-setup/downloads)。在仓库根目录执行：

```powershell
. .\scripts\dev-env.ps1
uv sync --locked --group packaging
.\scripts\build-windows.ps1 -InnoCompiler 'C:\path\to\ISCC.exe'
```

脚本使用锁定的 PyInstaller、每次独立的工作目录和缓存，下载并校验固定版本的 BGE 与 MobileNetV3 模型，再生成 `dist\SeekFolio-0.2.0.dev1-Setup.exe`。也可传入 `-BgeModel` 和 `-ImageModel` 指向已有模型，脚本会校验并复制，不修改原文件；图片模型的 JSON 类别表须与 ONNX 文件同目录同名。输出文件已存在时脚本会停止，避免覆盖。构建中间文件位于 Git 忽略的 `build/`。

安装包使用 GUI 入口和独立的控制台子进程，共享冻结运行库；OCR 权重、模型归属、第三方许可和 Qt 许可说明随包提供。开发验收可使用 `-IncludeTester` 生成额外的测试探针，安装器仍会排除该可执行文件；发布构建不应使用此选项。安装器与第三方组件的来源见 [第三方说明](../installer/THIRD_PARTY.md)，Inno Setup 的许可证与商业使用说明以[官方页面](https://jrsoftware.org/inno-setup/purchase)为准。

打包回归可在独立输出目录使用 `-IncludeTester` 构建，然后运行输出中 `Bundle:` 所示目录下的 `SeekFolioTester.exe <空的测试目录>`。探针会在该目录创建合成资料，检查导入、检索、原文预览，以及受管文件的整理和撤销；不可指向已有资料库。正式发布仍需不带 `-IncludeTester` 重新构建，并验证实际安装包。

本地 BGE 权重可用于完整的检索测试。用 `SEEKFOLIO_TEST_MODEL` 指定已安装的 ONNX 文件再运行 pytest。权重的安装和评测命令见 [检索评测](evaluation.md)。

在 PowerShell 中设置 `$env:SEEKFOLIO_EMBED_DEVICE = 'cpu'` 可强制在 CPU 上运行语义检索，用于对照测试。

### 构建与验收 Windows MSI

`scripts/dev-env.ps1` 优先使用项目 `data/cargo` 和 `data/rustup` 中已安装的本地工具链，其他情况下使用系统 Rust。GNU 的工具目录可用 `SEEKFOLIO_MINGW_BIN` 指定，也可在使用本地工具链时将路径单独写入忽略的 `data/cargo/mingw-bin.txt`。测试附加模型时可设置 `SEEKFOLIO_TEST_EXTRA` 为包含 `clip`、`reranker` 两组 ONNX 和 JSON 的目录。

```powershell
uv run --locked python scripts/build_windows.py
```

脚本使用 Windows x64、CPython 3.12 的 msilib 和 rustc，复用锁定的运行时依赖，校验包内导入和数据库。输出在 `dist`。MSI 安装目标为当前用户的 `%LOCALAPPDATA%\Programs\SeekFolio`，快捷方式指向 Rust 启动器。应用数据和按需模型与安装目录分离。未签名构建仅作内部测试。分发前在干净的 Windows 环境验证安装、升级、托盘和卸载，更新 MSI 产品标识与数字版本，完成签名和第三方许可审阅。

Windows CI 除常规检查外，配置了独立的真实模型任务：下载并校验固定 BGE 权重，执行真实模型用例和独立合成留出集，并检查相关模式没有跳过。留出集内容是虚构的小样本，结果不能替代真实资料库评测；该工作流的实际运行状态以 GitHub Actions 结果为准。

## 分支、提交与发布

- 本地开发统一在 `main` 进行。提交前核对需求、测试和相关文档，每个提交描述一项可验证的变更。
- 应用版本以 `pyproject.toml` 的 `project.version` 为准。开发版使用 `0.2.0.devN` 形式。正式发布按语义版本管理，更新版本号和 [变更日志](../CHANGELOG.md)，通过检查后为发布提交创建 `v<版本号>` 标签。
- 记录影响使用者的变化和实际验收情况。需求变更更新 [需求与验收](requirements.md)，架构选择记录在 [文档索引](README.md) 的架构决定中。
- 仓库只追踪源码、工程配置、无隐私样例和文档。应用数据、虚拟环境、模型、密钥与本地产物由 Git 忽略规则管理。
