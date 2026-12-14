# SeekFolio

SeekFolio（原名 FileMind）是《智能软件工程》课程项目。Windows 桌面开发版可持续索引本机文件，按名称、路径或内容查找资料，定位原文并用资料回答问题。文件与索引保存在本机。

## 在 Windows 上运行

### 使用安装包

在 Windows x64 上双击 `SeekFolio-0.1.0.dev3-Setup.exe`，按向导安装并从开始菜单启动，无需另装 Python 或 uv。默认安装到当前用户的 `%LOCALAPPDATA%\Programs\SeekFolio`；资料库存放在 `%LOCALAPPDATA%\SeekFolio`，也可沿用旧版 FileMind 资料库。

安装包内置已校验的 BGE、MobileNetV3 和 OCR 模型，可离线检索和识别。资料库中已有且通过校验的模型优先使用；本地模型不完整或损坏时，应用会提示并尝试使用内置副本，不会改写原文件。若所有可用副本都未通过校验，相关模型功能会显示未启用。

安装位置不能与资料库重叠，也不能包含链接或硬链接；非空目录仅允许升级已注册的 SeekFolio 安装。升级或卸载前请从托盘退出正在运行的程序。卸载保留资料库、自选目录和用户添加的文件；仅当登录启动项指向本次卸载的程序时，卸载才会清理该项。当前测试安装包未进行代码签名，Windows 可能提示无法识别发布者。第三方组件和模型来源见安装目录下 `_internal\licenses\THIRD_PARTY.md`。

### 从源码运行

在仓库根目录打开 PowerShell。开发环境使用 Windows x64、Python 3.12 和 uv。尚未安装 uv 时，可运行 `winget install --id astral-sh.uv --exact`，再重新打开 PowerShell。

```powershell
. .\scripts\dev-env.ps1
uv sync --locked
uv run --locked seekfolio
```

从源码启动时，SQLite 数据库、受管副本和模型保存在仓库的 `data/library/`。开发命令在 `data/` 下存放缓存、Python 和临时文件。设置页可以打开当前资料库目录。单独安装的应用可用 `--data-dir` 指定存放位置。

### 从 FileMind 升级

源码目录或指定数据目录中只有旧版 `filemind.sqlite3` 时，SeekFolio 在持锁并安全合并 WAL 后将其改名为 `seekfolio.sqlite3`，沿用原工作区并保留文件、引用和已有模型。安装版在新默认目录没有资料库时，也会使用旧的 `%LOCALAPPDATA%\FileMind` 资料库。运行时会同时检查新旧版本的数据目录锁；若 FileMind 正在运行，请先退出旧程序。

同一数据目录同时存在 `filemind.sqlite3` 和 `seekfolio.sqlite3` 时，应用会停止并提示核对，避免选错资料库。请先退出相关程序并备份两个数据库及其 WAL 文件，确认需要保留的资料后再处理冲突。若安装版的新旧默认目录各有资料库，请用 `--data-dir` 指定要打开的目录。默认资料库启动时会尝试将旧版 FileMind 登录启动项替换为当前入口；如未能替换，可在 Windows「设置 → 应用 → 启动」中检查。

### 常驻索引

