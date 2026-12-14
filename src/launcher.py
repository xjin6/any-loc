#!/usr/bin/env python3
"""
any-loc all-in-one launcher (becomes AnyLoc.exe on Windows / AnyLoc.app on macOS)
=================================================================================
Start the local web server and device worker, then give the main thread to
pywebview. The user selects USB or Wi-Fi before connecting. Each iOS session
owns its tunnel; automatic tunneld monitors do not run alongside it.
The Windows release retains its administrator manifest for older iOS USB
support. iOS 17.4+ uses an in-process tunnel on both Windows and macOS.
"""
import logging
import os
import subprocess
import sys
import threading
import time
import webbrowser

IS_WINDOWS = os.name == "nt"
IS_MACOS = sys.platform == "darwin"

# ctypes.windll only exists on Windows; import it lazily where needed so the
# module imports cleanly on macOS/Linux.
if IS_WINDOWS:
    import ctypes

# Source entry points and frozen bundles both need to resolve the app modules.
for _d in (os.path.dirname(os.path.abspath(sys.executable)),
           os.path.dirname(os.path.abspath(__file__))):
    if _d not in sys.path:
        sys.path.insert(0, _d)

import applog

# A Windows GUI executable may have no standard streams. Install safe streams
# before importing the application or its third-party dependencies.
applog.install_null_streams()

import backend
from app_lifecycle import _Shutdown, install_signal_handlers
from device_watchers import AdbWatcher, DevModeWatcher

from http.server import ThreadingHTTPServer

WEB_HOST = "127.0.0.1"
WEB_PORT = 8765


def _native_error(message: str, title: str = "AnyLoc") -> None:
    """Show a native, blocking error dialog (best-effort; falls back to print)."""
    if IS_WINDOWS:
        try:
            ctypes.windll.user32.MessageBoxW(None, message, title, 0x10)  # MB_ICONERROR
            return
        except Exception:
            pass
    elif IS_MACOS:
        try:
            script = (
                f'display dialog {json_str(message)} with title {json_str(title)} '
                f'buttons {{"OK"}} default button "OK" with icon stop'
            )
            subprocess.run(["osascript", "-e", script], check=False)
            return
        except Exception:
            pass
    print(f"\n[{title}] {message}\n", file=sys.stderr)


def json_str(s: str) -> str:
    """Quote Unicode text for the native macOS error dialog."""
    import json
    return json.dumps(s, ensure_ascii=False)


# =============================================================================
# Web UI server thread (reuses backend.DeviceWorker + backend.Handler)
# =============================================================================
def start_web_server(worker: "backend.DeviceWorker") -> ThreadingHTTPServer:
    backend.Handler.worker = worker
    httpd = ThreadingHTTPServer((WEB_HOST, WEB_PORT), backend.Handler)
    # The UI asks for the Mac's real position the moment the window opens, and
    # the first CoreLocation query costs a couple of seconds. Warm it now so
    # that request is already answered when it arrives.
    if IS_MACOS:
        threading.Thread(target=backend.warm_real_location, daemon=True,
                         name="mac-location-warm").start()
    t = threading.Thread(target=httpd.serve_forever, daemon=True, name="web-server")
    t.start()
    return httpd


def open_browser(url: str) -> None:
    """Open the browser as the logged-in user, including under sudo on macOS."""
    if IS_MACOS:
        sudo_user = os.environ.get("SUDO_USER")
        try:
            euid_root = os.geteuid() == 0
        except AttributeError:
            euid_root = False
        if euid_root and sudo_user and sudo_user != "root":
            try:
                subprocess.Popen(["sudo", "-u", sudo_user, "open", url])
                return
            except Exception:
                pass  # fall through to webbrowser
    try:
        webbrowser.open(url)
    except Exception:
        pass


# Hold the process-wide mutex or file lock while this window is running.
_MUTEX_NAME = "Local\\AnyLoc.SingleInstance.v1"
_ERROR_ALREADY_EXISTS = 183
_instance_mutex = None  # module-level: keep the handle alive for the process


