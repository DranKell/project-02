"""Generate the server-side dashboard page (backend/app/web/templates/dashboard.html) from the demo index.html.

The demo ``index.html`` in the repository root is the customer-facing GitHub Pages demo: it stays
untouched and keeps working standalone (file:// and GitHub Pages). The project's own HTML for ``/dashboard``
is a separate file generated from it: the same markup, styles and scripts, but with the server title and
a generated header. ``GET /dashboard`` serves this generated file; the two copies are independent.

Usage (from anywhere):

    python backend/scripts/build_dashboard.py
    python backend/scripts/build_dashboard.py --check   # exit 1 if the generated file is out of date
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "index.html"
TARGET = ROOT / "backend" / "app" / "web" / "templates" / "dashboard.html"

_TITLE_RE = re.compile(r"<title>[^<]*</title>")
# The header comment is located by its first line only, so the rest of the comment is matched safely.
_HEADER_START = "<!--\n  Серверная версия панели диспетчера"
_HEADER_END = "\n-->\n"


def _strip_header(text: str) -> str:
    start = text.find(_HEADER_START)
    if start == -1:
        return text
    end = text.find(_HEADER_END, start)
    if end == -1:
        return text
    return text[:start] + text[end + len(_HEADER_END):]


def render(source: str) -> str:
    """Return the server dashboard HTML built from the demo index.html content.

    The output is deterministic (no build timestamp) so that ``--check`` in tests compares files
    byte-for-byte: any edit of index.html must be followed by a rebuild."""
    text = _strip_header(source)
    text = _TITLE_RE.sub("<title>Диспетчерская котельных</title>", text, count=1)
    banner = (
        _HEADER_START + "\n"
        "  Генерируется из демо index.html скриптом backend/scripts/build_dashboard.py.\n"
        "  Не редактируйте вручную: внесите правки в index.html и выполните\n"
        "  python backend/scripts/build_dashboard.py.\n"
        "-->\n"
    )
    pos = text.find("\n") + 1 if text.startswith("<!DOCTYPE html>") else 0
    return text[:pos] + banner + text[pos:]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build the server dashboard HTML from the demo index.html")
    ap.add_argument("--check", action="store_true", help="verify that dashboard.html matches the source without writing")
    args = ap.parse_args(argv)
    if not SOURCE.exists():
        print(f"[ОШИБКА] Не найден демо-файл {SOURCE}")
        return 1
    html = render(SOURCE.read_text(encoding="utf-8"))
    if args.check:
        if not TARGET.exists() or TARGET.read_text(encoding="utf-8") != html:
            print(f"[ОШИБКА] {TARGET.relative_to(ROOT)} устарел. Запустите python backend/scripts/build_dashboard.py")
            return 1
        print("OK: dashboard.html соответствует index.html")
        return 0
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    TARGET.write_text(html, encoding="utf-8")
    print(f"Сгенерирован {TARGET.relative_to(ROOT)} ({len(html)} байт)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
