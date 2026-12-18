function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function formatBody(body) {
  return typeof body === "string" && body ? body : "(empty response)";
}

export function mount(_slot, container, api) {
  let disposed = false;
  let infoSeq = 0;
  let reqSeq = 0;

  const root = el("section", "hm-api");
  const head = el("header", "hm-api-head");
  const hostPill = el("span", "hm-api-pill", "Checking...");
  head.append(el("h2", "", "API Connector"), hostPill);

  const hint = el("div", "hm-api-hint");
  hint.hidden = true;
  hint.append(el("span", "", "Configure "));
  hint.append(el("code", "", "base_url"));
  hint.append(el("span", "", " (and optional "));
  hint.append(el("code", "", "api_key"));
  hint.append(el("span", "", ") via "));
  const link = el("a", "hm-api-link", "Settings -> Extensions");
  link.href = "#settings/extensions";
  hint.append(link, el("span", "", " (when available) or "));
  hint.append(el("code", "", "POST /api/extensions/api-connector/config"));
  hint.append(el("span", "", ". See "));
  hint.append(el("code", "", "AGENT_SETUP.md"));
  hint.append(el("span", "", "."));

  const form = el("form", "hm-api-form");
  const row = el("div", "hm-api-row");
  const method = el("select", "hm-api-method");
  method.setAttribute("aria-label", "HTTP method");
  for (const m of ["GET", "POST"]) {
    const opt = el("option", "", m);
    opt.value = m;
    method.append(opt);
  }
  const pathInput = el("input", "hm-api-path");
  pathInput.type = "text";
  pathInput.value = "/health";
  pathInput.placeholder = "/health";
  pathInput.setAttribute("aria-label", "Relative path");

  const sendBtn = el("button", "hm-api-btn", "Send");
  sendBtn.type = "submit";
  row.append(method, pathInput, sendBtn);

  const bodyLabel = el("label", "hm-api-label", "JSON body (POST only, optional)");
  const bodyInput = el("textarea", "hm-api-body");
  bodyInput.rows = 5;
  bodyInput.placeholder = '{"ping": true}';
  bodyInput.disabled = true;
  bodyLabel.append(bodyInput);
  bodyLabel.hidden = true;

  form.append(row, bodyLabel);

  const respBox = el("div", "hm-api-resp");
  respBox.hidden = true;
  const respHead = el("div", "hm-api-resp-head");
  const respStatus = el("span", "hm-api-pill", "");
  const respType = el("span", "hm-api-type", "");
  respHead.append(respStatus, respType);
  const pre = el("pre", "hm-api-pre", "");
  respBox.append(respHead, pre);

  const msg = el("p", "hm-api-msg", "Send a relative GET or POST request to your configured API.");

  root.append(head, hint, form, msg, respBox);
  container.replaceChildren(root);

  method.addEventListener("change", () => {
    const isPost = method.value === "POST";
    bodyLabel.hidden = !isPost;
    bodyInput.disabled = !isPost;
  });

  async function loadInfo() {
    const seq = ++infoSeq;
    try {
      const data = await api.fetchExt("info");
      if (disposed || seq !== infoSeq) return;
      const configured = Boolean(data?.configured);
      hint.hidden = configured;
      hostPill.textContent = configured ? (data.base_url || "Configured") : "Unconfigured";
      hostPill.dataset.tone = configured ? "ok" : "warn";
      if (typeof data?.default_path === "string" && data.default_path.startsWith("/")) {
        pathInput.value = data.default_path;
      }
    } catch {
      if (!disposed && seq === infoSeq) {
        hostPill.textContent = "Unavailable";
        hostPill.dataset.tone = "bad";
      }
    }
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const path = pathInput.value.trim();
    if (!path.startsWith("/") || path.startsWith("//")) {
      msg.textContent = "Path must start with a single '/'.";
      msg.dataset.tone = "warn";
      return;
    }
    const payload = { method: method.value, path };
    if (method.value === "POST" && bodyInput.value.trim()) {
      try {
        payload.body = JSON.parse(bodyInput.value);
      } catch {
        msg.textContent = "Request body must be valid JSON.";
        msg.dataset.tone = "warn";
        return;
      }
    }
    const seq = ++reqSeq;
    sendBtn.disabled = true;
    msg.textContent = `Sending ${payload.method} ${path}...`;
    msg.dataset.tone = "muted";
    try {
      const res = await api.fetchExt("request", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (disposed || seq !== reqSeq) return;
      respBox.hidden = false;
      respStatus.textContent = `HTTP ${res?.status ?? "?"}${res?.ok ? " OK" : ""}`;
      respStatus.dataset.tone = res?.ok ? "ok" : "bad";
      respType.textContent = res?.content_type || "unknown content-type";
      pre.textContent = formatBody(res?.body);
      msg.textContent = "Response received.";
      msg.dataset.tone = res?.ok ? "ok" : "warn";
    } catch (err) {
      if (disposed || seq !== reqSeq) return;
      respBox.hidden = true;
      msg.textContent = err instanceof Error && err.message
        ? `Request failed: ${err.message}`
        : "Request failed.";
      msg.dataset.tone = "bad";
    } finally {
      if (!disposed && seq === reqSeq) sendBtn.disabled = false;
    }
  });

  void loadInfo();
  return () => {
    disposed = true;
    infoSeq += 1;
    reqSeq += 1;
    container.replaceChildren();
  };
}
