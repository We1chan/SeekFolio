"""Build a separate thousand-file corpus and compare four local retrieval pipelines."""

import argparse
import json
import shutil
import tempfile
from difflib import SequenceMatcher
from pathlib import Path
from time import perf_counter, process_time

from PIL import Image, ImageDraw, ImageFont

from samples.evaluate import evaluate
from samples.materialize import write_sample
from seekfolio.config import AppPaths, checkout_data_dir
from seekfolio.library import Library
from seekfolio.qa import Questions
from seekfolio.search import Search
from seekfolio.storage import LocalStore

# Fixed holdout separate from samples/corpus.json. File names contain no answer hints.
HOLDOUT = [
    (
        "数据库恢复",
        "系统故障后，使用预写日志重做已提交的事务，撤销未提交的事务。",
        "数据库崩溃以后如何恢复已提交的操作",
        "预写日志",
    ),
    (
        "编译器",
        "消除直接左递归可以将递归产生式改写成使用辅助非终结符的形式。",
        "文法左递归如何消除",
        "左递归",
    ),
    (
        "内存管理",
        "缺页中断发生后，操作系统将缺少的页面从外存调入物理内存。",
        "访问还不在内存中的页面会怎么样",
        "缺页中断",
    ),
    (
        "软件测试",
        "边界值分析选取输入区间端点及端点两侧的值设计测试用例。",
        "测试数据为什么要取区间两头",
        "边界值分析",
    ),
    (
        "数字图像",
        "直方图均衡化通过灰度变换增强图像对比度。",
        "怎么提升照片的明暗对比",
        "直方图均衡化",
    ),
    (
        "计算机网络",
        "拥塞避免阶段每个往返时间增加一个最大报文段长度。",
        "拥塞避免时窗口怎样增长",
        "拥塞避免",
    ),
    (
        "机器学习",
        "训练集过拟合时可以使用早停、正则化或者数据增强改善泛化。",
        "模型训练集效果很好但测试差怎么办",
        "过拟合",
    ),
    (
        "数据结构",
        "广度优先搜索借助队列按层访问顶点，可以求无权图的最短路径。",
        "无权图怎么求最短路",
        "广度优先搜索",
    ),
]
OCR = ["SATURN TRANSIT", "SPRING TERM", "PROJECT NOTES"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", type=Path, required=True)
    ap.add_argument("--bge", type=Path, default=AppPaths.resolve().model)
    ap.add_argument("--output", type=Path, default=Path("data/evaluation/scale.json"))
    args = ap.parse_args()
    corpus = json.loads(Path(__file__).with_name("corpus.json").read_text(encoding="utf8"))
    report = {}
    with tempfile.TemporaryDirectory(dir=checkout_data_dir() / "tmp") as work:
        root = Path(work)
        inputs = root / "course"
        inputs.mkdir()
        paths = AppPaths.resolve(root / "app")
        paths.prepare()
        paths.model.parent.mkdir()
        shutil.copyfile(args.bge, paths.model)
        db = LocalStore(paths.database)
        db.initialize()
        lib = Library(paths, db)
        lib.project_data = None
        queries = list(corpus["queries"])
        for name, title, body in corpus["documents"]:
            write_sample(inputs / name, title, body)
        for i, (title, text, query, _) in enumerate(HOLDOUT):
            name = f"holdout-{i}.md"
            write_sample(inputs / name, title, [text])
            queries.append([query, [name]])
        for i, line in enumerate(OCR):
            img = Image.new("RGB", (1100, 400), "white")
            ImageDraw.Draw(img).text(
                (70, 112), line, font=ImageFont.load_default(size=76), fill="black"
            )
            img.save(inputs / f"scan-{i}.png")
        for i in range(1000 - len(list(inputs.iterdir()))):
            ext = (
                (".pdf", ".docx", ".pptx", ".txt", ".md")[i % 5]
                if i < 150
                else (".txt", ".md")[i % 2]
            )
            topic = (
                "艺术鉴赏",
                "校园社团",
                "体育比赛",
                "图书馆活动",
                "选修课通知",
                "技术交流",
                "校历",
                "讲座安排",
            )[i % 8]
            title = topic if ext != ".pdf" else "Seminar schedule"
            text = f"Group {i % 29} Room {i + 100} Session {i} Deadline {i % 28 + 1} November"
            write_sample(inputs / f"notice-{i}{ext}", title, [text])
        print("1000 files ready", flush=True)
        t = perf_counter()
        cpu = process_time()
        lib.link_directory(inputs)
        report.update(
            index_s=perf_counter() - t,
            main_process_cpu_s=process_time() - cpu,
            counts=db.task_counts(),
        )
        print(report, flush=True)
        files = {f.name: f for f in db.files()}
        assert len(files) == 1000
        accuracy = []
        for i, line in enumerate(OCR):
            p = db.first_passage(files[f"scan-{i}.png"].id)
            accuracy.append(SequenceMatcher(None, line, p.text.strip() if p else "").ratio())
        report["ocr_line_similarity"] = accuracy
        search = Search(lib)
        for mode in ("keyword", "semantic", "hybrid", "reranked"):
            search.use_reranker = mode == "reranked"
            if mode == "reranked":
                for ext in (".onnx", ".json"):
                    src = args.models / ("reranker" + ext)
                    shutil.copyfile(src, paths.model.parent / src.name)
            metrics = evaluate(search, "hybrid" if mode == "reranked" else mode, queries, 10)
            if "skipped" in metrics:
                raise RuntimeError(metrics["skipped"])
            rows = metrics["answered"]
            metrics["holdout_hits"] = sum(
                0 < (x["rank"] or 100) <= 5 for x in rows[-len(HOLDOUT) :]
            )
            metrics["empty"] = sum(x["returned"] == 0 for x in metrics["unanswerable"])
            report[mode] = metrics
            print(mode, {k: v for k, v in metrics.items() if not isinstance(v, list)}, flush=True)
        report["citation_hits"] = sum(
            any(
                c.passage.file.name == f"holdout-{i}.md" and term in c.quote
                for c in Questions(search).ask(term, "keyword").citations
            )
            for i, (*_, term) in enumerate(HOLDOUT)
        )
        args.output.parent.mkdir(exist_ok=True, parents=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
