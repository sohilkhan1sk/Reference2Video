(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  if (root) root.Reference2VideoBatchExport = api;
})(typeof window !== "undefined" ? window : globalThis, function () {
  "use strict";

  const ALLOWED_ASPECTS = new Set(["16:9", "9:16"]);

  async function runSequentialExports(aspects, runOne) {
    if (!Array.isArray(aspects) || aspects.length < 1 || aspects.length > 2) {
      throw new Error("Choose one or two export formats.");
    }
    if (typeof runOne !== "function") {
      throw new Error("A single-export callback is required.");
    }
    const seen = new Set();
    for (const aspect of aspects) {
      if (!ALLOWED_ASPECTS.has(aspect) || seen.has(aspect)) {
        throw new Error("Export formats must be unique 16:9 or 9:16 values.");
      }
      seen.add(aspect);
    }

    const results = [];
    for (const aspect of aspects) {
      try {
        const completed = await runOne(aspect);
        results.push({
          aspect,
          success: completed !== false,
          error: completed === false ? "The export did not complete." : null
        });
      } catch (error) {
        results.push({
          aspect,
          success: false,
          error: String(error && error.message ? error.message : error).slice(0, 500)
        });
      }
    }
    return results;
  }

  return { ALLOWED_ASPECTS, runSequentialExports };
});
