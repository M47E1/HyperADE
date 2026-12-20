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

function keyFields(title, clearTitle) {
  const input = el("input");
  input.type = "password";
  input.autocomplete = "new-password";
  input.maxLength = 1024;
  const clear = el("input");
  clear.type = "checkbox";
  const label = el("label", undefined, "hm-gateway-clear");
  label.append(clear, el("span", clearTitle));
  clear.addEventListener("change", () => {
    input.value = "";
    input.disabled = clear.checked;
  });
  return {
    input, clear, fields: [field(title, input), label],
    reset(stored) {
      input.value = "";
      input.disabled = false;
      input.placeholder = stored ? "Key stored" : "No key stored";
      clear.checked = false;
      clear.disabled = !stored;
    },
  };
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
    el("p", "Only direct local Hub requests can use this gateway. Enabling it sends chat content and the channel API key to this provider."));

  const editor = el("form", undefined, "hm-gateway-channel");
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
  const provider = keyFields("API key", "Clear stored key on save");
  const map = el("textarea");
  map.rows = 3;
  map.placeholder = "fast = provider-model";
  map.spellcheck = false;
  const save = el("button", "Save channel");
  save.type = "submit";
  editor.append(choose, identity, field("Base URL · public HTTPS only", base),
    ...provider.fields,
    el("p", "A blank key keeps the saved key only for the same host and port. Changing either clears it."),
    field("Model aliases · one alias = model per line", map), save);

  const access = el("form");
  const client = keyFields("Client key (optional)", "Clear client key on save");
  const policy = el("p");
  const saveClient = el("button", "Save client key");
  saveClient.type = "submit";
  access.append(el("h3", "SDK & CLI access"), el("code", "/api/ext/model-gateway/v1"),
    el("p", "Send X-HyperADE-Token to the local Hub. SSE responses are checked in full before delivery."),
    policy, ...client.fields,
    el("p", "This key applies to all channels and stays local. Leave blank to keep it."), saveClient);
  controls.append(routing, editor, access);
  root.append(head, status, controls);
  container.replaceChildren(root);

  function edit() {
    const row = config.channels.find(ch => ch.id === picker.value);
    id.value = row?.id ?? "";
    id.readOnly = Boolean(row);
    base.value = row?.base_url ?? "";
    timeout.value = String(row?.timeout_s ?? config.default_timeout_s);
    provider.reset(row?.has_api_key);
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
    client.reset(data.has_client_key);
    policy.textContent = data.has_client_key
      ? "Use the client key as the SDK Bearer token."
      : "Bearer is optional. If your SDK requires a key, use a non-secret placeholder.";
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
    provider.input.value = client.input.value = "";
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
  access.addEventListener("submit", event => {
    event.preventDefault();
    const patch = client.clear.checked ? { clear_client_key: true } : { client_key: client.input.value };
    void update("config", patch, picker.value);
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
      api_key: provider.clear.checked ? null : provider.input.value, model_map };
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
    provider.input.value = client.input.value = "";
    container.replaceChildren();
  };
}
