#!/usr/bin/env python3
"""
tgsearch — поиск слов в экспортированной переписке Telegram.
tgsearch — search for words in chats exported from Telegram Desktop.

Понимает оба формата экспорта Telegram Desktop:
  • HTML — папка с messages.html, messages2.html, …
  • JSON — файл result.json («машиночитаемый» формат)
Работает и с экспортом одного чата, и с полным экспортом аккаунта.
Нужен только Python 3.8+, никаких дополнительных библиотек.
Работает на macOS, Windows и Linux. Интерфейс на русском и английском.

Запуск:  python3 tgsearch.py --help      (на Windows: py tgsearch.py --help)
Run:     python3 tgsearch.py --lang en --help
"""

from __future__ import annotations

import argparse
import html as htmllib
import io
import json
import os
import re
import shlex
import sys
import threading
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

__version__ = "1.2"

IS_WINDOWS = os.name == "nt"
PYTHON_CMD = "py" if IS_WINDOWS else "python3"


def _enable_windows_colors() -> bool:
    """В консоли Windows цвета (ANSI-коды) нужно включить отдельно."""
    if not IS_WINDOWS:
        return True
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)                 # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))  # VT processing
    except Exception:
        return False


# ───────────────────────────── Язык интерфейса ─────────────────────────────

LANGS = ("ru", "en")
_default_lang = "ru"
_local = threading.local()      # окно поиска: у каждого запроса из браузера свой язык


def set_lang(code: str) -> None:
    global _default_lang
    _default_lang = code


def get_lang() -> str:
    return getattr(_local, "lang", None) or _default_lang


def T(ru: str, en: str) -> str:
    """Текст на текущем языке интерфейса."""
    return en if get_lang() == "en" else ru


def _lang_code(s: str) -> str:
    return (s or "").strip().lower()[:2]


def system_lang() -> str:
    """Язык системы: русский или (для всех остальных) английский."""
    for var in ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG"):
        m = re.match(r"([a-z]{2,3})(?:[_.@:-]|$)", os.environ.get(var, "").lower())
        if m and m.group(1) != "utf":
            return "ru" if m.group(1) == "ru" else "en"
    if IS_WINDOWS:
        try:
            import ctypes
            primary = ctypes.windll.kernel32.GetUserDefaultUILanguage() & 0x3FF
            return "ru" if primary == 0x19 else "en"          # 0x19 — LANG_RUSSIAN
        except Exception:
            pass
    if sys.platform == "darwin":
        try:
            import subprocess
            out = subprocess.run(["defaults", "read", "-g", "AppleLanguages"],
                                 capture_output=True, text=True, timeout=3).stdout
            m = re.search(r"[A-Za-z]{2}", out)
            if m:
                return "ru" if m.group(0).lower() == "ru" else "en"
        except Exception:
            pass
    return "en"


def choose_lang(argv: Sequence[str]) -> bool:
    """--lang, потом переменная TGSEARCH_LANG, потом язык системы. True — язык задан явно."""
    for i, a in enumerate(argv):
        if a == "--lang" and i + 1 < len(argv):
            value = argv[i + 1]
        elif a.startswith("--lang="):
            value = a[len("--lang="):]
        else:
            continue
        if _lang_code(value) in LANGS:
            set_lang(_lang_code(value))
            return True
    env = _lang_code(os.environ.get("TGSEARCH_LANG", ""))
    if env in LANGS:
        set_lang(env)
        return True
    set_lang(system_lang())
    return False


class LocalizedError(Exception):
    """Ошибка с текстом на двух языках: str() даёт текст на текущем языке."""

    def __init__(self, ru: str, en: str):
        super().__init__(ru, en)
        self.ru, self.en = ru, en

    def __str__(self) -> str:
        return T(self.ru, self.en)


class ExportError(LocalizedError):
    """Не удалось найти или прочитать экспорт."""


class QueryError(LocalizedError):
    """Ошибка в поисковом запросе."""


# ───────────────────────────── Данные ─────────────────────────────


@dataclass(eq=False)
class Message:
    chat: "Chat" = field(repr=False)
    idx: int                       # порядковый номер внутри чата
    msg_id: Optional[int]
    date: Optional[datetime]
    sender: str
    text: str
    media: str = ""                # ключ из MEDIA_NAMES, у стикера ещё и эмодзи: «sticker 😀»
    forwarded_from: str = ""
    source: Optional[Path] = None  # html-файл с этим сообщением (для ссылок)
    deleted: bool = False          # отправитель — удалённый аккаунт

    @property
    def link(self) -> str:
        if self.source is not None and self.msg_id is not None:
            return f"{self.source.as_uri()}#message{self.msg_id}"
        return ""


@dataclass(eq=False)
class Chat:
    name: str                      # пусто, если в экспорте у чата нет названия
    messages: List[Message] = field(default_factory=list)
    special: str = ""              # для чата без названия: "saved" (Избранное) или его id

    @property
    def title(self) -> str:
        if self.name:
            return self.name
        if self.special == "saved":
            return T("Избранное", "Saved Messages")
        return f"{T('Чат', 'Chat')} {self.special or '?'}"

    def add(self, **kw) -> None:
        self.messages.append(Message(chat=self, idx=len(self.messages), **kw))


MEDIA_NAMES = {
    "photo": ("фото", "photo"),
    "video": ("видео", "video"),
    "video_message": ("видеосообщение", "video message"),
    "voice": ("голосовое сообщение", "voice message"),
    "audio": ("аудио", "audio"),
    "gif": ("GIF", "GIF"),
    "sticker": ("стикер", "sticker"),
    "file": ("файл", "file"),
    "contact": ("контакт", "contact"),
    "location": ("геопозиция", "location"),
    "poll": ("опрос", "poll"),
    "game": ("игра", "game"),
    "invoice": ("счёт", "invoice"),
    "call": ("звонок", "call"),
    "media": ("медиа", "media"),
}


def media_label(media: str) -> str:
    key, sep, rest = media.partition(" ")
    names = MEDIA_NAMES.get(key)
    return (T(*names) if names else key) + sep + rest


def sender_label(m: Message) -> str:
    return m.sender or (T("Удалённый аккаунт", "Deleted Account") if m.deleted else "—")


def _squash(s: str) -> str:
    return " ".join(s.split())


def _int(s) -> Optional[int]:
    try:
        return int(s)
    except (TypeError, ValueError):
        return None


# ─────────────────────────── Формат JSON ───────────────────────────

JSON_MEDIA = {
    "voice_message": "voice",
    "video_message": "video_message",
    "video_file": "video",
    "animation": "gif",
    "audio_file": "audio",
}


def _json_text(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for p in value:
            if isinstance(p, str):
                parts.append(p)
            elif isinstance(p, dict):
                parts.append(str(p.get("text", "")))
        return "".join(parts)
    return ""


def _json_date(m: dict) -> Optional[datetime]:
    raw = m.get("date")
    if isinstance(raw, str):
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            pass
    unix = m.get("date_unixtime")
    try:
        return datetime.fromtimestamp(int(unix)) if unix else None
    except (ValueError, OverflowError, OSError):
        return None


def _json_media(m: dict) -> str:
    if "photo" in m:
        return "photo"
    kind = m.get("media_type")
    if kind == "sticker":
        emoji = m.get("sticker_emoji")
        return f"sticker {emoji}" if emoji else "sticker"
    if kind:
        return JSON_MEDIA.get(kind, "media")
    if "file" in m:
        return "file"
    if "poll" in m:
        return "poll"
    if "contact_information" in m:
        return "contact"
    if "location_information" in m:
        return "location"
    return ""


def load_json(path: Path) -> List[Chat]:
    with path.open(encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ExportError(f"{path.name}: это не похоже на экспорт Telegram",
                          f"{path.name}: this doesn't look like a Telegram export")

    raw_chats = []
    if isinstance(data.get("messages"), list):          # экспорт одного чата
        raw_chats.append(data)
    for key in ("chats", "left_chats"):                 # полный экспорт аккаунта
        section = data.get(key)
        if isinstance(section, dict) and isinstance(section.get("list"), list):
            raw_chats.extend(section["list"])

    chats = []
    for raw in raw_chats:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "")
        special = "" if name else (
            "saved" if raw.get("type") == "saved_messages" else str(raw.get("id", "?")))
        chat = Chat(name, special=special)
        for m in raw.get("messages", []):
            if not isinstance(m, dict) or m.get("type") != "message":
                continue
            text = _json_text(m.get("text"))
            poll = m.get("poll")
            if isinstance(poll, dict):
                lines = [_json_text(poll.get("question"))]
                lines += ["- " + _json_text(a.get("text"))
                          for a in poll.get("answers", []) if isinstance(a, dict)]
                text = "\n".join(x for x in [text] + lines if x)
            chat.add(
                msg_id=_int(m.get("id")),
                date=_json_date(m),
                sender=str(m.get("from") or ""),
                deleted=not m.get("from") and bool(m.get("from_id")),
                text=text,
                media=_json_media(m),
                forwarded_from=str(m.get("forwarded_from") or ""),
            )
        chats.append(chat)
    return chats


# ─────────────────────────── Формат HTML ───────────────────────────

HTML_MEDIA = {
    "photo_wrap": "photo", "media_photo": "photo",
    "video_file_wrap": "video", "media_video": "video",
    "animated_wrap": "gif",
    "sticker_wrap": "sticker",
    "media_voice_message": "voice",
    "media_audio_file": "audio",
    "media_file": "file",
    "media_contact": "contact",
    "media_location": "location", "media_live_location": "location",
    "media_poll": "poll",
    "media_game": "game",
    "media_invoice": "invoice",
    "media_call": "call",
}
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input",
             "link", "meta", "param", "source", "track", "wbr"}
