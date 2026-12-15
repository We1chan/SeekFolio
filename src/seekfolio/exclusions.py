"""Optional exclusions for linked folders, shared by discovery, events and pruning."""

import re

PRESETS = {
    "ai": "AI 工作目录、技能库副本和实验中间文件",
    "chat": "QQ 临时分片、缩略图和系统表情，微信视频缩略图",
    "apps": "软件安装资源、模板、调试与测试缓存",
}
PREFERENCE = "linked_exclusion_presets"


def _directories(*patterns: str) -> re.Pattern[str]:
    # Match entire path components, including their descendants, never a filename.
    return re.compile(r"(?:^|/)(?:" + "|".join(patterns) + r")(?:/|$)")


_AI = _directories(
    r"(?:codextemp|codex)/\d{4}-\d\d-\d\d/[^/]+/(?:work|test-env|env-\d+|ut-baseline)",
    r"codextemp/\d{4}-\d\d-\d\d/[^/]+/jiuwenswarm",
    r"model-?agent(?:-(?:\d{8}|prs|review-\d+))?/skills",
    r"local_validation",
    r"work/[^/]+-validation",
    r"(?:openjiuwen|qwen)/runs",
    r"openjiuwen/dist/_review",
    r"asc[^/]+/[^/]+/outputs/(?:\d{3}(?:_[^/]+)?|candidate_[^/]+|goal_[^/]+|diagnostic_[^/]+|cannlab_[^/]+|device910b\d+|910b\d+(?:_v\d+)?)",
    r"programfiles/asr/(?:logs|models)",
)
_CHAT = _directories(
    r"nt_qq/nt_temp",
    r"nt_qq/(?:global/)?nt_data/(?:vasupdatesystem|onlinestatus|pokeface|qqexbrowser|wmpf|ntnnmodel)",
    r"nt_qq/(?:global/)?nt_data/(?:pic|video|file|emoji|flashfransfer)/(?:[^/]+/)*(?:thumb|thumb_ori)",
    r"nt_qq/(?:global/)?nt_data/emoji/(?:baseemojisyastems|emoji-resource|marketface)",
    r"wechat files/[^/]+/applet",
    r"wechat files/[^/]+/filestorage/(?:cache|temp|thumb)",
)
_CHAT_DOCUMENTS = _directories(
    r"nt_qq/(?:global/)?nt_data/(?:file|pic|video|dataline|emoji)",
    r"xwechat_files/[^/]+/msg/(?:file|attach)",
    r"wechat files/[^/]+/filestorage/(?:file|image)",
)
_WECHAT_VIDEO = re.compile(r"(?:^|/)xwechat_files/[^/]+/msg/video(?:/\d{4}-\d\d)?$")
_APPS = _directories(
    r"qq/versions",
    r"tencentmeeting/wemeet/\d+(?:\.\d+){2,}",
    r"quarkclouddrive/\d+(?:\.\d+){2,}/resources",
    r"mysql workbench [^/]+/(?:images|swb|python|script_templates|snippets)",
    r"moonbit365(?:\.proton-previous)?/resources",
    r"izotoperx/[^/]+/html help",
    r"baidunetdisk/(?:sysres|module)",
    r"sunshine/assets",
    r"maa(?:jiyuan)?/(?:resource|res|debug)",
    r"test-output/(?:[^/]*chrome-[^/]+|performance-browser-data-[^/]+)",
)


def exclusion_category(parts: tuple[str, ...], directory: bool) -> str | None:
    """Use case-folded paths relative to the selected root. Explicit imports bypass presets."""
    folders = "/".join(parts if directory else parts[:-1])
    if not folders:
        return None
    if _CHAT.search(folders):
        return "chat"
    if (
        not directory
        and parts[-1].endswith(("_thumb.jpg", "_thumb.jpeg", "_thumb.png"))
        and _WECHAT_VIDEO.search(folders)
    ):
        return "chat"
    if _CHAT_DOCUMENTS.search(folders):
        return None
    if _AI.search(folders):
        return "ai"
    if _APPS.search(folders):
        return "apps"
    return None
