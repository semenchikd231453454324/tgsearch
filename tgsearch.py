#!/usr/bin/env python3
"""
tgsearch — поиск слов в экспортированной переписке Telegram.

Понимает оба формата экспорта Telegram Desktop:
  • HTML — папка с messages.html, messages2.html, …
  • JSON — файл result.json («машиночитаемый» формат)
Работает и с экспортом одного чата, и с полным экспортом аккаунта.
Нужен только Python 3.8+, никаких дополнительных библиотек.
Работает на macOS, Windows и Linux.

Запуск:  python3 tgsearch.py --help      (на Windows: py tgsearch.py --help)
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
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

__version__ = "1.1"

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


class ExportError(Exception):
    """Не удалось найти или прочитать экспорт."""


class QueryError(Exception):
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
    media: str = ""                # «фото», «голосовое сообщение», …
    forwarded_from: str = ""
    source: Optional[Path] = None  # html-файл с этим сообщением (для ссылок)

    @property
    def link(self) -> str:
        if self.source is not None and self.msg_id is not None:
            return f"{self.source.as_uri()}#message{self.msg_id}"
        return ""


@dataclass(eq=False)
class Chat:
    name: str
    messages: List[Message] = field(default_factory=list)

    def add(self, **kw) -> None:
        self.messages.append(Message(chat=self, idx=len(self.messages), **kw))


def _squash(s: str) -> str:
    return " ".join(s.split())


def _int(s) -> Optional[int]:
    try:
        return int(s)
    except (TypeError, ValueError):
        return None


# ─────────────────────────── Формат JSON ───────────────────────────

JSON_MEDIA = {
    "voice_message": "голосовое сообщение",
    "video_message": "видеосообщение",
    "video_file": "видео",
    "animation": "GIF",
    "audio_file": "аудио",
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
        return "фото"
    kind = m.get("media_type")
    if kind == "sticker":
        emoji = m.get("sticker_emoji")
        return f"стикер {emoji}" if emoji else "стикер"
    if kind:
        return JSON_MEDIA.get(kind, "медиа")
    if "file" in m:
        return "файл"
    if "poll" in m:
        return "опрос"
    if "contact_information" in m:
        return "контакт"
    if "location_information" in m:
        return "геопозиция"
    return ""


def load_json(path: Path) -> List[Chat]:
    with path.open(encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ExportError(f"{path.name}: это не похоже на экспорт Telegram")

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
        name = raw.get("name") or (
            "Избранное" if raw.get("type") == "saved_messages" else f"Чат {raw.get('id', '?')}"
        )
        chat = Chat(str(name))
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
                sender=str(m.get("from") or ("Удалённый аккаунт" if m.get("from_id") else "")),
                text=text,
                media=_json_media(m),
                forwarded_from=str(m.get("forwarded_from") or ""),
            )
        chats.append(chat)
    return chats


# ─────────────────────────── Формат HTML ───────────────────────────

HTML_MEDIA = {
    "photo_wrap": "фото", "media_photo": "фото",
    "video_file_wrap": "видео", "media_video": "видео",
    "animated_wrap": "GIF",
    "sticker_wrap": "стикер",
    "media_voice_message": "голосовое сообщение",
    "media_audio_file": "аудио",
    "media_file": "файл",
    "media_contact": "контакт",
    "media_location": "геопозиция", "media_live_location": "геопозиция",
    "media_poll": "опрос",
    "media_game": "игра",
    "media_invoice": "счёт",
    "media_call": "звонок",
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
        raise ExportError(f"Не знаю, как читать «{path.name}». Нужен result.json или messages.html.")
    if not path.is_dir():
        raise ExportError(f"Не найдено: {path}")

    if (path / "result.json").is_file():
        return load_json(path / "result.json"), "JSON"
    # В папке может лежать несколько экспортов — читаем все.
    html_dirs = sorted({p.parent for p in path.rglob("messages*.html") if _HTML_NAME.match(p.name)})
    jsons = sorted(path.rglob("result.json"))
    if not html_dirs and not jsons:
        raise ExportError(f"В папке {path} нет ни result.json, ни messages.html.")
    chats: List[Chat] = [load_html_dir(d) for d in html_dirs]
    for j in jsons:
        chats.extend(load_json(j))
    fmt = "HTML и JSON" if html_dirs and jsons else ("HTML" if html_dirs else "JSON")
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
        return here, " (папка с утилитой)"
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
    return best, (f" (самый свежий из {len(candidates)})" if len(candidates) > 1 else "")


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
                raise QueryError(f"неверное регулярное выражение «{t}»: {e}")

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
    raise QueryError(f"не понимаю дату «{s}». Пишите так: 2024-01-31 или 31.01.2024")


def search(chats: Sequence[Chat], matcher: Matcher, ns) -> List[Message]:
    since = parse_day(ns.since) if ns.since else None
    until = parse_day(ns.until) if ns.until else None
    sender = _norm(ns.sender) if ns.sender else None
    chat_q = _norm(ns.chat) if ns.chat else None
    hits = []
    for chat in chats:
        if chat_q and chat_q not in _norm(chat.name):
            continue
        for m in chat.messages:
            if sender and sender not in _norm(m.sender):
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
    return f"{n:,}".replace(",", " ")


def _fmt_dt(d: Optional[datetime]) -> str:
    return d.strftime("%d.%m.%Y %H:%M") if d else "дата неизвестна"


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
    who = m.sender or "—"
    extra = ""
    if m.forwarded_from:
        extra += f" (переслано от {m.forwarded_from})"
    if m.media:
        extra += f" [{m.media}]"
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
            out.write(f"{gap}{st.chat}══ {chat.name} ══{st.reset}\n\n")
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
    s = f"Найдено: {fmt_n(total)} {plural(total, 'сообщение', 'сообщения', 'сообщений')}"
    if multi and total:
        s += f" в {fmt_n(n_chats)} {plural(n_chats, 'чате', 'чатах', 'чатах')}"
    if shown < total:
        s += f" (показаны {fmt_n(shown)})"
    return s


def print_stats(hits: Sequence[Message], matcher: Matcher, st: Style, multi: bool, out) -> None:
    if matcher.terms and hits:
        occ = sum(len(matcher.spans(m.text)) for m in hits)
        out.write(f"Совпадений в тексте: {fmt_n(occ)}\n")

    def table(title, items, total_kinds=None):
        if not items:
            return
        out.write(f"\n{st.bold}{title}{st.reset}\n")
        width = max(len(fmt_n(c)) for _, c in items)
        for name, c in items:
            out.write(f"  {fmt_n(c):>{width}}  {name}\n")
        if total_kinds and total_kinds > len(items):
            out.write(f"  {st.dim}…и ещё {fmt_n(total_kinds - len(items))}{st.reset}\n")

    senders = Counter(m.sender or "—" for m in hits)
    table("По отправителям", senders.most_common(20), len(senders))
    if multi:
        chats = Counter(m.chat.name for m in hits)
        table("По чатам", chats.most_common(20), len(chats))
    years = Counter(m.date.year for m in hits if m.date)
    table("По годам", sorted(years.items()))


_HTML_HEAD = """<!doctype html>
<html lang="ru">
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
    parts = [_HTML_HEAD.format(title=e(title), summary=e(summary))]
    prev = None
    for chat, items in blocks:
        if multi and chat is not prev:
            parts.append(f"<h2>{e(chat.name)}</h2>")
            prev = chat
        parts.append('<div class="block">')
        for m, hit in items:
            text = _highlight_html(m.text, matcher.spans(m.text) if hit else [])
            meta = f'<span class="who">{e(m.sender or "—")}</span> · {e(_fmt_dt(m.date))}'
            if m.forwarded_from:
                meta += f" · переслано от {e(m.forwarded_from)}"
            if m.media:
                meta += f" · {e(m.media)}"
            if m.link:
                meta += f' · <a href="{e(m.link)}">открыть в переписке</a>'
            cls = "msg" if hit else "msg ctx"
            parts.append(f'<div class="{cls}"><div class="meta">{meta}</div>'
                         f'<div class="text">{text}</div></div>')
        parts.append("</div>")
    parts.append("</main></body></html>\n")
    return "\n".join(parts)


