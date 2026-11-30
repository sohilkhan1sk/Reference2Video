import test from "node:test";
import assert from "node:assert/strict";
import "../static/project_cloud.js";

const { createClient } = globalThis.Reference2VideoProjectCloud;

function response(status, body) {
  return { ok: status >= 200 && status < 300, status, json: async () => body };
}

test("list sends owner token without persisting it", async () => {
  let captured;
  const client = createClient({
    getToken: () => "owner-secret",
    fetch: async (url, options) => {
      captured = { url, options };
      return response(200, { projects: [], storage_backend: "postgres" });
    }
  });
  const data = await client.listProjects();
  assert.deepEqual(data.projects, []);
  assert.equal(captured.options.headers["X-Owner-Token"], "owner-secret");
  assert.equal(captured.options.cache, "no-store");
  assert.equal(captured.options.body, undefined);
});

test("missing owner token stops before network request", async () => {
  let called = false;
  const client = createClient({ getToken: () => "", fetch: async () => { called = true; return response(200, {}); } });
  await assert.rejects(client.listProjects(), /owner access token/i);
  assert.equal(called, false);
});

test("save sends project and expected revision", async () => {
  let captured;
  const project = { project_id: "r2v-1", name: "Test" };
  const client = createClient({
    getToken: () => "owner-secret",
    fetch: async (url, options) => {
      captured = { url, options };
      return response(201, { project_id: "r2v-1", revision: 1 });
    }
  });
  const result = await client.saveProject(project, 0);
  assert.equal(result.revision, 1);
  assert.equal(captured.options.method, "PUT");
  assert.deepEqual(JSON.parse(captured.options.body), { project, expected_revision: 0 });
});

test("revision conflict is surfaced with HTTP status", async () => {
  const client = createClient({
    getToken: () => "owner-secret",
    fetch: async () => response(409, { error: "Cloud project changed", code: "revision_conflict" })
  });
  await assert.rejects(client.saveProject({ project_id: "r2v-1" }, 2), error => {
    assert.equal(error.status, 409);
    assert.equal(error.code, "revision_conflict");
    return true;
  });
});

test("invalid project IDs are rejected before network request", async () => {
  let called = false;
  const client = createClient({ getToken: () => "owner-secret", fetch: async () => { called = true; return response(200, {}); } });
  assert.throws(() => client.getProject("../secret"), /valid cloud project/i);
  assert.equal(called, false);
});

test("delete uses revision-checked DELETE request", async () => {
  let captured;
  const client = createClient({
    getToken: () => "owner-secret",
    fetch: async (url, options) => {
      captured = { url, options };
      return response(200, { deleted: true });
    }
  });
  const result = await client.deleteProject("r2v-1", 3);
  assert.equal(result.deleted, true);
  assert.equal(captured.options.method, "DELETE");
  assert.deepEqual(JSON.parse(captured.options.body), { expected_revision: 3 });
});


test("uploads an audio asset as multipart without persisting the owner token", async () => {
  let captured;
  const blob = new Blob(["fake audio"], { type: "audio/mpeg" });
  Object.defineProperty(blob, "name", { value: "voice.mp3" });
  const client = createClient({
    getToken: () => "owner-secret",
    fetch: async (url, options) => {
      captured = { url, options };
      return response(201, { asset: { asset_id: "asset-1", file_name: "voice.mp3" } });
    }
  });
  const result = await client.uploadAsset("project-1", "voiceover", "main", blob);
  assert.equal(result.asset.asset_id, "asset-1");
  assert.equal(captured.options.method, "POST");
  assert.equal(captured.options.headers["X-Owner-Token"], "owner-secret");
  assert.equal(captured.options.headers["Content-Type"], undefined);
  assert.equal(captured.options.body instanceof FormData, true);
});

test("lists, downloads and deletes project audio assets with owner authorization", async () => {
  const calls = [];
  const client = createClient({
    getToken: () => "owner-secret",
    fetch: async (url, options) => {
      calls.push({ url, options });
      if (url.endsWith("/file")) {
        return { ok: true, status: 200, blob: async () => new Blob(["audio"], { type: "audio/wav" }) };
      }
      if (options.method === "DELETE") return response(200, { deleted: true });
      return response(200, { assets: [{ asset_id: "asset-1" }] });
    }
  });
  const listed = await client.listAssets("project-1");
  assert.equal(listed.assets.length, 1);
  const blob = await client.downloadAsset("project-1", "asset-1");
  assert.equal(await blob.text(), "audio");
  const deleted = await client.deleteAsset("project-1", "asset-1");
  assert.equal(deleted.deleted, true);
  assert.equal(calls.length, 3);
  assert.ok(calls.every(call => call.options.headers["X-Owner-Token"] === "owner-secret"));
});

test("rejects malformed project and asset IDs before upload or download", async () => {
  let called = false;
  const client = createClient({ getToken: () => "owner-secret", fetch: async () => { called = true; return response(200, {}); } });
  await assert.rejects(client.listAssets("../bad"), /valid cloud project/i);
  await assert.rejects(client.downloadAsset("project-1", "../asset"), /valid cloud audio asset/i);
  assert.equal(called, false);
});