_CAPTURE = {"text", "from", "fwd_from", "poll", "header"}
_HTML_DATE = re.compile(r"(\d{1,2})\.(\d{1,2})\.(\d{4})\s+(\d{1,2}):(\d{2})(?::(\d{2}))?")
_HTML_NAME = re.compile(r"^messages(\d*)\.html$", re.IGNORECASE)


def _html_date(s: str) -> Optional[datetime]:
    m = _HTML_DATE.search(s or "")
    if not m:
        return None
    d, mo, y, h, mi, sec = m.groups()
    try:
        return datetime(int(y), int(mo), int(d), int(h), int(mi), int(sec or 0))
    except ValueError:
        return None


class _TelegramHTMLParser(HTMLParser):
    """Достаёт сообщения из messages*.html, которые делает Telegram Desktop."""

    def __init__(self, chat: Chat):
        super().__init__(convert_charrefs=True)
        self.chat = chat
        self.title = ""
        self._title_parts: List[str] = []
        self.source: Optional[Path] = None
        self.stack: List[Tuple[str, Optional[str]]] = []
        self.cur: Optional[dict] = None
        self.last_sender = ""

    def _has(self, role: str) -> bool:
        return any(r == role for _, r in self.stack)

    def _capturing(self) -> Optional[str]:
        for _, role in reversed(self.stack):
            if role in ("skip", "service", "msg"):
                return None
            if role in _CAPTURE:
                return role
        return None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = (a.get("class") or "").split()
        if tag == "br":
            if self._capturing() == "text":
                self.cur["text"].append("\n")
            return

        role = None
        if self.cur is None:
            if tag == "div":
                if "message" in cls and (a.get("id") or "").startswith("message"):
                    if "service" in cls:
                        role = "service"
                    else:
                        role = "msg"
                        self.cur = {"id": _int(a["id"][len("message"):]),
                                    "joined": "joined" in cls, "date": None,
                                    "from": [], "fwd": [], "text": [], "poll": [],
                                    "media": ""}
                elif "page_header" in cls:
                    role = "page_header"
                elif "text" in cls and self._has("page_header"):
                    role = "header"
        else:
            if tag == "span" and "details" in cls:
                role = "skip"                       # «via @bot», дата пересланного и т.п.
            elif tag == "div":
                if "from_name" in cls:
                    role = "fwd_from" if self._has("fwd") else "from"
                elif "forwarded" in cls:
                    role = "fwd"
                elif "reply_to" in cls or "signature" in cls:
                    role = "skip"
                elif "text" in cls:
                    role = "text"
                    if self.cur["text"]:
                        self.cur["text"].append("\n")
                elif "date" in cls and "details" in cls:
                    if self.cur["date"] is None:
                        self.cur["date"] = _html_date(a.get("title") or "")
                elif "question" in cls or "answer" in cls:
                    role = "poll"
                    self.cur["poll"].append([])
            if not self.cur["media"]:
                for c in cls:
                    if c in HTML_MEDIA:
                        self.cur["media"] = HTML_MEDIA[c]
                        break

        if tag not in VOID_TAGS:
            self.stack.append((tag, role))

    def handle_data(self, data):
        role = self._capturing()
        if role is None:
            return
        if role == "header":
            self._title_parts.append(data)
        elif role == "text":
            # переносы строк внутри HTML — это вёрстка, настоящие переносы приходят как <br>
            self.cur["text"].append(data.replace("\r", "").replace("\n", ""))
        elif role == "poll":
            self.cur["poll"][-1].append(data)
        elif role == "from":
            self.cur["from"].append(data)
        else:
            self.cur["fwd"].append(data)

    def handle_endtag(self, tag):
        if tag in VOID_TAGS or not any(t == tag for t, _ in self.stack):
            return
        while self.stack:
            t, role = self.stack.pop()
            if role == "msg":
                self._finish()
            elif role == "header":
                if not self.title:
                    self.title = _squash("".join(self._title_parts))
                self._title_parts = []
            if t == tag:
                break

    def _finish(self):
        c, self.cur = self.cur, None
        sender = _squash("".join(c["from"]))
        if not sender and c["joined"]:
            sender = self.last_sender           # подряд идущие сообщения одного автора
        if sender:
            self.last_sender = sender
        text = "".join(c["text"]).strip()
        poll = "\n".join(s for s in (_squash("".join(p)) for p in c["poll"]) if s)
        if poll:
            text = (text + "\n" + poll).strip()
        self.chat.add(msg_id=c["id"], date=c["date"], sender=sender, text=text,
                      media=c["media"], forwarded_from=_squash("".join(c["fwd"])),
                      source=self.source)


def _html_order(p: Path) -> int:
    m = _HTML_NAME.match(p.name)
    return int(m.group(1) or 1) if m else 0


def load_html_dir(folder: Path) -> Chat:
    files = sorted((p for p in folder.iterdir() if _HTML_NAME.match(p.name)), key=_html_order)
    chat = Chat(folder.name)
    parser = _TelegramHTMLParser(chat)
    for f in files:
        parser.source = f
        parser.feed(f.read_text(encoding="utf-8", errors="replace"))
    parser.close()
    if parser.title:
        chat.name = parser.title
    return chat


# ─────────────────────── Где лежит экспорт ───────────────────────


def load_export(path: Path) -> Tuple[List[Chat], str]:
    path = path.expanduser().resolve()
    if path.is_file():
        if path.suffix.lower() == ".json":
            return load_json(path), "JSON"
        if _HTML_NAME.match(path.name):
            return [load_html_dir(path.parent)], "HTML"
        raise ExportError(f"Не знаю, как читать «{path.name}». Нужен result.json или messages.html.",
                          f"Don't know how to read “{path.name}”. "
                          f"It should be result.json or messages.html.")
    if not path.is_dir():
        raise ExportError(f"Не найдено: {path}", f"Not found: {path}")

    if (path / "result.json").is_file():
        return load_json(path / "result.json"), "JSON"
    # В папке может лежать несколько экспортов — читаем все.
    html_dirs = sorted({p.parent for p in path.rglob("messages*.html") if _HTML_NAME.match(p.name)})
    jsons = sorted(path.rglob("result.json"))
    if not html_dirs and not jsons:
        raise ExportError(f"В папке {path} нет ни result.json, ни messages.html.",
                          f"There is no result.json or messages.html in {path}.")
    chats: List[Chat] = [load_html_dir(d) for d in html_dirs]
    for j in jsons:
        chats.extend(load_json(j))
    fmt = (T("HTML и JSON", "HTML and JSON") if html_dirs and jsons
           else ("HTML" if html_dirs else "JSON"))
    return chats, fmt


def _has_export(folder: Path) -> bool:
    try:
        return (next(folder.rglob("result.json"), None) is not None
                or any(_HTML_NAME.match(p.name) for p in folder.rglob("messages*.html")))
    except OSError:
        return False


def find_default_export() -> Tuple[Optional[Path], str]:
    """Сначала смотрит в папку, где лежит сама утилита, потом в «Загрузки»."""
    here = Path(__file__).resolve().parent
    if _has_export(here):
        return here, T(" (папка с программой)", " (the program's folder)")
    candidates = []
    for base in (Path.home() / "Downloads" / "Telegram Desktop", Path.home() / "Downloads"):
        try:
            for p in base.iterdir():
                if p.is_dir() and re.match(r"(ChatExport|DataExport)", p.name):
                    candidates.append(p)
        except OSError:
            continue
    if not candidates:
        return None, ""
    best = max(candidates, key=lambda p: p.stat().st_mtime)
    n = len(candidates)
    return best, (T(f" (самый свежий из {n})", f" (the newest of {n})") if n > 1 else "")


