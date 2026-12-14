#!/usr/bin/env python3
"""Serve the desktop web UI and local device API. Also runnable as a standalone server."""

import argparse
import json
import logging
import os
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from device_worker import DeviceWorker

log = logging.getLogger("any-loc")

# Dev mode: enables the browser live-reload endpoint + injected reload script.
# Turned on by launcher.py --dev (via env var) or ANYLOC_DEV=1.
DEV_MODE = os.environ.get("ANYLOC_DEV") == "1"

# When frozen by PyInstaller, data files (web/) are unpacked to sys._MEIPASS.
# From source, the code lives in src/ but web/ sits at the repo root (one level
# up), so fall back to ../web when there's no web/ next to this file.
if getattr(sys, "frozen", False):
    _BASE_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(sys.executable)))
    WEB_DIR = os.path.join(_BASE_DIR, "web")
else:
    _SRC_DIR = os.path.dirname(os.path.abspath(__file__))
    _cand = os.path.join(_SRC_DIR, "web")
    if os.path.isdir(_cand):
        WEB_DIR = _cand                                    # web/ beside this file
    else:
        WEB_DIR = os.path.join(os.path.dirname(_SRC_DIR), "web")  # repo-root web/

# Cache the approximate starting map view for the lifetime of the server.
_IPLOC_CACHE = None
_IPLOC_LOCK = threading.Lock()


def _lookup_ip_location() -> dict:
    """Best-effort coarse location for this machine. {} when unavailable."""
    global _IPLOC_CACHE
    with _IPLOC_LOCK:
        if _IPLOC_CACHE is not None:
            return _IPLOC_CACHE

    import urllib.request
    result = {}
    # Two providers, tried in order: both are key-less and return lat/lon.
    # ipwho.is is materially more precise (city-level) than geojs, which has
    # been observed to answer with a point ~600km from the real one -- so it
    # goes first and geojs is only the fallback.
    providers = (
        ("https://ipwho.is/", lambda d: (d.get("latitude"), d.get("longitude"),
                                         d.get("city") or d.get("region") or "")),
        ("https://get.geojs.io/v1/ip/geo.json",
         lambda d: (d.get("latitude"), d.get("longitude"), d.get("city") or "")),
    )
    for url, pick in providers:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "AnyLoc"})
            with urllib.request.urlopen(req, timeout=4) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
            lat, lon, city = pick(data)
            lat, lon = float(lat), float(lon)
            # Reject a nonsense answer rather than pointing the map at null island.
            if not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
                continue
            if lat == 0 and lon == 0:
                continue
            result = {"lat": lat, "lon": lon, "city": city or ""}
            log.info("Startup map view from IP geolocation: %s (%.4f, %.4f)",
                     city or "?", lat, lon)
            break
        except Exception as e:
            log.debug("ip geolocation via %s failed: %s: %s", url, type(e).__name__, e)

    if not result:
        log.info("IP geolocation unavailable; map opens on its default view.")
    with _IPLOC_LOCK:
        _IPLOC_CACHE = result
    return result

def warm_real_location() -> None:
    """Prime the Mac-location cache; safe to call from a daemon thread."""
    try:
        _real_location()
    except Exception as e:                  # warming must never kill a thread
        log.debug("real-location warm-up failed: %s: %s", type(e).__name__, e)


def _real_location() -> dict:
    """Where this machine actually is: CoreLocation first, IP second.

    DVT reports nothing back about the device, so the only truth the UI can be
    given is the Mac's own position -- same room as the phone, tens of metres --
    with the coarse IP lookup as a last resort.
    """
    try:
        import mac_location
        loc = mac_location.current_location()
    except Exception as e:
        log.debug("mac location unavailable: %s: %s", type(e).__name__, e)
        loc = None
    if loc and loc.get("lat") is not None and loc.get("lon") is not None:
        return {"lat": loc["lat"], "lon": loc["lon"], "source": "mac",
                "accuracy": loc.get("accuracy")}
    ip = _lookup_ip_location()
    if isinstance(ip, dict) and ip.get("lat") is not None:
        return {"lat": ip["lat"], "lon": ip["lon"], "source": "ip",
                "city": ip.get("city") or ""}
    return {"source": "none"}


