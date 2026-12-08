"""Branded email layout shared by every message Koresha sends.

Built with tables and inline styles, which is what email clients (Gmail, Outlook, Apple Mail,
phone apps) reliably render. Every email also gets a plain-text version.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from html import escape

VIOLET = "#3a166a"
VIOLET_SOFT = "#f4ecff"
ORANGE = "#e45400"
INK = "#181721"
MUTED = "#665f75"
PAGE = "#f5f2fa"
BORDER = "#e7e1f0"


@dataclass(frozen=True)
class Email:
    subject: str
    html: str
    text: str


@dataclass
class EmailContent:
    """What a message says; `render` turns it into the branded layout."""

    subject: str
    preheader: str  # the grey preview line shown next to the subject in the inbox
    heading: str
    greeting_name: str
    paragraphs: list[str]
    code: str | None = None
    code_caption: str | None = None
    details: list[tuple[str, str]] = field(default_factory=list)
    button: tuple[str, str] | None = None  # (label, url)
    footnote: str | None = None
    reason: str = "You're receiving this email because of activity on your Koresha account."


def _p(text: str, *, color: str = INK, size: int = 15, margin: str = "0 0 16px") -> str:
    return f'<p style="margin:{margin};font-size:{size}px;line-height:1.6;color:{color};">{escape(text)}</p>'


def render(content: EmailContent, site_url: str) -> Email:
    site = site_url.rstrip("/")
    blocks: list[str] = [
        f'<h1 style="margin:0 0 20px;font-size:22px;line-height:1.3;font-weight:700;color:{VIOLET};">{escape(content.heading)}</h1>',
        _p(f"Hello {content.greeting_name},"),
        *(_p(paragraph) for paragraph in content.paragraphs),
    ]
    if content.code:
        blocks.append(
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:8px 0 20px;">'
            f'<tr><td align="center" style="background:{VIOLET_SOFT};border:1px solid {BORDER};border-radius:12px;padding:22px 12px;">'
            f"<div style=\"font-family:'SFMono-Regular',Menlo,Consolas,monospace;font-size:32px;font-weight:700;white-space:nowrap;"
            f'letter-spacing:10px;padding-left:10px;color:{VIOLET};">{escape(content.code)}</div>'
            + (
                f'<div style="margin-top:8px;font-size:13px;color:{MUTED};">{escape(content.code_caption)}</div>'
                if content.code_caption
                else ""
            )
            + "</td></tr></table>"
        )
    if content.details:
        rows = "".join(
            f'<tr><td style="padding:10px 0;border-bottom:1px solid {BORDER};font-size:13px;color:{MUTED};width:38%;">'
            f"{escape(label)}</td>"
            f'<td style="padding:10px 0;border-bottom:1px solid {BORDER};font-size:14px;font-weight:600;color:{INK};">'
            f"{escape(value)}</td></tr>"
            for label, value in content.details
        )
        blocks.append(f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:4px 0 22px;">{rows}</table>')
    if content.button:
        label, url = content.button
        blocks.append(
            f'<table role="presentation" cellpadding="0" cellspacing="0" style="margin:6px 0 22px;"><tr>'
            f'<td style="border-radius:10px;background:{ORANGE};">'
            f'<a href="{escape(url)}" style="display:inline-block;padding:13px 26px;font-size:15px;font-weight:700;'
            f'color:#ffffff;text-decoration:none;border-radius:10px;">{escape(label)}</a></td></tr></table>'
        )
    if content.footnote:
        blocks.append(_p(content.footnote, color=MUTED, size=13, margin="0"))

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light">
<title>{escape(content.subject)}</title>
</head>
<body style="margin:0;padding:0;background:{PAGE};
font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;">
<div style="display:none;max-height:0;overflow:hidden;opacity:0;">{escape(content.preheader)}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:{PAGE};">
<tr><td align="center" style="padding:32px 16px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px;">
<tr><td style="background:{VIOLET};border-radius:16px 16px 0 0;padding:22px 32px;">
<table role="presentation" cellpadding="0" cellspacing="0"><tr>
<td style="vertical-align:middle;">
<img src="{site}/icon-192.png" width="36" height="36" alt="" style="display:block;border:0;border-radius:9px;"></td>
<td style="vertical-align:middle;padding-left:12px;font-size:20px;font-weight:700;color:#ffffff;letter-spacing:-0.3px;">Koresha</td>
</tr></table>
</td></tr>
<tr><td style="background:#ffffff;border:1px solid {BORDER};border-top:0;border-radius:0 0 16px 16px;padding:32px;">
{"".join(blocks)}
</td></tr>
<tr><td style="padding:22px 12px 0;text-align:center;font-size:12px;line-height:1.6;color:{MUTED};">
{escape(content.reason)}<br>
Koresha · Electronic device repair · <a href="{site}" style="color:{MUTED};">{escape(site.removeprefix("https://").removeprefix("http://"))}</a>
</td></tr>
</table>
</td></tr>
</table>
</body>
</html>"""

    lines = [content.heading, "", f"Hello {content.greeting_name},", "", *[p + "\n" for p in content.paragraphs]]
    if content.code:
        lines += [f"    {content.code}", content.code_caption or "", ""]
    lines += [f"{label}: {value}" for label, value in content.details]
    if content.details:
        lines.append("")
    if content.button:
        lines += [f"{content.button[0]}: {content.button[1]}", ""]
    if content.footnote:
        lines += [content.footnote, ""]
    lines += ["—", content.reason, f"Koresha · {site}"]
    return Email(subject=content.subject, html=html, text="\n".join(lines))