# ───────────────────────────── Поиск ─────────────────────────────

_TERM = re.compile(r'"([^"]+)"|«([^»]+)»|“([^”]+)”|(\S+)')


def parse_terms(tokens: Sequence[str]) -> List[str]:
    """Слова и фразы: «"день рождения"» или «день рождения» в ёлочках — одна фраза."""
    line = " ".join(f'"{t}"' if (any(ch.isspace() for ch in t) and '"' not in t) else t
                    for t in tokens)
    terms = []
    for m in _TERM.finditer(line):
        t = next(g for g in m.groups() if g is not None).strip()
        if t:
            terms.append(t)
    return terms


def _yo(escaped: str, case_sensitive: bool) -> str:
    """«е» и «ё» считаем одной буквой."""
    def rep(m):
        if case_sensitive:
            return "[её]" if m.group(0) in "её" else "[ЕЁ]"
        return "[еёЕЁ]"
    return re.sub("[еёЕЁ]", rep, escaped)


class Matcher:
    def __init__(self, terms: Sequence[str], *, any_mode=False, whole_word=False,
                 regex=False, case_sensitive=False, exclude: Sequence[str] = ()):
        flags = 0 if case_sensitive else re.IGNORECASE

        def compile_term(t: str):
            if regex:
                pat = f"(?:{t})"
            else:
                pat = r"\s+".join(_yo(re.escape(w), case_sensitive) for w in t.split())
            if whole_word:
                pat = rf"(?<!\w){pat}(?!\w)"
            try:
                return re.compile(pat, flags)
            except re.error as e:
                raise QueryError(f"неверное регулярное выражение «{t}»: {e}",
                                 f"invalid regular expression “{t}”: {e}")

        self.terms = [compile_term(t) for t in terms]
        self.exclude = [compile_term(t) for t in exclude]
        self.any_mode = any_mode

    def match(self, text: str) -> bool:
        if self.terms:
            found = (r.search(text) for r in self.terms)
            if not (any(found) if self.any_mode else all(found)):
                return False
        return not any(r.search(text) for r in self.exclude)

    def spans(self, text: str) -> List[List[int]]:
        found = sorted((m.start(), m.end()) for r in self.terms
                       for m in r.finditer(text) if m.end() > m.start())
        merged: List[List[int]] = []
        for s, e in found:
            if merged and s <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e])
        return merged


def _norm(s: str) -> str:
    return s.casefold().replace("ё", "е")


def parse_day(s: str) -> date:
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d.%m.%y"):
        try:
            return datetime.strptime(s.strip(), fmt).date()
        except ValueError:
            pass
    raise QueryError(f"не понимаю дату «{s}». Пишите так: 2024-01-31 или 31.01.2024",
                     f"can't read the date “{s}”. Write it like 2024-01-31 or 31.01.2024")


def search(chats: Sequence[Chat], matcher: Matcher, ns) -> List[Message]:
    since = parse_day(ns.since) if ns.since else None
    until = parse_day(ns.until) if ns.until else None
    sender = _norm(ns.sender) if ns.sender else None
    chat_q = _norm(ns.chat) if ns.chat else None
    hits = []
    for chat in chats:
        if chat_q and chat_q not in _norm(chat.title):
            continue
        for m in chat.messages:
            if sender and sender not in _norm(sender_label(m)):
                continue
            if since or until:
                if m.date is None:
                    continue
                d = m.date.date()
                if (since and d < since) or (until and d > until):
                    continue
            if matcher.match(m.text):
                hits.append(m)
    return hits


Block = Tuple[Chat, List[Tuple[Message, bool]]]


def make_blocks(hits: Sequence[Message], context: int, newest_first: bool) -> List[Block]:
    """Группирует найденное в блоки (с соседними сообщениями, если нужен контекст)."""
    by_chat: Dict[Chat, List[Message]] = {}
    for m in hits:
        by_chat.setdefault(m.chat, []).append(m)

    blocks: List[Block] = []
    for chat, ms in by_chat.items():
        ms.sort(key=lambda m: m.idx)
        hit_idx = {m.idx for m in ms}
        ranges: List[List[int]] = []
        for m in ms:
            lo = max(0, m.idx - context)
            hi = min(len(chat.messages) - 1, m.idx + context)
            if ranges and lo <= ranges[-1][1] + 1:
                ranges[-1][1] = max(ranges[-1][1], hi)
            else:
                ranges.append([lo, hi])
        chat_blocks = [(chat, [(chat.messages[i], i in hit_idx) for i in range(lo, hi + 1)])
                       for lo, hi in ranges]
        if newest_first:
            chat_blocks.reverse()
        blocks.extend(chat_blocks)
    return blocks


# ───────────────────────────── Вывод ─────────────────────────────


def plural(n: int, one: str, few: str, many: str) -> str:
    n10, n100 = n % 10, n % 100
    if n10 == 1 and n100 != 11:
        return one
    if 2 <= n10 <= 4 and not 12 <= n100 <= 14:
        return few
    return many


def fmt_n(n: int) -> str:
    s = f"{n:,}"
    return s if get_lang() == "en" else s.replace(",", " ")


def count(n: int, ru: Tuple[str, str, str], en: Tuple[str, str]) -> str:
    """«5 сообщений» / «5 messages»."""
    word = (en[0] if n == 1 else en[1]) if get_lang() == "en" else plural(n, *ru)
    return f"{fmt_n(n)} {word}"


MESSAGES = (("сообщение", "сообщения", "сообщений"), ("message", "messages"))
MONTHS_EN = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def _fmt_dt(d: Optional[datetime]) -> str:
    if d is None:
        return T("дата неизвестна", "unknown date")
    if get_lang() == "en":
        return f"{d.day} {MONTHS_EN[d.month - 1]} {d.year}, {d:%H:%M}"
    return d.strftime("%d.%m.%Y %H:%M")


def loaded_line(chats: Sequence[Chat], total: int) -> str:
    if len(chats) == 1:
        where = T(f"из чата «{chats[0].title}»", f"from the chat “{chats[0].title}”")
    else:
        where = T("из ", "from ") + count(len(chats), ("чата", "чатов", "чатов"), ("chat", "chats"))
    return f"{T('Загружено', 'Loaded')} {count(total, *MESSAGES)} {where}"


class Style:
    def __init__(self, enabled: bool):
        on = enabled
        self.reset = "\033[0m" if on else ""
        self.bold = "\033[1m" if on else ""
        self.dim = "\033[2m" if on else ""
        self.mark = "\033[30;103m" if on else ""   # чёрным по жёлтому
        self.chat = "\033[1;36m" if on else ""


def _highlight(text: str, spans, on: str, off: str) -> str:
    if not spans or not on:
        return text
    out, pos = [], 0
    for s, e in spans:
        out.append(text[pos:s])
        out.append(on + text[s:e].replace("\n", off + "\n" + on) + off)
        pos = e
    out.append(text[pos:])
    return "".join(out)


def _highlight_html(text: str, spans) -> str:
    e = htmllib.escape
    out, pos = [], 0
    for s, t in spans:
        out.append(e(text[pos:s]))
        out.append("<mark>" + e(text[s:t]) + "</mark>")
        pos = t
    out.append(e(text[pos:]))
    return "".join(out)


def render_message(m: Message, is_hit: bool, matcher: Matcher, st: Style, marker: bool) -> str:
    who = sender_label(m)
    extra = ""
    if m.forwarded_from:
        extra += T(f" (переслано от {m.forwarded_from})", f" (forwarded from {m.forwarded_from})")
    if m.media:
        extra += f" [{media_label(m.media)}]"
    if is_hit:
        head = f"{st.dim}[{_fmt_dt(m.date)}]{st.reset} {st.bold}{who}{st.reset}{st.dim}{extra}{st.reset}"
        text = _highlight(m.text, matcher.spans(m.text), st.mark, st.reset)
        lines = text.split("\n") if text else []
    else:
        head = f"{st.dim}[{_fmt_dt(m.date)}] {who}{extra}{st.reset}"
        lines = [f"{st.dim}{ln}{st.reset}" for ln in m.text.split("\n")] if m.text else []
    if marker:
        head = ("► " if is_hit else "  ") + head
    indent = "      " if marker else "    "
    return "\n".join([head] + [indent + ln for ln in lines])


