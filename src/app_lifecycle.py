"""Ordered device cleanup and process signal handling for the desktop app."""

import logging
import os
import threading


class _Shutdown:
    """Release the device session before closing the local web server.

    Window close, process signals and atexit may all request this teardown.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._done = False
        self.worker = None
        self.httpd = None
        self.watchers = []
        self.log = logging.getLogger("any-loc")

    def __call__(self) -> None:
        # Lock, not just a flag: the window-close handler and atexit can land on
        # two different threads, and a half-done teardown is worse than none.
        with self._lock:
            if self._done:
                return
            self._done = True
            self.log.info("Shutting down …")
            for watcher in self.watchers:
                watcher.stop()

            # Request the reset while the device channel is still open.
            if self.worker is not None:
                try:
                    ok = self.worker.shutdown(timeout=8.0, clear_first=True)
                    self.log.info("  device session teardown completed=%s", ok)
                except Exception:
                    self.log.exception("  worker shutdown failed")

            # 2) web UI
            if self.httpd is not None:
                try:
                    self.httpd.shutdown()
                    self.log.info("  web server stopped")
                except Exception:
                    self.log.exception("  web server shutdown failed")

            self.log.info("Shutdown complete.")


def install_signal_handlers(shutdown_all: "_Shutdown") -> None:
    """Restore the device on POSIX hangup, interrupt or termination.

    Call this on the main thread before entering the native window loop.
    Signals can arrive while that thread is blocked in Cocoa.
    """
    if os.name == "nt":
        return

    import signal

    log = logging.getLogger("any-loc")

    # Two mechanisms can deliver the same signal (Python handler and wakeup pipe), so
    # the teardown must be entered exactly once. _Shutdown is itself idempotent;
    # this guard additionally stops the second caller from racing the os.kill()
    # re-raise while the first is still restoring the phone.
    _firing = threading.Lock()
    _fired = [False]

    def _teardown(signum):
        with _firing:
            if _fired[0]:
                return
            _fired[0] = True
        name = signal.Signals(signum).name
        log.info("Received %s — restoring real GPS before exit …", name)
        try:
            shutdown_all()
        except Exception:
            log.exception("teardown on %s failed", name)
        # Re-raise with the DEFAULT disposition so the process dies the way the
        # sender intended (and reports the right exit status) instead of us
        # silently swallowing the signal. Teardown has already run by now.
        try:
            # Detach the wakeup pipe first: with SIG_DFL about to fire, a stale
            # fd would only invite a write error on the way out.
            try:
                signal.set_wakeup_fd(-1)
            except Exception:
                pass
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)
        except Exception:
            # If re-raising fails for any reason, still leave — the caller asked
            # us to stop and the device is already released.
            os._exit(0)

    # A Python signal handler alone can be delayed while Cocoa owns the main
    # thread. The process-wide disposition catches signals on any thread,
    # and CPython wakes our selector via the pipe even before Python resumes.
    # Either the main handler or the watcher can run the idempotent teardown.
    sigs = (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)

    for sig in sigs:
        try:
            signal.signal(sig, lambda s, _f: _teardown(s))
        except (ValueError, OSError, AttributeError) as e:
            log.debug("Could not install a handler for %s: %s", sig, e)

    try:
        r_fd, w_fd = os.pipe()
        os.set_blocking(r_fd, False)
        os.set_blocking(w_fd, False)
        # Must be called from the main thread; returns the previous fd (-1).
        signal.set_wakeup_fd(w_fd)

        def _wakeup_watch():
            import selectors
            sel = selectors.DefaultSelector()
            sel.register(r_fd, selectors.EVENT_READ)
            while True:
                if not sel.select(timeout=None):
                    continue
                try:
                    data = os.read(r_fd, 64)
                except BlockingIOError:
                    continue
                if not data:
                    return
                # The byte(s) written are the signal number(s).
                _teardown(data[-1])
                return

        threading.Thread(target=_wakeup_watch, daemon=True,
                         name="signal-watch").start()
    except (ValueError, OSError, AttributeError) as e:
        # Without the pipe we still have the plain handlers, which cover every
        # case except "main thread parked in a native run loop".
        log.debug("set_wakeup_fd unavailable (%s); using plain handlers only.", e)
