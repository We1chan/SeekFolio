import os
from pathlib import Path

import pytest
from PIL import Image, ImageDraw, ImageFont

from seekfolio import library as library_module
from seekfolio.config import AppPaths
from seekfolio.library import Library
from seekfolio.storage import LocalStore


def pytest_configure() -> None:
    temporary = Path(__file__).resolve().parents[1] / "data" / "tmp"
    temporary.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("PYTEST_DEBUG_TEMPROOT", str(temporary))


@pytest.fixture(autouse=True)
def allow_local_test_fixtures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(library_module, "checkout_data_dir", lambda: None)


@pytest.fixture
def library(tmp_path: Path) -> Library:
    paths = AppPaths.resolve(tmp_path / "app")
    paths.prepare()
    store = LocalStore(paths.database)
    store.initialize()
    return Library(paths, store)


@pytest.fixture
def scanned_page() -> Image.Image:
    image = Image.new("RGB", (1100, 450), "white")
    font = ImageFont.load_default(size=76)
    ImageDraw.Draw(image).text((75, 130), "SATURN TRANSIT", font=font, fill="black")
    return image