def print_results(blocks: Sequence[Block], matcher: Matcher, st: Style, context: int,
                  multi_chat: bool, out) -> None:
    prev_chat = None
    for i, (chat, items) in enumerate(blocks):
        if multi_chat and chat is not prev_chat:
            gap = "\n" if i and context <= 0 else ("\n\n" if i else "")
            out.write(f"{gap}{st.chat}══ {chat.title} ══{st.reset}\n\n")
            prev_chat = chat
        elif i and context > 0:
            out.write(f"  {st.dim}· · ·{st.reset}\n")
        for m, hit in items:
            out.write(render_message(m, hit, matcher, st, context > 0) + "\n")
            if context <= 0:
                out.write("\n")
    if blocks and context > 0:
        out.write("\n")


def summary_line(total: int, n_chats: int, multi: bool, shown: int) -> str:
    s = T("Найдено: ", "Found ") + count(total, *MESSAGES)
    if multi and total:
        s += T(" в ", " in ") + count(n_chats, ("чате", "чатах", "чатах"), ("chat", "chats"))
    if shown < total:
        s += T(f" (показаны {fmt_n(shown)})", f" (showing {fmt_n(shown)})")
    return s


def print_stats(hits: Sequence[Message], matcher: Matcher, st: Style, multi: bool, out) -> None:
    if matcher.terms and hits:
        occ = sum(len(matcher.spans(m.text)) for m in hits)
        out.write(f"{T('Совпадений в тексте', 'Matches in the text')}: {fmt_n(occ)}\n")

    def table(title, items, total_kinds=None):
        if not items:
            return
        out.write(f"\n{st.bold}{title}{st.reset}\n")
        width = max(len(fmt_n(c)) for _, c in items)
        for name, c in items:
            out.write(f"  {fmt_n(c):>{width}}  {name}\n")
        if total_kinds and total_kinds > len(items):
            more = fmt_n(total_kinds - len(items))
            out.write(f"  {st.dim}{T(f'…и ещё {more}', f'…and {more} more')}{st.reset}\n")

    senders = Counter(sender_label(m) for m in hits)
    table(T("По отправителям", "By sender"), senders.most_common(20), len(senders))
    if multi:
        chats = Counter(m.chat.title for m in hits)
        table(T("По чатам", "By chat"), chats.most_common(20), len(chats))
    years = Counter(m.date.year for m in hits if m.date)
    table(T("По годам", "By year"), sorted(years.items()))


_HTML_HEAD = """<!doctype html>
<html lang="{lang}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
:root {{ color-scheme: light dark; --bg:#f4f5f7; --card:#fff; --ink:#1d1f23; --muted:#6b7280; --accent:#2b6cb0; --mark:#ffe58a; }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#16181c; --card:#202329; --ink:#e7e9ee; --muted:#9aa1ad; --accent:#7fb2f0; --mark:#6b5900; }} }}
body {{ margin:0; background:var(--bg); color:var(--ink); font:15px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }}
main {{ max-width:760px; margin:0 auto; padding:32px 16px 64px; }}
h1 {{ font-size:22px; margin:0 0 4px; }}
.summary {{ color:var(--muted); margin:0 0 24px; }}
h2 {{ font-size:16px; margin:32px 0 10px; color:var(--accent); }}
.block {{ margin:0 0 14px; }}
.msg {{ background:var(--card); border-radius:12px; padding:10px 14px; margin:0 0 4px; box-shadow:0 1px 2px rgba(0,0,0,.06); }}
.msg.ctx {{ opacity:.55; }}
.meta {{ font-size:13px; color:var(--muted); }}
.who {{ font-weight:600; color:var(--ink); }}
.text {{ white-space:pre-wrap; overflow-wrap:anywhere; margin-top:2px; }}
mark {{ background:var(--mark); color:inherit; border-radius:3px; padding:0 1px; }}
a {{ color:var(--accent); text-decoration:none; }}
a:hover {{ text-decoration:underline; }}
</style>
</head>
<body><main>
<h1>{title}</h1>
<p class="summary">{summary}</p>
"""


def render_html(blocks: Sequence[Block], matcher: Matcher, title: str, summary: str,
                multi: bool) -> str:
    e = htmllib.escape
    parts = [_HTML_HEAD.format(lang=get_lang(), title=e(title), summary=e(summary))]
    prev = None
    for chat, items in blocks:
        if multi and chat is not prev:
            parts.append(f"<h2>{e(chat.title)}</h2>")
            prev = chat
        parts.append('<div class="block">')
        for m, hit in items:
            text = _highlight_html(m.text, matcher.spans(m.text) if hit else [])
            meta = f'<span class="who">{e(sender_label(m))}</span> · {e(_fmt_dt(m.date))}'
            if m.forwarded_from:
                meta += f" · {T('переслано от', 'forwarded from')} {e(m.forwarded_from)}"
            if m.media:
                meta += f" · {e(media_label(m.media))}"
            if m.link:
                meta += f' · <a href="{e(m.link)}">{T("открыть в переписке", "open in chat")}</a>'
            cls = "msg" if hit else "msg ctx"
            parts.append(f'<div class="{cls}"><div class="meta">{meta}</div>'
                         f'<div class="text">{text}</div></div>')
        parts.append("</div>")
    parts.append("</main></body></html>\n")
    return "\n".join(parts)


def describe_query(tokens: Sequence[str], ns) -> str:
    bits = [" ".join(tokens)] if tokens else [T("все сообщения", "all messages")]
    if ns.exclude:
        bits.append(T("без: ", "without: ") + ", ".join(ns.exclude))
    if ns.sender:
        bits.append(T("от: ", "from: ") + ns.sender)
    if ns.chat:
        bits.append(T("чат: ", "chat: ") + ns.chat)
    if ns.since:
        bits.append(T("с ", "since ") + ns.since)
    if ns.until:
        bits.append(T("по ", "until ") + ns.until)
    return " · ".join(bits)


def run_query(chats: Sequence[Chat], tokens: Sequence[str], ns, st: Style, out=None) -> int:
    out = out or sys.stdout
    terms = list(tokens) if ns.regex else parse_terms(tokens)
    matcher = Matcher(terms, any_mode=ns.any, whole_word=ns.word, regex=ns.regex,
                      case_sensitive=ns.case, exclude=ns.exclude)
    hits = search(chats, matcher, ns)
    if ns.newest:
        hits.reverse()
    total = len(hits)
    multi = len(chats) > 1
    n_chats = len({id(m.chat) for m in hits})
    shown = hits[:ns.limit] if ns.limit and ns.limit > 0 else hits
    context = max(0, ns.context or 0)
    summary = summary_line(total, n_chats, multi, len(shown))
    blocks = make_blocks(shown, context, ns.newest)

    if ns.count:
        out.write(f"{st.bold}{summary_line(total, n_chats, multi, total)}{st.reset}\n")
        print_stats(hits, matcher, st, multi, out)
    else:
        print_results(blocks, matcher, st, context, multi, out)
        out.write(f"{st.bold}{summary}{st.reset}\n")

    if ns.save:
        target = Path(ns.save).expanduser()
        title = f"{T('Поиск', 'Search')}: {describe_query(tokens, ns)}"
        if target.suffix.lower() in (".html", ".htm"):
            content = render_html(blocks, matcher, title, summary, multi)
        else:
            buf = io.StringIO()
            buf.write(f"{title}\n{summary}\n\n")
            print_results(blocks, matcher, Style(False), context, multi, buf)
            content = buf.getvalue()
        try:
            target.write_text(content, encoding="utf-8")
            out.write(f"{T('Сохранено в файл', 'Saved to')}: {target.resolve()}\n")
        except OSError as e:
            out.write(T(f"Не удалось сохранить {target}: {e}", f"Couldn't save {target}: {e}") + "\n")
    return total


# ─────────────────────── Простое окно поиска в браузере ───────────────────────