class Handler(BaseHTTPRequestHandler):
    worker: DeviceWorker = None  # injected

    # keep the console clean
    def log_message(self, fmt, *args):
        log.debug("%s - %s", self.address_string(), fmt % args)

    # ---- helpers ----
    def _send_json(self, obj, code=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, relpath):
        # prevent path traversal
        safe = os.path.normpath(relpath).lstrip("\\/")
        full = os.path.join(WEB_DIR, safe)
        if not os.path.abspath(full).startswith(os.path.abspath(WEB_DIR)) \
                or not os.path.isfile(full):
            self.send_error(404, "Not found")
            return
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".js": "text/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".svg": "image/svg+xml",
            ".ico": "image/x-icon",
        }.get(os.path.splitext(full)[1].lower(), "application/octet-stream")
        with open(full, "rb") as f:
            data = f.read()
        # In dev mode, inject a tiny live-reload script into index.html so the
        # browser auto-refreshes when you edit web/ files (no packaging needed).
        if DEV_MODE and full.lower().endswith("index.html"):
            snippet = (
                b"<script>(function(){let last=null;setInterval(async()=>{"
                b"try{const r=await fetch('/api/livereload');const j=await r.json();"
                b"if(last!==null&&j.mtime>last){location.reload();}last=j.mtime;"
                b"}catch(e){}},1000);})();</script>"
            )
            if b"</body>" in data:
                data = data.replace(b"</body>", snippet + b"</body>", 1)
            else:
                data = data + snippet
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        if DEV_MODE:
            self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except (TypeError, ValueError):
            raise ValueError("Invalid Content-Length.") from None
        if length < 0:
            raise ValueError("Invalid Content-Length.")
        if not length:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError("Invalid JSON body.") from None
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object.")
        return data

    def _origin_allows_write(self):
        """Allow browser writes only from a loopback page.

        Command-line clients normally omit Origin and remain supported. Browsers
        always include Origin on cross-origin writes, so reject explicit external
        origins before dispatching any device command.
        """
        origin = self.headers.get("Origin")
        if not origin:
            return True
        try:
            parsed = urlsplit(origin)
            _ = parsed.port  # force validation of malformed port values
        except ValueError:
            return False
        return (
            parsed.scheme in ("http", "https")
            and parsed.hostname in ("localhost", "127.0.0.1", "::1")
            and parsed.username is None
            and parsed.password is None
            and parsed.path in ("", "/")
            and not parsed.query
            and not parsed.fragment
        )

    def _logs_payload(self):
        """
        Serve the in-memory log ring for the UI's log panel.

        This is the ONLY way to see what the app is doing in the windowed
        (console=False) build: there is no console, sys.stdout is None, and
        print()/logging output is silently discarded. So the ring is not a
        nicety — it is the diagnostic channel.

        `after` is a cursor, not an index: pass back the `next` from the previous
        response and you get only what has appeared since. Everything is parsed
        defensively (garbage query strings must not 500 the log viewer — that is
        precisely when you need it).
        """
        qs = parse_qs(urlsplit(self.path).query)

        def _int(name, default, lo, hi):
            try:
                v = int(qs.get(name, [default])[0])
            except (TypeError, ValueError, IndexError):
                return default
            return max(lo, min(hi, v))

        after = _int("after", 0, 0, 2 ** 62)
        limit = _int("limit", 200, 1, 2000)

        try:
            import applog
            entries, nxt = applog.get_ring().snapshot(after=after, limit=limit)
        except Exception as e:
            # A broken log viewer must never take the app down with it.
            return {"entries": [], "next": after, "error": f"{type(e).__name__}: {e}"}
        return {"entries": list(entries), "next": nxt}

    # ---- routes ----
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/ios/devices":
            transport = parse_qs(urlsplit(self.path).query).get("transport", ["usb"])[0]
            try:
                devices = self.worker.ios_operation("discover", transport)
                return self._send_json({"ok": True, "devices": devices})
            except ValueError as e:
                return self._send_json({"ok": False, "error": str(e)}, 400)
            except Exception as e:
                log.exception("iOS discovery failed")
                return self._send_json({"ok": False, "error": str(e)}, 503)
        if path == "/" or path == "/index.html":
            return self._send_file("index.html")
        if path == "/api/status":
            return self._send_json(self.worker.status())
        if path == "/api/logs":
            return self._send_json(self._logs_payload())
        if path == "/api/iploc":
            # Coarse startup map view only -- never applied to the device.
            return self._send_json(_lookup_ip_location())
        if path == "/api/reallocation":
            # Where this Mac really is: the map opens here, and Reset jumps back
            # here. Display only -- it is never sent to the device.
            return self._send_json(_real_location())
        if path == "/api/livereload":
            # Dev-only: report the newest mtime across web/ so the page can
            # auto-refresh when a file changes. Cheap to poll.
            newest = 0.0
            try:
                for root, _dirs, files in os.walk(WEB_DIR):
                    for fn in files:
                        try:
                            newest = max(newest, os.path.getmtime(os.path.join(root, fn)))
                        except OSError:
                            pass
            except Exception:
                pass
            return self._send_json({"mtime": newest, "dev": DEV_MODE})
        if path.startswith("/api/"):
            return self.send_error(404, "Unknown API")
        return self._send_file(path)

    def do_POST(self):
        if not self._origin_allows_write():
            return self._send_json({"ok": False, "error": "Origin is not allowed."}, 403)
        path = self.path.split("?", 1)[0]
        if path == "/api/connect":
            try:
                data = self._read_json()
                reconnect = data.get("reconnect", False)
                if not isinstance(reconnect, bool):
                    raise ValueError("reconnect must be a boolean.")
                connection = None
                if "transport" in data or "device_id" in data:
                    connection = {"transport": data.get("transport", "usb"),
                                  "device_id": data.get("device_id")}
                self.worker.connect(connection, reconnect=reconnect)
            except (ValueError, RuntimeError) as e:
                return self._send_json({"ok": False, "error": str(e)}, 400)
            return self._send_json({"ok": True, **self.worker.status()})
        if path == "/api/ios/wifi/enable":
            try:
                data = self._read_json()
                device_id = data.get("device_id")
                if device_id is not None and (not isinstance(device_id, str) or len(device_id) > 256):
                    raise ValueError("Invalid device_id.")
                result = self.worker.ios_operation("enable_wifi", device_id or None)
                return self._send_json({**result, "ok": True})
            except ValueError as e:
                return self._send_json({"ok": False, "error": str(e)}, 400)
            except Exception as e:
                log.exception("Wi-Fi preparation failed")
                return self._send_json({"ok": False, "error": str(e)}, 503)
        if path == "/api/clear":
            self.worker.clear()
            return self._send_json({"ok": True})
        if path == "/api/set":
            try:
                data = self._read_json()
            except ValueError as e:
                return self._send_json({"ok": False, "error": str(e)}, 400)
            try:
                lat = float(data["lat"])
                lon = float(data["lon"])
            except (KeyError, TypeError, ValueError):
                return self._send_json({"ok": False, "error": "lat/lon required"}, 400)
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                return self._send_json({"ok": False, "error": "out of range"}, 400)
            self.worker.set_location(lat, lon)
            return self._send_json({"ok": True})
        return self.send_error(404, "Unknown API")


