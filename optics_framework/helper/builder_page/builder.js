// The Optics test builder: point at the live screen, pick an element, see its measured locators, add steps, run
// them one at a time, and add them to the project's own files. It talks only to the server that sent it, through
// the same public endpoints any client uses. The project stays on this machine: the browser reads and writes it.

const $ = (id) => document.getElementById(id);
const PROJECT_FILE = /\.(csv|ya?ml)$/i;
const PROJECT_IMAGE = /\boptics-image-([a-f0-9]{64})\.png\b/g;
const ELEMENT_NAME = /[^a-z0-9]+/g;

const state = {
  dir: null,            // the project folder's handle
  files: new Map(),     // project file name -> {handle, text}: the text exactly as read, BOM included
  project: null,        // the project as the runner reads it (from POST /v1/project/edits)
  session: null,
  uploadedImages: new Map(),
  stream: null,
  rows: [],
  renderedSig: "",
  picked: null,         // {row, reply}: the selected element and its measured locators
  measuring: 0,
  region: null,
  deferredScreen: null,
  keywords: [],
  params: {element: [], typed_value: {}, hidden: []},
  steps: [],
  nextStep: 1,
  secrets: new Map(),   // step id -> a secret value typed while building; kept in memory only, never sent to a file
  token: "",            // optional OPTICS_API_TOKEN bearer token; kept in memory only
  preview: null,
  saving: false,        // a save reads state.dir and state.files across its waits, so no folder is opened meanwhile
};

function say(message, error = false) {
  const status = $("status");
  status.textContent = message;
  status.classList.toggle("error", error);
}

function parseBody(text) {
  if (!text) return null;
  try {
    return JSON.parse(text);
  } catch {
    return text;
  }
}

function authHeaders(extra = {}) {
  return state.token ? {...extra, Authorization: `Bearer ${state.token}`} : extra;
}

