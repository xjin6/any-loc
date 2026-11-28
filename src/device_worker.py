"""Run device sessions and serialize connection and location requests on the worker loop."""

import asyncio
import logging
import threading

from backend_base import LocationBackend

log = logging.getLogger("any-loc")


class DeviceWorker:
    def __init__(self, backend: LocationBackend):
        self.backend = backend

        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)

        # These asyncio primitives are loop-agnostic at construction in py3.10+.
        self._dirty = asyncio.Event()   # "there is a new target / clear request"
        self._stop = asyncio.Event()
        self._want_clear = False
        self._session_task = None
        self._control_lock = asyncio.Lock()
        self._requests = set()
        self._pending_lock = threading.Lock()
        self._pending_connections = 0
        self._closing = False
        self._clear_error = None

        # Signals that the session has fully finished tearing down. A
        # threading.Event (not asyncio) because shutdown() is called from
        # non-loop threads and must BLOCK on it. Starts SET: with no session
        # running there is nothing to wait for.
        self._done = threading.Event()
        self._done.set()

        # Public-ish state (plain attribute reads from HTTP threads; GIL-safe enough).
        self.state = "idle"             # idle | connecting | connected | error
        self.error = None
        self.device = {}                # neutral schema (see backend_base)
        self.target = None              # (lat, lon) desired
        self.applied = None             # (lat, lon) last applied on device
        self.devmode = {"state": "idle", "msg": ""}  # setup status (iOS DevMode / Android adb)


    # ---- lifecycle ----------------------------------------------------------
    def start(self):
        self._thread.start()

    def _run_loop(self):
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_forever()
        finally:
            self.loop.close()

    # ---- called from HTTP threads ------------------------------------------
    def connect(self, connection=None, reconnect=False):
        """Serialize transport changes after the old device has been cleared."""
        if connection is not None:
            validate = getattr(self.backend, "validate_connection", None)
            if validate is None:
                raise ValueError("This device does not support iOS connection modes.")
            connection = validate(connection)
        if self._closing:
            raise RuntimeError("The application is shutting down.")
        with self._pending_lock:
            self._pending_connections += 1
            self._done.clear()

        def _schedule():
            if self._closing:
                with self._pending_lock:
                    self._pending_connections -= 1
                self._mark_done_if_idle()
                return
            task = self.loop.create_task(self._connect_serial(connection, reconnect))
            self._requests.add(task)
            task.add_done_callback(self._connection_finished)
        self.loop.call_soon_threadsafe(_schedule)

    def _mark_done_if_idle(self):
        with self._pending_lock:
            if not self._pending_connections and not self._requests and (self._session_task is None or self._session_task.done()):
                self._done.set()

    def _connection_finished(self, task):
        with self._pending_lock:
            self._pending_connections -= 1
        self._requests.discard(task)
        self._mark_done_if_idle()

    async def _stop_current(self):
        task = self._session_task
        if task is None or task.done():
            return
        self._clear_error = None
        self._want_clear = True
        self._stop.set()
        self._dirty.set()
        if self.state == "connecting":
            task.cancel()  # no location channel yet; cancel discovery/handshake
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=12)
        except asyncio.CancelledError:
            if not task.cancelled():
                raise
        except asyncio.TimeoutError:
            raise RuntimeError("旧连接尚未关闭，请稍后重试；未切换设备。") from None
        if self._clear_error:
            raise RuntimeError("无法确认旧设备已恢复真实定位；请重新连接旧设备并恢复定位后再切换。")

    async def _connect_serial(self, connection, reconnect):
        try:
            async with self._control_lock:
                if self._closing:
                    return
                active = self._session_task is not None and not self._session_task.done()
                current = getattr(self.backend, "connection", None)
                changed = connection is not None and connection != current
                if changed and self._clear_error:
                    raise RuntimeError("旧设备尚未确认恢复真实定位。请先重连旧设备并恢复定位，再切换连接。")
                if active and not (changed or reconnect):
                    return
                if active:
                    await self._stop_current()
                if self._closing:
                    return
                if changed or reconnect or self._clear_error:
                    # A newly selected device must never receive the previous target.
                    self.target = self.applied = None
                    self._want_clear = bool(self._clear_error)
                    self._dirty.clear()
                if connection is not None:
                    self.backend.configure_connection(connection)
                    self.devmode = {"state": "idle", "msg": ""}
                self.state, self.error = "connecting", None
                self._stop.clear()
                self._done.clear()
                self._session_task = self.loop.create_task(self._session())
                self._session_task.add_done_callback(lambda _: self._mark_done_if_idle())
        except Exception as e:
            self.state, self.error = "error", str(e)
            log.exception("Connection change failed")

    def ios_operation(self, operation, *args):
        """Run discovery/setup on the device loop, never concurrently with a switch."""
        if getattr(self.backend, "platform", None) != "ios":
            raise ValueError("iOS connection settings are unavailable in Android mode.")
        if self._closing:
            raise RuntimeError("The application is shutting down.")

        async def run():
            task = asyncio.current_task()
            self._requests.add(task)
            try:
                async with self._control_lock:
                    if self._closing:
                        raise RuntimeError("The application is shutting down.")
                    if operation == "enable_wifi":
                        await self._stop_current()
                        self.target = self.applied = None
                        self._want_clear = False
                        self.state, self.error = "idle", None
                    return await getattr(self.backend, operation)(*args)
            finally:
                self._requests.discard(task)
                self._mark_done_if_idle()

        self._done.clear()
        future = asyncio.run_coroutine_threadsafe(run(), self.loop)
        try:
            return future.result(timeout=45)
        except TimeoutError:
            future.cancel()
            raise RuntimeError("操作超时。请解锁 iPhone、检查连接后重试。") from None

    def set_location(self, lat: float, lon: float):
        """Store desired coordinate; applied by the mover on the open channel."""
        def _apply():
            # Once shutdown has been requested, ignore further movement: the UI
            # streams ~10 POSTs/second while the joystick is held, so one that
            # was already in flight when the window closed would otherwise land
            # here and clear _want_clear — cancelling the shutdown clear and
            # leaving the phone on the fake location.
            if self._stop.is_set():
                return
            self.target = (lat, lon)
            self._want_clear = False
            self._dirty.set()
        self.loop.call_soon_threadsafe(_apply)

    def clear(self):
        def _apply():
            self._want_clear = True
            self._dirty.set()
        self.loop.call_soon_threadsafe(_apply)

    def status(self):
        return {
            "state": self.state,
            "error": self.error,
            "device": self.device,
            "target": self.target,
            "applied": self.applied,
            "devmode": self.devmode,
            "platform": getattr(self.backend, "platform", "unknown"),
            "connection_pending": bool(self._pending_connections),
            **self.backend.status_extra(),
        }

    def shutdown(self, timeout: float = 8.0, clear_first: bool = True) -> bool:
        """Stop the session, requesting a location reset while its channel is open.

        Return True when teardown finishes and False on timeout. A device can
        reject the reset during teardown. The session records that error separately.
        """
        # Nothing running (or never started): there is nothing to release.
        self._closing = True
        if self._done.is_set() or not self._thread.is_alive():
            return True

        def _apply():
            if clear_first:
                self._want_clear = True
            self._stop.set()
            self._dirty.set()
            if self.state == "connecting" and self._session_task:
                self._session_task.cancel()
            for task in list(self._requests):
                task.cancel()

        try:
            self.loop.call_soon_threadsafe(_apply)
        except Exception:
            # The loop is already gone; nothing left to wait for.
            return True

        if not self._done.wait(timeout):
            log.warning("Worker shutdown timed out after %.1fs "
                        "(device may still be simulating).", timeout)
            return False
        return True

    # ---- the session (runs on the worker loop) ------------------------------
    async def _device_alive(self) -> bool:
        """Quick health check: is our device still present?"""
        try:
            return await self.backend.is_alive()
        except Exception:
            return False

    async def _session(self):
        try:
            async with self.backend.session() as sess:
                try:
                    await self._run_session(sess)
                finally:
                    # THE LAST-CHANCE CLEAR — this is the guarantee behind
                    # "closing the app restores your real GPS".
                    #
                    # _run_session() has SEVERAL exits: the `while` header
                    # re-check, a `break` on error, and two `return`s for a
                    # vanished device. Only one of them used to do the clear, so
                    # stopping the worker while the loop happened to be inside a
                    # health probe or an apply() skipped it entirely — and
                    # shutdown() still returned True, so the app logged "real GPS
                    # restored=True" with the phone still frozen at the fake
                    # coordinate. (Reproduced deterministically with a slow
                    # is_alive().)
                    #
                    # Doing it HERE, inside the `async with`, means every exit
                    # path runs it while the channel is still open — which iOS
                    # requires, since its DVT close() is a documented no-op.
                    if self._want_clear:
                        self._want_clear = False
                        try:
                            await sess.clear()
                            self.applied = None
                            self._clear_error = None
                            log.info("Cleared on shutdown (real GPS restored).")
                        except Exception as e:
                            self._clear_error = str(e)
                            log.exception("clear on shutdown failed")
        except Exception as e:
            self.state = "error"
            self.error = str(e)
            log.error("Session error: %s", e)
        finally:
            if self.state != "error":
                self.state = "idle"
            self.device = {}
            log.info("Session ended (state=%s).", self.state)
            # Release shutdown()'s waiter LAST: once this is set, the caller is
            # entitled to assume the device has been released and may start
            # tearing down the tunnel the session was talking through.
            # The task's done callback also accounts for queued connection changes.
            if self._session_task is not asyncio.current_task():
                self._mark_done_if_idle()

    async def _run_session(self, sess):
        """The mover loop. Runs inside _session()'s open channel."""
        self.device = self.backend.device_info()
        self.state = "connected"
        self.error = None
        log.info("Location channel open. Ready to spoof.")

        # If a clear was requested while we were (re)connecting — e.g. the
        # user hit "Reset real GPS" from an error state, which triggers a
        # reconnect — honour it right away so the button actually works.
        if self._want_clear:
            self._want_clear = False
            try:
                await sess.clear()
                self.applied = None
                self._clear_error = None
                log.info("Pending clear applied on connect (real GPS restored).")
            except Exception as e:
                self._clear_error = str(e)
                log.exception("pending clear failed")

        # Apply an initial target immediately if one is already queued.
        if self.target is not None:
            self._dirty.set()

        while not self._stop.is_set():
            # Wait for a new target, but wake up every ~3s to run a health
            # check so we notice the device being unplugged in real time.
            try:
                await asyncio.wait_for(self._dirty.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                # heartbeat: is the device still reachable?
                if not await self._device_alive():
                    self.state = "idle"
                    self.error = None
                    self.device = {}
                    log.info("Device disconnected. Back to idle.")
                    return
                continue
            self._dirty.clear()
            if self._stop.is_set():
                # The clear happens in _session()'s finally, which covers this
                # exit and every other one.
                break

            if self._want_clear:
                self._want_clear = False
                try:
                    await sess.clear()
                    self.applied = None
                    self._clear_error = None
                    log.info("Location simulation cleared (real GPS restored).")
                except Exception as e:
                    self._clear_error = str(e)
                    self.state = "error"
                    self.error = f"clear failed: {e}"
                    log.exception("clear failed")
                    break
                continue

            target = self.target
            if target is None:
                continue
            try:
                await sess.apply(float(target[0]), float(target[1]))
                self.applied = target
            except Exception as e:
                # A failed apply almost always means the device went away.
                if not await self._device_alive():
                    self.state = "idle"; self.error = None; self.device = {}
                    log.info("Device disconnected during set. Back to idle.")
                    return
                self.state = "error"
                self.error = "set failed"
                log.exception("set failed")
                break
