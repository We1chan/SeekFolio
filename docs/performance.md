# SeekFolio 桌面性能评测

## 2026-12-16 · 大库向量访问

本机只读快照有约 25.5 万条文件记录，其中约 10.6 万条缺失，约 11.2 万条待处理。向量约 31.5 万个。统计记录数与正文可检索数必须区分。未将原始文件、查询、路径、模型和数据库纳入版本库。

指定一份含 11 个向量的 PDF 测量 `LocalStore.embeddings`。旧查询两次超过 35 秒的观察上限。按文件、段落、块的索引顺序读取后，三次分别为 5.66、2.69、2.56 ms。只统计取向量的 SQL 路径，未包含模型、向量打分、哈希复核和界面显示。旧查询没有完整耗时，不能计算确切加速倍数。

任务列表默认失败优先，待处理排在缺失前。默认统计保留缺失记录，进度条分母移除缺失项，向量积压单列。单项读取结果不代表全盘补建时间。千文件端到端检索和 HNSW 小样本对照见[检索评测](evaluation.md)。

## 历史桌面性能测试

2026-11-22，Windows 11 26200，8 个逻辑处理器，CPython 3.12.16，SQLite 3.53.1。使用同一台机器、同一 uv 环境和仓库所在的 X 盘。每轮使用新的临时资料库。测试数据由仓库生成。

## 正文解析与常驻索引

混合集含 120 份文件。PDF、DOCX、PPTX、XLSX 各 24 份，TXT 与 Markdown 各 12 份。每份文档有 1–8 段内容，语料约 1.77 MiB。另用 120 份 Markdown 测纯文本目录索引和监听增量。混合文档场景跑两轮，纯文本场景跑三轮，计时前预热分词器和 WordPiece 词表。两版按相同规则生成正文和位置，Office 生成时间等容器元数据可不同。

基线为 `c7d587f`。批量导入从提交文件列表到副本和正文索引完成。目录首次索引从登记目录到来源显示就绪。监听增量从向已完成初次扫描的空目录复制文件开始，直到所有文件在 SQLite 中标记为已索引。计时包含应用的文件校验、正文解析、分块和 SQLite 写入，向量模型未参与计时。

| 场景 | 优化前各轮（秒） | 优化后各轮（秒） | 中位耗时变化 |
| --- | ---: | ---: | ---: |
| 导入 120 份混合文档 | 51.565 / 50.182 | 6.758 / 6.444 | 50.873 → 6.601 秒（−87.0%） |
| 关联目录首次索引 120 份混合文档 | 46.202 / 41.275 | 3.987 / 3.963 | 43.739 → 3.975 秒（−90.9%） |
| 关联目录首次索引 120 份 Markdown | 5.635 / 4.651 / 4.590 | 2.632 / 2.543 / 2.437 | 4.651 → 2.543 秒（−45.3%） |
| 监听到 120 份新增 Markdown 并建立索引 | 8.331 / 8.532 / 8.945 | 5.440 / 5.743 / 5.986 | 8.532 → 5.743 秒（−32.7%） |

诊断时另外测了 30 份混合文档，其中一次旧版导入耗时 12.394 秒，解析调用累计 9.825 秒。复用隔离解析进程后，120 份混合文档的导入和首次索引中位耗时先降到 10.384 和 6.134 秒，纯 Markdown 的首次索引仍有较大波动。随后合并新文件的首次指纹和正文索引写入，每份新文件少一次独立事务。现代 Office 和 PDF 的子进程每次最多服务 32 份文件，应用仍按文件检查大小、路径、内容版本和超时。常驻索引有积压时缩短批次间等待。

每轮检查所有文件均为已索引，并比较按文件名排序的正文、来源位置、标题、块偏移和分词结果的 SHA-256。混合集在两个入口均得到 435 块，摘要为 `89db4b470d56957a2e3960ce7e5f123ecdd6c0fae17948b72f3db4bd16295c92`。Markdown 在两个场景均得到 120 块，摘要为 `e0381237947324c48538ab0e4b603b978d9e16256dbbbd8a09815429fd0ef0d5`。两组优化前后摘要一致。

另在优化版用本机真实 BGE 权重和 CPU，对同一套 120 个 Markdown 文本块单独测量。模型加载 0.613 秒，加载后生成并存储 120 个向量耗时 0.448 秒。该次测量未与旧版比较。

## PDF 阅读扩样

基线为上次优化之前的 `a558f1d`。样本为 12 份文本 PDF，文档页数从 2 到 40 页，总计 174 页。使用 Qt 离屏窗口，每轮打开每份 PDF 的首页并依次跳到末页、中间页和末页，跑两轮，共 24 次打开和 72 次翻页。计时从已读取的字节交给阅读器或触发跳页开始，到图像就绪并更新界面。每次核对图像、页码和总页数。

