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