def main():
    from ios_backend import IosBackend, TUNNELD_DEFAULT_ADDRESS

    ap = argparse.ArgumentParser(description="any-loc backend")
    ap.add_argument("--host", default="127.0.0.1", help="web UI bind host")
    ap.add_argument("--port", type=int, default=8765, help="web UI port")
    ap.add_argument("--tunneld-host", default=TUNNELD_DEFAULT_ADDRESS[0])
    ap.add_argument("--tunneld-port", type=int, default=TUNNELD_DEFAULT_ADDRESS[1])
    ap.add_argument("--no-browser", action="store_true", help="don't auto-open browser")
    ap.add_argument("--no-connect", action="store_true",
                    help="don't auto-connect to device on startup")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s  %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    # quiet noisy libs unless -v
    if not args.verbose:
        for noisy in ("pymobiledevice3", "urllib3", "asyncio"):
            logging.getLogger(noisy).setLevel(logging.WARNING)

    worker = DeviceWorker(IosBackend(args.tunneld_host, args.tunneld_port))
    worker.start()
    if not args.no_connect:
        worker.connect()

    Handler.worker = worker
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)

    url = f"http://{args.host}:{args.port}/"
    print("\n" + "=" * 60)
    print("  any-loc is running")
    print(f"  Open:  {url}")
    print(f"  Tunneld: {args.tunneld_host}:{args.tunneld_port}")
    print("  Press Ctrl+C to stop.")
    print("=" * 60 + "\n")

    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[any-loc] Shutting down ...")
    finally:
        worker.shutdown()
        httpd.shutdown()


if __name__ == "__main__":
    main()