def _acquire_single_instance_posix() -> bool:
    """
    POSIX single-instance guard: hold an exclusive, non-blocking flock().

    Returns True if we got the lock, False if another AnyLoc holds it.

    The lock FILE is never deleted — deleting it would race a second process
    that already has it open. What matters is the flock itself, which the kernel
    releases automatically when this process exits (crash included), so there is
    no stale-lock cleanup to get wrong.

    The fd is stashed in a module-level global on purpose: if it were garbage
    collected the file would close and the lock would silently vanish.

    Any failure here returns True — the lock is a convenience, and a broken lock
    mechanism must never be the reason the app refuses to start.
    """
    global _instance_mutex
    try:
        import fcntl

        # Alongside the app's other per-user state, and writable without root.
        try:
            import gui
            lock_dir = gui._app_data_root()
        except Exception:
            lock_dir = os.path.join(os.path.expanduser("~"), ".anyloc")
        os.makedirs(lock_dir, exist_ok=True)
        path = os.path.join(lock_dir, "anyloc.lock")

        fd = open(path, "w")
        try:
            fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            # Held by another live AnyLoc.
            fd.close()
            return False

        # Record who holds it — purely diagnostic, for reading the file by hand.
        try:
            fd.write(f"{os.getpid()}\n")
            fd.flush()
        except Exception:
            pass

        _instance_mutex = fd      # keep alive for the life of the process
        return True
    except Exception:
        return True


def _already_running_error() -> None:
    """
    Tell the user another AnyLoc holds the lock but shows no window.

    The instructions MUST match the OS: sending a Mac user to "Task Manager" to
    kill "AnyLoc.exe" names a program and an application that do not exist on
    their machine. Shared by both the iOS and Android paths so the two can never
    drift apart.
    """
    if IS_WINDOWS:
        how = ("请打开任务管理器（Ctrl+Shift+Esc），结束所有 AnyLoc.exe，然后重新打开。\n\n"
               "An AnyLoc process is still holding the lock but has no window.\n"
               "Open Task Manager, end any AnyLoc.exe, then start it again.")
    else:
        how = ("请打开「活动监视器」（Activity Monitor），搜索 AnyLoc 并强制退出，然后重新打开。\n"
               "也可以在终端运行：pkill -f AnyLoc\n\n"
               "An AnyLoc process is still holding the lock but has no window.\n"
               "Open Activity Monitor, search for AnyLoc and Force Quit it, then "
               "start it again — or run:  pkill -f AnyLoc")
    _native_error("AnyLoc 好像还有一个没退干净的进程占着，但它没有窗口。\n" + how,
                  "AnyLoc")