| 操作 | 中位耗时优化前 → 优化后 | p95 优化前 → 优化后 |
| --- | ---: | ---: |
| 打开首页（24 次） | 1,310.0 → 840.1 ms | 1,696.6 → 1,074.3 ms |
| 同一文档内翻页（72 次） | 1,354.2 → 183.3 ms | 1,668.6 → 215.3 ms |

## 回归验证

Ruff 检查和格式检查通过。使用真实 BGE 模型跑完 42 项 pytest，另在 Windows 原生 Qt 平台复跑 6 项窗口测试。新增回归覆盖多格式共用解析进程、损坏文件隔离、超时重建，以及首次索引写入失败时的事务回滚和重试。源码包和 wheel 构建成功。

## 复现

在含本评测脚本的仓库根目录，用 PowerShell 运行。保留当前工作树，使用 Git 归档提取基线源码。

```powershell
. .\scripts\dev-env.ps1
uv sync --locked
uv run --locked python -m samples.benchmark_desktop processing
uv run --locked python -m samples.benchmark_desktop pdf

$seekFolioBenchmarkRoot = (Get-Location).Path
$seekFolioBenchmarkBase = Join-Path $env:TEMP ("seekfolio-compare-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $seekFolioBenchmarkBase | Out-Null
$seekFolioSavedPythonPath = $env:PYTHONPATH
try {
    foreach ($seekFolioTrial in @(@{ Commit = 'c7d587f'; Scenario = 'processing' },
                                 @{ Commit = 'a558f1d'; Scenario = 'pdf' })) {
        $seekFolioTrialPath = Join-Path $seekFolioBenchmarkBase $seekFolioTrial.Commit
        git archive --format=zip --output="$seekFolioTrialPath.zip" $seekFolioTrial.Commit src pyproject.toml
        Expand-Archive -LiteralPath "$seekFolioTrialPath.zip" -DestinationPath $seekFolioTrialPath
        $env:PYTHONPATH = "$seekFolioTrialPath/src;$seekFolioBenchmarkRoot"
        uv run --locked python -m samples.benchmark_desktop $seekFolioTrial.Scenario
    }
} finally {
    $env:PYTHONPATH = $seekFolioSavedPythonPath
}
```

脚本以 JSON 输出每轮耗时、索引摘要、PDF 中位数与 p95。复测纯文本时，可在两版的 `processing` 命令后加 `--repeats 3 --operation markdown_watch --operation markdown_changes`。当前数据覆盖小型文档和文本型 PDF。图片密集 PDF、旧版 Office、网络盘及真实资料库上的向量补建吞吐未纳入本次对照。

## 大资料库隔离测量 · 2026-12-14

同一台 Windows 11（26300）机器、Intel Core i9-14900HX（32 个逻辑处理器）、Python 3.12.13 和 SQLite 3.53.1，使用源码环境与固定版本 BGE ONNX 的 CPU 推理。临时资料库建立在 D 盘，测试期间未访问日常资料库。以下是每档各一次运行的结果；查询样本量较小，延迟会随磁盘缓存与机器负载变化。

两档分别创建 1,000 和 10,000 个真实的合成 TXT 文件，保存实际文件身份、SHA-256 和可预览文本。对 16 个主题段落分别用真实 BGE 生成向量，再为相同主题的其他文本块复用这些向量；SQLite、全文索引和向量通过批量 SQL 直接写入。每份文件末尾有未纳入索引的唯一编号，用于使文件哈希不同。这是重复内容较多的压力数据，不是实际用户文件分布，也不能用来推断真实语义检索质量。每种模式的主题 Hit@1 和 Hit@5 均为 12/12，只表示返回了同主题的合成文件。

| 数据 | 设计规模档 | 超缓存档 |
| --- | ---: | ---: |
| 文件数 | 1,000 | 10,000 |
| 文本块与向量数 | 24,000 | 400,000 |
| 向量实际字节量 | 49,152,000（46.88 MiB） | 819,200,000（781.25 MiB） |
| SQLite 数据库大小 | 112,783,360（107.56 MiB） | 1,877,524,480（1,790.55 MiB） |
| 创建合成文件 | 0.73 秒 | 39.75 秒 |
| 直接写入合成 SQLite/FTS/向量 | 2.75 秒 | 132.19 秒 |
| 真实 BGE 加载 / 16 个主题向量生成 | 0.394 / 0.047 秒 | 0.390 / 0.044 秒 |

直接写库耗时不是应用完整索引耗时。另取每档各 100 份合成 TXT，使用应用的实际导入、解析和全文索引流程，不生成向量：设计档共 2,500 个文本块，耗时 32.49 秒；超缓存档共 4,100 个文本块，耗时 35.48 秒。两档的实际导入都只测了 100 份样本，不能直接当成全部文件的索引耗时。

### 服务端检索

每个模式新建检索对象后测一次首次查询，再在该对象中运行 12 条后续查询。服务端限定正文范围且不补建向量；首次只表示进程内模型或向量缓存首次加载，未清空 Windows 文件系统缓存。p50 和 p95 按 inclusive 分位数计算。

