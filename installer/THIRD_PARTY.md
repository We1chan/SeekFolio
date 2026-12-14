# Third-party software and model notices

SeekFolio includes open-source components. Their distribution-provided license and
notice files are retained in the `licenses` folder. The standard Apache-2.0,
GPL-2.0, GPL-3.0 and LGPL-3.0 texts are included in `licenses/standard`.

- BAAI `bge-small-zh-v1.5`: MIT, upstream model
  https://huggingface.co/BAAI/bge-small-zh-v1.5 ; the bundled ONNX conversion
  is from https://huggingface.co/Xenova/bge-small-zh-v1.5/tree/75c43b069aac4d136ba6bc1122f995fedcfd2781 .
  The upstream MIT notice is in `licenses/models/BGE-LICENSE.txt`.
- timm `mobilenetv3_small_100.lamb_in1k`: Apache-2.0, upstream model
  https://huggingface.co/timm/mobilenetv3_small_100.lamb_in1k ; the ONNX conversion
  and configuration are from https://huggingface.co/onnx-community/mobilenetv3_small_100.lamb_in1k/tree/b1a19675d33130739e56503b5bfd6534a0f9e01d .
- RapidOCR and its bundled OCR models: see the RapidOCR distribution's
  `LICENSE` and `MODEL_LICENSES.md` in `licenses/rapidocr-3.10.0`.
- PySide6, Shiboken and Qt are available under their respective LGPL/GPL or
  commercial terms. Their source releases and license details are available at
  https://www.qt.io/qt-for-python and https://download.qt.io/official_releases/QtForPython/ .
  Qt libraries are provided as separate files in the application directory.
- ONNX Runtime DirectML: https://github.com/microsoft/onnxruntime ; the wheel's
  `LICENSE` and `ThirdPartyNotices.txt` are provided in `licenses/onnxruntime`.

The app uses these local models for retrieval and image recognition. It does not
transmit documents for remote question answering unless the user enables it.
