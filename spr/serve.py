"""Serve a folder so pages that need "cross-origin isolation" (SharedArrayBuffer, threads, WebGPU games) work.

Usage:
    python serve.py                      serve the folder this file is in, at http://localhost:8000/
    python serve.py path\\to\\folder       serve another folder
    python serve.py path\\to\\folder 8780  ... on another port

What it adds over `python -m http.server`:
  * Cross-Origin-Opener-Policy / Cross-Origin-Embedder-Policy, which is what makes the page "cross-origin isolated"
  * Range requests (partial downloads), which games use to read big data files
  * Split files: a request for a missing file that has <name>.part001, .part002, ... is answered as one file,
    joined on the fly from the pieces (19,922,944 bytes each, the last one smaller). Works for every request,
    whichever thread makes it.
  * CORS + Cross-Origin-Resource-Policy, so an isolated page can load files from this server on another port
  * the right type for .wasm, and no stale caching while you are testing

It only listens on this computer (localhost). Browsers treat localhost as a secure context, which these pages need;
a plain-http address on your network would not work for them.
"""
import argparse
import os
import posixpath
import re
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TYPES = {
    ".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json", ".webmanifest": "application/manifest+json", ".wasm": "application/wasm",
    ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
    ".webp": "image/webp", ".ico": "image/x-icon", ".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".wav": "audio/wav",
    ".mp4": "video/mp4", ".webm": "video/webm", ".woff": "font/woff", ".woff2": "font/woff2", ".ttf": "font/ttf",
    ".txt": "text/plain; charset=utf-8",
}
CHUNK = 1024 * 1024
RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")
PIECE = 19922944          # every piece is this size except the last one


def split_parts(path):
    """If `path` is missing but <path>.part001, .part002, ... exist, return (piece paths, total size). Else None."""
    if os.path.exists(path):
        return None
    parts = []
    while os.path.isfile("%s.part%03d" % (path, len(parts) + 1)):
        parts.append("%s.part%03d" % (path, len(parts) + 1))
    if not parts:
        return None
    size = (len(parts) - 1) * PIECE + os.path.getsize(parts[-1])
    return parts, size


def iter_parts(parts, start, end):
    """Yield the bytes start..end (inclusive) of the joined file, read from the piece files."""
    pos = start
    while pos <= end:
        k = pos // PIECE
        offset = pos - k * PIECE
        take = min(end - pos + 1, os.path.getsize(parts[k]) - offset)
        if take <= 0:
            break
        with open(parts[k], "rb") as f:
            f.seek(offset)
            data = f.read(min(take, CHUNK))
        if not data:
            break
        yield data
        pos += len(data)


class Handler(BaseHTTPRequestHandler):
    root = "."
    server_version = "IsolatedServe/1.0"
    protocol_version = "HTTP/1.1"

    # -- helpers ---------------------------------------------------------------------------
    def log_message(self, fmt, *args):
        if "-q" not in sys.argv:
            sys.stderr.write("%s  %s\n" % (self.address_string(), fmt % args))

    def common_headers(self):
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Embedder-Policy", "require-corp")
        self.send_header("Cross-Origin-Resource-Policy", "cross-origin")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Expose-Headers", "Content-Length, Content-Range, Accept-Ranges, ETag")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Accept-Ranges", "bytes")

    def reply(self, code, body=b"", ctype="text/plain; charset=utf-8", extra=()):
        self.send_response(code)
        self.common_headers()
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def local_path(self):
        path = posixpath.normpath(urllib.parse.unquote(urllib.parse.urlsplit(self.path).path))
        full = os.path.realpath(os.path.join(self.root, *[p for p in path.split("/") if p not in ("", ".", "..")]))
        base = os.path.realpath(self.root)
        return full if full == base or full.startswith(base + os.sep) else None

    # -- requests --------------------------------------------------------------------------
    def do_OPTIONS(self):
        self.send_response(204)
        self.common_headers()
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", self.headers.get("Access-Control-Request-Headers", "*"))
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):
        self.serve()

    def do_GET(self):
        self.serve()

    def serve(self):
        try:
            self._serve()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass   # the browser stopped waiting (a cancelled or replaced download)

    def _serve(self):
        path = self.local_path()
        if path is None:
            return self.reply(404, b"Not found\n")
        parts = None
        if not os.path.exists(path):
            parts = split_parts(path)
            if parts is None:
                return self.reply(404, b"Not found\n")
            size, stamp = parts[1], parts[0][0]
        else:
            if os.path.isdir(path):
                if not urllib.parse.urlsplit(self.path).path.endswith("/"):
                    return self.reply(301, b"", extra=[("Location", urllib.parse.urlsplit(self.path).path + "/")])
                path = os.path.join(path, "index.html")
                if not os.path.isfile(path):
                    return self.reply(404, b"No index.html in this folder\n")
            size, stamp = os.path.getsize(path), path
        ctype = TYPES.get(os.path.splitext(path)[1].lower(), "application/octet-stream")
        etag = '"%x-%x"' % (int(os.path.getmtime(stamp)), size)
        if self.headers.get("If-None-Match") == etag:
            return self.reply(304, b"", ctype, [("ETag", etag)])

        start, end, code = 0, size - 1, 200
        m = RANGE.match(self.headers.get("Range", "").strip())
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:                                   # "bytes=-500": the last 500 bytes
                start = max(0, size - int(m.group(2)))
            if start >= size or start > end:
                return self.reply(416, b"", ctype, [("Content-Range", f"bytes */{size}")])
            code = 206

        length = end - start + 1
        self.send_response(code)
        self.common_headers()
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("ETag", etag)
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD":
            return
        if parts is not None:
            for chunk in iter_parts(parts[0], start, end):
                self.wfile.write(chunk)
            return
        with open(path, "rb") as f:
            f.seek(start)
            left = length
            while left > 0:
                data = f.read(min(CHUNK, left))
                if not data:
                    break
                self.wfile.write(data)
                left -= len(data)


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description="Serve a folder with cross-origin isolation headers.")
    ap.add_argument("folder", nargs="?", default=here, help="folder to serve (default: the folder this file is in)")
    ap.add_argument("port", nargs="?", type=int, default=8000)
    ap.add_argument("-q", action="store_true", help="do not print each request")
    args = ap.parse_args()
    if not os.path.isdir(args.folder):
        sys.exit(f"Not a folder: {args.folder}")
    Handler.root = args.folder
    try:
        server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    except OSError as e:
        sys.exit(f"Could not use port {args.port}: {e}. Close the other server, or pick another port: python serve.py . 8001")
    server.daemon_threads = True
    print(f"Serving {os.path.abspath(args.folder)}\nOpen  http://localhost:{args.port}/   (Chrome or Edge)\nCtrl+C to stop")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()