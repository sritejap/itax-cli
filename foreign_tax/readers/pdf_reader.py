"""Zero-dependency PDF text extractor (pdftotext/pypdf, macOS Swift PDFKit, and pure-Python FlateDecode fallback)."""

import re
import shutil
import subprocess
import tempfile
import zlib
from pathlib import Path
from typing import List


SWIFT_PDF_SCRIPT = r"""
import Foundation
import PDFKit

let args = CommandLine.arguments
if args.count < 2 {
    exit(2)
}
let url = URL(fileURLWithPath: args[1])
guard let doc = PDFDocument(url: url) else {
    fputs("Failed to open PDF\n", stderr)
    exit(1)
}
for i in 0..<doc.pageCount {
    if let page = doc.page(at: i), let text = page.string {
        print("--- PAGE \(i + 1) ---")
        print(text)
    }
}
"""


def _decode_pdf_literal(raw: bytes) -> str:
    """Unescape PDF literal string bytes inside (...)."""
    out = bytearray()
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == 92 and i + 1 < n:  # backslash
            nxt = raw[i + 1]
            esc = {
                ord("n"): 10,
                ord("r"): 13,
                ord("t"): 9,
                ord("b"): 8,
                ord("f"): 12,
                ord("("): 40,
                ord(")"): 41,
                ord("\\"): 92,
            }
            if nxt in esc:
                out.append(esc[nxt])
                i += 2
                continue
            if 48 <= nxt <= 55:  # octal
                oct_digits = raw[i + 1:i + 4]
                m = re.match(rb"^[0-7]{1,3}", oct_digits)
                if m:
                    out.append(int(m.group(0), 8) & 0xFF)
                    i += 1 + len(m.group(0))
                    continue
        out.append(ch)
        i += 1
    if out.startswith(b"\xfe\xff"):
        return out[2:].decode("utf-16-be", errors="replace")
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError:
        return out.decode("latin1", errors="replace")


def _extract_strings_from_content_stream(stream_bytes: bytes) -> List[str]:
    """Extract text lines from PDF content stream operators Tj / TJ / '."""
    lines: List[str] = []
    for block in re.findall(rb"BT\b(.*?)\bET", stream_bytes, flags=re.DOTALL):
        tokens: List[str] = []
        i = 0
        n = len(block)
        while i < n:
            if block[i:i + 1] == b"(":
                j = i + 1
                depth = 1
                while j < n and depth > 0:
                    if block[j] == 92:
                        j += 2
                        continue
                    if block[j] == 40:
                        depth += 1
                    elif block[j] == 41:
                        depth -= 1
                    j += 1
                lit = _decode_pdf_literal(block[i + 1:j - 1])
                tokens.append(lit)
                i = j
            elif block[i:i + 2] in (b"T*", b"Td", b"TD") and tokens:
                lines.append("".join(tokens).strip())
                tokens = []
                i += 2
            else:
                i += 1
        if tokens:
            lines.append("".join(tokens).strip())
    return [ln for ln in lines if ln]


def _pure_python_pdf_text(path: Path) -> str:
    """Extract readable text from uncompressed or FlateDecode PDFs using stdlib zlib."""
    data = path.read_bytes()
    chunks: List[str] = []
    for m in re.finditer(rb"stream\r?\n(.*?)\r?\n?endstream", data, flags=re.DOTALL):
        raw_stream = m.group(1)
        candidates = []
        for wbits in (15, -15):
            try:
                candidates.append(zlib.decompressobj(wbits).decompress(raw_stream))
                break
            except zlib.error:
                continue
        if not candidates:
            candidates.append(raw_stream)
        for cand in candidates:
            if b"BT" in cand and (b"Tj" in cand or b"TJ" in cand):
                chunks.extend(_extract_strings_from_content_stream(cand))
    return "\n".join(chunks)


def extract_pdf_text(path_str: str) -> str:
    """Extract text from a PDF file using pdftotext, pypdf, macOS Swift PDFKit, or stdlib fallback."""
    path = Path(path_str)
    if not path.exists():
        raise FileNotFoundError(f"PDF file not found: {path}")

    # 1. Try pdftotext if installed
    pdftotext = shutil.which("pdftotext")
    if pdftotext:
        proc = subprocess.run(
            [pdftotext, "-layout", str(path), "-"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout

    # 2. Try pypdf / PyPDF2 if available
    for mod_name in ("pypdf", "PyPDF2"):
        try:
            mod = __import__(mod_name)
            reader = mod.PdfReader(str(path))
            pages = [p.extract_text() or "" for p in reader.pages]
            text = "\n".join(pages)
            if text.strip():
                return text
        except Exception:
            pass

    # 3. Try pure-Python stdlib FlateDecode text extractor (instant, zero subprocess overhead)
    fallback_txt = _pure_python_pdf_text(path)
    if fallback_txt.strip():
        return fallback_txt

    # 4. Try macOS Swift + PDFKit with writable /tmp module cache for complex PDFs
    swift_bin = shutil.which("swift")
    if swift_bin:
        with tempfile.NamedTemporaryFile("w", suffix=".swift", delete=True) as tf:
            tf.write(SWIFT_PDF_SCRIPT)
            tf.flush()
            proc = subprocess.run(
                [swift_bin, "-module-cache-path", "/tmp/ftax_swift_modcache", tf.name, str(path)],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout

    raise RuntimeError(
        f"Cannot read PDF {path.name}: no text could be extracted (scanned/image PDF or unsupported encoding)."
    )
