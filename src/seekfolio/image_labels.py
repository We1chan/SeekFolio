"""Classify familiar objects in images locally with MobileNetV3-Small."""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING

from seekfolio.model_files import ModelError, install_model_file, verified_bytes

if TYPE_CHECKING:
    from PIL import Image

# Advance this when the model, preprocessing or label vocabulary changes.
IMAGE_LABEL_VERSION = 1
_MODEL_SOURCE = (
    "https://huggingface.co/onnx-community/mobilenetv3_small_100.lamb_in1k/resolve/"
    "b1a19675d33130739e56503b5bfd6534a0f9e01d/"
)
_MODEL_BYTES = 10_204_519
_MODEL_SHA256 = "d36eea8c3298d339c232581dff18beed6651eacd607d0a531b7bdb100f8dc713"
_CONFIG_BYTES = 69_803
_CONFIG_SHA256 = "697bd60337931e54bd8d58b6ef8b587de6d97c59241940810d4759e25e9885bc"
_MIN_SCORE = 0.30
_MAX_LABELS = 3

_CHINESE = {
    "accordion": "手风琴",
    "acoustic guitar": "吉他",
    "airliner": "客机",
    "ambulance": "救护车",
    "backpack": "背包",
    "ballpoint": "圆珠笔",
    "banana": "香蕉",
    "basketball": "篮球",
    "binoculars": "望远镜",
    "bicycle-built-for-two": "自行车",
    "book jacket": "书籍封面",
    "bookcase": "书架",
    "bottlecap": "瓶盖",
    "bow tie": "领结",
    "broccoli": "西兰花",
    "cab": "出租车",
    "candle": "蜡烛",
    "car wheel": "车轮",
    "cellular telephone": "手机",
    "cheeseburger": "汉堡",
    "chocolate sauce": "巧克力酱",
    "church": "教堂",
    "coffee mug": "马克杯",
    "coffeepot": "咖啡壶",
    "computer keyboard": "键盘",
    "convertible": "敞篷车",
    "corkscrew": "开瓶器",
    "desk": "书桌",
    "desktop computer": "台式电脑",
    "digital clock": "电子钟",
    "digital watch": "电子手表",
    "dining table": "餐桌",
    "dishwasher": "洗碗机",
    "electric guitar": "电吉他",
    "electric locomotive": "火车",
    "envelope": "信封",
    "espresso": "咖啡",
    "fire engine": "消防车",
    "fountain": "喷泉",
    "garbage truck": "垃圾车",
    "gas pump": "加油机",
    "goldfish": "金鱼",
    "golf ball": "高尔夫球",
    "golfcart": "高尔夫球车",
    "grand piano": "钢琴",
    "hand-held computer": "掌上电脑",
    "hen": "鸡",
    "hotdog": "热狗",
    "hourglass": "沙漏",
    "ice cream": "冰淇淋",
    "jean": "牛仔裤",
    "joystick": "游戏摇杆",
    "laptop": "笔记本电脑",
    "lawn mower": "割草机",
    "lemon": "柠檬",
    "library": "图书馆",
    "loudspeaker": "音箱",
    "maillot": "泳衣",
    "microphone": "麦克风",
    "microwave": "微波炉",
    "minibus": "小巴",
    "minivan": "面包车",
    "monitor": "显示器",
    "moped": "摩托车",
    "mountain bike": "自行车",
    "mouse": "鼠标",
    "notebook": "笔记本电脑",
    "orange": "橙子",
    "park bench": "长椅",
    "passenger car": "火车车厢",
    "peacock": "孔雀",
    "pick": "镐",
    "pickup": "皮卡",
    "pizza": "披萨",
    "plate": "盘子",
    "printer": "打印机",
    "projector": "投影仪",
    "refrigerator": "冰箱",
    "remote control": "遥控器",
    "rocking chair": "摇椅",
    "school bus": "校车",
    "screen": "屏幕",
    "scuba diver": "潜水员",
    "sewing machine": "缝纫机",
    "shoji": "日式拉门",
    "shopping basket": "购物篮",
    "shopping cart": "购物车",
    "soccer ball": "足球",
    "sports car": "跑车",
    "steam locomotive": "火车",
    "stopwatch": "秒表",
    "strawberry": "草莓",
    "streetcar": "有轨电车",
    "suit": "西装",
    "sunglasses": "太阳镜",
    "sweatshirt": "卫衣",
    "swimming trunks": "泳裤",
    "table lamp": "台灯",
    "teapot": "茶壶",
    "teddy": "泰迪熊",
    "television": "电视",
    "tennis ball": "网球",
    "toaster": "烤面包机",
    "tractor": "拖拉机",
    "traffic light": "红绿灯",
    "trailer truck": "货车",
    "tripod": "三脚架",
    "trolleybus": "公交车",
    "umbrella": "雨伞",
    "vacuum": "吸尘器",
    "violin": "小提琴",
    "volleyball": "排球",
    "waffle iron": "华夫饼机",
    "wall clock": "挂钟",
    "washer": "洗衣机",
    "water bottle": "水瓶",
    "water jug": "水壶",
    "web site": "网页",
    "whiskey jug": "酒壶",
    "wine bottle": "酒瓶",
}
_ALIASES = {
    "公交车": ("公共汽车", "巴士", "bus"),
    "手机": ("移动电话", "phone"),
    "狗": ("小狗", "犬", "dog"),
    "猫": ("小猫", "cat"),
    "笔记本电脑": ("笔记本", "手提电脑", "laptop"),
    "自行车": ("单车", "脚踏车", "bicycle", "bike"),
    "足球": ("soccer", "football"),
    "键盘": ("电脑键盘", "keyboard"),
    "鹦鹉": ("parrot", "macaw"),
}


