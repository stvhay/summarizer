"""Shared offline synthetic media, PDF, EPUB, HTTP server, and CLI test helpers."""

from __future__ import annotations

import functools
import http.server
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


def run_cli(*args: object, ok: bool = True, env: dict[str, str] | None = None) -> dict:
    """Invoke `python -m summarizer.cli` and assert JSON ok/blocked contract."""
    merged = {**os.environ, "PYTHONPATH": str(SRC)}
    if env:
        merged.update(env)
    proc = subprocess.run(
        [sys.executable, "-m", "summarizer.cli", *map(str, args)],
        capture_output=True,
        text=True,
        env=merged,
    )
    assert (proc.returncode == 0) == ok, (args, proc.returncode, proc.stdout, proc.stderr)
    payload = json.loads(proc.stdout)
    assert payload["status"] == ("ok" if ok else "blocked"), payload
    return payload


def run_tool(*args: object) -> bytes:
    return subprocess.run([str(a) for a in args], check=True, capture_output=True).stdout


def make_video(path: Path, *, duration: float = 3.0, color: str = "blue", size: str = "160x120") -> Path:
    """Generate a tiny synthetic Matroska video with audio."""
    run_tool(
        "ffmpeg", "-v", "error", "-nostdin", "-y",
        "-f", "lavfi", "-i", f"color=c={color}:size={size}:rate=10",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000",
        "-t", str(duration),
        "-c:v", "ffv1", "-c:a", "pcm_s16le",
        path,
    )
    return path


def make_scene_video(path: Path, *, size: str = "160x120") -> Path:
    """Generate a synthetic video with clear hard color cuts for scene detection."""
    run_tool(
        "ffmpeg", "-v", "error", "-nostdin", "-y",
        "-f", "lavfi", "-i", f"color=c=red:size={size}:rate=10:d=1.5",
        "-f", "lavfi", "-i", f"color=c=green:size={size}:rate=10:d=1.5",
        "-f", "lavfi", "-i", f"color=c=blue:size={size}:rate=10:d=1.5",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000:d=4.5",
        "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]",
        "-map", "[v]", "-map", "3:a",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
        path,
    )
    return path


def make_audio(path: Path, *, duration: float = 3.0) -> Path:
    """Generate a tiny synthetic MP3/WAV audio file."""
    codec = ["-c:a", "libmp3lame"] if path.suffix.lower() == ".mp3" else ["-c:a", "pcm_s16le"]
    run_tool(
        "ffmpeg", "-v", "error", "-nostdin", "-y",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000",
        "-t", str(duration),
        *codec,
        path,
    )
    return path


def make_image(path: Path, *, color: str = "navy", size: str = "640x480") -> Path:
    """Generate a synthetic image via ffmpeg."""
    run_tool(
        "ffmpeg", "-v", "error", "-nostdin", "-y",
        "-f", "lavfi", "-i", f"color=c={color}:size={size}:d=0.1",
        "-frames:v", "1",
        path,
    )
    return path


def make_minimal_pdf(path: Path, pages: list[str]) -> Path:
    """Write a valid multi-page PDF with real searchable text streams (zero third-party libs)."""
    objects: list[bytes] = []

    def add_obj(body: str | bytes) -> int:
        raw = body.encode("latin-1") if isinstance(body, str) else body
        objects.append(raw)
        return len(objects)

    font_id = add_obj("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    page_ids: list[int] = []
    content_ids: list[int] = []
    for text in pages:
        lines = text.splitlines()
        ops = ["BT", "/F1 12 Tf", "50 750 Td", "16 TL"]
        for idx, line in enumerate(lines):
            escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            ops.append(f"({escaped}) Tj" if idx == 0 else f"T* ({escaped}) Tj")
        ops.append("ET")
        stream_data = "\n".join(ops).encode("latin-1", errors="replace")
        cid = add_obj(f"<< /Length {len(stream_data)} >>\nstream\n".encode("latin-1") + stream_data + b"\nendstream")
        content_ids.append(cid)
        page_ids.append(0)  # placeholder

    pages_obj_id = len(objects) + len(page_ids) + 1
    for i, cid in enumerate(content_ids):
        pid = add_obj(
            f"<< /Type /Page /Parent {pages_obj_id} 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 {font_id} 0 R >> >> /Contents {cid} 0 R >>"
        )
        page_ids[i] = pid

    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    actual_pages_id = add_obj(f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>")
    assert actual_pages_id == pages_obj_id
    catalog_id = add_obj(f"<< /Type /Catalog /Pages {pages_obj_id} 0 R >>")

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for idx, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out.extend(f"{idx} 0 obj\n".encode("latin-1"))
        out.extend(obj)
        out.extend(b"\nendobj\n")
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("latin-1"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("latin-1"))
    out.extend(f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("latin-1"))
    path.write_bytes(bytes(out))
    return path


def make_epub(path: Path, *, title: str = "Sample Book", chapters: list[tuple[str, str]], zip_slip: bool = False) -> Path:
    """Create a valid EPUB3 archive with nav TOC, chapters, and optional embedded images."""
    img_bytes = make_image(path.with_suffix(".tmp.png"), color="teal", size="64x64").read_bytes()
    path.with_suffix(".tmp.png").unlink(missing_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        manifest_items = ['<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>', '<item id="img1" href="images/fig1.png" media-type="image/png"/>']
        spine_items = []
        nav_links = []
        for idx, (ch_title, ch_body) in enumerate(chapters, 1):
            fname = f"ch{idx}.xhtml"
            manifest_items.append(f'<item id="ch{idx}" href="{fname}" media-type="application/xhtml+xml"/>')
            spine_items.append(f'<itemref idref="ch{idx}"/>')
            nav_links.append(f'<li><a href="{fname}">{ch_title}</a></li>')
            img_tag = '<img src="../../evil.png" alt="bad"/>' if (zip_slip and idx == 1) else '<img src="images/fig1.png" alt="Figure 1"/>'
            zf.writestr(
                f"OEBPS/{fname}",
                f'<html><head><title>{ch_title}</title></head><body><h1>{ch_title}</h1><p>{ch_body}</p>{img_tag}</body></html>',
            )
        zf.writestr("OEBPS/images/fig1.png", img_bytes)
        if zip_slip:
            zf.writestr("evil.png", img_bytes)
        zf.writestr(
            "OEBPS/nav.xhtml",
            f'<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
            f'<body><nav epub:type="toc"><ol>{"".join(nav_links)}</ol></nav></body></html>',
        )
        zf.writestr(
            "OEBPS/content.opf",
            f'<?xml version="1.0" encoding="utf-8"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            f'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>{title}</dc:title><dc:creator>Ada Lovelace</dc:creator>'
            f'<dc:identifier>978-0-123456-78-9</dc:identifier></metadata>'
            f'<manifest>{"".join(manifest_items)}</manifest><spine>{"".join(spine_items)}</spine></package>',
        )
    return path


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


class LocalServer:
    """Context manager serving a local directory over loopback HTTP."""

    def __init__(self, directory: Path):
        self.directory = directory
        handler = functools.partial(_QuietHandler, directory=str(directory))
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> LocalServer:
        self._thread.start()
        return self

    def __exit__(self, *_args: object) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=5)
