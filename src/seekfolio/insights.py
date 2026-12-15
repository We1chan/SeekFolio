"""Bounded content-based organization suggestions. No filesystem writes."""

import re
from pathlib import Path

from seekfolio import _core
from seekfolio.library import FileAccessError
from seekfolio.model_files import ModelError
from seekfolio.storage import SearchScope

SUBJECTS = {
    "编译原理": "词法分析 语法分析 语义分析 递归 文法 自动机 编译器",
    "计算机网络": "网络协议 TCP IP 路由 分组 拥塞控制 套接字",
    "操作系统": "进程 调度 中断 缺页 内存 页面置换 文件系统",
    "数据库原理": "数据库 日志恢复 SQL 关系代数 事务 范式",
    "软件工程": "软件需求 设计模式 UML 测试用例 软件架构",
    "数据结构": "算法复杂度 链表 堆栈 图搜索 二叉树 排序",
    "机器学习": "分类器 过拟合 正则化 深度学习 神经网络",
}


def subject(text, semantic):
    matches = {
        k: sum(t.casefold() in text.casefold() for t in v.split() + [k])
        for k, v in SUBJECTS.items()
    }
    best = max(matches, key=matches.get)
    if matches[best] >= 2 or best in text:
        return best
    if semantic.path.is_file():
        try:
            vectors = semantic.encode_texts(
                [text[:420], *[k + " " + v for k, v in SUBJECTS.items()]]
            )
            scores = vectors[1:] @ vectors[0]
            if scores.max() >= 0.57:
                return list(SUBJECTS)[int(scores.argmax())]
        except ModelError:
            pass
    return best if matches[best] else "其他资料"


def proposals(library, semantic, ids, *, rename, cancelled):
    result = {}
    for fid in sorted(ids):
        if cancelled():
            return {}
        samples = library.store.sample_passages(SearchScope(file_ids=(fid,)), limit=3)
        if not samples:
            continue
        file = samples[0].file
        if file.source_id is not None or not library.content_current(file):
            continue
        text = "\n".join(p.text[:500] for p in samples)
        path = Path(file.relative_path)
        if rename:
            title = next(
                (s.strip("# \t") for s in text.splitlines() if len(s.strip("# \t")) >= 3), ""
            )
            stem = re.sub(r"[^\w\u4e00-\u9fff+-]+", "_", title)[:48].strip("_")
            if not stem:
                continue
            dest = path.with_name(stem + file.extension)
        else:
            dest = Path("课程资料") / subject(text, semantic) / file.name
        if dest != path:
            result[fid] = (dest, file.version, file.sha256)
    if not result:
        raise FileAccessError("没有可用的正文建议，请检查选中文件或现有名称。")
    return result


def related(library, file, semantic, cancelled):
    """Recommend similar files by semantic similarity, with a lexical fallback."""
    from seekfolio.search import Search

    samples = library.store.sample_passages(SearchScope(file_ids=(file.id,)), limit=2)
    if not samples or not library.content_current(file):
        raise FileAccessError("当前文件缺少有效正文。")
    query = " ".join(p.text[:180] for p in samples)
    search = Search(library)
    search.semantic = semantic
    result = search.find(query, "hybrid", limit=12, wait_for_vectors=False, cancelled=cancelled)
    return [
        (hit.file, hit.passages[0].location if hit.passages else "文件信息")
        for hit in result.hits
        if hit.file.id != file.id and hit.file.sha256 != file.sha256
    ]


def similar(library, ids, cancelled):
    if not 2 <= len(ids) <= 120:
        raise FileAccessError("请勾选 2 至 120 份受管文档。")
    docs = []
    files = {}
    for fid in sorted(ids):
        if cancelled():
            return []
        samples = library.store.sample_passages(SearchScope(file_ids=(fid,)), limit=4)
        if not samples:
            continue
        file = samples[0].file
        if file.source_id is not None or not library.content_current(file):
            continue
        docs.append((fid, "\n".join(p.text[:650] for p in samples)))
        files[fid] = file
    return [
        (files[a], files[b], score)
        for a, b, score in _core.similar(docs, 0.45)
        if files[a].sha256 != files[b].sha256
    ]


def space_report(store):
    counts, duplicates = store.space_usage()
    total = sum(r[1] for r in counts)
    mb = 1024**2
    return "\n".join(
        [
            f"已知逻辑大小 {total / mb:,.1f} MiB",
            f"同哈希副本的理论冗余 {duplicates / mb:,.1f} MiB",
            "按索引估算，硬链接可能重复计入。未删除任何文件。",
            "",
            *[f"{ext}    {size / mb:,.1f} MiB    {n:,} 份" for ext, size, n in counts],
        ]
    )