在「文件库」点击「接入常用位置」，可只读关联当前 Windows 用户的文档、下载，以及 `D:\`。也可单独选择其他目录。首轮先分批登记文件名和路径，再在后台读取正文与文件信息。按「关闭」会收进系统托盘，新增、修改和删除会继续更新。

左键点击托盘图标可恢复窗口。右键菜单显示后台索引状态，可暂停或恢复后台索引、立即刷新索引或退出。默认资料库可在「设置与任务」启用「登录 Windows 时启动」。

「导入文件」可保存受管副本，同名文件各自保留。「设置与任务」可管理排除目录、取消关联和查看失败原因。扫描跳过常见缓存、构建产物和工具安装目录。排除目录里的旧索引会清理，恢复后重新纳入扫描。选择结果后点击「定位文件」，会在资源管理器中选中原文件。

### 文件检索

| 类型 | 索引内容 |
| --- | --- |
| Word、PowerPoint、Excel | DOCX/DOCM、PPTX/PPTM、XLSX/XLS/XLSM/XLSB 的可读正文或单元格值。DOC/PPT 由 Windows 已安装的文档筛选器提取正文 |
| PDF、MD、TXT | PDF 文字层和扫描页识别结果、Markdown 和纯文本 |
| PNG、JPEG、WebP、BMP | 本地 OCR 识别图片里的中文和英文 |
| ZIP、7Z、RAR、TAR 等 | 文件名、路径、包内条目名 |
| EXE | 文件名、路径、说明、产品、公司和版本等可用信息 |

全文解析上限为单个文件 32 MiB。更大的文件可按名称和路径检索。压缩包读取目录条目，程序文件读取静态版本资源。

在「智能检索」点击「筛选」，可按图片、文档、表格、PPT 或压缩文件限定类型，并叠加来源和所选文件条件。文档包括 Word、PDF、Markdown 和纯文本。EXE 可在「全部类型」中找到。切换或清除筛选会自动刷新已提交的检索。

「文件名与路径」逐个显示匹配的文件。内容检索合并 SHA-256 相同的非空文件，并显示匹配范围内的副本数。点击结果或问答引用可预览对应的页、幻灯片、段落或行范围。文本支持 UTF-8、带 BOM 的 UTF-16 和 GB18030。

检索或问答进行时，可切换页面查看已显示的信息，状态栏提供「取消检索或问答」。启动其他任务需要先取消或等待当前任务结束；已取消或已过时的结果不会覆盖当前界面。

### 扫描件与图片识别

导入图片、扫描版 PDF，或关联它们所在的目录即可开始识别。微信、QQ 等应用已保存到本机的普通图片可以用同一方式接入。OCR 模型随锁定依赖安装，识别在本机后台运行。

PDF 优先使用页面原有文字，对无文字的页面做 OCR，命中后可打开对应的物理页。图片命中后可查看识别文本，再通过「定位文件」打开文件所在的位置。首次升级扫描会重新检查已有 PDF。超出 OCR 处理时限时保留已有识别结果，并在「设置与任务」里显示未完成的页数。没有识别出文字的图片仍可按名称查找。

### 按画面内容找图片

安装包已内置 MobileNetV3-Small；源码运行时可用下方命令安装。SeekFolio 在 CPU 后台为图片生成画面标签。例如在「智能检索」使用关键词或混合模式输入「找一张小狗的照片」，可命中带「狗」标签且图中没有文字的照片。画面标签可在结果和文件详情中查看。模型使用固定物体类别，常见类别提供中文标签。

```powershell
uv run --locked python -m seekfolio --install-image-model
```

模型和类别表约 9.8 MiB，安装时下载并校验。在后台补扫或手动「刷新索引」时会给已有图片补标签，保留已有 OCR。图片内容变更后重新分类，搜索时读取已保存的标签索引。使用独立资料库时，给安装命令加上同一个 `--data-dir`。

### 语义检索

安装包已内置 BGE Small 中文模型，可离线使用语义与混合检索。源码运行时，以下命令下载约 95 MB 的 ONNX 权重并校验 SHA-256。缺少有效权重时应用显示「语义检索未启用」并使用关键词检索。

```powershell
uv run --locked python -m seekfolio --install-model
```

Windows x64 优先用 DirectML GPU 计算 BGE 向量，GPU 不可用时会回退到 CPU。「设置与任务」会显示当前推理设备。PDF、Office 和文本的解析由 CPU 执行。已有的向量在切换推理设备后可以继续使用。

### 带引用问答

问答默认展示带位置的原文摘录。使用兼容 Chat Completions 的服务时，在启动前设置 `SEEKFOLIO_LLM_URL`（完整的 HTTPS 接口地址）、`SEEKFOLIO_LLM_MODEL` 和 `SEEKFOLIO_LLM_API_KEY`。直连 OpenAI 可用 `https://api.openai.com/v1/chat/completions` 和模型名 `gpt-6-luna`。参见 [OpenAI 官方模型文档](https://developers.openai.com/api/docs/models/gpt-6-luna)。

