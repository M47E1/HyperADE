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

function toggle(title, input) {
  input.type = "checkbox";
  const label = el("label", undefined, "hm-bridge-toggle");
  label.append(input, el("span", title));
  return label;
}

function credential(title, name, maxLength) {
  const box = el("div", undefined, "hm-bridge-secret");
  const input = el("input");
  input.type = "password";
  input.autocomplete = "new-password";
  input.maxLength = maxLength;
  const clear = el("input");
  clear.setAttribute("aria-label", "Clear stored " + title);
  clear.addEventListener("change", () => {
    input.disabled = clear.checked;
    input.value = "";
  });
  box.append(field(title, input), toggle("Clear stored value", clear));
  return {
    box, name,
    read: () => clear.checked ? null : input.value,
    reset(data) {
      const stored = !!data?.["has_" + name];
      clear.disabled = !stored;
      clear.checked = input.disabled = false;
      input.value = "";
      input.placeholder = stored ? "Stored · blank keeps current" : "Not configured";
    },
  };
}

export function mount(_slot, container, api) {
  let disposed = false;
  let settings;
  const root = el("section", undefined, "hm-bridge");
  const head = el("header");
  const state = el("strong", "Checking…");
  head.append(el("h2", "Bot Bridge"), state);
  const form = el("form");
  const fields = el("fieldset");
  fields.disabled = true;
  const enabled = el("input");
  const provider = el("select");
  for (const name of ["Telegram", "Feishu"]) {
    const option = el("option", name);
    option.value = name.toLowerCase();
    provider.append(option);
  }
  const secret = credential("Webhook secret", "secret", 256);
  const senders = el("textarea");
  senders.rows = 5;
  senders.spellcheck = false;
  const outbound = el("input");
  const telegram = credential("Telegram bot token", "telegram_bot_token", 256);
  const feishu = credential("Feishu tenant access token", "feishu_tenant_access_token", 2050);
  const region = el("select");
  for (const host of ["open.feishu.cn", "open.larksuite.com"]) {
    const option = el("option", host);
    option.value = host;
    region.append(option);
  }
  const target = el("div", undefined, "hm-bridge-target");
  const replies = el("section", undefined, "hm-bridge-replies");
  replies.append(el("h3", "Private replies"), toggle("Send a reply to the sender", outbound),
    el("p", "Off by default. Sends counts or a decision receipt only, never the command or reason."), target);
  const save = el("button", "Save settings");
  save.type = "submit";
  const message = el("p", "Loading settings…");
  message.setAttribute("role", "status");
  fields.append(toggle("Allow signed inbound commands", enabled), field("Provider", provider), secret.box,
    field("Allowed sender IDs · one per line, up to 64", senders),
    el("p", "Use Telegram user IDs or Feishu open IDs. These senders can approve or decline pending decisions."),
    replies, save);
  form.append(fields, message);

  const audit = el("section");
  const auditHead = el("header");
  const refresh = el("button", "Refresh");
  refresh.type = "button";
  auditHead.append(el("h3", "Recent inbound activity"), refresh);
  const events = el("ol");
  audit.append(auditHead, el("p", "Last 50 callbacks this session · local time"), events);
  const columns = el("div", undefined, "hm-bridge-columns");
  columns.append(form, audit);
  root.append(head, el("code", "POST /api/ext/bot-bridge/inbound"),
    el("p", "/status · /inbox · /approve <id> · /decline <id> [reason]"), columns);
  container.replaceChildren(root);

  function showTarget() {
    if (provider.value === "feishu") {
      target.replaceChildren(field("API region", region), feishu.box,
        el("p", "Renew expired tokens manually. Replace or clear the token when changing region."));
    } else {
      target.replaceChildren(telegram.box, el("p", "Use a bot token, not the webhook secret."));
    }
  }

  function resetCredentials() {
    for (const item of [secret, telegram, feishu]) item.reset(settings);
  }

  provider.addEventListener("change", () => {
    enabled.checked = false;
    outbound.checked = false;
    resetCredentials();
    showTarget();
    message.textContent = "Replace the webhook secret and sender IDs before enabling a new provider.";
  });

  function showConfig(data) {
    settings = data;
    enabled.checked = data.enabled;
    provider.value = data.provider;
    senders.value = data.allowed_sender_ids.join("\n");
    outbound.checked = data.outbound_enabled === true;
    region.value = data.feishu_host || "open.feishu.cn";
    resetCredentials();
    showTarget();
    const ready = data.enabled && data.has_secret && data.allowed_sender_ids.length > 0;
    state.textContent = ready ? "Enabled" : data.enabled ? "Blocked · missing secret or sender" : "Disabled";
    if (!ready && data.enabled && data.has_secret && data.provider === "feishu") {
      state.textContent = "Verification only · no senders";
    }
    state.dataset.active = ready ? "1" : "0";
    fields.disabled = false;
  }

  async function loadAudit() {
    refresh.disabled = true;
    try {
      const data = await api.fetchExt("audit");
      if (disposed) return;
      events.replaceChildren();
      for (const entry of data.events) {
        const row = el("li");
        const status = el("b", String(entry.status));
        status.dataset.failed = entry.status >= 400 ? "1" : "0";
        const reply = entry.outbound ? " · reply: " + entry.outbound : "";
        row.append(el("time", new Date(entry.at).toLocaleString()),
          el("span", entry.provider + " · " + entry.command + reply), status);
        events.append(row);
      }
      if (!data.events.length) events.append(el("li", "No callbacks recorded."));
    } catch {
      if (!disposed) events.replaceChildren(el("li", "Activity unavailable."));
    } finally {
      if (!disposed) refresh.disabled = false;
    }
  }

  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (fields.disabled) return;
    fields.disabled = true;
    message.textContent = "Saving…";
    const patch = {
      enabled: enabled.checked, provider: provider.value, secret: secret.read(),
      allowed_sender_ids: senders.value.split(/\r?\n/).map(s => s.trim()).filter(Boolean),
    };
    const token = provider.value === "telegram" ? telegram : feishu;
    const value = token.read();
    if (value !== "") patch[token.name] = value;
    if (outbound.checked || "outbound_enabled" in settings || value !== "") {
      patch.outbound_enabled = outbound.checked;
    }
    if (token === feishu && region.value !== (settings.feishu_host || "open.feishu.cn")) {
      patch.feishu_host = region.value;
    }
    const body = JSON.stringify(patch);
    resetCredentials();
    try {
      const data = await api.fetchExt("config", {
        method: "POST", headers: { "Content-Type": "application/json" }, body,
      });
      if (!disposed) {
        showConfig(data);
        message.textContent = data.outbound_enabled && !data["has_" + token.name]
          ? "Settings saved. Replies need a token." : "Settings saved.";
      }
    } catch {
      if (!disposed) {
        message.textContent = "Save failed. Check sender IDs and region, then re-enter any new credentials.";
        fields.disabled = false;
      }
    }
  });
  refresh.addEventListener("click", loadAudit);
  api.fetchExt("config").then(data => {
    if (!disposed) {
      showConfig(data);
      message.textContent = "Changing providers? Replace both the secret and sender list.";
    }
  }).catch(() => {
    if (!disposed) {
      state.textContent = "Unavailable";
      message.textContent = "Cannot read settings. Reopen the tab to retry.";
    }
  });
  void loadAudit();
  return () => {
    disposed = true;
    resetCredentials();
    container.replaceChildren();
  };
}
