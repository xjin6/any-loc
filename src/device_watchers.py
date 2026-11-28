"""USB device setup and authorization watchers for the desktop app."""

import asyncio
import logging
import subprocess
import threading
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from backend import DeviceWorker


class AdbWatcher:
    """Report adb authorization changes and reconnect when a device appears."""

    def __init__(self, worker: "DeviceWorker"):
        self.worker = worker
        self._stop = threading.Event()

    def _set(self, state: str, msg: str = ""):
        self.worker.devmode = {"state": state, "msg": msg}

    def run_blocking(self):
        from android_backend import find_adb
        adb = find_adb()
        last_ready = None
        while not self._stop.is_set():
            state, serial = "adb_waiting", None
            try:
                out = subprocess.run([adb, "devices"], capture_output=True,
                                     timeout=15, text=True).stdout
                rows = []
                for line in out.splitlines()[1:]:
                    line = line.strip()
                    if "\t" in line:
                        s, st = line.split("\t", 1)
                        rows.append((s.strip(), st.strip()))
                ready = [s for s, st in rows if st == "device"]
                unauth = [s for s, st in rows if st == "unauthorized"]
                if ready:
                    state, serial = "adb_ready", ready[0]
                elif unauth:
                    state = "adb_unauthorized"
                else:
                    state = "adb_waiting"
            except Exception as e:
                state = "adb_error"
                self._set(state, str(e))
                time.sleep(2.0)
                continue

            self._set(state)
            # When a device becomes ready and the worker isn't connected, connect.
            if state == "adb_ready" and last_ready != serial:
                self.worker.connect()
            if state != "adb_ready":
                # device unplugged / de-authorized → drop back so it reconnects.
                last_ready = None
            else:
                last_ready = serial
            time.sleep(2.0)

    def stop(self):
        self._stop.set()


class DevModeWatcher:
    """Poll the selected USB device and report pairing and Developer Mode status.

    Reveal Developer Mode in Settings after pairing. Enabling it and restarting
    the phone remain explicit user actions.
    """

    def __init__(self, worker):
        self.worker = worker
        self.log = logging.getLogger("any-loc.devmode")
        self._loop = None
        self._task = None
        self._thread = threading.Thread(target=self._run, daemon=True, name="devmode-watch")
        self._stop = False           # set True to end the watch loop
        self._revealed = False       # have we already revealed the option?
        self._set("waiting", "等待设备… 请插上 iPhone 并解锁")

    def _set(self, state, msg):
        # state: waiting | trust | revealing | reveal_done | enabled | error
        if getattr(getattr(self.worker, "backend", None), "connection", {}).get("transport") == "wifi" and state != "idle":
            return
        try:
            self.worker.devmode = {"state": state, "msg": msg}
        except Exception:
            pass
        self.log.info("[devmode] %s: %s", state, msg)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop = True
        if self._loop is not None and self._task is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._task.cancel)

    def _run(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._task = self._loop.create_task(self._watch())
            self._loop.run_until_complete(self._task)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            self._set("error", f"检查开发者模式出错: {e}")
        finally:
            self._loop.close()

    async def _watch(self):
        from pymobiledevice3.lockdown import create_using_usbmux
        from pymobiledevice3.services.amfi import AmfiService
        from pymobiledevice3.usbmux import list_devices

        last_id = None
        while not self._stop:
            selection = dict(getattr(getattr(self.worker, "backend", None), "connection", {}))
            if selection.get("transport", "usb") != "usb":
                self._set("idle", "")
                await asyncio.sleep(2)
                continue
            try:
                devs = [d for d in await asyncio.wait_for(list_devices(), 5)
                        if d.connection_type == "USB"]
            except Exception:
                devs = []
            selected_id = selection.get("device_id")
            if selected_id:
                devs = [d for d in devs if d.serial == selected_id]
            if len(devs) != 1:
                self._revealed = False
                self._set("idle" if devs else "waiting",
                          "请选择要连接的 iPhone。" if devs else "请用数据线连接 iPhone 并解锁。")
                await asyncio.sleep(2)
                continue
            serial = devs[0].serial
            if serial != last_id:
                self._revealed = False
                last_id = serial
            lockdown = None
            try:
                lockdown = await asyncio.wait_for(
                    create_using_usbmux(serial=serial, connection_type="USB",
                                        autopair=True, pair_timeout=8), 12)
                # A mode/device change during the handshake must not update the new UI.
                if selection != dict(getattr(getattr(self.worker, "backend", None), "connection", {})):
                    continue
                if await asyncio.wait_for(lockdown.get_developer_mode_status(), 5):
                    self._set("enabled", "开发者模式已开启 ✓ 可以连接了")
                    self._revealed = False
                else:
                    if not self._revealed:
                        self._set("revealing", "正在显示「开发者模式」设置…")
                        async with AmfiService(lockdown) as amfi:
                            await asyncio.wait_for(amfi.reveal_developer_mode_option_in_ui(), 5)
                        self._revealed = True
                    self._set("reveal_done", "请在 iPhone 的设置 > 隐私与安全性中打开开发者模式。")
            except Exception as e:
                self.log.debug("Developer-mode check: %s", e)
                self._set("trust", "请解锁 iPhone，信任这台电脑后重试。")
            finally:
                if lockdown is not None:
                    try:
                        await asyncio.wait_for(lockdown.close(), 3)
                    except Exception:
                        pass
            await asyncio.sleep(3)
