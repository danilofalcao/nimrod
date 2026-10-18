// Nimrod context plugin for OpenCode 2 (installed by `nimrod install`).
//
// OpenCode 2 plugins default-export a definition with an `id` and a `setup`
// function; hooks are registered per domain on the plugin context. We register
// a single "context" hook, which runs right before an agent model request, and
// inject the Nimrod awareness notice into the system prompt once per session.
// (The brief itself is never injected -- the model fetches it through the MCP
// tools when it needs context. Capture of the session itself happens through
// the same hook script the other agents use.)
import { execFile } from "node:child_process";

const NIMROD_BIN = process.env.NIMROD_BIN || "__NIMROD_BIN__";
const injected = new Set();

function run(args, timeoutMs) {
  return new Promise((resolve) => {
    execFile(NIMROD_BIN, args, { timeout: timeoutMs, maxBuffer: 4 * 1024 * 1024 },
      (error, stdout) => resolve(error ? "" : String(stdout || "")));
  });
}

export default {
  id: "nimrod.context",
  async setup(ctx) {
    // ctx.location is the location this instance was loaded for, so
    // `project.directory` is the repository root (fallback: process.cwd()).
    const project =
      process.env.NIMROD_PROJECT ||
      ctx?.location?.project?.directory ||
      ctx?.location?.directory ||
      process.cwd();

    await ctx.session.hook("context", async (event) => {
      const sessionID = event?.sessionID;
      if (!sessionID || injected.has(sessionID)) return;
      injected.add(sessionID);

      const text = await run(
        ["hook", "session-start", "--agent", "opencode", "--project", project],
        20000,
      );
      const trimmed = text.trim();
      if (trimmed && Array.isArray(event?.system)) {
        event.system.push({ type: "text", text: trimmed });
      }
    });
  },
};
