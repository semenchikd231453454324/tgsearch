#!/usr/bin/env python3
"""
Собирает архивы для скачивания в папку dist/:
  tgsearch-windows.zip, tgsearch-macos.zip, tgsearch-linux.tar.gz

Запуск из корня репозитория:
  python3 tools/build_archives.py
Затем выложить их в новый релиз (версия берётся из __version__ в tgsearch.py):
  gh release create vX.Y dist/* --title "tgsearch X.Y" --notes "что нового"
Ссылки в README ведут на .../releases/latest/download/…, поэтому их менять не нужно.
"""

from __future__ import annotations

import io
import re
import tarfile
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
TOP = "tgsearch"          # папка, которая появится после распаковки
REPO_URL = "https://github.com/semenchikd231453454324/tgsearch"

EXPORT_STEPS = """\
КАК ВЫГРУЗИТЬ ПЕРЕПИСКУ
  1) Откройте Telegram Desktop и нужный чат.
  2) Нажмите ⋮ (три точки справа вверху) → «Экспорт истории чата».
  3) Формат подойдёт любой: HTML или JSON. Фото и видео для поиска не нужны.
  4) Положите получившуюся папку ChatExport_… в эту папку, рядом с tgsearch.py.
     Выгрузок можно положить несколько — поиск пойдёт по всем сразу."""

SEARCH_TIPS = f"""\
КАК ИСКАТЬ
  отпуск море        сообщения, где есть оба слова
  "день рождения"    точная фраза (в кавычках)
  работ              найдёт «работа», «работы», «заработал»
Большие и маленькие буквы не важны, «е» и «ё» — одна буква.

Всё работает только на вашем компьютере, переписка никуда не отправляется.
Подробная инструкция и новые версии: {REPO_URL}"""

README_WINDOWS = f"""\
ПОИСК ПО ПЕРЕПИСКЕ TELEGRAM — для Windows

СНАЧАЛА
  • Распакуйте архив: правой кнопкой по нему → «Извлечь всё».
    Из самого архива программа не запустится.
  • Установите Python 3 с https://www.python.org/downloads/
    При установке обязательно отметьте галочку «Add python.exe to PATH».

{EXPORT_STEPS}

ЗАПУСК
  Дважды щёлкните start-windows.bat.
  Откроется чёрное окно (не закрывайте его, пока ищете) и страница поиска в браузере.
  Закончили — закройте чёрное окно.

  Если Windows пишет «Система Windows защитила ваш компьютер» —
  нажмите «Подробнее» → «Выполнить в любом случае».

{SEARCH_TIPS}
"""

README_MACOS = f"""\
ПОИСК ПО ПЕРЕПИСКЕ TELEGRAM — для macOS

{EXPORT_STEPS}

ЗАПУСК
  Дважды щёлкните start-macos.command.
  Откроется окно Терминала (не закрывайте его, пока ищете) и страница поиска в браузере.
  Закончили — закройте окно Терминала.

  Если macOS пишет, что не может проверить разработчика:
  Системные настройки → Конфиденциальность и безопасность → внизу «Всё равно открыть».
  Если предложит установить «инструменты разработчика» — согласитесь, это Python.

{SEARCH_TIPS}
"""

README_LINUX = f"""\
ПОИСК ПО ПЕРЕПИСКЕ TELEGRAM — для Linux

Нужен Python 3.8+ (обычно уже установлен).

{EXPORT_STEPS}

ЗАПУСК
  ./start-linux.sh            окно поиска в браузере
  python3 tgsearch.py --help  поиск из командной строки

{SEARCH_TIPS}
"""


def read(name: str) -> bytes:
    return (ROOT / name).read_bytes()


def crlf(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")


def text(s: str, windows: bool = False) -> bytes:
    data = s.encode("utf-8")
    # BOM в начале — чтобы старый Блокнот Windows понял, что это UTF-8
    return b"\xef\xbb\xbf" + crlf(data) if windows else data


# (имя в архиве, содержимое, исполняемый ли файл)
BUNDLES = {
    "windows": [
        ("README.txt", text(README_WINDOWS, windows=True), False),
        ("start-windows.bat", crlf(read("start-windows.bat")), False),
        ("tgsearch.py", read("tgsearch.py"), False),
        ("LICENSE.txt", crlf(read("LICENSE")), False),
    ],
    "macos": [
        ("README.txt", text(README_MACOS), False),
        ("start-macos.command", read("start-macos.command"), True),
        ("tgsearch.py", read("tgsearch.py"), True),
        ("LICENSE.txt", read("LICENSE"), False),
    ],
    "linux": [
        ("README.txt", text(README_LINUX), False),
        ("start-linux.sh", read("start-linux.sh"), True),
        ("tgsearch.py", read("tgsearch.py"), True),
        ("LICENSE.txt", read("LICENSE"), False),
    ],
}


def build_zip(target: Path, files) -> None:
    stamp = time.localtime()[:6]
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
        d = zipfile.ZipInfo(f"{TOP}/", stamp)
        d.create_system = 3                       # Unix — чтобы сохранились права
        d.external_attr = (0o40755 << 16) | 0x10
        zf.writestr(d, b"")
        for name, data, exe in files:
            info = zipfile.ZipInfo(f"{TOP}/{name}", stamp)
            info.create_system = 3
            info.external_attr = (0o100755 if exe else 0o100644) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, data)


def build_tar(target: Path, files) -> None:
    now = int(time.time())
    with tarfile.open(target, "w:gz") as tf:
        d = tarfile.TarInfo(TOP)
        d.type, d.mode, d.mtime = tarfile.DIRTYPE, 0o755, now
        tf.addfile(d)
        for name, data, exe in files:
            info = tarfile.TarInfo(f"{TOP}/{name}")
            info.size, info.mode, info.mtime = len(data), (0o755 if exe else 0o644), now
            tf.addfile(info, io.BytesIO(data))


def main() -> None:
    version = re.search(r'__version__ = "([^"]+)"', read("tgsearch.py").decode("utf-8")).group(1)
    DIST.mkdir(exist_ok=True)
    for old in DIST.glob("tgsearch-*"):
        old.unlink()
    outputs = [
        (DIST / "tgsearch-windows.zip", build_zip, BUNDLES["windows"]),
        (DIST / "tgsearch-macos.zip", build_zip, BUNDLES["macos"]),
        (DIST / "tgsearch-linux.tar.gz", build_tar, BUNDLES["linux"]),
    ]
    for target, builder, files in outputs:
        builder(target, files)
        print(f"{target.relative_to(ROOT)}  ({target.stat().st_size // 1024} КБ)")
    print(f"Версия {version}. Дальше: gh release create v{version} dist/* --title \"tgsearch {version}\"")


if __name__ == "__main__":
    main()