async function api(method, path, body) {
  const reply = await fetch(path, {
    method,
    headers: authHeaders(body === undefined ? {} : {"Content-Type": "application/json"}),
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = parseBody(await reply.text());
  if (!reply.ok) {
    if (reply.status === 401) $("token-bar").hidden = false;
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
    if (name.startsWith(".")) continue;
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

function clearPreview() {
  state.preview = null;
  $("save").disabled = true;
  $("preview-out").replaceChildren();
}

async function openProject() {
  if (state.saving) throw new Error("A save is in progress; open the folder when it ends.");
  state.dir = await window.showDirectoryPicker({mode: "readwrite"});
  const files = new Map();
  const skipped = [];
  await readTree(state.dir, "", files, skipped);
  state.files = files;
  clearPreview();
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
  fillList("test-devices", reply.devices);
  const named = Object.values(state.project.test_cases).flat().some((step) => step.device);
  $("test-device").value ||= named && reply.devices.length === 1 ? reply.devices[0] : "";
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
  const current = new Map([...box.querySelectorAll("input")].map((input) => [input.id, input.value]));
  box.replaceChildren();
  for (const [kind, label] of [["modules", "Module file"], ["elements", "Elements file"], ["test_cases", "Test cases file"]]) {
    const id = `file-${kind}`;
    const field = Object.assign(document.createElement("label"), {htmlFor: id, textContent: `${label} (a new name or an existing file)`});
    const input = Object.assign(document.createElement("input"), {id, spellcheck: false});
    const list = Object.assign(document.createElement("datalist"), {id: `${id}-list`});
    const known = filesOf(kind);
    list.replaceChildren(...known.map((name) => Object.assign(document.createElement("option"), {value: name})));
    input.setAttribute("list", list.id);
    input.value = current.get(id) || (known.length === 1 ? known[0] : "");
    box.append(field, input, list);
  }
}

// ---- Session and screen ----------------------------------------------------------------------------------------

async function startSession() {
  const text = $("sources").value.trim();
  if (!text) throw new Error("Give the session's sources, or open a project whose config.yaml has them");
  const sources = JSON.parse(text);
  if (sources && typeof sources === "object" && "devices" in sources) {
    throw new Error("The builder drives one device at a time: give driver_sources/elements_sources for one device, or attach to an existing device session id");
  }
  const csv = state.project ? {modules_csv: state.project.modules_csv, elements_csv: state.project.elements_csv} : {};
  const reply = await api("POST", "/v1/sessions/start", {...sources, ...csv});
  $("session-id").value = reply.session_id;
  await attach(reply.session_id);
}

function handleStreamChunk(chunk) {
  const lines = chunk.split(/\r?\n/).filter((line) => line.startsWith("data:")).map((line) => line.slice(5).trimStart());
  if (!lines.length) return;
  const data = JSON.parse(lines.join("\n"));
  if (data.type === "error") say(data.message, true);
  else if ("screenshot" in data) showScreen(data);
}

async function consumeStream(id, handle, controller) {
  const url = `/v1/sessions/${encodeURIComponent(id)}/workspace/stream`;
  try {
    const reply = await fetch(url, {headers: authHeaders({Accept: "text/event-stream"}), signal: controller.signal});
    if (!reply.ok || !reply.body) {
      if (reply.status === 401) $("token-bar").hidden = false;
      throw new Error(`stream failed: ${reply.status}`);
    }
    const reader = reply.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    while (true) {
      const {done, value} = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, {stream: true});
      const chunks = buffer.split(/\r?\n\r?\n/);
      buffer = chunks.pop() ?? "";
      chunks.forEach(handleStreamChunk);
    }
  } catch (error) {
    if (controller.signal.aborted) return;
    console.warn("Workspace stream ended:", error);
  }
  if (!controller.signal.aborted && state.stream === handle) {
    say(`The screen of session ${id} stopped coming: the session ended or the server restarted. Start or pick a session; your steps are kept.`, true);
    resetImageRegion();
    state.uploadedImages.delete(id);
    state.session = null;
    $("stop").disabled = true;
  }
}

function openStream(id) {
  const controller = new AbortController();
  const handle = {close: () => controller.abort()};
  void consumeStream(id, handle, controller);
  return handle;
}

async function attach(id) {
  if (!id) throw new Error("Give a session id");
  await api("GET", `/v1/sessions/${encodeURIComponent(id)}/variables`);
  await syncSession(id);
  state.stream?.close();
  resetImageRegion();
  state.session = id;
  $("stop").disabled = false;
  state.stream = openStream(id);
  say(`Using session ${id}`);
}

async function stopSession() {
  const id = state.session;
  state.stream?.close();
  resetImageRegion();
  state.session = null;
  $("stop").disabled = true;
  await api("DELETE", `/v1/sessions/${encodeURIComponent(id)}/stop`);
  state.uploadedImages.delete(id);
  say(`Stopped session ${id}`);
}

function showScreen(data) {
  if (state.region) {
    state.deferredScreen = data;
    return;
  }
  const shot = $("shot");
  if (data.screenshot) {
    shot.src = `data:image/png;base64,${data.screenshot}`;
    shot.hidden = false;
    $("no-screen").hidden = true;
    $("image-mode").disabled = false;
  }
  state.rows = data.elements ?? [];
  shot.decode().then(drawRows, drawRows);
}

function rowName(row, extra) {
  const raw = (row.text ?? "").trim();
  return raw || extra.placeholder || extra["aria-label"] || extra.name || extra.id || "";
}

function rowLabel(row) {
  const extra = row.extra ?? {};
  const tag = extra.tag ?? extra.class ?? row.class ?? "element";
  const name = rowName(row, extra);
  return name ? `${tag} "${name}"` : tag;
}

function rowKey(row) {
  const ocr = row.ocr ? `\u0000${row.text ?? ""}\u0000${row.ocr_index ?? ""}` : "";
  return `${row.loc ?? ""}\u0000${row.xpath ?? ""}${ocr}`;
}

function rowSignature(width, height) {
  return JSON.stringify([width, height, state.rows.map((row) => [
    rowKey(row), row.bounds?.x1, row.bounds?.y1, row.bounds?.x2, row.bounds?.y2, rowLabel(row),
  ])]);
}

function makeBox(row, index, width, height, picked) {
  if (!row.bounds || !width || !height) return null;  // with no screenshot drawn yet, a box has nothing to sit on
  const {x1, y1, x2, y2} = row.bounds;
  const box = document.createElement("div");
  Object.assign(box.style, {
    left: `${(100 * x1) / width}%`, top: `${(100 * y1) / height}%`,
    width: `${(100 * (x2 - x1)) / width}%`, height: `${(100 * (y2 - y1)) / height}%`,
  });
  box.dataset.index = index;
  box.classList.toggle("picked", rowKey(row) === picked);
  return box;
}

function drawRows() {
  const shot = $("shot");
  const width = shot.naturalWidth;
  const height = shot.naturalHeight;
  const picked = state.picked && rowKey(state.picked.row);
  const sig = rowSignature(width, height);
  if (sig === state.renderedSig) {
    for (const box of $("boxes").children) box.classList.toggle("picked", rowKey(state.rows[Number(box.dataset.index)]) === picked);
    for (const opt of $("elements").options) opt.selected = rowKey(state.rows[Number(opt.value)]) === picked;
    return;
  }
  state.renderedSig = sig;
  $("boxes").replaceChildren(...state.rows.map((row, index) => makeBox(row, index, width, height, picked)).filter(Boolean));
  $("elements").replaceChildren(...state.rows.map((row, index) => Object.assign(document.createElement("option"), {
    id: `row-${index}`, value: String(index), selected: rowKey(row) === picked, textContent: rowLabel(row),
    title: row.loc ?? row.xpath ?? "",
  })));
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

function pickPayload(row) {
  const secret = Boolean($("step-form")?.querySelector('input[id^="secret-"]:checked'));
  const flag = secret ? {secret: true} : {};
  const locator = row.loc ?? row.xpath;
  if (locator) return {locator, ...flag};
  if (row.ocr && row.text) return {locator: `TEXT_ONLY:${row.text}`, ...flag};
  const box = row.window_bounds ?? row.bounds;
  if (box) return {at: [(box.x1 + box.x2) / 2, (box.y1 + box.y2) / 2], ...flag};
  throw new Error("This element has no locator or bounds to measure");
}

async function pick(index) {
  const row = state.rows[index];
  if (!row) return;
  if (!state.session) throw new Error("Start or pick a session first");
  const payload = pickPayload(row);
  $("image-preview").hidden = true;
  const ticket = ++state.measuring;
  state.picked = {row, reply: null};
  drawRows();
  $("candidates").tBodies[0].replaceChildren();  // the last element's locators are not this one's
  $("candidates-note").textContent = `Measuring the locators of ${rowLabel(row)}...`;
  const reply = await api("POST", `/v1/sessions/${encodeURIComponent(state.session)}/locators`, payload);
  if (ticket !== state.measuring) return;  // a later pick won
  state.picked.reply = reply;
  renderCandidates(reply);
  $("element-name").value = elementName(reply);
  renderParams();
}

// A crop of the screen is a file in the session's own folder, so a saved element cannot name it.
function sessionOnly(candidate) {
  return candidate.kind === "image" && !candidate.saved && !candidate.portable;
}

function imageMode() {
  return $("image-mode").getAttribute("aria-pressed") === "true";
}

function resetImageRegion() {
  state.region = state.deferredScreen = null;
  state.measuring++;
  $("image-region").hidden = true;
  $("image-mode").setAttribute("aria-pressed", "false");
  $("image-mode").disabled = true;
  $("shot").classList.remove("select-image");
}

function framePoint(event, shot) {
  const rect = shot.getBoundingClientRect();
  const fraction = (offset, length) => Math.max(0, Math.min(1, offset / length));
  return [
    fraction(event.clientX - rect.left - shot.clientLeft, shot.clientWidth),
    fraction(event.clientY - rect.top - shot.clientTop, shot.clientHeight),
  ];
}

function beginRegion(event) {
  const shot = $("shot");
  if (!imageMode() || !state.session || state.region || event.button !== 0 || !shot.complete || !shot.naturalWidth) return;
  event.preventDefault();
  state.measuring++;
  const frame = Object.assign(document.createElement("canvas"), {width: shot.naturalWidth, height: shot.naturalHeight});
  frame.getContext("2d").drawImage(shot, 0, 0);
  state.region = {frame, session: state.session, pointer: event.pointerId, start: framePoint(event, shot)};
  shot.setPointerCapture(event.pointerId);
}

function regionBox(event, region) {
  const [x, y] = framePoint(event, $("shot"));
  const [sx, sy] = region.start;
  return [Math.min(x, sx), Math.min(y, sy), Math.max(x, sx), Math.max(y, sy)];
}

function drawRegion(event) {
  if (state.region?.pointer !== event.pointerId) return;
  const [left, top, right, bottom] = regionBox(event, state.region);
  const outline = $("image-region");
  Object.assign(outline.style, {
    left: `${left * 100}%`, top: `${top * 100}%`,
    width: `${(right - left) * 100}%`, height: `${(bottom - top) * 100}%`,
  });
  outline.hidden = false;
}

function releaseRegion() {
  const pending = state.deferredScreen;
  state.region = state.deferredScreen = null;
  $("image-region").hidden = true;
  if (pending) showScreen(pending);
}

async function sha256(blob) {
  const digest = await crypto.subtle.digest("SHA-256", await blob.arrayBuffer());
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

async function finishRegion(event) {
  const region = state.region;
  if (region?.pointer !== event.pointerId) return;
  const [left, top, right, bottom] = regionBox(event, region);
  releaseRegion();
  const frame = region.frame;
  const x = Math.floor(left * frame.width);
  const y = Math.floor(top * frame.height);
  const width = Math.ceil(right * frame.width) - x;
  const height = Math.ceil(bottom * frame.height) - y;
  if (width < 12 || height < 12) throw new Error("Select a region at least 12 × 12 screen pixels.");
  if (!crypto.subtle) throw new Error("Image locator authoring needs HTTPS or a localhost connection.");
  const ticket = ++state.measuring;
  state.picked = null;
  $("element-name").value = "";
  $("candidates").hidden = true;
  renderParams();
  const crop = Object.assign(document.createElement("canvas"), {width, height});
  crop.getContext("2d").drawImage(frame, x, y, width, height, 0, 0, width, height);
  const data = crop.toDataURL("image/png");
  const blob = new Blob([Uint8Array.from(atob(data.split(",")[1]), (ch) => ch.charCodeAt(0))], {type: "image/png"});
  const digest = await sha256(blob);
  if (ticket !== state.measuring || region.session !== state.session) return;
  const name = `optics-image-${digest}.png`;
  const preview = $("image-preview");
  preview.src = data;
  preview.hidden = false;
  $("candidates-note").textContent = "Checking the crop against the current screen…";
  const base = `/v1/sessions/${encodeURIComponent(region.session)}`;
  let checked;
  try {
    await uploadImage(region.session, name, data);
    checked = await api("POST", `${base}/image-locators/${name}`);
  } catch (error) {
    if (ticket !== state.measuring || region.session !== state.session) return;
    $("candidates-note").textContent = error.message;
    throw error;
  }
  if (ticket !== state.measuring || region.session !== state.session) return;
  if (checked.ambiguous === null) {
    $("candidates-note").textContent = "Found a match but could not verify that it is unique. Select a fresh region.";
    return;
  }
  if (!checked.match || checked.ambiguous) {
    $("candidates-note").textContent = checked.ambiguous
      ? "More than one match. Select a region with more distinctive detail."
      : "No match on the current screen. Choose a fresh region.";
    return;
  }
  const [hitX, hitY] = checked.match[0];
  const reply = {
    target: {label: "Screen image"}, order: [0], looks: [],
    candidates: [{kind: "image", locator: name, portable: true, checked: 1, survived: 1,
      results: [{look: "Current screen", count: 1, found: "same"}]}],
  };
  state.picked = {row: {}, reply, image: {name, digest, data, blob}};
  renderCandidates(reply);
  $("candidates-note").textContent = `One match near (${hitX}, ${hitY}). The crop is saved with the project when used in a step.`;
  $("element-name").value = elementName(reply);
  renderParams();
}

function renderCandidates(reply) {
  const body = $("candidates").tBodies[0];
  const first = reply.order.find((index) => !sessionOnly(reply.candidates[index]));
  body.replaceChildren(...reply.order.map((index) => {
    const candidate = reply.candidates[index];
    const row = document.createElement("tr");
    const use = Object.assign(document.createElement("input"), {
      type: "checkbox", checked: index === first, disabled: sessionOnly(candidate), value: candidate.locator,
    });
    use.setAttribute("aria-label", `Save ${candidate.locator}`);
    use.addEventListener("change", () => { $("element-name").value = elementName(reply); renderParams(); });
    const looks = document.createElement("td");
    for (const result of candidate.results) {
      const span = document.createElement("span");
      span.className = `found-${result.found}`;
      const count = result.count === null ? "?" : `${result.count}x`;
      const verdict = result.found === "not_checked" ? `not checked (${result.why})` : `${count} ${result.found}`;
      span.textContent = `${result.look}: ${verdict}`;
      looks.append(span, document.createElement("br"));
    }
    row.append(
      cell(use),
      cell(Object.assign(document.createElement("code"), {textContent: candidate.locator})),
      cell(document.createTextNode([candidate.kind, ...(candidate.saved ? ["saved"] : []), ...(sessionOnly(candidate) ? ["this session only"] : [])].join(", "))),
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
  const saved = state.project?.elements ?? {};
  for (const step of state.steps) {
    if (!step.element || step.saved) continue;
    const existing = saved[step.element.name];
    if (existing && existing.join("\n") === step.element.locators.join("\n")) continue;
    pending.set(step.element.name, step.element.locators);
  }
  return pending;
}

function knownElements() {
  return {...state.project?.elements, ...Object.fromEntries(pendingElements())};
}

function uniqueElementName(stem, known) {
  if (!(stem in known)) return stem;
  let n = 2;
  while (`${stem}_${n}` in known) n += 1;
  return `${stem}_${n}`;
}

function elementName(reply) {
  const locators = chosenLocators();
  const known = knownElements();
  const same = Object.entries(known).find(([, values]) => values.join("\n") === locators.join("\n"));
  if (same) return same[0];
  // A secret field's label is withheld, so its name comes from the value its locator matches on, such as password.
  const quoted = [...(locators[0] ?? "").matchAll(/["']([^"']+)["']/g)].at(-1)?.[1];
  const label = reply.target.secret ? quoted : reply.target.label || quoted;
  const stem = (`${label || reply.target.cls || "element"}`).toLowerCase().replace(ELEMENT_NAME, "_").replace(/^_|_$/g, "").slice(0, 40) || "element";
  return uniqueElementName(stem, known);
}

// ---- Steps -----------------------------------------------------------------------------------------------------

function keywordInfo() {
  return state.keywords.find((info) => info.keyword_slug === $("keyword").value);
}

function typedParam(info) {
  return info && state.params.typed_value[info.keyword_slug];
}

function paramValue(param, name, typed, id) {
  if (state.params.element.includes(param.name) && name && state.picked) return `\${${name}}`;
  return typed.has(id) ? typed.get(id) : "";
}

function renderParamField(param, info, typed, name, secret) {
  const id = `param-${param.name}`;
  const label = Object.assign(document.createElement("label"), {htmlFor: id, textContent: param.required ? `${param.name} (required)` : param.name});
  const input = Object.assign(document.createElement("input"), {
    id, name: param.name, spellcheck: false, required: Boolean(param.required), value: paramValue(param, name, typed, id),
  });
  if (param.default !== null && param.default !== undefined) input.placeholder = `default ${param.default}`;
  const target = state.params.hidden.includes(param.name) ? $("hidden-params") : $("params");
  target.append(label, input);
  if (param.name === typedParam(info)) target.append(...secretFields(param.name, input, secret, typed));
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
  for (const param of info.parameters) renderParamField(param, info, typed, name, secret);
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

function stepInputs(form) {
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
  return {params, secret};
}

function buildStepElement(params, name) {
  if (!state.picked?.row || !Object.values(params).includes(`\${${name}}`)) return null;
  const locators = chosenLocators();
  if (!locators.length) throw new Error("Tick at least one locator for the element");
  const known = knownElements()[name];
  if (!known) return {name, locators};
  if (known.join("\n") === locators.join("\n")) return null;
  throw new Error(`The project already has an element ${name} with other locators; give this one another name`);
}

async function addStep(event) {
  const form = $("step-form");
  if (!form.reportValidity()) return;
  const info = keywordInfo();
  const {params, secret} = stepInputs(form);
  const name = $("element-name").value.trim();
  const element = buildStepElement(params, name);
  const image = state.picked?.image;
  const usesImage = image && (state.params.element.some((param) => params[param] === image.name)
    || (Object.values(params).includes(`\${${name}}`) && chosenLocators().includes(image.name)));
  const template = usesImage ? image : null;
  const step = {id: state.nextStep++, keyword: info.keyword, params, secret, saved: false, status: "", message: "", element, template};
  if (secret) {
    const typed = form.querySelector(`[name="${secret.param}"]`);
    state.secrets.set(step.id, typed.value);
    typed.value = "";
  }
  state.steps.push(step);
  renderSteps();
  if (event.submitter?.name === "run") await runStep(step);
}

async function syncSession(sessionId = state.session) {
  const pending = pendingElements();
  const hasProject = Boolean(state.project);
  if (!sessionId || (!hasProject && !pending.size)) return;
  const changes = [...pending].map(([name, locators]) => ({add: "element", name, locators, file: elementsFile()}));
  const {project} = await api("POST", "/v1/project/edits", {files: texts(), changes});
  const body = hasProject
    ? {modules_csv: project.modules_csv, elements_csv: project.elements_csv}
    : {modules_csv: null, elements_csv: project.elements_csv};
  await api("PUT", `/v1/sessions/${encodeURIComponent(sessionId)}/modules`, body);
  return project;
}

async function uploadImage(session, name, data) {
  if (!state.uploadedImages.has(session)) state.uploadedImages.set(session, new Map());
  const images = state.uploadedImages.get(session);
  if (!images.has(name)) {
    const path = `/v1/sessions/${encodeURIComponent(session)}/templates`;
    images.set(name, api("POST", path, {name, image_base64: data}).catch((error) => {
      images.delete(name);
      throw error;
    }));
  }
  await images.get(name);
}

async function readProjectImage(dir, name, digest) {
  let file;
  try {
    const folder = await dir.getDirectoryHandle("templates");
    file = await (await folder.getFileHandle(name)).getFile();
  } catch (error) {
    if (error.name === "NotFoundError") return null;
    throw error;
  }
  if (await sha256(file) !== digest) throw new Error(`The contents of templates/${name} have changed. Restore the original PNG.`);
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  });
}

async function restoreImages(session, dir, project, params, retained) {
  // A module can call another module or name an element alias. Use both rendered files, including pending aliases.
  const references = [project?.modules_csv, project?.elements_csv,
    ...state.params.element.map((param) => params[param])].join("\n");
  const images = new Map(Array.from(references.matchAll(PROJECT_IMAGE), ([name, digest]) => [name, digest]));
  for (const [name, digest] of images) {
    const uploaded = state.uploadedImages.get(session)?.get(name);
    if (uploaded) {
      await uploaded;
      continue;
    }
    const data = retained.get(name) ?? (dir ? await readProjectImage(dir, name, digest) : null);
    if (data) await uploadImage(session, name, data);
  }
}

function elementsFile() {
  return $("file-elements")?.value.trim() || filesOf("elements")[0] || "test_data/elements.csv";
}

async function runStep(step) {
  const session = state.session;  // the session in use when Run was clicked; another may be picked while the step waits
  const dir = state.dir;
  if (!session) throw new Error("Start or pick a session first");
  const retained = new Map(state.steps.flatMap(({template}) => template ? [[template.name, template.data]] : []));
  const params = {...step.params};
  if (step.secret) {
    const typed = state.secrets.get(step.id);
    if (!typed) throw new Error("The secret was cleared after saving (or reload); add the step again to re-run.");
    params[step.secret.param] = `@:${typed}`;  // masked in the server's logs
  }
  step.status = "running";
  step.message = "";
  renderSteps();
  try {
    const project = await syncSession(session);
    if (step.template) {
      const {name, data} = step.template;
      await uploadImage(session, name, data);
    }
    await restoreImages(session, dir, project, step.params, retained);
    const reply = await api("POST", `/v1/sessions/${encodeURIComponent(session)}/action`, {mode: "keyword", keyword: step.keyword, params});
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
    const missingSecret = Boolean(step.secret) && !state.secrets.has(step.id);
    actions.append(button(`Run step ${index + 1}`, "Run", guarded(() => runStep(step)), missingSecret));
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
  clearPreview();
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
  const imageOnlyProject = unsaved.some((step) => step.template) && !filesOf("elements").length;
  const elementFile = imageOnlyProject ? elementsFile() : file("elements");
  const list = [...pendingElements()].map(([name, locators]) => ({add: "element", name, locators, file: elementFile}));
  list.push({add: "steps", module, file: file("modules"), steps: unsaved.map((step) => ({
    keyword: step.keyword, params: step.params, secrets: step.secret ? {[step.secret.param]: step.secret.env} : {},
  }))});
  const testCase = $("test-case").value.trim();
  const device = $("test-device").value.trim();
  if (testCase) list.push({add: "test_step", test_case: testCase, module, device, file: file("test_cases")});
  return list;
}

async function preview() {
  if (!state.dir) throw new Error("Open the project folder first");
  const asked = changes();
  // What the reply was made from: a step added, moved or removed, or a project opened while it was asked, would be
  // saved as written although the reply left it out.
  const dir = state.dir;
  const sent = texts();
  const steps = state.steps.filter((step) => !step.saved);
  const reply = await api("POST", "/v1/project/edits", {files: sent, changes: asked});
  const now = state.steps.filter((step) => !step.saved);
  if (state.dir !== dir || now.length !== steps.length || now.some((step, index) => step !== steps[index])) {
    throw new Error("The steps or the project changed while the preview was made; preview again.");
  }
  const before = new Map(Object.keys(reply.files).map((name) => [name, sent[name] ?? null]));
  const images = new Map(steps.filter((step) => step.template)
    .map(({template}) => [`templates/${template.name}`, template]));
  state.preview = {dir, before, files: reply.files, images, project: reply.project, steps};
  const out = $("preview-out");
  out.replaceChildren(...Object.entries(reply.files).map(([name, text]) => {
    const block = document.createElement("pre");
    block.append(Object.assign(document.createElement("strong"), {textContent: `${name}${state.files.has(name) ? "" : " (new file)"}\n`}));
    for (const line of addedLines(state.files.get(name)?.text ?? "", text)) {
      block.append(Object.assign(document.createElement("ins"), {textContent: `+ ${line}`}));
    }
    return block;
  }));
  for (const [path, template] of images) {
    const block = document.createElement("pre");
    block.textContent = `+ ${path} (${template.blob.size} bytes)`;
    out.append(block);
  }
  $("save").disabled = false;
  say(`Review ${Object.keys(reply.files).length} project edits and ${images.size} image templates before writing.`);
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

async function folderOf(name, create) {
  return name.split("/").slice(0, -1).reduce(
    async (parent, part) => (await parent).getDirectoryHandle(part, {create}), Promise.resolve(state.dir),
  );
}

async function fileHandle(name, create) {
  return (await folderOf(name, create)).getFileHandle(name.split("/").at(-1), {create});
}

async function writeFile(handle, content) {
  const writable = await handle.createWritable();
  try {
    await writable.write(content);
    await writable.close();
  } catch (error) {
    await writable.abort().catch(() => {});
    throw error;
  }
}

async function fileChanged(name, expected) {
  const known = state.files.get(name);
  try {
    const handle = known?.handle ?? await fileHandle(name, false);
    return await readText(handle) !== expected;
  } catch (error) {
    if (error.name !== "NotFoundError") throw error;
    return expected !== null;
  }
}

async function putBack(planned, name) {
  const known = state.files.get(name);
  if (known) return writeFile(known.handle, planned.before.get(name));
  return (await folderOf(name, false)).removeEntry(name.split("/").at(-1));
}

async function writeFiles(planned, images) {
  // Writes stay in order. When one fails, each file the save wrote or made gets its earlier state back, so a
  // retry does not add the same lines a second time. state.files learns of the new text only when all are written.
  const handles = new Map();
  const changed = [];
  try {
    await [...images, ...Object.entries(planned.files)].reduce(async (previous, [name, content]) => {
      await previous;
      const known = state.files.get(name)?.handle;
      const handle = known ?? await fileHandle(name, true);
      if (!known) changed.push(name);
      await writeFile(handle, content);
      if (known) changed.push(name);
      handles.set(name, handle);
    }, Promise.resolve());
  } catch (error) {
    const kept = (await Promise.allSettled(changed.map((name) => putBack(planned, name))))
      .flatMap((result, index) => (result.status === "rejected" ? [changed[index]] : []));
    if (!kept.length) throw error;
    throw new Error(`${error.message}. These files kept the new lines: ${kept.join(", ")}; open the project again and check them.`);
  }
  for (const name of Object.keys(planned.files)) state.files.set(name, {handle: handles.get(name), text: planned.files[name]});
}

async function newImages(images) {
  const writes = new Map();
  for (const [name, template] of images) {
    try {
      const handle = await fileHandle(name, false);
      if (await sha256(await handle.getFile()) !== template.digest) {
        throw new Error(`An image with different contents already exists at ${name}. Nothing was written.`);
      }
    } catch (error) {
      if (error.name !== "NotFoundError") throw error;
      writes.set(name, template.blob);
    }
  }
  return writes;
}

async function save() {
  const planned = state.preview;
  if (!planned) throw new Error("Preview the changes first");
  if (planned.dir !== state.dir) throw new Error("Another project folder was opened; preview again before saving.");
  if (state.saving) throw new Error("A save is in progress; wait until it ends.");
  // One save at a time across this browser's tabs; each file is read again so an edit made since it was opened,
  // here or in an editor, is never written over.
  state.saving = true;
  try {
    await navigator.locks.request(`optics-builder:${state.dir.name}`, async () => {
      const names = Object.keys(planned.files);
      const changed = await Promise.all(names.map((name) => fileChanged(name, planned.before.get(name) ?? null)));
      const stale = names.filter((_, index) => changed[index]);
      if (stale.length) {
        throw new Error(`Changed on disk since the project was opened: ${stale.join(", ")}. Nothing was written; open the project again and save.`);
      }
      await writeFiles(planned, await newImages(planned.images));
    });
  } finally {
    state.saving = false;
  }
  for (const step of planned.steps) {
    step.saved = true;
    state.secrets.delete(step.id);
  }
  state.project = planned.project;
  fillList("modules", Object.keys(state.project.modules));
  fillList("test-cases", Object.keys(state.project.test_cases));
  renderFileChoices();
  renderSteps();
  say(`Wrote ${[...Object.keys(planned.files), ...planned.images.keys()].join(", ")}`);
}

// ---- Start -----------------------------------------------------------------------------------------------------

async function loadCatalog() {
  const [keywords, params] = await Promise.all([api("GET", "/v1/keywords"), api("GET", "/v1/builder/params")]);
  state.keywords = keywords;
  state.params = params;
  $("keyword").replaceChildren(...keywords.map((info) => Object.assign(document.createElement("option"), {value: info.keyword_slug, textContent: info.keyword})));
  renderParams();
}

async function applyToken() {
  state.token = $("api-token").value.trim();
  $("api-token").value = "";
  await loadCatalog();
  $("token-bar").hidden = true;
  say("Connected with API token.");
}

async function start() {
  if (!window.showDirectoryPicker) {
    $("open-project").disabled = true;
    $("project-name").textContent = "Saving to project files needs Chrome or Edge (the File System Access API); you can still pick, run and see locators.";
  }
  $("apply-token").addEventListener("click", guarded(applyToken));
  $("open-project").addEventListener("click", guarded(openProject));
  $("start").addEventListener("click", guarded(startSession));
  $("attach").addEventListener("click", guarded(() => attach($("session-id").value.trim())));
  $("stop").addEventListener("click", guarded(stopSession));
  $("image-mode").addEventListener("click", () => {
    const select = !imageMode();
    $("image-mode").setAttribute("aria-pressed", String(select));
    $("shot").classList.toggle("select-image", select);
    if (select) say("Drag around the part of the screen the test should find.");
  });
  $("shot").addEventListener("pointerdown", beginRegion);
  $("shot").addEventListener("pointermove", drawRegion);
  $("shot").addEventListener("pointerup", guarded(finishRegion));
  $("shot").addEventListener("pointercancel", releaseRegion);
  $("shot").addEventListener("click", guarded((event) => {
    if (!imageMode()) return pick(rowAt(event));
  }));
  $("shot").addEventListener("mousemove", hover);
  $("elements").addEventListener("change", guarded((event) => pick(Number(event.target.value))));
  $("keyword").addEventListener("change", renderParams);
  $("element-name").addEventListener("change", renderParams);
  $("step-form").addEventListener("submit", guarded(addStep));
  $("preview").addEventListener("click", guarded(preview));
  $("save-form").addEventListener("submit", guarded(save));
  $("save-form").addEventListener("input", clearPreview);
  window.addEventListener("pagehide", () => { state.secrets.clear(); state.token = ""; });
  await loadCatalog();
}

try {
  await start();
} catch (error) {
  say(error.message, true);
}