GUI_PAGE = r"""<!doctype html>
<html lang="__LANG__">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>tgsearch</title>
<style>
:root { color-scheme: light dark; --bg:#f4f5f7; --card:#fff; --ink:#1d1f23; --muted:#6b7280; --line:#d9dce1; --accent:#2b6cb0; --mark:#ffe58a; --err:#c0392b; }
@media (prefers-color-scheme: dark) { :root { --bg:#16181c; --card:#202329; --ink:#e7e9ee; --muted:#9aa1ad; --line:#363a42; --accent:#7fb2f0; --mark:#6b5900; --err:#ff8a80; } }
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--ink); font:15px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
main { max-width:780px; margin:0 auto; padding:32px 16px 64px; }
header { display:flex; justify-content:space-between; align-items:center; gap:12px; margin:0 0 2px; }
h1 { font-size:24px; margin:0; }
.lang { display:flex; flex-shrink:0; }
.lang button { font-size:12px; padding:4px 10px; border:1px solid var(--line); border-radius:0; background:transparent; color:var(--muted); }
.lang button:first-child { border-radius:8px 0 0 8px; }
.lang button:last-child { border-radius:0 8px 8px 0; border-left:0; }
.lang button[aria-pressed="true"] { background:var(--accent); border-color:var(--accent); color:#fff; }
#status { color:var(--muted); margin:0 0 20px; font-size:14px; }
.row { display:flex; gap:8px; }
.row input { flex:1; min-width:0; font:inherit; font-size:17px; padding:10px 14px; border:1px solid var(--line); border-radius:10px; background:var(--card); color:inherit; }
.row input:focus { outline:2px solid var(--accent); outline-offset:-1px; }
button { font:inherit; font-weight:600; padding:10px 20px; border:0; border-radius:10px; background:var(--accent); color:#fff; cursor:pointer; }
.opts { display:flex; flex-wrap:wrap; gap:10px 20px; margin:14px 0 24px; font-size:14px; color:var(--muted); align-items:center; }
.opts label { display:flex; gap:6px; align-items:center; }
.opts input[type=text], .opts input[type=date], .opts select { font:inherit; padding:4px 8px; border:1px solid var(--line); border-radius:8px; background:var(--card); color:var(--ink); }
#summary { font-weight:600; margin:0 0 14px; }
#summary.error, .error { color:var(--err); }
h2 { font-size:16px; color:var(--accent); margin:28px 0 10px; }
.block { margin:0 0 14px; }
.msg { background:var(--card); border-radius:12px; padding:10px 14px; margin:0 0 4px; box-shadow:0 1px 2px rgba(0,0,0,.06); }
.msg.ctx { opacity:.55; }
.meta { font-size:13px; color:var(--muted); }
.who { font-weight:600; color:var(--ink); }
.text { white-space:pre-wrap; overflow-wrap:anywhere; margin-top:2px; }
mark { background:var(--mark); color:inherit; border-radius:3px; padding:0 1px; }
a { color:var(--accent); text-decoration:none; }
a:hover { text-decoration:underline; }
#loadbox p { margin:0 0 10px; }
.hint { color:var(--muted); font-size:13px; margin-top:32px; border-top:1px solid var(--line); padding-top:14px; }
.hint p { margin:0 0 4px; }
</style>
</head>
<body><main>
<header>
  <h1 data-t="title"></h1>
  <div class="lang" role="group" aria-label="Language / Язык">
    <button type="button" data-lang="ru" title="Русский">RU</button><button type="button" data-lang="en" title="English">EN</button>
  </div>
</header>
<p id="status"></p>

<form id="loadbox" hidden>
  <p data-t="notFound"></p>
  <div class="row"><input id="path" placeholder="__PATH_EXAMPLE__"><button data-t="open"></button></div>
</form>

<form id="form" hidden>
  <div class="row"><input id="q" data-ph="qph" autocomplete="off"><button data-t="find"></button></div>
  <div class="opts">
    <label><input type="checkbox" id="any"> <span data-t="any"></span></label>
    <label><input type="checkbox" id="word"> <span data-t="word"></span></label>
    <label><input type="checkbox" id="new"> <span data-t="newest"></span></label>
    <label><span data-t="from"></span> <input type="text" id="from" size="12"></label>
    <label id="chatwrap" hidden><span data-t="chat"></span> <select id="chat"><option value="" data-t="all"></option></select></label>
    <label><span data-t="since"></span> <input type="date" id="since"></label>
    <label><span data-t="until"></span> <input type="date" id="until"></label>
    <label><span data-t="context"></span> <select id="context"><option>0</option><option>1</option><option>2</option><option>3</option><option>5</option></select></label>
  </div>
</form>

<p id="summary"></p>
<div id="results"></div>

<div class="hint">
  <p data-h="hint1"></p>
  <p data-h="hint2"></p>
  <p data-h="hint3"></p>
</div>
</main>
<script>
const $ = (id) => document.getElementById(id);

const I18N = {
  ru: {
    title: "Поиск по переписке",
    loading: "Загружаю…",
    notFound: "Не нашёл экспорт переписки. Положите папку экспорта Telegram (ChatExport_…) в папку с программой и обновите страницу или вставьте сюда путь к ней:",
    open: "Открыть",
    qph: "Слова для поиска, например: отпуск море",
    find: "Найти",
    any: "любое из слов",
    word: "только целые слова",
    newest: "сначала новые",
    from: "от кого",
    chat: "чат",
    all: "все",
    since: "с",
    until: "по",
    context: "соседние сообщения",
    hint1: "Ищутся сообщения, где есть <b>все</b> написанные слова. Чтобы хватало любого, отметьте «любое из слов».",
    hint2: 'Точная фраза берётся в кавычки: <b>"день рождения"</b>. Большие и маленькие буквы не важны, «е» и «ё» — одно и то же.',
    hint3: "Слово ищется и внутри других: «работ» найдёт «работа» и «заработал». Чтобы этого не было, отметьте «только целые слова».",
    fwd: "переслано от",
    openInChat: "открыть в переписке",
    searching: "Ищу…",
    reading: "Читаю переписку…",
    noConn: "Нет связи с программой. Окно, в котором она запущена, не закрыто?",
    noStart: "Нет связи с программой. Запустите её заново.",
  },
  en: {
    title: "Telegram chat search",
    loading: "Loading…",
    notFound: "No chat export found. Put the Telegram export folder (ChatExport_…) into the program’s folder and reload the page, or paste the path to it here:",
    open: "Open",
    qph: "Words to search for, e.g. holiday beach",
    find: "Search",
    any: "any of the words",
    word: "whole words only",
    newest: "newest first",
    from: "from",
    chat: "chat",
    all: "all",
    since: "since",
    until: "until",
    context: "messages around",
    hint1: "Finds messages that contain <b>all</b> the words you type. To match any of them, tick “any of the words”.",
    hint2: 'Put an exact phrase in quotes: <b>"happy birthday"</b>. Upper and lower case don’t matter.',
    hint3: "Words are also found inside longer ones: “work” finds “worked” and “homework”. To avoid that, tick “whole words only”.",
    fwd: "forwarded from",
    openInChat: "open in chat",
    searching: "Searching…",
    reading: "Reading the export…",
    noConn: "Lost connection to the program. Is its window still open?",
    noStart: "Can’t reach the program. Please start it again.",
  },
};

const SERVER_LANG = "__LANG__", LANG_FORCED = __FORCED__;
function storedLang() {
  try { return localStorage.getItem("tgsearch-lang"); } catch (e) { return null; }
}
let lang = (!LANG_FORCED && I18N[storedLang()]) ? storedLang() : SERVER_LANG;
const t = (key) => I18N[lang][key];

function applyLang() {
  document.documentElement.lang = lang;
  document.title = t("title");
  document.querySelectorAll("[data-t]").forEach((n) => { n.textContent = t(n.dataset.t); });
  document.querySelectorAll("[data-h]").forEach((n) => { n.innerHTML = t(n.dataset.h); });
  document.querySelectorAll("[data-ph]").forEach((n) => { n.placeholder = t(n.dataset.ph); });
  document.querySelectorAll("[data-lang]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.lang === lang)));
}

async function api(path, params) {
  const r = await fetch(path + "?" + new URLSearchParams(Object.assign({ lang: lang }, params || {})));
  return r.json();
}

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

function showInfo(d) {
  const st = $("status");
  st.className = "";
  if (d.loaded) {
    st.textContent = d.info;
    $("loadbox").hidden = true;
    $("form").hidden = false;
    const sel = $("chat");
    const keep = sel.selectedIndex;
    sel.length = 1;
    if (d.chats.length > 1) {
      d.chats.forEach((n) => sel.add(new Option(n, n)));
      if (keep > 0 && keep < sel.length) sel.selectedIndex = keep;
      $("chatwrap").hidden = false;
    } else {
      $("chatwrap").hidden = true;
    }
    $("q").focus();
  } else {
    st.textContent = d.error || "";
    st.className = d.error ? "error" : "";
    $("loadbox").hidden = false;
    $("form").hidden = true;
    $("path").focus();
  }
}

function render(d) {
  const res = $("results");
  const sum = $("summary");
  res.replaceChildren();
  if (d.error) { sum.textContent = d.error; sum.className = "error"; return; }
  sum.className = "";
  sum.textContent = d.summary;
  let prev = null;
  for (const b of d.blocks) {
    if (d.multi && b.chat !== prev) { res.append(el("h2", "", b.chat)); prev = b.chat; }
    const block = el("div", "block");
    for (const m of b.items) {
      const box = el("div", m.hit ? "msg" : "msg ctx");
      const meta = el("div", "meta");
      let extra = " · " + m.date;
      if (m.fwd) extra += " · " + t("fwd") + " " + m.fwd;
      if (m.media) extra += " · " + m.media;
      meta.append(el("span", "who", m.sender), extra);
      if (m.link) {
        const a = el("a", "", t("openInChat"));
        a.href = m.link; a.target = "_blank";
        meta.append(" · ", a);
      }
      const text = el("div", "text");
      text.innerHTML = m.html;   // сервер уже экранировал текст, добавлены только <mark>
      box.append(meta, text);
      block.append(box);
    }
    res.append(block);
  }
}

let searched = false;
async function doSearch(ev) {
  if (ev) ev.preventDefault();
  const p = {
    q: $("q").value, from: $("from").value, chat: $("chat").value,
    since: $("since").value, until: $("until").value, context: $("context").value,
    any: $("any").checked ? "1" : "", word: $("word").checked ? "1" : "", new: $("new").checked ? "1" : "",
  };
  $("summary").className = "";
  $("summary").textContent = t("searching");
  try { render(await api("/api/search", p)); searched = true; }
  catch (e) { render({ error: t("noConn") }); }
}

async function loadInfo() {
  try { showInfo(await api("/api/info")); }
  catch (e) { $("status").textContent = t("noStart"); $("status").className = "error"; }
}

document.querySelectorAll("[data-lang]").forEach((b) => b.addEventListener("click", async () => {
  if (b.dataset.lang === lang) return;
  lang = b.dataset.lang;
  try { localStorage.setItem("tgsearch-lang", lang); } catch (e) {}
  applyLang();
  await loadInfo();
  if (searched) doSearch();
}));

$("form").addEventListener("submit", doSearch);
$("form").addEventListener("change", (ev) => { if (searched && ev.target.id !== "q") doSearch(); });
$("loadbox").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  $("status").textContent = t("reading");
  try { showInfo(await api("/api/load", { path: $("path").value })); }
  catch (e) { $("status").textContent = t("noConn"); $("status").className = "error"; }
});

applyLang();
$("status").textContent = t("loading");
loadInfo();
</script>
</body>
</html>
"""