def focus_existing_window() -> bool:
    """
    Find an already-running AnyLoc window and bring it to the front.

    Used when the single-instance lock turns out to be held: switching the user
    to the window they already have is what they actually wanted, and it beats a
    dialog telling them to go hunt through the taskbar themselves.

    Returns False when no window is found — which is the interesting case. It
    means the lock is held by a process with no window (wedged, or still tearing
    down), and the caller should say so rather than pretend all is well.
    """
    if IS_MACOS:
        # Raise the running AnyLoc via System Events. Without this a second
        # launch always fell through to the "it has no window, Force Quit it"
        # dialog — alarming advice for the ordinary case of double-clicking the
        # app twice, where the right answer is simply to show the window that is
        # already open. Matches on the bundle/process name, and is best-effort:
        # if System Events is unavailable or denied, we return False and the
        # caller explains the situation instead.
        me = os.getpid()
        script = f'''
            tell application "System Events"
                set procs to (every process whose name contains "AnyLoc")
                repeat with p in procs
                    if unix id of p is not {me} then
                        set frontmost of p to true
                        return "ok"
                    end if
                end repeat
            end tell
            return "none"
        '''
        try:
            out = subprocess.run(["osascript", "-e", script],
                                 capture_output=True, text=True, timeout=10)
            return out.stdout.strip() == "ok"
        except Exception:
            return False

    if not IS_WINDOWS:
        return False
    try:
        u = ctypes.windll.user32
        # restype/argtypes are NOT optional here. ctypes defaults a function's
        # return type to C `int` (32-bit), but an HWND is a POINTER — on 64-bit
        # Windows a handle above 2^31 comes back sign-extended/truncated, and
        # the following calls then operate on a bogus handle (or silently fail).
        # Declaring the signatures keeps the full 64-bit value intact.
        u.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
        u.FindWindowW.restype = ctypes.c_void_p
        u.IsIconic.argtypes = [ctypes.c_void_p]
        u.IsIconic.restype = ctypes.c_int
        u.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        u.ShowWindow.restype = ctypes.c_int
        u.SetForegroundWindow.argtypes = [ctypes.c_void_p]
        u.SetForegroundWindow.restype = ctypes.c_int

        # Match on the title set by gui.run_window(title="AnyLoc"); the window
        # class belongs to pywebview's WinForms host and is not ours to rely on.
        hwnd = u.FindWindowW(None, "AnyLoc")
        if not hwnd:
            return False
        # Restore first — SetForegroundWindow is ignored on a minimized window.
        if u.IsIconic(hwnd):
            u.ShowWindow(hwnd, 9)      # SW_RESTORE
        u.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


def acquire_single_instance() -> bool:
    """Hold an OS mutex (Windows) or an exclusive file lock (macOS)."""
    global _instance_mutex
    if not IS_WINDOWS:
        return _acquire_single_instance_posix()
    try:
        # use_last_error=True is not optional: with the plain `ctypes.windll`
        # handle, ctypes does not preserve the thread's Win32 last-error across
        # the call, so a separate GetLastError() can read a value clobbered by
        # ctypes' own internals. This routes it through ctypes' saved copy,
        # which is the documented way to read it reliably.
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                          ctypes.c_wchar_p]
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        handle = kernel32.CreateMutexW(None, False, _MUTEX_NAME)
        err = ctypes.get_last_error()
        if handle and err == _ERROR_ALREADY_EXISTS:
            # Someone else owns the name. Drop our (valid but redundant) handle
            # so we don't keep the object alive past our own exit.
            try:
                kernel32.CloseHandle(ctypes.c_void_p(handle))
            except Exception:
                pass
            return False
        if not handle:
            # CreateMutexW itself failed — don't let that block the launch.
            return True
        # Stash the handle so it lives as long as the process does. The kernel
        # releases the name when we exit, INCLUDING on a hard kill, so a crash
        # can never leave a stale lock behind.
        _instance_mutex = handle
        return True
    except Exception:
        # Never let the lock mechanism itself stop the app from launching.
        return True


def run_ui_blocking(url: str, shutdown_all: "_Shutdown", log) -> None:
    """
    Hand the MAIN thread to the UI and block until the user closes the window.

    pywebview raises WebViewException("pywebview must be run on a main thread")
    if started anywhere else, so this is always the last thing main() does and
    everything else in the app is a daemon thread.

    Three tiers, best first:
      1. native window (Edge WebView2) — the real product,
      2. a DEDICATED browser window, whose process exiting tells us the user
         closed it (the same "closed → tear down" signal the native window's
         close event gives us),
      3. the plain default browser + an idle loop, when even that fails.
    `gui` is imported lazily so that --dev / --selftest never need pywebview.
    """
    import gui

    if gui.can_use_native_window():
        log.info("Opening the app window …")
        if gui.run_window(
            url,
            on_close=shutdown_all,
            title="AnyLoc",
            # pywebview sizes are PHYSICAL pixels, not CSS pixels — these are
            # the values that look right on a 150% display.
            width=1280, height=860, min_size=(940, 640),
        ):
            return
        log.warning("Native window unavailable — falling back to the browser.")

    log.info("Opening in a browser window …")
    proc = gui.run_browser_fallback(url)
    if proc is None:
        # Last resort: the default browser, which we cannot watch for close.
        open_browser(url)
        log.info("界面已在默认浏览器打开：%s", url)
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
    else:
        try:
            proc.wait()
        except KeyboardInterrupt:
            pass
    shutdown_all()


