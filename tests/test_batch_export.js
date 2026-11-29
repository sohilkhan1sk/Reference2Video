import test from "node:test";
import assert from "node:assert/strict";
import "../static/batch_export.js";

const { runSequentialExports } = globalThis.Reference2VideoBatchExport;

test("runs both aspect ratios sequentially in the requested order", async () => {
  const events = [];
  let active = 0;
  const results = await runSequentialExports(["16:9", "9:16"], async aspect => {
    active += 1;
    assert.equal(active, 1, "exports must not overlap");
    events.push("start:" + aspect);
    await Promise.resolve();
    events.push("end:" + aspect);
    active -= 1;
    return true;
  });
  assert.deepEqual(events, ["start:16:9", "end:16:9", "start:9:16", "end:9:16"]);
  assert.deepEqual(results.map(item => [item.aspect, item.success]), [["16:9", true], ["9:16", true]]);
});

test("continues to the second format when the first export reports failure", async () => {
  const called = [];
  const results = await runSequentialExports(["16:9", "9:16"], async aspect => {
    called.push(aspect);
    return aspect !== "16:9";
  });
  assert.deepEqual(called, ["16:9", "9:16"]);
  assert.equal(results[0].success, false);
  assert.equal(results[1].success, true);
});

test("captures thrown errors and still attempts the remaining format", async () => {
  const called = [];
  const results = await runSequentialExports(["9:16", "16:9"], async aspect => {
    called.push(aspect);
    if (aspect === "9:16") throw new Error("FFmpeg unavailable");
    return true;
  });
  assert.deepEqual(called, ["9:16", "16:9"]);
  assert.equal(results[0].error, "FFmpeg unavailable");
  assert.equal(results[1].success, true);
});

test("rejects duplicate and unsupported aspect ratios before starting", async () => {
  let called = false;
  await assert.rejects(runSequentialExports(["16:9", "16:9"], async () => { called = true; }));
  await assert.rejects(runSequentialExports(["1:1"], async () => { called = true; }));
  assert.equal(called, false);
});

test("rejects empty batches and missing callbacks", async () => {
  await assert.rejects(runSequentialExports([], async () => true));
  await assert.rejects(runSequentialExports(["16:9"], null));
});
