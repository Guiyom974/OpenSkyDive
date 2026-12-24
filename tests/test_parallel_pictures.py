"""Tests that the multi-core picture helpers give exactly the results of the single-core originals."""

from __future__ import annotations

import random

import numpy as np
import pytest
from PIL import Image

from openskydive import screens

# Source and target sizes: width pass first, height pass first (height shrinks far more), one axis only, growing.
SIZES = [
    ((640, 400), (308, 196)),
    ((992, 1571), (1232, 588)),
    ((412, 945), (1792, 700)),
    ((2600, 120), (252, 84)),
    ((300, 300), (300, 84)),
    ((300, 300), (84, 300)),
    ((5, 900), (7, 3)),
]


def _noise(size: tuple[int, int], mode: str = "RGB", seed: int = 1) -> Image.Image:
    shape = (size[1], size[0], 3) if mode == "RGB" else (size[1], size[0])
    return Image.fromarray(np.random.default_rng(seed).integers(0, 256, shape, np.uint8))


@pytest.mark.parametrize("mode", ["RGB", "L"])
@pytest.mark.parametrize(("source", "target"), SIZES)
def test_resized_equals_pillow(monkeypatch: pytest.MonkeyPatch, mode: str, source: tuple, target: tuple) -> None:
    monkeypatch.setattr(screens, "PARALLEL_PIXELS", 0)
    image = _noise(source, mode)
    expected = image.resize(target, Image.Resampling.LANCZOS)
    assert screens.resized(image, target).tobytes() == expected.tobytes()


def test_resized_equals_pillow_on_random_sizes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(screens, "PARALLEL_PIXELS", 0)
    rng = random.Random(7)  # noqa: S311 - test sizes, not secrets
    for _ in range(120):
        source = (rng.randint(1, 700), rng.randint(1, 700))
        target = (rng.randint(1, 700), rng.randint(1, 700))
        image = _noise(source)
        expected = image.resize(target, Image.Resampling.LANCZOS)
        assert screens.resized(image, target).tobytes() == expected.tobytes(), (source, target)


def test_large_picture_for_the_model_is_unchanged() -> None:
    image = _noise((2560, 1600))
    fitted, _ = screens.fit(image, screens.Rect(0, 0, 2560, 1600))
    assert fitted.tobytes() == image.resize(fitted.size, Image.Resampling.LANCZOS).tobytes()


def test_changed_fraction_equals_single_core_result() -> None:
    before, after = _noise((1921, 1081), seed=1), _noise((1921, 1081), seed=2)
    small = (before.width // 4, before.height // 4)
    a = np.asarray(before.convert("L").resize(small), np.int16)
    b = np.asarray(after.convert("L").resize(small), np.int16)
    expected = float(np.count_nonzero(np.abs(a - b) >= 16)) / (small[0] * small[1])
    assert screens.changed_fraction(before, after) == pytest.approx(expected)