# =============================================================================
# Main
# =============================================================================
def run_dev(log) -> None:
    """Serve the development UI with the same USB/Wi-Fi worker as the app."""
    os.environ["ANYLOC_DEV"] = "1"
    backend.DEV_MODE = True
    dev_host, dev_port = "127.0.0.1", 8766
    worker = _ios_worker()
    worker.start()
    backend.Handler.worker = worker
    try:
        httpd = ThreadingHTTPServer((dev_host, dev_port), backend.Handler)
    except OSError as e:
        log.error("无法启动开发服务器 %s:%s (%s)。", dev_host, dev_port, e)
        return
    threading.Thread(target=httpd.serve_forever, daemon=True, name="web-dev").start()
    url = f"http://{dev_host}:{dev_port}/"
    log.info("开发界面: %s — 选择有线或 Wi-Fi，然后点击连接。", url)
    watcher = DevModeWatcher(worker)
    watcher.start()
    threading.Timer(0.8, lambda: open_browser(url)).start()
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        watcher.stop()
        worker.shutdown()
        httpd.shutdown()


def _log_file_path() -> str:
    """
    Where applog put the log file, asked of logging itself rather than of applog.

    Reading it back off the root logger's handlers means we don't depend on an
    applog API beyond setup_logging() — and it still works if setup_logging()
    never ran (then there is no file handler, and we say so).
    """
    for h in logging.getLogger().handlers:
        name = getattr(h, "baseFilename", None)
        if name:
            return name
    return "(no log file)"


def main() -> None:
    """
    Entry point. Wraps _main() so that a crash in the WINDOWED build is visible.

    With console=False there is no console and sys.stdout is None: an unhandled
    traceback goes precisely nowhere and the app just vanishes with no
    explanation. So catch everything at the top, log it (the file log survives),
    and put it in front of the user in a native box along with the log path so
    they have something to send us.
    """
    try:
        _main()
    except SystemExit:
        raise                       # --selftest et al. exit deliberately
    except KeyboardInterrupt:
        pass
    except BaseException as e:
        try:
            logging.getLogger("any-loc").exception("Fatal error")
        except Exception:
            pass
        try:
            path = _log_file_path()
        except Exception:
            path = "(unknown)"
        _native_error(
            f"AnyLoc 遇到了一个错误，需要退出。\n\n"
            f"{type(e).__name__}: {e}\n\n"
            f"详细日志 / full log:\n{path}",
            "AnyLoc")
        raise SystemExit(1)


