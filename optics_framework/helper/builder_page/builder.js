// The Optics test builder: point at the live screen, pick an element, see its measured locators, add steps, run
// them one at a time, and add them to the project's own files. It talks only to the server that sent it, through
// the same public endpoints any client uses. The project stays on this machine: the browser reads and writes it.

const $ = (id) => document.getElementById(id);
const PROJECT_FILE = /\.(csv|ya?ml)$/i;
const ELEMENT_NAME = /[^a-z0-9]+/g;

const state = {
  dir: null,            // the project folder's handle
  files: new Map(),     // project file name -> {handle, text}: the text exactly as read, BOM included
  project: null,        // the project as the runner reads it (from POST /v1/project/edits)
  session: null,
  stream: null,
  rows: [],
  picked: null,         // {row, reply}: the selected element and its measured locators
  measuring: 0,
  keywords: [],
  params: {element: [], typed_value: {}, hidden: []},
  steps: [],
  nextStep: 1,
  secrets: new Map(),   // step id -> a secret value typed while building; kept in memory only, never sent to a file
  preview: null,
};

function say(message, error = false) {
  const status = $("status");
  status.textContent = message;
  status.classList.toggle("error", error);
}

async function api(method, path, body) {
  const reply = await fetch(path, {
    method,
    headers: body === undefined ? {} : {"Content-Type": "application/json"},
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const text = await reply.text();
  const data = text ? JSON.parse(text) : null;
  if (!reply.ok) {
    const error = new Error(describe(data?.detail ?? data) || `${method} ${path}: ${reply.status}`);
    error.status = reply.status;
    error.detail = data?.detail;
    throw error;
  }
  return data;
}

function describe(detail) {
  if (!detail) return "";
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) return detail.map((item) => item.msg ?? JSON.stringify(item)).join("; ");
  const parts = [detail.code, detail.message, detail.hint].filter(Boolean);
  return parts.length ? parts.join(": ") : JSON.stringify(detail);
}

function guarded(work) {
  return async (event) => {
    event?.preventDefault?.();
    try {
      await work(event);
    } catch (error) {
      say(error.message, true);
    }
  };
}

// ---- Project files ---------------------------------------------------------------------------------------------

async function readText(handle) {
  const bytes = await (await handle.getFile()).arrayBuffer();
  // ignoreBOM keeps a BOM in the text, so the edit keeps it; fatal refuses a file that is not UTF-8.
  return new TextDecoder("utf-8", {fatal: true, ignoreBOM: true}).decode(bytes);
}

async function readTree(dir, prefix, files, skipped) {
  for await (const [name, handle] of dir.entries()) {
    const path = prefix + name;
    if (handle.kind === "directory") {
      await readTree(handle, `${path}/`, files, skipped);
    } else if (PROJECT_FILE.test(name)) {
      try {
        files.set(path, {handle, text: await readText(handle)});
      } catch {
        skipped.push(path);
      }
    }
  }
}

function texts() {
  return Object.fromEntries([...state.files].map(([name, file]) => [name, file.text]));
}

async function openProject() {
  state.dir = await window.showDirectoryPicker({mode: "readwrite"});
  const files = new Map();
  const skipped = [];
  await readTree(state.dir, "", files, skipped);
  state.files = files;
  await loadProject();
  const folder = state.dir.name || "the project folder";
  $("project-name").textContent = `${folder}: ${files.size} project files`;
  say(skipped.length ? `Not UTF-8, so left alone: ${skipped.join(", ")}` : `Opened ${folder}`, skipped.length > 0);
}

async function loadProject() {
  const reply = await api("POST", "/v1/project/edits", {files: texts(), changes: []});
  state.project = reply.project;
  if (Object.keys(reply.sources).length && !$("sources").value.trim()) {
    $("sources").value = JSON.stringify(reply.sources, null, 2);
  }
  fillList("modules", Object.keys(state.project.modules));
  fillList("test-cases", Object.keys(state.project.test_cases));
  renderFileChoices();
}

function fillList(id, names) {
  $(id).replaceChildren(...names.map((name) => Object.assign(document.createElement("option"), {value: name})));
}

function filesOf(kind) {
  return Object.entries(state.project?.files ?? {}).filter(([, kinds]) => kinds.includes(kind)).map(([name]) => name);
}

function renderFileChoices() {
  const box = $("file-choices");
  box.replaceChildren();
  for (const [kind, label] of [["modules", "Module file"], ["elements", "Elements file"], ["test_cases", "Test cases file"]]) {
    const id = `file-${kind}`;
    const field = Object.assign(document.createElement("label"), {htmlFor: id, textContent: `${label} (a new name or an existing file)`});
    const input = Object.assign(document.createElement("input"), {id, spellcheck: false});
    const list = Object.assign(document.createElement("datalist"), {id: `${id}-list`});
    const known = filesOf(kind);
    list.replaceChildren(...known.map((name) => Object.assign(document.createElement("option"), {value: name})));
    input.setAttribute("list", list.id);
    if (known.length === 1) input.value = known[0];
    box.append(field, input, list);
  }
}

// ---- Session and screen ----------------------------------------------------------------------------------------

async function startSession() {
  const text = $("sources").value.trim();
  if (!text) throw new Error("Give the session's sources, or open a project whose config.yaml has them");
  const sources = JSON.parse(text);
  const csv = state.project ? {modules_csv: state.project.modules_csv, elements_csv: state.project.elements_csv} : {};
  const reply = await api("POST", "/v1/sessions/start", {...sources, ...csv});
  $("session-id").value = reply.session_id;
  await attach(reply.session_id);
}

async function attach(id) {
  if (!id) throw new Error("Give a session id");
  state.stream?.close();
  state.session = id;
  $("stop").disabled = false;
  await syncSession();
  const stream = new EventSource(`/v1/sessions/${encodeURIComponent(id)}/workspace/stream`);
  stream.onmessage = (event) => {
    const data = JSON.parse(event.data);
    if (data.type === "error") say(data.message, true);
    if ("screenshot" in data) showScreen(data);
  };
  stream.onerror = () => {
    if (stream.readyState === EventSource.CLOSED && state.stream === stream) {
      say(`The screen of session ${id} stopped coming: the session ended or the server restarted. Start or pick a session; your steps are kept.`, true);
      state.session = null;
      $("stop").disabled = true;
    }
  };
  state.stream = stream;
  say(`Using session ${id}`);
}

async function stopSession() {
  const id = state.session;
  state.stream?.close();
  state.session = null;
  $("stop").disabled = true;
  await api("DELETE", `/v1/sessions/${encodeURIComponent(id)}/stop`);
  say(`Stopped session ${id}`);
}

function showScreen(data) {
  const shot = $("shot");
  if (data.screenshot) {
    shot.src = `data:image/png;base64,${data.screenshot}`;
    shot.hidden = false;
    $("no-screen").hidden = true;
  }
  state.rows = data.elements ?? [];
  shot.decode().then(drawRows, drawRows);
}

function rowLabel(row) {
  const extra = row.extra ?? {};
  const name = (row.text ?? "").trim() || extra.placeholder || extra["aria-label"] || extra.name || extra.id || "";
  return `${extra.tag ?? row.class ?? "element"}${name ? ` "${name}"` : ""}`;
}

function rowKey(row) {
  return `${row.loc ?? ""}\u0000${row.xpath ?? ""}`;
}

function drawRows() {
  const shot = $("shot");
  const width = shot.naturalWidth || 1;
  const height = shot.naturalHeight || 1;
  const picked = state.picked && rowKey(state.picked.row);
  $("boxes").replaceChildren(...state.rows.map((row, index) => {
    const {x1, y1, x2, y2} = row.bounds;
    const box = document.createElement("div");
    Object.assign(box.style, {
      left: `${(100 * x1) / width}%`, top: `${(100 * y1) / height}%`,
      width: `${(100 * (x2 - x1)) / width}%`, height: `${(100 * (y2 - y1)) / height}%`,
    });
    box.dataset.index = index;
    box.classList.toggle("picked", rowKey(row) === picked);
    return box;
  }));
  const list = $("elements");
  list.replaceChildren(...state.rows.map((row, index) => {
    const item = document.createElement("li");
    item.id = `row-${index}`;
    item.setAttribute("role", "option");
    item.setAttribute("aria-selected", String(rowKey(row) === picked));
    item.textContent = rowLabel(row);
    item.title = row.loc ?? row.xpath ?? "";
    item.addEventListener("click", guarded(() => pick(index)));
    return item;
  }));
}

function rowAt(event) {
  const shot = $("shot");
  const x = (event.offsetX * shot.naturalWidth) / shot.clientWidth;
  const y = (event.offsetY * shot.naturalHeight) / shot.clientHeight;
  let best = -1;
  let bestArea = Infinity;
  state.rows.forEach(({bounds: {x1, y1, x2, y2}}, index) => {
    const area = (x2 - x1) * (y2 - y1);
    if (x >= x1 && x <= x2 && y >= y1 && y <= y2 && area < bestArea) {
      best = index;
      bestArea = area;
    }
  });
  return best;
}

function hover(event) {
  const index = rowAt(event);
  for (const box of $("boxes").children) box.classList.toggle("hover", Number(box.dataset.index) === index);
}

// ---- Picking and measured locators -----------------------------------------------------------------------------

async function pick(index) {
  const row = state.rows[index];
  if (!row) return;
  if (!state.session) throw new Error("Start or pick a session first");
  const locator = row.loc ?? row.xpath;
  const ticket = ++state.measuring;
  state.picked = {row, reply: null};
  drawRows();
  setActive(index);
  $("candidates").tBodies[0].replaceChildren();  // the last element's locators are not this one's
  $("candidates-note").textContent = `Measuring the locators of ${rowLabel(row)}...`;
  const reply = await api("POST", `/v1/sessions/${encodeURIComponent(state.session)}/locators`, {locator});
  if (ticket !== state.measuring) return;  // a later pick won
  state.picked.reply = reply;
  renderCandidates(reply);
  $("element-name").value = elementName(reply);
  renderParams();
}

function renderCandidates(reply) {
  const body = $("candidates").tBodies[0];
  body.replaceChildren(...reply.order.map((index, rank) => {
    const candidate = reply.candidates[index];
    const row = document.createElement("tr");
    const use = Object.assign(document.createElement("input"), {type: "checkbox", checked: rank === 0, value: candidate.locator});
    use.setAttribute("aria-label", `Save ${candidate.locator}`);
    use.addEventListener("change", () => { $("element-name").value = elementName(reply); renderParams(); });
    const looks = document.createElement("td");
    for (const result of candidate.results) {
      const span = document.createElement("span");
      span.className = `found-${result.found}`;
      const count = result.count === null ? "?" : `${result.count}x`;
      span.textContent = `${result.look}: ${result.found === "not_checked" ? `not checked (${result.why})` : `${count} ${result.found}`}`;
      looks.append(span, document.createElement("br"));
    }
    row.append(
      cell(use),
      cell(Object.assign(document.createElement("code"), {textContent: candidate.locator})),
      cell(document.createTextNode([candidate.kind, ...(candidate.flags ?? [])].join(", "))),
      cell(document.createTextNode(candidate.checked ? `${candidate.survived} of ${candidate.checked}` : "not checked")),
      looks,
    );
    return row;
  }));
  $("candidates").hidden = false;
  const lost = reply.looks.filter((look) => !look.ran).map((look) => `${look.name}: ${look.why}`);
  $("candidates-note").textContent = [reply.tie_break && `Order: held on most looks first; ties by ${reply.tie_break}.`, ...lost].filter(Boolean).join(" ");
}

function cell(child) {
  const td = document.createElement("td");
  td.append(child);
  return td;
}

function chosenLocators() {
  return [...$("candidates").querySelectorAll("input:checked")].map((box) => box.value);
}

function pendingElements() {
  const pending = new Map();
  for (const step of state.steps) if (step.element && !step.saved) pending.set(step.element.name, step.element.locators);
  return pending;
}

function elementName(reply) {
  const locators = chosenLocators();
  const known = {...(state.project?.elements ?? {}), ...Object.fromEntries(pendingElements())};
  const same = Object.entries(known).find(([, values]) => values.join("\n") === locators.join("\n"));
  if (same) return same[0];
  // A secret field's label is withheld, so its name comes from the value its locator matches on, such as password.
  const quoted = [...(locators[0] ?? "").matchAll(/["']([^"']+)["']/g)].at(-1)?.[1];
  const label = reply.target.secret ? quoted : reply.target.label || quoted;
  const stem = (`${label || reply.target.cls || "element"}`).toLowerCase().replace(ELEMENT_NAME, "_").replace(/^_+|_+$/g, "").slice(0, 40) || "element";
  let name = stem;
  for (let n = 2; name in known; n += 1) name = `${stem}_${n}`;
  return name;
}

// ---- Keyboard: the element list is a listbox, the accessible way to pick without the image -----------------------

function setActive(index) {
  const list = $("elements");
  for (const item of list.children) item.classList.toggle("active", item.id === `row-${index}`);
  if (index >= 0 && list.children[index]) {
    list.setAttribute("aria-activedescendant", `row-${index}`);
    list.children[index].scrollIntoView({block: "nearest"});
  }
}

function listKeys(event) {
  const list = $("elements");
  const current = Number((list.getAttribute("aria-activedescendant") ?? "row--1").slice(4));
  const last = state.rows.length - 1;
  const moves = {ArrowDown: Math.min(current + 1, last), ArrowUp: Math.max(current - 1, 0), Home: 0, End: last};
  if (event.key in moves) {
    event.preventDefault();
    setActive(moves[event.key]);
  } else if ((event.key === "Enter" || event.key === " ") && current >= 0) {
    event.preventDefault();
    guarded(() => pick(current))();
  }
}

// ---- Steps -----------------------------------------------------------------------------------------------------

function keywordInfo() {
  return state.keywords.find((info) => info.keyword_slug === $("keyword").value);
}

function typedParam(info) {
  return info && state.params.typed_value[info.keyword_slug];
}

function renderParams() {
  const info = keywordInfo();
  const shown = $("params");
  const hidden = $("hidden-params");
  // What was typed stays when the form is drawn again for another element; element params take the new one.
  const typed = new Map([...$("step-form").querySelectorAll("#params input, #hidden-params input")]
    .map((input) => [input.id, input.type === "checkbox" ? input.checked : input.value]));
  shown.replaceChildren();
  hidden.replaceChildren();
  if (!info) return;
  const name = $("element-name").value.trim();
  const secret = Boolean(state.picked?.reply?.target.secret);
  for (const param of info.parameters) {
    const id = `param-${param.name}`;
    const label = Object.assign(document.createElement("label"), {htmlFor: id, textContent: param.required ? `${param.name} (required)` : param.name});
    const input = Object.assign(document.createElement("input"), {id, name: param.name, spellcheck: false});
    if (param.default !== null && param.default !== undefined) input.placeholder = `default ${param.default}`;
    if (state.params.element.includes(param.name) && name && state.picked) input.value = `\${${name}}`;
    else if (typed.has(id)) input.value = typed.get(id);
    const target = state.params.hidden.includes(param.name) ? hidden : shown;
    target.append(label, input);
    if (param.name === typedParam(info)) target.append(...secretFields(param.name, input, secret, typed));
  }
}

function secretFields(name, input, secret, typed) {
  // A secret value runs as typed but is never saved: the saved test reads it from an environment variable.
  const box = Object.assign(document.createElement("input"), {type: "checkbox", id: `secret-${name}`, checked: secret});
  const boxLabel = Object.assign(document.createElement("label"), {htmlFor: box.id, textContent: ` ${name} is secret: never save it`});
  boxLabel.prepend(box);
  if (!secret && typed.has(box.id)) box.checked = typed.get(box.id);
  const env = Object.assign(document.createElement("input"), {id: `env-${name}`, name: `env:${name}`, pattern: "[A-Za-z_][A-Za-z0-9_]*", spellcheck: false});
  env.value = typed.get(env.id) ?? "";
  const envLabel = Object.assign(document.createElement("label"), {htmlFor: env.id, textContent: `Environment variable the saved test reads ${name} from`});
  const apply = () => {
    input.type = box.checked ? "password" : "text";
    input.autocomplete = box.checked ? "off" : "on";
    env.required = box.checked;
    envLabel.hidden = env.hidden = !box.checked;
  };
  box.addEventListener("change", apply);
  apply();
  return [boxLabel, envLabel, env];
}

function stepCall(step) {
  const shown = Object.entries(step.params).map(([name, value]) => `${name}=${value}`);
  if (step.secret) shown.push(`${step.secret.param}=****`);
  return [step.keyword, ...shown].join("  ");
}

async function addStep(event) {
  const form = $("step-form");
  if (!form.reportValidity()) return;
  const info = keywordInfo();
  const params = {};
  let secret = null;
  for (const input of form.querySelectorAll("#params input[name], #hidden-params input[name]")) {
    const value = input.value;
    if (input.name.startsWith("env:") || value === "") continue;  // a param left empty keeps its default
    if (input.type === "password") {
      secret = {param: input.name, env: form.querySelector(`[name="env:${input.name}"]`).value};
    } else {
      params[input.name] = value;
    }
  }
  const name = $("element-name").value.trim();
  const usesPicked = state.picked && Object.values(params).includes(`\${${name}}`);
  const locators = chosenLocators();
  if (usesPicked && !locators.length) throw new Error("Tick at least one locator for the element");
  const known = state.project?.elements?.[name];
  const step = {
    id: state.nextStep++, keyword: info.keyword, params, secret, saved: false, status: "", message: "",
    element: usesPicked && !(known && known.join("\n") === locators.join("\n")) ? {name, locators} : null,
  };
  if (known && step.element) throw new Error(`The project already has an element ${name} with other locators; give this one another name`);
  if (secret) {
    const typed = form.querySelector(`[name="${secret.param}"]`);
    state.secrets.set(step.id, typed.value);
    typed.value = "";
  }
  state.steps.push(step);
  renderSteps();
  if (event.submitter?.name === "run") await runStep(step);
}

async function syncSession() {
  if (!state.session || !state.project) return;
  const changes = [...pendingElements()].map(([name, locators]) => ({add: "element", name, locators, file: elementsFile()}));
  const {project} = await api("POST", "/v1/project/edits", {files: texts(), changes});
  await api("PUT", `/v1/sessions/${encodeURIComponent(state.session)}/modules`,
            {modules_csv: project.modules_csv, elements_csv: project.elements_csv});
}

function elementsFile() {
  return $("file-elements")?.value.trim() || filesOf("elements")[0] || "test_data/elements.csv";
}

async function runStep(step) {
  if (!state.session) throw new Error("Start or pick a session first");
  const params = {...step.params};
  if (step.secret) {
    const typed = state.secrets.get(step.id);
    if (!typed) throw new Error("The secret typed for this step is gone (the page reloaded); add the step again");
    params[step.secret.param] = `@:${typed}`;  // masked in the server's logs
  }
  step.status = "running";
  step.message = "";
  renderSteps();
  try {
    await syncSession();
    const reply = await api("POST", `/v1/sessions/${encodeURIComponent(state.session)}/action`, {mode: "keyword", keyword: step.keyword, params});
    step.status = "pass";
    step.message = reply.data?.result !== undefined && reply.data.result !== null ? `Passed: ${JSON.stringify(reply.data.result)}` : "Passed";
  } catch (error) {
    step.status = "fail";
    step.message = error.message;
  }
  renderSteps();
  say(`Step ${state.steps.indexOf(step) + 1} ${step.keyword}: ${step.message}`, step.status === "fail");
}

function renderSteps() {
  $("steps").replaceChildren(...state.steps.map((step, index) => {
    const item = document.createElement("li");
    item.className = [step.status, step.saved ? "saved" : ""].join(" ").trim();
    const call = Object.assign(document.createElement("span"), {className: "call", textContent: stepCall(step)});
    const result = Object.assign(document.createElement("span"), {className: "result", textContent: step.saved ? `Saved. ${step.message}` : step.message});
    const actions = document.createElement("div");
    actions.className = "bar";
    actions.append(button(`Run step ${index + 1}`, "Run", guarded(() => runStep(step))));
    if (!step.saved) {
      actions.append(
        button(`Move step ${index + 1} up`, "Up", () => move(index, -1), index === 0),
        button(`Move step ${index + 1} down`, "Down", () => move(index, 1), index === state.steps.length - 1),
        button(`Remove step ${index + 1}`, "Remove", () => { state.steps.splice(index, 1); state.secrets.delete(step.id); renderSteps(); }),
      );
    }
    item.append(call, result, actions);
    return item;
  }));
  state.preview = null;
  $("save").disabled = true;
}

function button(label, text, onClick, disabled = false) {
  const element = Object.assign(document.createElement("button"), {type: "button", textContent: text, disabled});
  element.setAttribute("aria-label", label);
  element.addEventListener("click", onClick);
  return element;
}

function move(index, by) {
  const [step] = state.steps.splice(index, 1);
  state.steps.splice(index + by, 0, step);
  renderSteps();
}

// ---- Save ------------------------------------------------------------------------------------------------------

function changes() {
  const module = $("module").value.trim();
  const unsaved = state.steps.filter((step) => !step.saved);
  if (!module) throw new Error("Name the module the steps go into");
  if (!unsaved.length) throw new Error("There are no unsaved steps");
  const file = (kind) => $(`file-${kind}`)?.value.trim() || undefined;
  const list = [...pendingElements()].map(([name, locators]) => ({add: "element", name, locators, file: file("elements")}));
  list.push({add: "steps", module, file: file("modules"), steps: unsaved.map((step) => ({
    keyword: step.keyword, params: step.params, secrets: step.secret ? {[step.secret.param]: step.secret.env} : {},
  }))});
  const testCase = $("test-case").value.trim();
  if (testCase) list.push({add: "test_step", test_case: testCase, module, file: file("test_cases")});
  return list;
}

async function preview() {
  if (!state.dir) throw new Error("Open the project folder first");
  const asked = changes();
  const reply = await api("POST", "/v1/project/edits", {files: texts(), changes: asked});
  state.preview = {files: reply.files, project: reply.project, steps: state.steps.filter((step) => !step.saved)};
  const out = $("preview-out");
  out.replaceChildren(...Object.entries(reply.files).map(([name, text]) => {
    const block = document.createElement("pre");
    block.append(Object.assign(document.createElement("strong"), {textContent: `${name}${state.files.has(name) ? "" : " (new file)"}\n`}));
    for (const line of addedLines(state.files.get(name)?.text ?? "", text)) {
      block.append(Object.assign(document.createElement("ins"), {textContent: `+ ${line}`}));
    }
    return block;
  }));
  $("save").disabled = false;
  say(`${Object.keys(reply.files).length} files would change; only the lines marked + are added. Write them, or change the steps.`);
}

function addedLines(before, after) {
  // The edit only inserts lines, so one pass in order finds them.
  const old = before.split(/\r\n|\n|\r/);
  const lines = after.split(/\r\n|\n|\r/);
  let i = 0;
  return lines.filter((line) => {
    if (i < old.length && old[i] === line) {
      i += 1;
      return false;
    }
    return true;
  });
}

async function fileHandle(name, create) {
  const parts = name.split("/");
  let dir = state.dir;
  for (const part of parts.slice(0, -1)) dir = await dir.getDirectoryHandle(part, {create});
  return dir.getFileHandle(parts.at(-1), {create});
}

async function save() {
  const planned = state.preview;
  if (!planned) throw new Error("Preview the changes first");
  // One save at a time across this browser's tabs; each file is read again so an edit made since it was opened,
  // here or in an editor, is never written over.
  await navigator.locks.request(`optics-builder:${state.dir.name}`, async () => {
    const stale = [];
    for (const name of Object.keys(planned.files)) {
      const known = state.files.get(name);
      let now = null;
      try {
        now = await readText(known?.handle ?? await fileHandle(name, false));
      } catch (error) {
        if (error.name !== "NotFoundError") throw error;
      }
      if ((known ? known.text : null) !== now) stale.push(name);
    }
    if (stale.length) {
      throw new Error(`Changed on disk since the project was opened: ${stale.join(", ")}. Nothing was written; open the project again and save.`);
    }
    for (const [name, text] of Object.entries(planned.files)) {
      const handle = state.files.get(name)?.handle ?? await fileHandle(name, true);
      const writable = await handle.createWritable();
      await writable.write(text);
      await writable.close();
      state.files.set(name, {handle, text});
    }
  });
  for (const step of planned.steps) {
    step.saved = true;
    state.secrets.delete(step.id);
  }
  state.project = planned.project;
  fillList("modules", Object.keys(state.project.modules));
  fillList("test-cases", Object.keys(state.project.test_cases));
  renderSteps();
  $("preview-out").replaceChildren();
  say(`Wrote ${Object.keys(planned.files).join(", ")}`);
}

// ---- Start -----------------------------------------------------------------------------------------------------

async function start() {
  if (!window.showDirectoryPicker) {
    $("open-project").disabled = true;
    $("project-name").textContent = "Saving to project files needs Chrome or Edge (the File System Access API); you can still pick, run and see locators.";
  }
  const [keywords, params] = await Promise.all([api("GET", "/v1/keywords"), api("GET", "/v1/builder/params")]);
  state.keywords = keywords;
  state.params = params;
  $("keyword").replaceChildren(...keywords.map((info) => Object.assign(document.createElement("option"), {value: info.keyword_slug, textContent: info.keyword})));
  renderParams();
  $("open-project").addEventListener("click", guarded(openProject));
  $("start").addEventListener("click", guarded(startSession));
  $("attach").addEventListener("click", guarded(() => attach($("session-id").value.trim())));
  $("stop").addEventListener("click", guarded(stopSession));
  $("shot").addEventListener("click", guarded((event) => pick(rowAt(event))));
  $("shot").addEventListener("mousemove", hover);
  $("elements").addEventListener("keydown", listKeys);
  $("keyword").addEventListener("change", renderParams);
  $("element-name").addEventListener("change", renderParams);
  $("step-form").addEventListener("submit", guarded(addStep));
  $("preview").addEventListener("click", guarded(preview));
  $("save-form").addEventListener("submit", guarded(save));
  window.addEventListener("pagehide", () => state.secrets.clear());
}

start().catch((error) => say(error.message, true));
