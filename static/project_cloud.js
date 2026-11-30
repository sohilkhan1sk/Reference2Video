(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  if (root) root.Reference2VideoProjectCloud = api;
})(typeof window !== "undefined" ? window : globalThis, function () {
  "use strict";

  function createClient(options) {
    const settings = options && typeof options === "object" ? options : {};
    const fetcher = settings.fetch || (typeof fetch === "function" ? fetch.bind(globalThis) : null);
    if (typeof fetcher !== "function" || typeof settings.getToken !== "function") {
      throw new Error("Cloud project client requires fetch and a getToken callback.");
    }

    function validId(id) {
      return typeof id === "string" && /^[A-Za-z0-9_-]{1,100}$/.test(id);
    }

    function headers() {
      const token = String(settings.getToken() || "").trim();
      if (!token) throw new Error("Enter the owner access token configured privately in Render. It is not saved by this page.");
      return { "Accept": "application/json", "X-Owner-Token": token };
    }

    async function request(method, path, body) {
      const requestHeaders = headers();
      const init = { method, headers: requestHeaders, cache: "no-store" };
      if (body !== undefined) {
        requestHeaders["Content-Type"] = "application/json";
        init.body = JSON.stringify(body);
      }
      const response = await fetcher(path, init);
      let data = {};
      try { data = await response.json(); }
      catch (_) { throw new Error("The cloud project server returned an invalid response."); }
      if (!response.ok) {
        const error = new Error(data.error || ("Cloud project request failed (HTTP " + response.status + ")."));
        error.status = response.status;
        error.code = data.code || "";
        throw error;
      }
      return data;
    }

    async function requestBlob(path) {
      const response = await fetcher(path, {
        method: "GET",
        headers: headers(),
        cache: "no-store"
      });
      if (!response.ok) {
        let data = {};
        try { data = await response.json(); } catch (_) {}
        const error = new Error(data.error || ("Cloud audio download failed (HTTP " + response.status + ")."));
        error.status = response.status;
        error.code = data.code || "";
        throw error;
      }
      return response.blob();
    }

    return {
      listProjects: function () {
        return request("GET", "/api/projects");
      },
      getProject: function (projectId) {
        if (!validId(projectId)) throw new Error("Choose a valid cloud project.");
        return request("GET", "/api/projects/" + encodeURIComponent(projectId));
      },
      saveProject: function (project, expectedRevision) {
        if (!project || !validId(project.project_id)) throw new Error("The project ID is invalid.");
        if (!Number.isInteger(expectedRevision) || expectedRevision < 0) {
          throw new Error("Expected project revision must be a non-negative integer.");
        }
        return request("PUT", "/api/projects/" + encodeURIComponent(project.project_id), {
          project,
          expected_revision: expectedRevision
        });
      },
      deleteProject: function (projectId, expectedRevision) {
        if (!validId(projectId)) throw new Error("Choose a valid cloud project.");
        if (!Number.isInteger(expectedRevision) || expectedRevision < 1) {
          throw new Error("Expected project revision must be a positive integer.");
        }
        return request("DELETE", "/api/projects/" + encodeURIComponent(projectId), {
          expected_revision: expectedRevision
        });
      },
      listAssets: function (projectId) {
        if (!validId(projectId)) throw new Error("Choose a valid cloud project.");
        return request("GET", "/api/projects/" + encodeURIComponent(projectId) + "/assets");
      },
      uploadAsset: async function (projectId, kind, slot, file) {
        if (!validId(projectId)) throw new Error("Choose a valid cloud project.");
        if (!file || typeof file.name !== "string" || !file.name) throw new Error("Choose an audio file to upload.");
        if (!["voiceover", "music", "sfx"].includes(kind)) throw new Error("Invalid audio asset type.");
        const form = new FormData();
        form.append("kind", kind);
        form.append("slot", String(slot));
        form.append("file", file, file.name);
        const response = await fetcher("/api/projects/" + encodeURIComponent(projectId) + "/assets", {
          method: "POST",
          headers: headers(),
          body: form,
          cache: "no-store"
        });
        let data = {};
        try { data = await response.json(); }
        catch (_) { throw new Error("The cloud asset server returned an invalid response."); }
        if (!response.ok) {
          const error = new Error(data.error || ("Cloud asset upload failed (HTTP " + response.status + ")."));
          error.status = response.status;
          error.code = data.code || "";
          throw error;
        }
        return data;
      },
      downloadAsset: function (projectId, assetId) {
        if (!validId(projectId) || !validId(assetId)) throw new Error("Choose a valid cloud audio asset.");
        return requestBlob("/api/projects/" + encodeURIComponent(projectId) + "/assets/" + encodeURIComponent(assetId) + "/file");
      },
      deleteAsset: function (projectId, assetId) {
        if (!validId(projectId) || !validId(assetId)) throw new Error("Choose a valid cloud audio asset.");
        return request("DELETE", "/api/projects/" + encodeURIComponent(projectId) + "/assets/" + encodeURIComponent(assetId));
      }
    };
  }

  return { createClient };
});
