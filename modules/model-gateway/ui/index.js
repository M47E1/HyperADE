function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function field(title, input) {
  const label = el("label", title);
  label.append(input);
  return label;
}

function button(title) {
  const node = el("button", title);
  node.type = "button";
  return node;
}

function aliases(text) {
  const map = Object.create(null);
  for (const line of text.split(/\r?\n/)) {
    if (!line.trim()) continue;
    const pair = line.split("=").map(value => value.trim());
    if (pair.length !== 2 || !pair[0] || !pair[1] || pair[0] in map) throw new Error();
    map[pair[0]] = pair[1];
  }
  return map;
}

export function mount(_slot, container, api) {
  let disposed = false;
  let config;
  const root = el("section", undefined, "hm-gateway");
  const head = el("header");
  const state = el("strong", "Checking…");
  head.append(el("h2", "Model Gateway"), state);
  const status = el("p", "Loading settings…");
  status.setAttribute("role", "status");

  const controls = el("fieldset");
  controls.disabled = true;
  const routing = el("section");
  const active = el("h3");
  const destination = el("code");
  const toggle = button("Enable forwarding");
  routing.append(el("small", "ACTIVE CHANNEL"), active, destination, toggle,
    el("p", "Only direct local Hub requests can use this gateway. Enabling it sends chat content and the selected key to this provider."),
    el("code", "/api/ext/model-gateway/v1"));

  const editor = el("form");
  const picker = el("select");
  const activate = button("Make active");
  const choose = el("div", undefined, "hm-gateway-row");
  choose.append(field("Edit channel", picker), activate);
  const id = el("input");
  id.required = true;
  id.maxLength = 32;
  id.pattern = "[A-Za-z0-9][A-Za-z0-9_\\-]{0,31}";
  id.placeholder = "primary";
  const base = el("input");
  base.type = "url";
  base.required = true;
  base.maxLength = 2048;
  base.placeholder = "https://api.example.com/v1";
  const timeout = el("input");
  timeout.type = "number";
  timeout.min = "1";
  timeout.max = "60";
  timeout.step = "any";
  timeout.required = true;
  const identity = el("div", undefined, "hm-gateway-row");
  identity.append(field("Channel ID", id), field("Timeout (s)", timeout));
  const secret = el("input");
  secret.type = "password";
  secret.autocomplete = "new-password";
  secret.maxLength = 1024;
  const clear = el("input");
  clear.type = "checkbox";
  const clearLabel = el("label", undefined, "hm-gateway-clear");
  clearLabel.append(clear, el("span", "Clear stored key on save"));
  const map = el("textarea");
  map.rows = 3;
  map.placeholder = "fast = provider-model";
  map.spellcheck = false;
  const save = el("button", "Save channel");
  save.type = "submit";
  editor.append(choose, identity, field("Base URL · public HTTPS only", base),
    field("API key", secret), clearLabel,
    el("p", "A blank key keeps the saved key only for the same host and port. Changing either clears it."),
    field("Model aliases · one alias = model per line", map), save);
  controls.append(routing, editor);
  root.append(head, status, controls);
  container.replaceChildren(root);

  function edit() {
    const row = config.channels.find(ch => ch.id === picker.value);
    id.value = row?.id ?? "";
    id.readOnly = Boolean(row);
    base.value = row?.base_url ?? "";
    timeout.value = String(row?.timeout_s ?? config.default_timeout_s);
    secret.value = "";
    secret.disabled = false;
    secret.placeholder = row?.has_api_key ? "Key stored" : "No key stored";
    clear.checked = false;
    clear.disabled = !row?.has_api_key;
    map.value = Object.entries(row?.model_map ?? {}).map(([a, b]) => a + " = " + b).join("\n");
    activate.disabled = !row || row.id === config.active_channel;
  }

  function show(data, selected) {
    config = data;
    const current = data.channels.find(ch => ch.id === data.active_channel);
    active.textContent = current?.id ?? "No channel selected";
    destination.textContent = current?.base_url ?? "Save a channel and make it active.";
    const ready = data.enabled && current?.has_api_key;
    state.textContent = data.host_blocked ? "Blocked by Hub" : !data.enabled ? "Off" :
      ready ? "Forwarding on" : current ? "Key required" : "Channel required";
    state.dataset.ready = ready ? "1" : "0";
    toggle.textContent = data.enabled ? "Disable forwarding" : "Enable forwarding";
    toggle.disabled = data.host_blocked || (!data.enabled && !current?.has_api_key);
    picker.replaceChildren();
    for (const ch of data.channels) {
      const option = el("option", ch.id + (ch === current ? " · active" : ""));
      option.value = ch.id;
      picker.append(option);
    }
    const add = el("option", "+ New channel");
    add.value = "";
    picker.append(add);
    picker.value = selected ?? current?.id ?? data.channels[0]?.id ?? "";
    edit();
    controls.disabled = false;
  }

  async function update(path, patch, selected) {
    if (disposed || controls.disabled) return;
    controls.disabled = true;
    secret.value = "";
    status.textContent = "Saving…";
    try {
      const payload = config && typeof config.revision === "number"
        ? { ...patch, expected_revision: config.revision } : patch;
      const data = await api.fetchExt(path, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
      });
      if (disposed) return;
      show(data, selected);
      status.textContent = "Settings saved.";
    } catch (err) {
      if (disposed) return;
      if (err && err.status === 409) {
        status.textContent = "Settings changed in another window. Reloading…";
        try {
          const fresh = await api.fetchExt("config");
          if (!disposed) { show(fresh); status.textContent = "Settings changed in another window. Review and save again."; }
        } catch {
          if (!disposed) controls.disabled = false;
        }
        return;
      }
      controls.disabled = false;
      status.textContent = "Save failed. Check the channel settings and re-enter any new key.";
    }
  }

  picker.addEventListener("change", edit);
  clear.addEventListener("change", () => {
    secret.value = "";
    secret.disabled = clear.checked;
  });
  activate.addEventListener("click", () => update("active", { active_channel: picker.value }, picker.value));
  toggle.addEventListener("click", () => update("config", { enabled: !config.enabled }, picker.value));
  editor.addEventListener("submit", event => {
    event.preventDefault();
    if (disposed || controls.disabled) return;
    if (!picker.value && config.channels.some(ch => ch.id === id.value)) {
      status.textContent = "That channel ID is already in use. Select it to edit.";
      return;
    }
    let model_map;
    try {
      model_map = aliases(map.value);
    } catch {
      status.textContent = "Use one alias = model per line. Each alias must be unique.";
      return;
    }
    const row = { id: id.value, base_url: base.value, timeout_s: Number(timeout.value),
      api_key: clear.checked ? null : secret.value, model_map };
    const channels = config.channels.map(ch => ch.id === row.id ? row : { id: ch.id });
    if (!picker.value) channels.push(row);
    void update("config", { channels }, row.id);
  });
  api.fetchExt("config").then(data => {
    if (disposed) return;
    show(data);
    status.textContent = data.host_blocked ? "Allow forwarding in the Hub extension settings first." :
      "No automatic fallback. Only the active channel receives requests.";
  }).catch(() => {
    if (disposed) return;
    state.textContent = "Unavailable";
    status.textContent = "Open this tab on the primary local Hub with owner access.";
  });
  return () => {
    disposed = true;
    secret.value = "";
    container.replaceChildren();
  };
}
