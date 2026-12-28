"""Deterministic simulated camera snapshot (SVG). It is always marked as simulated."""
from datetime import datetime, timezone
from html import escape


def simulated_snapshot_svg(title: str, caption: str = "", ts: datetime | None = None) -> str:
    ts = ts or datetime.now(timezone.utc)
    safe = escape(title)
    cap = escape(caption[:90])
    stamp = ts.strftime("%d.%m.%Y %H:%M:%S UTC")
    seed = sum(ord(c) for c in title) or 7
    bars = "".join(
        f'<rect x="{40 + i * 62}" y="{300 - ((seed * (i + 3)) % 80)}" width="40" height="{((seed * (i + 3)) % 80) + 20}" rx="3" fill="rgba(56,189,248,{0.08 + (i % 4) * 0.04:.2f})"/>'
        for i in range(12)
    )
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="800" height="450" viewBox="0 0 800 450" font-family="Segoe UI, Arial, sans-serif">
<defs><linearGradient id="bg" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#0b1622"/><stop offset="1" stop-color="#050a12"/></linearGradient></defs>
<rect width="800" height="450" fill="url(#bg)"/>
<g opacity=".5">{bars}</g>
<rect x="0" y="0" width="800" height="30" fill="rgba(0,0,0,.55)"/>
<circle cx="18" cy="15" r="6" fill="#f87171"/>
<text x="32" y="20" fill="#e6f2fc" font-size="14" font-weight="700">СИМУЛЯЦИЯ КАМЕРЫ · ДЕМО-СНИМОК</text>
<rect x="0" y="404" width="800" height="46" fill="rgba(0,0,0,.6)"/>
<text x="16" y="424" fill="#e6f2fc" font-size="16" font-weight="700">{safe}</text>
<text x="16" y="442" fill="#9fb4c8" font-size="12">{cap}</text>
<text x="784" y="424" text-anchor="end" fill="#9fb4c8" font-size="12">{stamp}</text>
</svg>'''
