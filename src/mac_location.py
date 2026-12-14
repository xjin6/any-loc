#!/usr/bin/env python3
"""The Mac's own location, via CoreLocation.

AnyLoc can WRITE a location to the phone over DVT but can never READ the phone's
real one, so "show me where I actually am" needs a second source. The Mac sits
in the same room, and macOS exposes CoreLocation to ordinary processes once
location services are authorised for the responsible app.

Everything here is lazy and defensive: without the pyobjc binding, without
authorisation, or with location services off, ``current_location()`` simply
returns None and the caller falls back to whatever it had.
"""
from __future__ import annotations

import logging
import threading
import time

log = logging.getLogger("any-loc")

# A fix stays useful for a while: /api/reallocation is hit at startup and on
# every Reset press, and each miss costs a couple of seconds of run loop.
_MAX_AGE = 60.0

_LOCK = threading.Lock()          # guards the cache
_LOOKUP_LOCK = threading.Lock()   # serialises the (single) in-flight lookup
_CACHE = {"loc": None, "at": 0.0}


def available() -> bool:
    """True when the CoreLocation binding is importable on this machine."""
    try:
        import CoreLocation  # noqa: F401
        return True
    except Exception:
        return False


def current_location(timeout: float = 4.0, max_age: float = _MAX_AGE):
    """Return {'lat', 'lon', 'accuracy'} for this Mac, or None.

    Never raises and never blocks for longer than ``timeout`` seconds.
    """
    with _LOCK:
        cached = _CACHE["loc"]
        if cached is not None and (time.time() - _CACHE["at"]) <= max_age:
            return dict(cached)

    with _LOOKUP_LOCK:
        # Another request may have refreshed the cache while we waited.
        with _LOCK:
            cached = _CACHE["loc"]
            if cached is not None and (time.time() - _CACHE["at"]) <= max_age:
                return dict(cached)
        loc = _lookup(timeout)
        if loc is not None:
            with _LOCK:
                _CACHE["loc"] = dict(loc)
                _CACHE["at"] = time.time()
            log.info("Mac CoreLocation: %.5f, %.5f (±%.0fm)",
                     loc["lat"], loc["lon"], loc.get("accuracy") or 0.0)
        return loc


def _lookup(timeout: float):
    try:
        from Foundation import NSDate, NSObject, NSRunLoop
        import CoreLocation as CL
    except Exception as e:                      # no pyobjc binding here
        log.debug("CoreLocation unavailable: %s: %s", type(e).__name__, e)
        return None

    box = {}
    done = threading.Event()

    # A delegate class per call is fine: pyobjc registers it under a generated
    # name, and _LOOKUP_LOCK guarantees only one lives at a time.
    class _Delegate(NSObject):
        def locationManager_didUpdateLocations_(self, _mgr, locations):
            if locations:
                box["loc"] = locations[-1]
                done.set()

        def locationManager_didFailWithError_(self, _mgr, error):
            box["err"] = error
            done.set()

    manager = None
    try:
        manager = CL.CLLocationManager.alloc().init()
        delegate = _Delegate.alloc().init()      # keep it referenced while we spin
        manager.setDelegate_(delegate)

        status = manager.authorizationStatus()
        if status in (0, 1, 2):                  # not determined / restricted / denied
            manager.requestWhenInUseAuthorization()

        started = False
        deadline = time.time() + timeout
        while time.time() < deadline and not done.is_set():
            NSRunLoop.currentRunLoop().runMode_beforeDate_(
                "kCFRunLoopDefaultMode", NSDate.dateWithTimeIntervalSinceNow_(0.1))
            if not started and manager.authorizationStatus() in (3, 4):   # always / when-in-use
                manager.startUpdatingLocation()
                started = True
        if not started:
            log.debug("CoreLocation not authorised (status=%s); no Mac position.",
                      manager.authorizationStatus())
    except Exception as e:
        log.debug("CoreLocation lookup failed: %s: %s", type(e).__name__, e)
        return None
    finally:
        try:
            if manager is not None:
                manager.stopUpdatingLocation()
        except Exception:
            pass

    loc = box.get("loc")
    if loc is None:
        log.debug("CoreLocation returned no fix (err=%s)", box.get("err"))
        return None
    coord = loc.coordinate()
    lat, lon = float(coord.latitude), float(coord.longitude)
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0) or (lat == 0.0 and lon == 0.0):
        return None
    return {"lat": lat, "lon": lon, "accuracy": float(loc.horizontalAccuracy())}
