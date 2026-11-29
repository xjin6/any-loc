"use strict";

// Keep the device reported by /api/status separate from the user's pending
// dropdown choice. A Wi-Fi scan may omit a phone while its active session is
// using the RemotePairing service.
const AnyLocIosDeviceState = (() => {
  function sameId(left, right) {
    return String(left || "").replaceAll("-", "").toLowerCase() ===
      String(right || "").replaceAll("-", "").toLowerCase();
  }

  function fromStatus(status) {
    const connection = status.connection || {};
    const raw = status.device || {};
    const transport = status.transport || connection.transport;
    const id = raw.id || connection.device_id;
    if (status.state !== "connected" || !["usb", "wifi"].includes(transport) || !id) return null;
    return {
      transport,
      device: {
        id,
        name: raw.name || raw.model || id,
        os_version: raw.os_version || "",
      },
    };
  }

  function mergeDiscovered(discovered, activeConnection, transport) {
    const devices = discovered.map((device) => ({ ...device }));
    if (!activeConnection || activeConnection.transport !== transport) return devices;

    const active = activeConnection.device;
    const index = devices.findIndex((device) => sameId(device.id, active.id));
    if (index >= 0) devices[index] = { ...active, ...devices[index] };
    else devices.unshift({ ...active });
    return devices;
  }

  function resolveSelection(devices, requestedId, activeConnection, transport) {
    const requested = devices.find((device) => sameId(device.id, requestedId));
    if (requested) return requested.id;
    if (activeConnection && activeConnection.transport === transport) {
      const active = devices.find((device) => sameId(device.id, activeConnection.device.id));
      if (active) return active.id;
    }
    return "";
  }

  return { fromStatus, mergeDiscovered, resolveSelection };
})();

if (typeof module !== "undefined") module.exports = AnyLocIosDeviceState;