| 规模 | 模式 | 首次 | 后续 p50 | 后续 p95 |
| --- | --- | ---: | ---: | ---: |
| 1,000 文件 | 关键词 | 1.512 秒 | 1.553 秒 | 1.613 秒 |
| 1,000 文件 | 语义 | 3.267 秒 | 1.630 秒 | 1.689 秒 |
| 1,000 文件 | 混合 | 3.384 秒 | 1.789 秒 | 1.879 秒 |
| 10,000 文件 | 关键词 | 4.352 秒 | 4.442 秒 | 4.480 秒 |
| 10,000 文件 | 语义 | 33.740 秒 | 33.023 秒 | 34.588 秒 |
| 10,000 文件 | 混合 | 33.035 秒 | 34.105 秒 | 35.614 秒 |

超缓存档的向量矩阵超过当前 640 MiB 的进程内缓存上限；两档的文件数和文本块数也不同，因此不能仅凭这次对照将耗时差全部归因于缓存。超缓存档混合检索的 12 次后续查询范围为 33.18–35.86 秒，值得在真实资料库和受控基准中进一步排查。

### 桌面与后台索引

使用 Windows Qt 平台的真实窗口和事件循环，但设置 `WA_DontShowOnScreen` 并隐藏托盘；Win32 检查确认窗口未显示到用户桌面。计时从程序设置完整检索词并点击按钮开始，到结果列表更新结束，不包含人工输入和屏幕最终绘制。每组测一次首次查询和 10 次后续混合查询。桌面使用默认全库范围；后台场景在同一基础库中额外关联 500 份合成 TXT 并启动正常的后台索引。

| 规模 | 场景 | 首次 | 后续 p50 | 后续 p95 | 后续查询期间实际发生目录修订 |
| --- | --- | ---: | ---: | ---: | ---: |
| 1,000 文件 | 空闲 | 3.482 秒 | 1.991 秒 | 2.034 秒 | 0/10 |
| 1,000 文件 | 后台索引 | 4.484 秒 | 2.270 秒 | 2.359 秒 | 7/10 |
| 10,000 文件 | 空闲 | 35.191 秒 | 35.388 秒 | 36.961 秒 | 0/10 |
| 10,000 文件 | 后台索引 | 43.327 秒 | 36.797 秒 | 42.848 秒 | 2/10 |

后台场景的首次查询期间，设计档记录 4 次目录修订，超缓存档也记录 4 次；修订次数不是文件数。尤其超缓存档仅 2/10 次后续查询与实际目录修订重叠，其分位数混合了重叠和未重叠样本，不能解释为纯并发 p95。应用进程生命周期内的峰值工作集分别约为 746.2 MiB 和 1,332.3 MiB；阶段工作集按 50 ms 采样，可能漏掉更短的峰值。

这些数据来自源码 Python 进程和合成库，未测已安装 EXE、真实用户资料库、图片密集文档或大批量真实模型向量生成。两份包含每条查询耗时和后台修订数的 JSON 报告保存在本机 Git 忽略目录：`data/evaluation/large-design-20261214-c7c244b4b37e4402b816d8a0e5057211.json` 和 `data/evaluation/large-over-cache-20261214-5b33d47778414b0f90a132e29e5d5634.json`。测量后两个合成临时库均已清理。

### 复现大资料库测量

在 Windows 的仓库根目录执行，须为临时目录准备足够磁盘空间；大档脚本启动前要求至少约 3.36 GiB 可用空间。输出文件必须不存在，脚本只删除自己创建并核对过路径的临时目录。若已有校验过的本地 BGE 权重，可直接替换 `$seekfolioModel`，无需重复下载。

```powershell
. .\scripts\dev-env.ps1
uv sync --locked
uv run --locked python -m seekfolio --install-model --data-dir .\data\benchmark-model
$seekfolioModel = (Resolve-Path .\data\benchmark-model\models\bge-small-zh-v1.5.onnx).Path
$seekfolioReportDir = Join-Path (Get-Location) 'data\evaluation'
New-Item -ItemType Directory -Force -Path $seekfolioReportDir | Out-Null
$seekfolioRunId = [guid]::NewGuid().ToString('N')
foreach ($seekfolioScenario in @('design', 'large')) {
    $seekfolioReport = Join-Path $seekfolioReportDir "large-$seekfolioScenario-$seekfolioRunId.json"
    uv run --locked python -m samples.benchmark_large --scenario $seekfolioScenario `
        --model $seekfolioModel --scratch-root $env:TEMP --output $seekfolioReport `
        --device cpu --samples 12 --ui-samples 10 --background-files 500 `
        --import-sample 100 --qt-platform windows
    if ($LASTEXITCODE -ne 0) { throw "Benchmark failed: $seekfolioScenario" }
}
```
