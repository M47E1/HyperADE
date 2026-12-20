function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function field(label, input) {
  const wrapper = el("label");
  wrapper.append(el("span", label), input);
  return wrapper;
}

function issueLink(raw) {
  if (typeof raw !== "string" || !/^https?:\/\//i.test(raw) || /[\s\\\x00-\x1f\x7f]/.test(raw)) return null;
  try {
    const url = new URL(raw);
    if (!["https:", "http:"].includes(url.protocol) || !url.hostname || url.username || url.password) return null;
    const link = el("a", "Open issue ↗");
    link.href = url.href;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    return link;
  } catch {
    return null;
  }
}

const providers = {
  github_gh: ["GitHub CLI", "", "Owner/repository · uses local gh authentication"],
  linear: ["Linear", "https://api.linear.app", "Project name · personal API key"],
  jira: ["Jira", "https://team.atlassian.net", "Project key · Bearer token, or email + API token for Basic"],
  gitlab: ["GitLab", "https://gitlab.com", "Project ID or group/repository · private token"],
};

export function mount(_slot, container, api) {
  let disposed = false;
  const root = el("section", undefined, "hm-issues");
  const form = el("form");
  const inputs = el("fieldset");
  inputs.disabled = true;
  const provider = el("select");
  for (const [id, [name]] of Object.entries(providers)) {
    const option = el("option", name);
    option.value = id;
    provider.append(option);
  }
  const target = el("input");
  target.required = true;
  const targetField = field("Project", target);
  const url = el("input");
  url.type = "url";
  const key = el("input");
  key.type = "password";
  key.autocomplete = "new-password";
  const remove = el("input");
  remove.type = "checkbox";
  const email = el("input");
  email.type = "email";
  email.autocomplete = "off";
  const clearEmail = el("input");
  clearEmail.type = "checkbox";
  const jira = el("div", undefined, "hm-issues-remote");
  jira.append(field("Jira email (optional)", email), field("Clear email · use Bearer", clearEmail));
  const loopback = el("input");
  loopback.type = "checkbox";
  const remote = el("div", undefined, "hm-issues-remote");
  remote.append(field("HTTPS base URL", url), jira, field("API key", key),
    field("Clear stored key", remove), field("Allow literal HTTPS loopback", loopback));
  const hint = el("p");
  const save = el("button", "Save settings");
  save.type = "submit";
  const pull = el("button", "Pull issues");
  pull.type = "button";
  const bar = el("footer");
  bar.append(save, pull);
  inputs.append(field("Source", provider), targetField, remote, hint, bar);
  form.append(inputs);
  const status = el("p", "Loading settings…");
  status.setAttribute("role", "status");
  const list = el("div", undefined, "hm-issues-list");
  root.append(el("h2", "Issue Tracker"), el("p", "Read up to 20 issues. Copy a plan without changing Git."), form,
    status, list);
  container.replaceChildren(root);

  function configure(cfg) {
    const github = cfg.provider === "github_gh";
    const [, example, note] = providers[cfg.provider];
    provider.value = cfg.provider;
    targetField.firstChild.textContent = github ? "Repository" : "Project";
    target.value = github ? cfg.repo : cfg.project;
    remote.hidden = github;
    url.required = !github;
    url.value = cfg.base_url;
    url.placeholder = example;
    jira.hidden = cfg.provider !== "jira";
    email.disabled = jira.hidden;
    email.value = "";
    email.placeholder = cfg.has_jira_email ? "Stored · leave blank to keep" : "Blank uses Bearer";
    clearEmail.checked = false;
    clearEmail.disabled = !cfg.has_jira_email;
    key.value = "";
    key.disabled = false;
    key.placeholder = cfg.has_api_key ? "Stored · leave blank to keep" : "No key stored";
    remove.checked = false;
    loopback.checked = cfg.allow_loopback;
    hint.textContent = note + (github ? "" : ". Changing provider or origin clears stored credentials.");
    pull.disabled = !target.value || (!github && !cfg.base_url);
  }

  function card(issue) {
    const row = el("article");
    const title = el("header");
    title.append(el("h3", issue.number + " · " + issue.title), el("span", issue.state || "N/A"));
    const meta = el("footer");
    const copy = el("button", "Copy for Commander");
    copy.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(issue.prompt);
        if (!disposed) copy.textContent = "Copied";
      } catch {
        if (!disposed) window.prompt("Copy this plan manually:", issue.prompt);
      }
    });
    meta.append(el("code", issue.branch));
    const link = issueLink(issue.url);
    if (link) meta.append(link);
    meta.append(copy);
    const preview = el("details");
    preview.append(el("summary", "Review prompt"), el("pre", issue.prompt));
    row.append(title);
    if (issue.labels.length) row.append(el("p", issue.labels.join(" · ")));
    row.append(meta, preview);
    return row;
  }

  const post = (path, data) => api.fetchExt(path, { method: "POST",
    headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) });

  form.addEventListener("input", () => {
    pull.disabled = true;
    status.textContent = "Save changes before pulling.";
    list.replaceChildren();
  });
  provider.addEventListener("change", () => configure({ provider: provider.value, base_url: "", repo: "", project: "" }));
  url.addEventListener("input", () => { key.value = ""; email.value = ""; });
  clearEmail.addEventListener("change", () => {
    email.value = "";
    email.disabled = clearEmail.checked;
  });
  remove.addEventListener("change", () => {
    key.value = "";
    key.disabled = remove.checked;
  });
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (inputs.disabled) return;
    inputs.disabled = true;
    const github = provider.value === "github_gh";
    const data = { provider: provider.value, base_url: github ? "" : url.value,
      repo: github ? target.value : "", project: github ? "" : target.value,
      allow_loopback: !github && loopback.checked, api_key: github || remove.checked ? null : key.value };
    if (!jira.hidden && (email.value || clearEmail.checked)) data.jira_email = clearEmail.checked ? "" : email.value;
    email.value = "";
    key.value = "";
    try {
      const cfg = await post("config", data);
      if (disposed) return;
      configure(cfg);
      list.replaceChildren();
      status.textContent = !cfg.has_api_key ? "Saved · no API key stored."
        : cfg.provider === "jira" ? (cfg.has_jira_email ? "Saved · Basic." : "Saved · Bearer.") : "Saved · key stored.";
    } catch {
      if (!disposed) status.textContent = "Not saved. Check the source, target and HTTPS settings.";
    } finally {
      if (!disposed) inputs.disabled = false;
    }
  });
  pull.addEventListener("click", async () => {
    if (inputs.disabled || pull.disabled) return;
    inputs.disabled = true;
    list.replaceChildren();
    status.textContent = "Pulling issues…";
    try {
      const { issues } = await post("pull", {});
      if (disposed) return;
      list.replaceChildren(...issues.map(card));
      status.textContent = issues.length ? "Issues loaded: " + issues.length : "No issues found.";
    } catch (err) {
      if (!disposed) status.textContent = err?.code === "gh_unavailable" ? "Install gh on the Hub first."
        : err?.code === "endpoint_or_redirect_blocked" ? "Endpoint or redirect blocked."
          : "Pull failed. Check the project, credentials and service.";
    } finally {
      if (!disposed) inputs.disabled = false;
    }
  });
  api.fetchExt("config").then(cfg => {
    if (disposed) return;
    configure(cfg);
    inputs.disabled = false;
    status.textContent = pull.disabled ? "Configure a source to begin." : "Ready to pull.";
  }).catch(() => {
    if (!disposed) status.textContent = "Settings unavailable. Reopen to retry.";
  });

  return () => {
    disposed = true;
    email.value = "";
    key.value = "";
    container.replaceChildren();
  };
}
