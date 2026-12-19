// Python kernel for the Sandbox: Pyodide in a (module) web worker, so long runs don't freeze the page.
// Pyodide 314+ only supports module workers, hence `new Worker(..., {type: "module"})` in notebook.js.
// Messages in:  {type: "run", id, code, count} | {type: "file", name, bytes} | {type: "read", id, name}
// Messages out: {type: "status", state, text} | {type: "output", id, out} | {type: "done", id, ok}
//               | {type: "file-read", id, bytes} or {type: "file-read", id, error}
import { loadPyodide } from "https://cdn.jsdelivr.net/pyodide/v314.0.7/full/pyodide.mjs";

let currentId = null, runCell = null;
const status = (state, text) => postMessage({ type: "status", state, text });

const ready = (async () => {
  status("loading", "Loading Python…");
  const py = await loadPyodide();
  py.registerJsModule("sandbox_bridge", { emit: (json) => postMessage({ type: "output", id: currentId, out: JSON.parse(json) }) });
  status("loading", "Installing dpg and scikit-learn…");
  await py.loadPackage("micropip");
  await py.pyimport("micropip").install("dpg");
  // the page's helpers and the copilot's (revalidated: a cached copy older than the page's scripts would lack
  // helpers they call)
  for (const file of ["dpg_sandbox.py", "sandbox_files.py"]) {
    const res = await fetch(file, { cache: "no-cache" });
    if (!res.ok) throw new Error(`${file}: HTTP ${res.status}`);
    py.FS.writeFile(`/home/pyodide/${file}`, await res.text());
  }
  status("loading", "Importing libraries…");
  await py.runPythonAsync("import dpg_sandbox; dpg_sandbox._setup(); import dpg, sklearn");
  runCell = py.pyimport("dpg_sandbox").run_cell;
  const versions = py.runPython(
    "import sys, sklearn; from importlib.metadata import version; " +
    "f'Python {sys.version.split()[0]} · dpg {version(\"dpg\")} · scikit-learn {sklearn.__version__}'");
  status("ready", versions);
  return py;
})();
ready.catch((err) => status("error", `Python failed to start: ${err.message || err}`));

// Run messages one at a time, in order.
let queue = Promise.resolve();
self.onmessage = (event) => {
  const msg = event.data;
  queue = queue.then(() => handle(msg)).catch(() => {});
};

async function handle(msg) {
  const py = await ready;
  if (msg.type === "file") {
    py.FS.writeFile(`/home/pyodide/${msg.name}`, new Uint8Array(msg.bytes));
    postMessage({ type: "file-saved", name: msg.name });
    return;
  }
  if (msg.type === "read") { // a file Python wrote (e.g. a dataset the copilot prepared), for the page to keep
    try {
      const bytes = py.FS.readFile(`/home/pyodide/${msg.name}`);
      postMessage({ type: "file-read", id: msg.id, bytes }, [bytes.buffer]);
    } catch {
      postMessage({ type: "file-read", id: msg.id, error: `no file ${msg.name} in the working directory` });
    }
    return;
  }
  if (msg.type === "run") {
    currentId = msg.id;
    status("busy", "Running…");
    let ok = false;
    try {
      ok = await runCell(msg.code, msg.count);
    } catch (err) {
      postMessage({ type: "output", id: msg.id, out: { kind: "error", ename: "SandboxError", evalue: String(err.message || err), traceback: "" } });
    }
    postMessage({ type: "done", id: msg.id, ok });
    status("ready");
    currentId = null;
  }
}