def _main() -> None:
    # In the windowed build there is no console and sys.stdout is None, so
    # print()/logging output is silently DISCARDED — a file log is the only way
    # this app is diagnosable at all. setup_logging() gives us that file plus an
    # in-memory ring that the UI reads back over /api/logs.
    # console=None means "attach a console handler only if there is a real
    # console", which keeps --dev/--selftest/CLI output exactly as it was.
    applog.setup_logging(level=logging.INFO)
    # NOTE: the chatty third-party loggers (pymobiledevice3, urllib3, asyncio,
    # uvicorn*) are squelched by setup_logging() itself via applog.NOISY_LOGGERS.
    # This used to repeat that list inline here; two copies of the same tuple
    # only ever drift apart, so the single owner is applog.
    log = logging.getLogger("any-loc")

    # --dev: developer mode. Fast iteration without packaging.
    #   * normal USB/Wi-Fi sessions use the same worker as the packaged app
    #   * separate port (8766) so it never clashes with a running release build
    #   * live-reload: edit anything in web/ and the browser auto-refreshes
    # Use this while working on the UI. Package to .exe/.app only for release.
    if "--dev" in sys.argv:
        return run_dev(log)

    # --devmode-test: run only the DevModeWatcher against a connected device for
    # ~12s and print its status transitions, then exit. Proves the frozen bundle
    # can actually drive Developer Mode setup. Needs no elevation/tunnel.
    if "--devmode-test" in sys.argv:
        import time
        class _W:
            devmode = {"state": "idle", "msg": ""}
        w = _W()
        dm = DevModeWatcher(w)
        dm.start()
        last = None
        for _ in range(12):
            time.sleep(1)
            if w.devmode != last:
                print(f"[devmode-test] {w.devmode['state']}: {w.devmode['msg']}")
                last = dict(w.devmode)
            if w.devmode["state"] in ("enabled", "error"):
                break
        print("[devmode-test] FINAL:", w.devmode["state"])
        sys.exit(0 if w.devmode["state"] in ("enabled", "waiting", "trust", "reveal_done") else 1)

    # --selftest: boot the web stack WITHOUT elevation or tunnel, prove the
    # frozen import graph + web server work, then exit. Used to validate builds.
    if "--selftest" in sys.argv:
        print("[selftest] booting web stack (no elevation, no tunnel) ...")
        worker = _ios_worker()
        worker.start()
        try:
            httpd = start_web_server(worker)
        except OSError as e:
            print(f"[selftest] FAIL: web server: {e}")
            sys.exit(2)
        import urllib.request
        ok = True
        try:
            # /api/logs is in here deliberately: it is the ONLY way to see what
            # the windowed build is doing, so a build where it 500s is broken
            # even though everything else looks fine.
            for path in ("/", "/app.css", "/coordinates.js", "/ios_device_state.js",
                         "/app.js", "/api/status", "/api/logs"):
                with urllib.request.urlopen(f"http://{WEB_HOST}:{WEB_PORT}{path}", timeout=5) as r:
                    code = r.getcode()
                    print(f"[selftest] GET {path} -> {code}")
                    ok = ok and (code == 200)
            # verify tunnel components import (the risky frozen bit)
            from pymobiledevice3.remote.module_imports import verify_tunnel_imports
            from pymobiledevice3.tunneld.server import TunneldRunner  # noqa
            tunnel_ok = verify_tunnel_imports()
            print(f"[selftest] verify_tunnel_imports -> {tunnel_ok}")
            ok = ok and tunnel_ok
        except Exception as e:
            print(f"[selftest] FAIL: {type(e).__name__}: {e}")
            ok = False
        finally:
            try:
                worker.shutdown(); httpd.shutdown()
            except Exception:
                pass
        print("[selftest] RESULT:", "PASS" if ok else "FAIL")
        sys.exit(0 if ok else 1)

    # An explicit platform overrides the probe for an authorized Android device.
    force_ios = "--ios" in sys.argv
    force_android = "--android" in sys.argv
    use_android = force_android or (not force_ios and detect_android())
    if use_android:
        return run_android(log)

    # A selected session owns its tunnel. Background auto-tunneld monitors
    # would race the process-global userspace network stack.
    if not userspace_tunnel_supported():
        _native_error(
            "USB / Wi-Fi 模式需要 pymobiledevice3 11.63.1 或更新版本。\n"
            "请运行 pip install -U -r requirements.txt 后重试。", "AnyLoc")
        return
    return run_ios_userspace(log)

# =============================================================================
# Android path (adb) — no elevation, no tunnel.
# =============================================================================
def detect_android() -> bool:
    """Return whether the bundled adb can see an authorized Android device."""
    try:
        from android_backend import find_adb
        adb = find_adb()
        # start-server is idempotent and quick; ignore its output.
        subprocess.run([adb, "start-server"], capture_output=True, timeout=15)
        out = subprocess.run([adb, "devices"], capture_output=True, timeout=15,
                             text=True).stdout
        for line in out.splitlines()[1:]:
            line = line.strip()
            if "\t" in line and line.split("\t", 1)[1].strip() == "device":
                return True
    except Exception:
        pass
    return False


