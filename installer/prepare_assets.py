"""Prepare and verify offline models and the Windows executable icon."""

import argparse
import os
import shutil
from pathlib import Path

from seekfolio.embeddings import MODEL_BYTES, MODEL_SHA256, install_model
from seekfolio.image_labels import (
    _CONFIG_BYTES,
    _CONFIG_SHA256,
    _MODEL_BYTES,
    _MODEL_SHA256,
    install_image_model,
)
from seekfolio.model_files import verified_bytes


def _copy_verified(source: Path, destination: Path, size: int, digest: str) -> None:
    verified_bytes(source, size, digest)
    if destination.exists():
        raise FileExistsError(f"Build asset already exists: {destination}")
    shutil.copyfile(source, destination)
    verified_bytes(destination, size, digest)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets", type=Path, required=True)
    parser.add_argument("--bge-model", type=Path)
    parser.add_argument("--image-model", type=Path)
    args = parser.parse_args()
    args.assets.mkdir(parents=True, exist_ok=True)
    bge = args.assets / "bge-small-zh-v1.5.onnx"
    image = args.assets / "mobilenetv3-small.onnx"
    if args.bge_model is not None:
        _copy_verified(args.bge_model, bge, MODEL_BYTES, MODEL_SHA256)
    else:
        install_model(bge)
    if args.image_model is not None:
        _copy_verified(args.image_model, image, _MODEL_BYTES, _MODEL_SHA256)
        _copy_verified(
            args.image_model.with_suffix(".json"),
            image.with_suffix(".json"),
            _CONFIG_BYTES,
            _CONFIG_SHA256,
        )
    else:
        install_image_model(image)

    # Generate the executable icon from the same artwork as the running app.
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PIL import Image
    from PySide6.QtWidgets import QApplication

    from seekfolio.ui.theme import application_icon

    app = QApplication.instance() or QApplication([])
    png = args.assets / "icon.png"
    if not application_icon().pixmap(256, 256).save(str(png)):
        raise RuntimeError("Could not generate the application icon")
    with Image.open(png) as image_file:
        image_file.save(
            args.assets / "seekfolio.ico", sizes=[(16, 16), (32, 32), (48, 48), (256, 256)]
        )
    del app


if __name__ == "__main__":
    main()
