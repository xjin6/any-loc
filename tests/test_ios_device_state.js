"use strict";

const assert = require("node:assert/strict");
const state = require("../web/ios_device_state.js");

const phoneA = { id: "0000-AAAA", name: "Phone A", os_version: "18.0" };
const phoneB = { id: "0000-BBBB", name: "Phone B", os_version: "18.1" };
const activeA = state.fromStatus({
  state: "connected",
  transport: "wifi",
  connection: { transport: "wifi", device_id: phoneA.id },
  device: { ...phoneA, platform: "ios", model: "iPhone" },
});

assert.deepEqual(activeA, { transport: "wifi", device: phoneA });

let devices = state.mergeDiscovered([], activeA, "wifi");
assert.deepEqual(devices, [phoneA], "an empty scan must preserve the actual connected phone");
assert.equal(
  state.resolveSelection(devices, phoneB.id, activeA, "wifi"), phoneA.id,
  "a vanished pending choice must fall back to the actual connected phone",
);

devices = state.mergeDiscovered([phoneB], activeA, "wifi");
assert.deepEqual(devices, [phoneA, phoneB], "a scan containing B must keep connected A too");
assert.equal(
  state.resolveSelection(devices, phoneB.id, activeA, "wifi"), phoneB.id,
  "the user must remain free to select B without changing the active connection fact",
);

devices = state.mergeDiscovered([{ ...phoneA, name: "Fresh A" }, phoneB], activeA, "wifi");
assert.deepEqual(devices, [{ ...phoneA, name: "Fresh A" }, phoneB]);
assert.deepEqual(state.mergeDiscovered([phoneB], activeA, "usb"), [phoneB]);
assert.equal(state.fromStatus({ state: "idle", device: phoneA }), null);

console.log("iOS device state regression tests: PASS");
