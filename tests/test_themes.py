import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import themes  # noqa: E402


def test_all_themes_define_every_colour():
    keys = set(themes.THEMES["light"])
    for name, palette in themes.THEMES.items():
        assert set(palette) == keys, name


def test_resolve_falls_back_safely():
    theme, palette, scale, family, autoplay = themes.resolve(
        {"theme": "nonsense", "text_size": "huge", "font": "Not A Font"}, available_fonts={"Segoe UI"})
    assert theme in themes.THEMES and palette is themes.THEMES[theme]
    assert scale == 1.0 and family == "Segoe UI" and autoplay is True


def test_explicit_choices_are_respected():
    theme, _, scale, family, autoplay = themes.resolve(
        {"theme": "high_contrast", "text_size": "extra_large", "font": "Verdana", "autoplay": False},
        available_fonts={"Verdana"})
    assert (theme, scale, family, autoplay) == ("high_contrast", 1.5, "Verdana", False)