def image_label_keywords(labels: tuple[str, ...]) -> str:
    return " ".join(word for label in labels for word in (label, *_ALIASES.get(label, ())))


def install_image_model(destination: Path) -> None:
    install_model_file(
        destination.with_suffix(".json"),
        _MODEL_SOURCE + "config.json",
        _CONFIG_BYTES,
        _CONFIG_SHA256,
    )
    install_model_file(
        destination, _MODEL_SOURCE + "onnx/model.onnx?download=true", _MODEL_BYTES, _MODEL_SHA256
    )


def image_model_installed(path: Path) -> bool:
    try:
        return (
            path.stat().st_size == _MODEL_BYTES
            and path.with_suffix(".json").stat().st_size == _CONFIG_BYTES
        )
    except OSError:
        return False


def _label(index: int, name: str) -> str:
    if 151 <= index <= 268:
        return "狗"
    if 281 <= index <= 285:
        return "猫"
    if 87 <= index <= 90:
        return "鹦鹉"
    return _CHINESE.get(name, name)


@cache
def _session(path: Path):
    import onnxruntime as ort

    config = json.loads(verified_bytes(path.with_suffix(".json"), _CONFIG_BYTES, _CONFIG_SHA256))
    labels = tuple(
        _label(index, config["id2label"][str(index)].split(",", 1)[0].casefold())
        for index in range(1000)
    )
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    session = ort.InferenceSession(
        verified_bytes(path, _MODEL_BYTES, _MODEL_SHA256),
        sess_options=options,
        providers=["CPUExecutionProvider"],
    )
    return session, labels


def classify_image(image: Image.Image, model: Path) -> tuple[str, ...]:
    import numpy as np
    from PIL import Image

    width, height = image.size
    # Center-crop the part that becomes 224 × 224 after resizing the short edge to 256.
    half = min(width, height) * (112 / 256)
    center_x, center_y = width / 2, height / 2
    crop = (center_x - half, center_y - half, center_x + half, center_y + half)
    pixels = np.asarray(
        image.resize((224, 224), Image.Resampling.BICUBIC, box=crop), dtype=np.float32
    )
    pixels /= 255
    pixels -= np.asarray((0.485, 0.456, 0.406), dtype=np.float32)
    pixels /= np.asarray((0.229, 0.224, 0.225), dtype=np.float32)
    tensor = np.ascontiguousarray(pixels.transpose(2, 0, 1)[None, ...])
    try:
        session, labels = _session(model)
        logits = session.run(None, {"pixel_values": tensor})[0][0]
    except ModelError:
        raise
    except Exception as error:
        raise ModelError("本地图片分类模型无法运行。") from error
    probabilities = np.exp(logits - logits.max())
    probabilities /= probabilities.sum()
    scores: dict[str, float] = {}
    for name, probability in zip(labels, probabilities, strict=True):
        scores[name] = scores.get(name, 0.0) + float(probability)
    return tuple(
        name
        for name in sorted(scores, key=scores.__getitem__, reverse=True)[:_MAX_LABELS]
        if scores[name] >= _MIN_SCORE
    )