def run_gui(path: Optional[Path], open_browser: bool = True, lang_forced: bool = False) -> int:
    import mimetypes
    import webbrowser
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs, quote, unquote, urlparse

    # error — функция, чтобы текст ошибки выдавался на языке, выбранном на странице
    state = {"chats": [], "total": 0, "root": None, "error": None}
    lock = threading.Lock()
    max_shown = 300

    def fail(make_text) -> None:
        with lock:
            state["error"] = make_text

    def load(p: Path) -> None:
        try:
            chats, _fmt = load_export(p)
            total = sum(len(c.messages) for c in chats)
            if not total:
                raise ExportError("в экспорте не нашлось ни одного сообщения",
                                  "no messages found in the export")
        except ExportError as e:
            return fail(lambda e=e: f"{T('Ошибка', 'Error')}: {e}")
        except json.JSONDecodeError:
            return fail(lambda: T(
                "Ошибка: не удалось прочитать result.json. Возможно, экспорт ещё не закончился.",
                "Error: couldn't read result.json. Maybe the export hasn't finished yet."))
        except OSError as e:
            return fail(lambda e=e: T(f"Ошибка: не удалось прочитать экспорт: {e}",
                                      f"Error: couldn't read the export: {e}"))
        root = p.expanduser().resolve()
        with lock:
            state.update(chats=chats, total=total, error=None,
                         root=root if root.is_dir() else root.parent)
        print(loaded_line(chats, total) + ".")

    def info() -> dict:
        with lock:
            chats, total, error = state["chats"], state["total"], state["error"]
        return {"loaded": bool(chats),
                "info": loaded_line(chats, total) + "." if chats else "",
                "error": error() if error else "",
                "chats": [c.title for c in chats]}

    def link(m: Message, root: Path) -> str:
        if m.source is None or m.msg_id is None:
            return ""
        try:
            rel = m.source.relative_to(root)
        except ValueError:
            return ""
        return "/export/" + quote(rel.as_posix()) + f"#message{m.msg_id}"

    def api_search(qs: dict) -> dict:
        with lock:
            chats, root = state["chats"], state["root"]
        if not chats:
            return {"error": T("Сначала укажите папку с экспортом.", "Choose the export folder first.")}
        q = qs.get("q", "").strip()
        ns = argparse.Namespace(sender=qs.get("from", "").strip() or None,
                                chat=qs.get("chat") or None,
                                since=qs.get("since") or None, until=qs.get("until") or None)
        if not q and not (ns.sender or ns.chat or ns.since or ns.until):
            return {"error": T("Напишите слово для поиска.", "Type a word to search for.")}
        try:
            matcher = Matcher(parse_terms(q.split()), any_mode=qs.get("any") == "1",
                              whole_word=qs.get("word") == "1")
            hits = search(chats, matcher, ns)
        except QueryError as e:
            return {"error": f"{T('Ошибка', 'Error')}: {e}"}
        newest = qs.get("new") == "1"
        if newest:
            hits.reverse()
        context = min(10, max(0, _int(qs.get("context")) or 0))
        shown = hits[:max_shown]
        multi = len(chats) > 1
        blocks = make_blocks(shown, context, newest)
        return {
            "summary": summary_line(len(hits), len({id(m.chat) for m in hits}), multi, len(shown)),
            "multi": multi,
            "blocks": [{"chat": chat.title, "items": [{
                "date": _fmt_dt(m.date), "sender": sender_label(m), "fwd": m.forwarded_from,
                "media": media_label(m.media) if m.media else "", "hit": hit, "link": link(m, root),
                "html": _highlight_html(m.text, matcher.spans(m.text) if hit else []),
            } for m, hit in items]} for chat, items in blocks],
        }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj: dict) -> None:
            self._send(200, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

        def do_GET(self):
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
            if host not in ("127.0.0.1", "localhost"):
                return self._send(403, b"Forbidden", "text/plain")
            url = urlparse(self.path)
            qs = {k: v[-1] for k, v in parse_qs(url.query, keep_blank_values=True).items()}
            _local.lang = qs.get("lang") if qs.get("lang") in LANGS else None
            if url.path == "/":
                return self._send(200, page, "text/html; charset=utf-8")
            if url.path == "/api/info":
                return self._json(info())
            if url.path == "/api/search":
                return self._json(api_search(qs))
            if url.path == "/api/load":
                raw = qs.get("path", "").strip().strip("'\"")
                if not IS_WINDOWS:
                    raw = raw.replace("\\ ", " ")   # путь, скопированный из Терминала macOS
                if raw:
                    load(Path(raw))
                return self._json(info())
            if url.path.startswith("/export/"):
                return self._export_file(unquote(url.path[len("/export/"):]))
            self._send(404, b"Not found", "text/plain")

        def _export_file(self, rel: str) -> None:
            """Отдаёт файлы самого экспорта, чтобы работала ссылка «открыть в переписке»."""
            with lock:
                root = state["root"]
            if root is None:
                return self._send(404, b"Not found", "text/plain")
            try:
                target = (root / rel).resolve()
                target.relative_to(root)
            except (ValueError, OSError):
                return self._send(403, b"Forbidden", "text/plain")
            if not target.is_file():
                return self._send(404, b"Not found", "text/plain")
            ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype.endswith("javascript"):
                ctype += "; charset=utf-8"
            self._send(200, target.read_bytes(), ctype)

    example = (r"C:\Users\…\Downloads\Telegram Desktop\ChatExport_2026-11-28" if IS_WINDOWS
               else "/Users/…/Downloads/Telegram Desktop/ChatExport_2026-11-28")
    page = (GUI_PAGE.replace("__PATH_EXAMPLE__", htmllib.escape(example))
            .replace("__LANG__", get_lang())
            .replace("__FORCED__", "true" if lang_forced else "false")).encode("utf-8")

    if path is not None:
        print(T("Читаю переписку…", "Reading the chat export…"))
        load(path)
        if state["error"]:
            print(state["error"]())

    class Server(ThreadingHTTPServer):
        # На Windows SO_REUSEADDR позволяет двум программам занять один порт — там он не нужен.
        allow_reuse_address = not IS_WINDOWS

    try:
        server = Server(("127.0.0.1", 8765), Handler)
    except OSError:                       # порт занят — берём любой свободный
        server = Server(("127.0.0.1", 0), Handler)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print()
    print(T(f"Окно поиска открыто в браузере: {url}",
            f"The search window is open in your browser: {url}"))
    print(T("Не закрывайте это окно, пока пользуетесь поиском.",
            "Keep this window open while you are searching."))
    print(T("Чтобы выключить поиск, закройте это окно или нажмите Ctrl+C.",
            "To stop, close this window or press Ctrl+C."))
    if open_browser:
        threading.Timer(0.6, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n" + T("Поиск выключен.", "Search stopped."))
    finally:
        server.server_close()
    return 0


# ─────────────────────────── Командная строка ───────────────────────────


def _examples(title: str, rows: Sequence[Tuple[str, str]]) -> str:
    width = max(len(cmd) for cmd, note in rows if note) + 2
    return title + "\n" + "\n".join(f"  {cmd.ljust(width)}{note}".rstrip() for cmd, note in rows)


def description() -> str:
    return T("""\
Поиск слов в экспортированной переписке Telegram (форматы HTML и JSON).

По умолчанию ищутся сообщения, где есть ВСЕ указанные слова. Регистр букв
не важен, «е» и «ё» — одна буква, а слово ищется и внутри других слов:
«работ» найдёт «работа», «заработал» (чтобы этого не было, добавьте -w).""", """\
Search for words in chats exported from Telegram Desktop (HTML or JSON).

By default it finds messages that contain ALL the given words. Case doesn't
matter, and a word is also found inside longer words: "work" finds "worked"
and "homework" (add -w to prevent that).""")


def cli_examples() -> str:
    if get_lang() == "en":
        return _examples("Examples:", [
            ("tgsearch.py EXPORT holiday", 'find "holiday"'),
            ("tgsearch.py EXPORT holiday beach", "both words in one message"),
            ("tgsearch.py EXPORT holiday beach -a", "any of the words"),
            ('tgsearch.py EXPORT "happy birthday"', "exact phrase"),
            ("tgsearch.py EXPORT cat -w", 'only "cat", not "category"'),
            ("tgsearch.py EXPORT money -f Alice --since 2024-01-01", ""),
            ("tgsearch.py EXPORT meeting -C 3", "plus 3 messages before and after"),
            ("tgsearch.py EXPORT holiday -s results.html", "save the results to a file"),
            ("tgsearch.py EXPORT", "interactive mode"),
            ("tgsearch.py --gui", "search window in the browser"),
            ("tgsearch.py holiday", "the export is found automatically (see below)"),
            ("tgsearch.py --lang ru", "Russian interface"),
        ]) + """

EXPORT is an export folder (ChatExport_…/DataExport_…), result.json or messages.html.
You can drag the folder into the Terminal (command prompt) window to paste its path.
Without EXPORT the program looks for exports in its own folder (all of them),
and if there are none, takes the newest one in Downloads/Telegram Desktop."""
    return _examples("Примеры:", [
        ("tgsearch.py ЭКСПОРТ отпуск", "найти «отпуск»"),
        ("tgsearch.py ЭКСПОРТ отпуск море", "оба слова в одном сообщении"),
        ("tgsearch.py ЭКСПОРТ отпуск море -a", "любое из слов"),
        ('tgsearch.py ЭКСПОРТ "день рождения"', "точная фраза"),
        ("tgsearch.py ЭКСПОРТ кот -w", "только «кот», без «котлеты»"),
        ("tgsearch.py ЭКСПОРТ деньги -f Маша --since 2024-01-01", ""),
        ("tgsearch.py ЭКСПОРТ встреча -C 3", "и по 3 сообщения до и после"),
        ("tgsearch.py ЭКСПОРТ отпуск -s итоги.html", "сохранить результаты в файл"),
        ("tgsearch.py ЭКСПОРТ", "интерактивный режим"),
        ("tgsearch.py --gui", "окно поиска в браузере"),
        ("tgsearch.py отпуск", "экспорт найдётся сам (см. ниже)"),
        ("tgsearch.py --lang en", "интерфейс на английском"),
    ]) + """

ЭКСПОРТ — папка экспорта (ChatExport_…/DataExport_…), result.json или messages.html.
Папку можно просто перетащить в окно Терминала (командной строки) — путь подставится сам.
Если ЭКСПОРТ не указан, программа ищет экспорты в своей папке (все сразу),
а если там нет — самый свежий в папке «Загрузки/Telegram Desktop»."""


def interactive_examples() -> str:
    if get_lang() == "en":
        return _examples("Examples:", [
            ("holiday beach", "both words in one message"),
            ("holiday beach -a", "any of the words"),
            ('"happy birthday"', "exact phrase"),
            ("cat -w", 'only "cat", not "category"'),
            ("money -f Alice -C 2", "from Alice, plus 2 messages around"),
            ("-f Alice --count", "statistics for Alice's messages"),
            ("q", "quit"),
        ])
    return _examples("Примеры:", [
        ("отпуск море", "оба слова в одном сообщении"),
        ("отпуск море -a", "любое из слов"),
        ('"день рождения"', "точная фраза"),
        ("кот -w", "только «кот», без «котлеты»"),
        ("деньги -f Маша -C 2", "от Маши и по 2 сообщения вокруг"),
        ("-f Маша --count", "статистика по сообщениям Маши"),
        ("q", "выход"),
    ])


def no_export_help() -> str:
    if get_lang() == "en":
        example = (r'py tgsearch.py "C:\Users\Name\Downloads\Telegram Desktop\ChatExport_2026-11-28" holiday'
                   if IS_WINDOWS else
                   r"python3 tgsearch.py ~/Downloads/Telegram\ Desktop/ChatExport_2026-11-28 holiday")
        terminal = "command prompt" if IS_WINDOWS else "Terminal"
        return f"""\
Couldn't find a chat export automatically.

Put the export folder (ChatExport_…) next to tgsearch.py
or give the path to it as the first argument, for example:
  {example}

You can drag the folder into the {terminal} window to paste its path.

How to export: Telegram Desktop → open the chat → ⋮ (three dots) →
"Export chat history". Both HTML and JSON formats work."""
    example = (r'py tgsearch.py "C:\Users\Имя\Downloads\Telegram Desktop\ChatExport_2026-11-28" отпуск'
               if IS_WINDOWS else
               r"python3 tgsearch.py ~/Downloads/Telegram\ Desktop/ChatExport_2026-11-28 отпуск")
    terminal = "командной строки" if IS_WINDOWS else "Терминала"
    return f"""\
Не нашёл экспорт переписки автоматически.

Положите папку экспорта (ChatExport_…) рядом с tgsearch.py
или укажите путь к ней первым аргументом, например:
  {example}

Папку можно просто перетащить в окно {terminal} — путь подставится сам.

Как сделать экспорт: Telegram Desktop → откройте чат → ⋮ (три точки) →
«Экспорт истории чата». Подойдёт и формат HTML, и JSON."""


class ArgError(Exception):
    pass


_ARG_ERRORS = [
    (re.compile(r"unrecognized arguments: (.*)"), r"неизвестные параметры: \1"),
    (re.compile(r"argument (\S+): expected one argument"), r"после \1 нужно указать значение"),
    (re.compile(r"argument (\S+): invalid int value: (.*)"), r"\1: нужно целое число, а не \2"),
    (re.compile(r"argument (\S+): invalid choice: (.*?) \(choose from (.*)\)"),
     r"\1: нельзя \2, можно: \3"),
]


class HelpFormatter(argparse.RawDescriptionHelpFormatter):
    def add_usage(self, usage, actions, groups, prefix=None):
        return super().add_usage(usage, actions, groups,
                                 prefix or T("Использование: ", "Usage: "))


class ArgumentParser(argparse.ArgumentParser):
    """argparse с сообщениями на языке интерфейса."""

    def __init__(self, *args, raise_errors: bool = False, **kw):
        self.raise_errors = raise_errors
        super().__init__(*args, **kw)

    def error(self, message):
        if get_lang() == "ru":
            for rx, repl in _ARG_ERRORS:
                message = rx.sub(repl, message)
        if self.raise_errors:
            raise ArgError(message)
        self.print_usage(sys.stderr)
        self.exit(2, f"{T('Ошибка', 'Error')}: {message}\n")


def build_parser(interactive: bool = False) -> ArgumentParser:
    word, export = T("СЛОВО", "WORD"), T("ЭКСПОРТ", "EXPORT")
    p = ArgumentParser(
        prog="tgsearch.py",
        usage=(T("СЛОВА [параметры]", "WORDS [options]") if interactive
               else T("%(prog)s [ЭКСПОРТ] [СЛОВА ...] [параметры]",
                      "%(prog)s [EXPORT] [WORDS ...] [options]")),
        description=None if interactive else description(),
        epilog=interactive_examples() if interactive else cli_examples(),
        formatter_class=HelpFormatter, add_help=False, raise_errors=interactive,
    )
    p._positionals.title = T("Что искать", "What to search for")
    p._optionals.title = T("Общее", "General")
    if interactive:
        p.add_argument("query", nargs="*", metavar=word,
                       help=T("слова; фразу берите в кавычки", "words; put a phrase in quotes"))
    else:
        p.add_argument("args", nargs="*", metavar=word,
                       help=T("сначала (необязательно) путь к экспорту, потом слова; "
                              "фразу берите в кавычки",
                              "first (optionally) the path to the export, then the words; "
                              "put a phrase in quotes"))
        p.add_argument("-p", "--path", metavar=export,
                       help=T("путь к экспорту отдельным параметром",
                              "the path to the export as a separate option"))
        p.add_argument("--gui", action="store_true",
                       help=T("открыть простое окно поиска в браузере",
                              "open a simple search window in the browser"))
        p.add_argument("--lang", type=_lang_code, choices=LANGS, metavar="ru|en",
                       help=T("язык интерфейса: ru — русский, en — английский "
                              "(обычно как в системе)",
                              "interface language: ru (Russian) or en (English); "
                              "by default the system language"))
    p.add_argument("-h", "--help", action="help", help=T("показать эту справку", "show this help"))

    g = p.add_argument_group(T("Как искать", "Search options"))
    g.add_argument("-a", "--any", action="store_true",
                   help=T("достаточно любого из слов (по умолчанию нужны все)",
                          "any of the words is enough (by default all are required)"))
    g.add_argument("-w", "--word", action="store_true",
                   help=T("только целые слова: «кот» не найдёт «котлету»",
                          'whole words only: "cat" won\'t find "category"'))
    g.add_argument("-x", "--not", dest="exclude", action="append", default=[], metavar=word,
                   help=T("исключить сообщения с этим словом (можно несколько раз)",
                          "skip messages containing this word (can be repeated)"))
    g.add_argument("--case", action="store_true",
                   help=T("учитывать большие и маленькие буквы", "case-sensitive search"))
    g.add_argument("-r", "--regex", action="store_true",
                   help=T("запрос — регулярное выражение", "the query is a regular expression"))

    f = p.add_argument_group(T("Фильтры", "Filters"))
    f.add_argument("-f", "--from", dest="sender", metavar=T("ИМЯ", "NAME"),
                   help=T("только сообщения этого человека (достаточно части имени)",
                          "only messages from this person (part of the name is enough)"))
    f.add_argument("--chat", metavar=T("НАЗВАНИЕ", "CHAT"),
                   help=T("только в этом чате (для полного экспорта)",
                          "only in this chat (for a full account export)"))
    f.add_argument("--since", metavar=T("ДАТА", "DATE"),
                   help=T("не раньше даты: 2024-01-31 или 31.01.2024",
                          "not before this date: 2024-01-31 or 31.01.2024"))
    f.add_argument("--until", metavar=T("ДАТА", "DATE"),
                   help=T("не позже даты", "not after this date"))

    o = p.add_argument_group(T("Вывод", "Output"))
    o.add_argument("-C", "--context", type=int, default=0, metavar="N",
                   help=T("показать N сообщений до и после найденного",
                          "show N messages before and after each match"))
    o.add_argument("-l", "--limit", type=int, metavar="N",
                   help=T("показать не больше N результатов", "show at most N results"))
    o.add_argument("--new", dest="newest", action="store_true",
                   help=T("сначала новые", "newest first"))
    o.add_argument("--count", action="store_true",
                   help=T("только статистика: сколько, от кого, по годам",
                          "statistics only: how many, from whom, by year"))
    o.add_argument("-s", "--save", metavar=T("ФАЙЛ", "FILE"),
                   help=T("сохранить результаты в файл .txt или .html (в .html — со ссылками на оригинал)",
                          "save the results to a .txt or .html file "
                          "(.html includes links to the original)"))
    o.add_argument("--no-color", action="store_true",
                   help=T("без цветной подсветки", "no color highlighting"))
    return p


def split_line(line: str) -> List[str]:
    lex = shlex.shlex(line, posix=True)
    lex.whitespace_split = True
    lex.commenters = ""     # чтобы #хэштеги не считались комментариями
    lex.escape = ""         # чтобы \d в регулярках не терялся
    lex.quotes = '"'        # апостроф — обычная буква
    try:
        return list(lex)
    except ValueError:
        return line.split()


def interactive(chats: Sequence[Chat], base_ns, st: Style) -> None:
    parser = build_parser(interactive=True)
    print(T("Напишите слово или несколько слов и нажмите Enter.",
            "Type a word or several words and press Enter."))
    print(T('Примеры: отпуск море · "день рождения" · кот -w · деньги -f Маша -C 2',
            'Examples: holiday beach · "happy birthday" · cat -w · money -f Alice -C 2'))
    print(T("? — все параметры, q — выход.", "? shows all options, q quits.") + "\n")
    prompt = T("поиск › ", "search › ")
    while True:
        try:
            line = input(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if not line:
            continue
        if line.lower() in {"q", "й", "exit", "quit", "выход"}:
            return
        if line.lower() in {"?", "h", "help", "помощь", "справка"}:
            print(parser.format_help())
            continue
        ns = argparse.Namespace(**{k: (list(v) if isinstance(v, list) else v)
                                   for k, v in vars(base_ns).items()})
        try:
            ns = parser.parse_intermixed_args(split_line(line), namespace=ns)
            print()
            run_query(chats, ns.query, ns, st)
        except ArgError as e:
            print(T(f"Ошибка: {e}. Напишите ? для справки.", f"Error: {e}. Type ? for help."))
        except QueryError as e:
            print(f"{T('Ошибка', 'Error')}: {e}")
        except SystemExit:
            pass
        print()


def main(argv: Optional[Sequence[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass

    argv = list(sys.argv[1:] if argv is None else argv)
    lang_forced = choose_lang(argv)          # до справки: она должна быть на нужном языке
    ns = build_parser().parse_intermixed_args(argv)
    if ns.lang:
        set_lang(ns.lang)
        lang_forced = True
    tokens = list(ns.args)
    path = Path(ns.path).expanduser() if ns.path else None
    if path is None and tokens:
        first = Path(tokens[0]).expanduser()
        if first.exists():
            path = first
            tokens.pop(0)
        elif "/" in tokens[0] or (IS_WINDOWS and "\\" in tokens[0]):
            print(T(f"Ошибка: не найдено «{tokens[0]}»", f"Error: not found: {tokens[0]}"),
                  file=sys.stderr)
            return 2
    if path is None:
        path, note = find_default_export()
        if path is not None:
            print(f"{T('Беру экспорт', 'Using the export')}: {path}{note}", file=sys.stderr)
        elif not ns.gui:
            print(no_export_help(), file=sys.stderr)
            return 2

    if ns.gui:
        return run_gui(path, open_browser="TGSEARCH_NO_BROWSER" not in os.environ,
                       lang_forced=lang_forced)

    error = T("Ошибка", "Error")
    try:
        chats, fmt = load_export(path)
    except ExportError as e:
        print(f"{error}: {e}", file=sys.stderr)
        return 2
    except json.JSONDecodeError as e:
        print(T(f"Ошибка: не удалось прочитать JSON ({e}). Возможно, экспорт ещё не закончился.",
                f"Error: couldn't read the JSON ({e}). Maybe the export hasn't finished yet."),
              file=sys.stderr)
        return 2
    except OSError as e:
        print(T(f"Ошибка: не удалось прочитать экспорт: {e}",
                f"Error: couldn't read the export: {e}"), file=sys.stderr)
        return 2

    total = sum(len(c.messages) for c in chats)
    if not total:
        print(T("В экспорте не нашлось ни одного сообщения.", "No messages found in the export."),
              file=sys.stderr)
        return 2
    print(f"{loaded_line(chats, total)} ({fmt}).\n", file=sys.stderr)

    color = (not ns.no_color and sys.stdout.isatty() and "NO_COLOR" not in os.environ
             and _enable_windows_colors())
    st = Style(color)
    if tokens or ns.count:
        try:
            found = run_query(chats, tokens, ns, st)
        except QueryError as e:
            print(f"{error}: {e}", file=sys.stderr)
            return 2
        return 0 if found else 1
    interactive(chats, ns, st)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except BrokenPipeError:       # например, при выводе в `head`
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        sys.exit(0)