如果 SeekFolio 已在托盘运行，先通过托盘菜单退出，再从有配置的环境启动。打开「设置与任务」，勾选「允许远程问答」后，问答会向指定服务发送当前问题、限定范围内的相关摘录及引用编号。证据不足时会说明原因，并保留已找到的摘录。服务不可用或引用校验失败时也可查看原文摘录。

应用核验引用来源、内容版本和摘录，但不会判定回答中的论断是否得到证据支持；请结合原文核对。取消远程问答会停止等待；网络线程共享取消状态，并在读取及兼容重试前检查。已发出或正在发起的请求可能仍在服务端处理，该请求结束前，新的远程问答会提示稍后重试。远程请求设置 60 秒期限，在取得控制及分块读取时检查；DNS、连接或阻塞读取仍可能超过这一期限。只有三个 `SEEKFOLIO_LLM_*` 环境变量均未配置时，才会整体使用旧版 `FILEMIND_LLM_*` 配置。

### 智能整理

在「文件库」选择文件并点击「编辑标签」，可手动填写标签或采纳根据格式和文件名生成的建议。受管副本和只读关联文件均可添加标签。「智能整理 → 受管文件」也支持编辑受管副本的标签。

打开「智能整理 → 重复文件」查看已索引的重复文件，或点击「扫描重复文件」按当前内容重新核对已登记的文件，包括只读关联文件和未保存索引哈希的文件。选择结果可查看 SHA-256 和路径，也可在资源管理器中定位。

勾选要移动的副本，点击「预览按类型整理」或「选择目标目录」。自选目录使用工作区内的相对路径，例如 `课程资料\编译原理`。在「整理计划」核对原位置和目标位置后，点击「确认执行」。按类型整理时，同名副本分配独立的目标路径。自选目录有同名文件时，预览会提示冲突。历史计划重启后仍可查看并撤销。

### 独立数据目录与诊断

如果需要隔离演示或测试数据，可以显式指定目录。

```powershell
uv run --locked python -m seekfolio --install-model --data-dir .\data\demo
uv run --locked seekfolio --data-dir .\data\demo
```

无需打开窗口即可检查版本、SQLite 结构版本和 FTS5 支持。诊断会初始化指定目录的数据库，并取得新旧版本的资料库锁；检查现有资料库前请先退出占用该目录的窗口和托盘进程。

```powershell
uv run --locked python -m seekfolio --check --data-dir .\data\check
```

### 从 FileMind 升级

项目原名 FileMind。拉取新代码后重新运行 `uv sync --locked`，命令和模块名改为 `seekfolio`。

- SeekFolio 首次打开旧资料库时（包括 `--check`），`filemind.sqlite3` 会改名为 `seekfolio.sqlite3`，索引、标签和整理记录保持不变。旧版仍在使用数据库时会提示先退出旧版。
- 已开启的 Windows 登录启动项会在首次启动默认资料库后换成新入口。
- 远程问答的环境变量改为 `SEEKFOLIO_LLM_URL`、`SEEKFOLIO_LLM_MODEL` 和 `SEEKFOLIO_LLM_API_KEY`。
- 单独安装的应用默认使用 `%LOCALAPPDATA%\SeekFolio`。要继续使用旧目录，用 `--data-dir` 指定 `%LOCALAPPDATA%\FileMind`。

## 开发文档

- [文档索引](docs/README.md)
- [开发与版本管理](docs/development.md)
- [开发进度与验收记录](docs/progress.md)
- [检索评测](docs/evaluation.md)
- [变更日志](CHANGELOG.md)

P0 和 P1 的范围与验收条件见 [需求与验收](docs/requirements.md)。
