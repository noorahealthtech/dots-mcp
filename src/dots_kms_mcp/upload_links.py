"""One-time upload links: attach photos and files from the person's own device.

A file attached in a Claude chat reaches the model as an image or text, never as bytes
a connector tool could forward. So the write tools hand out a short-lived link
instead: the person opens it, picks files on their phone or laptop, and this server
sends them to DOTS (``uploadMediaToGCS``, multipart mode) as that person. The model
then collects the returned ``fileData`` with ``get_uploaded_files`` and puts it in the
document's file field.

A link is a 256-bit random id that only the person who asked for it is shown. It
expires after ``LINK_TTL`` seconds, closes after the first upload that stores at
least one file, and its results can be read only by the same Google account.
Links live in memory: a restart simply invalidates them.
"""

from __future__ import annotations

import html
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any

LINK_TTL = 30 * 60
MAX_FILES = 10
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_REQUEST_BYTES = MAX_FILES * MAX_FILE_BYTES + 1024 * 1024

# What the file picker offers per mediaType (DOTS checks the real format again).
ACCEPT = {
    "image": "image/jpeg,image/png,image/webp",
    "pdf": "application/pdf,.pdf",
    "audio": "audio/*",
    "video": "video/*",
    "files": "application/pdf,.pdf,text/csv,.csv",
    "resources": "",
}
LABEL = {
    "image": "photos (JPEG, PNG or WebP)",
    "pdf": "PDFs",
    "audio": "audio files",
    "video": "videos",
    "files": "PDF or CSV files",
    "resources": "files",
}


@dataclass
class UploadLink:
    id: str
    subject: str
    email: str
    media_type: str
    folder: str
    purpose: str
    expires_at: float
    file_data: list[dict[str, Any]] = field(default_factory=list)
    failures: list[dict[str, Any]] = field(default_factory=list)
    used: bool = False

    @property
    def expired(self) -> bool:
        return time.time() > self.expires_at


class UploadLinkStore:
    def __init__(self) -> None:
        self._links: dict[str, UploadLink] = {}

    def create(self, *, subject: str, email: str, media_type: str, folder: str,
               purpose: str) -> UploadLink:
        self._prune()
        link = UploadLink(id=secrets.token_urlsafe(32), subject=subject, email=email,
                          media_type=media_type, folder=folder, purpose=purpose,
                          expires_at=time.time() + LINK_TTL)
        self._links[link.id] = link
        return link

    def get(self, link_id: str) -> UploadLink | None:
        return self._links.get(link_id or "")

    def _prune(self) -> None:
        # Keep finished links a while so their results can still be collected.
        cutoff = time.time() - LINK_TTL
        for key in [k for k, v in self._links.items() if v.expires_at < cutoff]:
            self._links.pop(key, None)


_SAFE_NAME = re.compile(r"[^A-Za-z0-9._ -]+")


def safe_filename(name: str | None, index: int) -> str:
    base = _SAFE_NAME.sub("_", (name or "").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]).strip(" .")
    return base[:120] or f"file-{index + 1}"


# --------------------------------------------------------------------------- #
# Pages
# --------------------------------------------------------------------------- #
PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; img-src https://storage.googleapis.com; "
        "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
}

_STYLE = """
body { font-family: system-ui, -apple-system, sans-serif; background: #f5f6f8; color: #1d2433;
       display: flex; justify-content: center; padding: 40px 16px; margin: 0; }
main { background: #fff; max-width: 460px; width: 100%; padding: 28px; border-radius: 12px;
       box-shadow: 0 1px 3px rgba(0,0,0,.08); }
h1 { font-size: 1.25rem; margin: 0 0 8px; }
p { line-height: 1.5; margin: 0 0 14px; font-size: .95rem; }
.purpose { background: #f0f4fb; padding: 10px 12px; border-radius: 8px; }
input[type=file] { width: 100%; padding: 14px 0; font-size: 1rem; }
button { font-size: 1rem; padding: 11px 20px; border-radius: 8px; cursor: pointer; border: 0;
         background: #1a73e8; color: #fff; margin-top: 8px; }
.hint { color: #5b6475; font-size: .85rem; }
.error { background: #fdecea; color: #8a1c13; padding: 10px 12px; border-radius: 8px; }
.ok { background: #e7f5ec; color: #14532d; padding: 10px 12px; border-radius: 8px; }
ul { padding-left: 18px; } li { margin: 4px 0; font-size: .92rem; }
img { max-width: 100%; max-height: 120px; border-radius: 6px; display: block; margin: 4px 0; }
"""


def _page(title: str, body: str) -> str:
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">'
            f"<title>{html.escape(title)}</title><style>{_STYLE}</style></head>"
            f"<body><main>{body}</main></body></html>")


def render_upload_form(link: UploadLink, action: str, error: str | None = None) -> str:
    e = html.escape
    what = LABEL.get(link.media_type, "files")
    accept = ACCEPT.get(link.media_type, "")
    accept_attr = f' accept="{e(accept)}"' if accept else ""
    purpose = f'<p class="purpose">For: {e(link.purpose)}</p>' if link.purpose else ""
    error_html = f'<p class="error" role="alert">{e(error)}</p>' if error else ""
    minutes = max(1, int((link.expires_at - time.time()) // 60))
    return _page("Upload files to the knowledge platform", f"""
<h1>Upload {e(what)}</h1>
{purpose}
<p>Pick up to {MAX_FILES} {e(what)} from this device (up to {MAX_FILE_BYTES // (1024 * 1024)} MB
each). They are uploaded to the knowledge platform as <strong>{e(link.email)}</strong>.</p>
{error_html}
<form method="post" action="{e(action)}" enctype="multipart/form-data">
<input type="file" name="files" multiple required{accept_attr}>
<button type="submit">Upload</button>
</form>
<p class="hint">Uploaded files are publicly served, so do not upload anything private.
This link works once and expires in about {minutes} minute{'s' if minutes != 1 else ''}.</p>""")


def render_upload_done(link: UploadLink) -> str:
    e = html.escape
    items = []
    for fd in link.file_data:
        name = e(str(fd.get("originalFilename") or fd.get("name") or "file"))
        url = str(fd.get("publicUrl") or "")
        thumb = (f'<img src="{e(url)}" alt="">'
                 if link.media_type == "image" and url.startswith("https://storage.googleapis.com/")
                 else "")
        items.append(f"<li>{name}{thumb}</li>")
    failed = "".join(
        f"<li>{e(str(f.get('file_name') or 'file'))}: {e(str(f.get('message') or 'rejected'))}</li>"
        for f in link.failures)
    failed_html = (f'<p class="error">Not uploaded:</p><ul>{failed}</ul>' if failed else "")
    count = len(link.file_data)
    return _page("Uploaded", f"""
<h1>Uploaded {count} file{'s' if count != 1 else ''}</h1>
<p class="ok">Go back to Claude and say <strong>done</strong>; it will attach them.</p>
<ul>{''.join(items)}</ul>
{failed_html}
<p class="hint">You can close this page.</p>""")


def render_upload_message(message: str) -> str:
    return _page("Upload link", f"<h1>Upload link</h1><p>{html.escape(message)}</p>")