def run_ios_userspace(log) -> None:
    """Host selectable USB/Wi-Fi sessions without automatic tunnel monitors.

    The transport falls back to a kernel tunnel for iOS 17.0-17.3 USB when
    already elevated, or explains that this older path requires elevation.
    """
    if not acquire_single_instance():
        if focus_existing_window():
            return
        _already_running_error()
        return

    log.info("=" * 62)
    log.info("  AnyLoc  —  iOS USB / Wi-Fi")
    log.info("  关闭窗口就会停止模拟并恢复真实定位。")
    log.info("=" * 62)

    worker = _ios_worker()
    worker.start()
    try:
        httpd = start_web_server(worker)
    except OSError as e:
        _native_error(
            f"无法在 {WEB_HOST}:{WEB_PORT} 启动界面服务。\n{e}\n\n"
            f"Could not start the web UI on {WEB_HOST}:{WEB_PORT}.\n"
            "另一个程序可能占用了这个端口。", "AnyLoc")
        return

    url = f"http://{WEB_HOST}:{WEB_PORT}/"
    log.info("Web UI:  %s", url)

    watcher = DevModeWatcher(worker)
    watcher.start()

    shutdown_all = _Shutdown()
    shutdown_all.worker = worker
    shutdown_all.httpd = httpd
    shutdown_all.watchers.append(watcher)
    import atexit
    atexit.register(shutdown_all)
    install_signal_handlers(shutdown_all)

    run_ui_blocking(url, shutdown_all, log)


def run_android(log) -> None:
    """Run the Android worker and adb watcher alongside the native window."""
    from android_backend import AndroidBackend

    if not acquire_single_instance():
        if focus_existing_window():
            return
        _already_running_error()
        return

    log.info("=" * 62)
    log.info("  AnyLoc  —  Android 模式 (adb)")
    log.info("  不需要管理员权限。关掉这个窗口就会停止模拟并恢复真实定位。")
    log.info("  最小化没关系，但模拟期间请不要关闭窗口。")
    log.info("=" * 62)

    worker = backend.DeviceWorker(AndroidBackend())
    worker.start()
    worker.connect()  # the UI's Connect button retries too
    try:
        httpd = start_web_server(worker)
    except OSError as e:
        # The mutex above is the single-instance check; a failure here means the
        # port is genuinely taken by something else.
        _native_error(
            f"无法在 {WEB_HOST}:{WEB_PORT} 启动界面服务。\n{e}\n\n"
            f"Could not start the web UI on {WEB_HOST}:{WEB_PORT}.\n"
            "另一个程序可能占用了这个端口。", "AnyLoc")
        return

    url = f"http://{WEB_HOST}:{WEB_PORT}/"
    log.info("Web UI:  %s", url)

    shutdown_all = _Shutdown()
    shutdown_all.worker = worker
    shutdown_all.httpd = httpd
    import atexit
    atexit.register(shutdown_all)

    install_signal_handlers(shutdown_all)

    watcher = AdbWatcher(worker)
    threading.Thread(target=watcher.run_blocking, daemon=True,
                     name="adb-watch").start()

    run_ui_blocking(url, shutdown_all, log)


def _ios_worker():
    """Build a DeviceWorker wired to the iOS (pymobiledevice3) backend."""
    from ios_backend import IosBackend
    return backend.DeviceWorker(IosBackend())


def userspace_tunnel_supported() -> bool:
    """Check the APIs required for explicit USB and Wi-Fi selection."""
    try:
        import inspect
        from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel
        parameters = inspect.signature(UserspaceRsdTunnel).parameters
        return "provider_factory" in parameters and "remotepairing" in parameters
    except (ImportError, ValueError):
        return False

if __name__ == "__main__":
    main()