def describe_query(tokens: Sequence[str], ns) -> str:
    bits = [" ".join(tokens)] if tokens else ["все сообщения"]
    if ns.exclude:
        bits.append("без: " + ", ".join(ns.exclude))
    if ns.sender:
        bits.append(f"от: {ns.sender}")
    if ns.chat:
        bits.append(f"чат: {ns.chat}")
    if ns.since:
        bits.append(f"с {ns.since}")
    if ns.until:
        bits.append(f"по {ns.until}")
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
        if target.suffix.lower() in (".html", ".htm"):
            content = render_html(blocks, matcher, f"Поиск: {describe_query(tokens, ns)}",
                                  summary, multi)
        else:
            buf = io.StringIO()
            buf.write(f"Поиск: {describe_query(tokens, ns)}\n{summary}\n\n")
            print_results(blocks, matcher, Style(False), context, multi, buf)
            content = buf.getvalue()
        try:
            target.write_text(content, encoding="utf-8")
            out.write(f"Сохранено в файл: {target.resolve()}\n")
        except OSError as e:
            out.write(f"Не удалось сохранить {target}: {e}\n")
    return total


# ─────────────────────── Простое окно поиска в браузере ───────────────────────

GUI_PAGE = r"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Поиск по переписке</title>
<style>
:root { color-scheme: light dark; --bg:#f4f5f7; --card:#fff; --ink:#1d1f23; --muted:#6b7280; --line:#d9dce1; --accent:#2b6cb0; --mark:#ffe58a; --err:#c0392b; }
@media (prefers-color-scheme: dark) { :root { --bg:#16181c; --card:#202329; --ink:#e7e9ee; --muted:#9aa1ad; --line:#363a42; --accent:#7fb2f0; --mark:#6b5900; --err:#ff8a80; } }
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--ink); font:15px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
main { max-width:780px; margin:0 auto; padding:32px 16px 64px; }
h1 { font-size:24px; margin:0 0 2px; }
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
<h1>Поиск по переписке</h1>
<p id="status">Загружаю…</p>

<form id="loadbox" hidden>
  <p>Не нашёл экспорт переписки. Положите папку экспорта Telegram (ChatExport_…) в папку с утилитой и обновите страницу или вставьте сюда путь к ней:</p>
  <div class="row"><input id="path" placeholder="__PATH_EXAMPLE__"><button>Открыть</button></div>
</form>

<form id="form" hidden>
  <div class="row"><input id="q" placeholder="Слова для поиска, например: отпуск море" autocomplete="off"><button>Найти</button></div>
  <div class="opts">
    <label><input type="checkbox" id="any"> любое из слов</label>
    <label><input type="checkbox" id="word"> только целые слова</label>
    <label><input type="checkbox" id="new"> сначала новые</label>
    <label>от кого <input type="text" id="from" size="12"></label>
    <label id="chatwrap" hidden>чат <select id="chat"><option value="">все</option></select></label>
    <label>с <input type="date" id="since"></label>
    <label>по <input type="date" id="until"></label>
    <label>соседние сообщения <select id="context"><option>0</option><option>1</option><option>2</option><option>3</option><option>5</option></select></label>
  </div>
</form>

<p id="summary"></p>
<div id="results"></div>

<div class="hint">
  <p>Ищутся сообщения, где есть <b>все</b> написанные слова. Чтобы хватало любого, отметьте «любое из слов».</p>
  <p>Точная фраза берётся в кавычки: <b>"день рождения"</b>. Большие и маленькие буквы не важны, «е» и «ё» — одно и то же.</p>
  <p>Слово ищется и внутри других: «работ» найдёт «работа» и «заработал». Чтобы этого не было, отметьте «только целые слова».</p>
</div>
</main>
<script>
const $ = (id) => document.getElementById(id);

async function api(path, params) {
  const r = await fetch(path + "?" + new URLSearchParams(params || {}));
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
    sel.length = 1;
    if (d.chats.length > 1) {
      d.chats.forEach((n) => sel.add(new Option(n, n)));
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
      if (m.fwd) extra += " · переслано от " + m.fwd;
      if (m.media) extra += " · " + m.media;
      meta.append(el("span", "who", m.sender), extra);
      if (m.link) {
        const a = el("a", "", "открыть в переписке");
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
  $("summary").textContent = "Ищу…";
  try { render(await api("/api/search", p)); searched = true; }
  catch (e) { render({ error: "Нет связи с утилитой. Она запущена? Окно Терминала не закрыто?" }); }
}

$("form").addEventListener("submit", doSearch);
$("form").addEventListener("change", (ev) => { if (searched && ev.target.id !== "q") doSearch(); });
$("loadbox").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  $("status").textContent = "Читаю переписку…";
  showInfo(await api("/api/load", { path: $("path").value }));
});

api("/api/info").then(showInfo).catch(() => {
  $("status").textContent = "Нет связи с утилитой. Запустите её заново.";
  $("status").className = "error";
});
</script>
</body>
</html>
"""


def run_gui(path: Optional[Path], open_browser: bool = True) -> int:
    import mimetypes
    import threading
    import webbrowser
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs, quote, unquote, urlparse

    state = {"chats": [], "root": None, "info": "", "error": ""}
    lock = threading.Lock()
    max_shown = 300

    def load(p: Path) -> None:
        try:
            chats, fmt = load_export(p)
            total = sum(len(c.messages) for c in chats)
            if not total:
                raise ExportError("в экспорте не нашлось ни одного сообщения")
        except ExportError as e:
            state["error"] = f"Ошибка: {e}"
            return
        except json.JSONDecodeError:
            state["error"] = "Ошибка: не удалось прочитать result.json. Возможно, экспорт ещё не закончился."
            return
        except OSError as e:
            state["error"] = f"Ошибка: не удалось прочитать экспорт: {e}"
            return
        root = p.expanduser().resolve()
        where = (f"из чата «{chats[0].name}»" if len(chats) == 1
                 else f"из {fmt_n(len(chats))} {plural(len(chats), 'чата', 'чатов', 'чатов')}")
        with lock:
            state.update(chats=chats, root=root if root.is_dir() else root.parent, error="",
                         info=f"Загружено {fmt_n(total)} "
                              f"{plural(total, 'сообщение', 'сообщения', 'сообщений')} {where}.")
        print(state["info"])

    def info() -> dict:
        with lock:
            return {"loaded": bool(state["chats"]), "info": state["info"], "error": state["error"],
                    "chats": [c.name for c in state["chats"]]}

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
            return {"error": "Сначала укажите папку с экспортом."}
        q = qs.get("q", "").strip()
        ns = argparse.Namespace(sender=qs.get("from", "").strip() or None,
                                chat=qs.get("chat") or None,
                                since=qs.get("since") or None, until=qs.get("until") or None)
        if not q and not (ns.sender or ns.chat or ns.since or ns.until):
            return {"error": "Напишите слово для поиска."}
        try:
            matcher = Matcher(parse_terms(q.split()), any_mode=qs.get("any") == "1",
                              whole_word=qs.get("word") == "1")
            hits = search(chats, matcher, ns)
        except QueryError as e:
            return {"error": f"Ошибка: {e}"}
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
            "blocks": [{"chat": chat.name, "items": [{
                "date": _fmt_dt(m.date), "sender": m.sender or "—", "fwd": m.forwarded_from,
                "media": m.media, "hit": hit, "link": link(m, root),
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
    page = GUI_PAGE.replace("__PATH_EXAMPLE__", htmllib.escape(example)).encode("utf-8")

    if path is not None:
        print("Читаю переписку…")
        load(path)
        if state["error"]:
            print(state["error"])

    class Server(ThreadingHTTPServer):
        # На Windows SO_REUSEADDR позволяет двум программам занять один порт — там он не нужен.
        allow_reuse_address = not IS_WINDOWS

    try:
        server = Server(("127.0.0.1", 8765), Handler)
    except OSError:                       # порт занят — берём любой свободный
        server = Server(("127.0.0.1", 0), Handler)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"\nОкно поиска открыто в браузере: {url}")
    print("Не закрывайте это окно, пока пользуетесь поиском.")
    print("Чтобы выключить поиск, закройте это окно или нажмите Ctrl+C.")
    if open_browser:
        threading.Timer(0.6, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nПоиск выключен.")
    finally:
        server.server_close()
    return 0


# ─────────────────────────── Командная строка ───────────────────────────

DESCRIPTION = """\
Поиск слов в экспортированной переписке Telegram (форматы HTML и JSON).

По умолчанию ищутся сообщения, где есть ВСЕ указанные слова. Регистр букв
не важен, «е» и «ё» — одна буква, а слово ищется и внутри других слов:
«работ» найдёт «работа», «заработал» (чтобы этого не было, добавьте -w)."""

CLI_EXAMPLES = """\
Примеры:
  tgsearch.py ЭКСПОРТ отпуск                 найти «отпуск»
  tgsearch.py ЭКСПОРТ отпуск море            оба слова в одном сообщении
  tgsearch.py ЭКСПОРТ отпуск море -a         любое из слов
  tgsearch.py ЭКСПОРТ "день рождения"        точная фраза
  tgsearch.py ЭКСПОРТ кот -w                 только «кот», без «котлеты»
  tgsearch.py ЭКСПОРТ деньги -f Маша --since 2024-01-01
  tgsearch.py ЭКСПОРТ встреча -C 3           и по 3 сообщения до и после
  tgsearch.py ЭКСПОРТ отпуск -s итоги.html   сохранить результаты в файл
  tgsearch.py ЭКСПОРТ                        интерактивный режим
  tgsearch.py --gui                          окно поиска в браузере
  tgsearch.py отпуск                         экспорт найдётся сам (см. ниже)

ЭКСПОРТ — папка экспорта (ChatExport_…/DataExport_…), result.json или messages.html.
Папку можно просто перетащить в окно Терминала (командной строки) — путь подставится сам.
Если ЭКСПОРТ не указан, утилита ищет экспорты в своей папке (все сразу),
а если там нет — самый свежий в папке «Загрузки/Telegram Desktop»."""

INTERACTIVE_EXAMPLES = """\
Примеры:
  отпуск море               оба слова в одном сообщении
  отпуск море -a            любое из слов
  "день рождения"           точная фраза
  кот -w                    только «кот», без «котлеты»
  деньги -f Маша -C 2       от Маши и по 2 сообщения вокруг
  -f Маша --count           статистика по сообщениям Маши
  q                         выход"""

_EXAMPLE_CMD = (
    r'py tgsearch.py "C:\Users\Имя\Downloads\Telegram Desktop\ChatExport_2026-11-28" отпуск'
    if IS_WINDOWS else
    r"python3 tgsearch.py ~/Downloads/Telegram\ Desktop/ChatExport_2026-11-28 отпуск"
)
_TERMINAL = "командной строки" if IS_WINDOWS else "Терминала"

NO_EXPORT_HELP = f"""\
Не нашёл экспорт переписки автоматически.

Положите папку экспорта (ChatExport_…) рядом с tgsearch.py
или укажите путь к ней первым аргументом, например:
  {_EXAMPLE_CMD}

Папку можно просто перетащить в окно {_TERMINAL} — путь подставится сам.

Как сделать экспорт: Telegram Desktop → откройте чат → ⋮ (три точки) →
«Экспорт истории чата». Подойдёт и формат HTML, и JSON."""


class ArgError(Exception):
    pass


_ARG_ERRORS = [
    (re.compile(r"unrecognized arguments: (.*)"), r"неизвестные параметры: \1"),
    (re.compile(r"argument (\S+): expected one argument"), r"после \1 нужно указать значение"),
    (re.compile(r"argument (\S+): invalid int value: (.*)"), r"\1: нужно целое число, а не \2"),
]


class RuHelpFormatter(argparse.RawDescriptionHelpFormatter):
    def add_usage(self, usage, actions, groups, prefix=None):
        return super().add_usage(usage, actions, groups, prefix or "Использование: ")


class RuArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args, raise_errors: bool = False, **kw):
        self.raise_errors = raise_errors
        super().__init__(*args, **kw)

    def error(self, message):
        for rx, repl in _ARG_ERRORS:
            message = rx.sub(repl, message)
        if self.raise_errors:
            raise ArgError(message)
        self.print_usage(sys.stderr)
        self.exit(2, f"Ошибка: {message}\n")


def build_parser(interactive: bool = False) -> RuArgumentParser:
    p = RuArgumentParser(
        prog="tgsearch.py",
        usage="СЛОВА [параметры]" if interactive else "%(prog)s [ЭКСПОРТ] [СЛОВА ...] [параметры]",
        description=None if interactive else DESCRIPTION,
        epilog=INTERACTIVE_EXAMPLES if interactive else CLI_EXAMPLES,
        formatter_class=RuHelpFormatter, add_help=False, raise_errors=interactive,
    )
    p._positionals.title = "Что искать"
    p._optionals.title = "Общее"
    if interactive:
        p.add_argument("query", nargs="*", metavar="СЛОВО", help="слова; фразу берите в кавычки")
    else:
        p.add_argument("args", nargs="*", metavar="СЛОВО",
                       help="сначала (необязательно) путь к экспорту, потом слова; "
                            "фразу берите в кавычки")
        p.add_argument("-p", "--path", metavar="ЭКСПОРТ", help="путь к экспорту отдельным параметром")
        p.add_argument("--gui", action="store_true", help="открыть простое окно поиска в браузере")
    p.add_argument("-h", "--help", action="help", help="показать эту справку")

    g = p.add_argument_group("Как искать")
    g.add_argument("-a", "--any", action="store_true",
                   help="достаточно любого из слов (по умолчанию нужны все)")
    g.add_argument("-w", "--word", action="store_true",
                   help="только целые слова: «кот» не найдёт «котлету»")
    g.add_argument("-x", "--not", dest="exclude", action="append", default=[], metavar="СЛОВО",
                   help="исключить сообщения с этим словом (можно несколько раз)")
    g.add_argument("--case", action="store_true", help="учитывать большие и маленькие буквы")
    g.add_argument("-r", "--regex", action="store_true", help="запрос — регулярное выражение")

    f = p.add_argument_group("Фильтры")
    f.add_argument("-f", "--from", dest="sender", metavar="ИМЯ",
                   help="только сообщения этого человека (достаточно части имени)")
    f.add_argument("--chat", metavar="НАЗВАНИЕ", help="только в этом чате (для полного экспорта)")
    f.add_argument("--since", metavar="ДАТА", help="не раньше даты: 2024-01-31 или 31.01.2024")
    f.add_argument("--until", metavar="ДАТА", help="не позже даты")

    o = p.add_argument_group("Вывод")
    o.add_argument("-C", "--context", type=int, default=0, metavar="N",
                   help="показать N сообщений до и после найденного")
    o.add_argument("-l", "--limit", type=int, metavar="N", help="показать не больше N результатов")
    o.add_argument("--new", dest="newest", action="store_true", help="сначала новые")
    o.add_argument("--count", action="store_true",
                   help="только статистика: сколько, от кого, по годам")
    o.add_argument("-s", "--save", metavar="ФАЙЛ",
                   help="сохранить результаты в файл .txt или .html (в .html — со ссылками на оригинал)")
    o.add_argument("--no-color", action="store_true", help="без цветной подсветки")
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
    print("Напишите слово или несколько слов и нажмите Enter.")
    print("Примеры: отпуск море · \"день рождения\" · кот -w · деньги -f Маша -C 2")
    print("? — все параметры, q — выход.\n")
    while True:
        try:
            line = input("поиск › ").strip()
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
            print(f"Ошибка: {e}. Напишите ? для справки.")
        except QueryError as e:
            print(f"Ошибка: {e}")
        except SystemExit:
            pass
        print()


def main(argv: Optional[Sequence[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass

    ns = build_parser().parse_intermixed_args(argv)
    tokens = list(ns.args)
    path = Path(ns.path).expanduser() if ns.path else None
    if path is None and tokens:
        first = Path(tokens[0]).expanduser()
        if first.exists():
            path = first
            tokens.pop(0)
        elif "/" in tokens[0] or (IS_WINDOWS and "\\" in tokens[0]):
            print(f"Ошибка: не найдено «{tokens[0]}»", file=sys.stderr)
            return 2
    if path is None:
        path, note = find_default_export()
        if path is not None:
            print(f"Беру экспорт: {path}{note}", file=sys.stderr)
        elif not ns.gui:
            print(NO_EXPORT_HELP, file=sys.stderr)
            return 2

    if ns.gui:
        return run_gui(path, open_browser="TGSEARCH_NO_BROWSER" not in os.environ)

    try:
        chats, fmt = load_export(path)
    except ExportError as e:
        print(f"Ошибка: {e}", file=sys.stderr)
        return 2
    except json.JSONDecodeError as e:
        print(f"Ошибка: не удалось прочитать JSON ({e}). Возможно, экспорт ещё не закончился.",
              file=sys.stderr)
        return 2
    except OSError as e:
        print(f"Ошибка: не удалось прочитать экспорт: {e}", file=sys.stderr)
        return 2

    total = sum(len(c.messages) for c in chats)
    if not total:
        print("В экспорте не нашлось ни одного сообщения.", file=sys.stderr)
        return 2
    where = (f"из чата «{chats[0].name}»" if len(chats) == 1
             else f"из {fmt_n(len(chats))} {plural(len(chats), 'чата', 'чатов', 'чатов')}")
    print(f"Загружено {fmt_n(total)} {plural(total, 'сообщение', 'сообщения', 'сообщений')} "
          f"{where} ({fmt}).\n", file=sys.stderr)

    color = (not ns.no_color and sys.stdout.isatty() and "NO_COLOR" not in os.environ
             and _enable_windows_colors())
    st = Style(color)
    if tokens or ns.count:
        try:
            found = run_query(chats, tokens, ns, st)
        except QueryError as e:
            print(f"Ошибка: {e}", file=sys.stderr)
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
