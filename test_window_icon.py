"""Владелец 2026-12-05: в заголовке окна бота синий квадрат CustomTkinter вместо алмаза."""
import os

from PIL import Image

import main as _main_module


def test_icon_file_is_diamond_ico_with_title_bar_size():
    path = _main_module.app_icon_path()
    assert os.path.isfile(path)
    im = Image.open(path)
    assert im.format == "ICO"
    assert (16, 16) in im.info["sizes"]   # заголовок окна берёт 16×16


def test_icon_is_applied_after_ctk_default():
    calls = []
    app = _main_module.TotalHunterApp.__new__(_main_module.TotalHunterApp)
    app.iconbitmap = lambda p: calls.append(p)
    app._apply_window_icon()
    assert calls == [_main_module.app_icon_path()]
