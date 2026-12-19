function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

export function mount(_slot, container, api) {
  let disposed = false;
  const root = el("section", undefined, "hm-vm");
  const form = el("form");
  const fields = el("fieldset");
  fields.disabled = true;

  function input(label, example, maxLength) {
    const wrapper = el("label", label);
    const node = el("input");
    node.placeholder = example;
    node.maxLength = maxLength;
    wrapper.append(node);
    fields.append(wrapper);
    return node;
  }
  const url = input("Hub endpoint", "https://hub.example.org", 2048);
  url.type = "url";
  url.required = true;
  const gpu = input("GPU label · optional", "H100", 64);
  const region = input("Region label · optional", "us-west", 64);
  const submit = el("button", "Render commands");
  submit.type = "submit";
  fields.append(submit);
  form.append(fields);
  const status = el("p", "Loading recipes…");
  status.setAttribute("role", "status");
  const list = el("div", undefined, "hm-vm-list");
  root.append(el("h2", "Cloud VM Recipes"), el("p",
    "Prepare a verified worker.py for an interactive shell. Do not paste an invite here. Nothing is launched or saved."),
    form, status, list);
  container.replaceChildren(root);

  function card(recipe) {
    const row = el("article");
    const head = el("header");
    head.append(el("h3", recipe.name));
    const steps = el("ol");
    for (const step of recipe.steps) steps.append(el("li", step));
    row.append(head, steps);
    if (recipe.command) {
      const copy = el("button", "Copy command");
      copy.addEventListener("click", async () => {
        try {
          await navigator.clipboard.writeText(recipe.command);
          if (!disposed) copy.textContent = "Copied";
        } catch {
          if (!disposed) window.prompt("Copy this command manually:", recipe.command);
        }
      });
      head.append(copy);
      row.append(el("pre", recipe.command));
    }
    return row;
  }

  let templates = [];
  function reset() {
    list.replaceChildren(...templates.map(card));
    status.textContent = "Enter the HTTPS endpoint from your invitation. Labels do not provision hardware.";
  }
  form.addEventListener("input", reset);
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (fields.disabled) return;
    fields.disabled = true;
    try {
      const { recipes } = await api.fetchExt("render", { method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ hub_url: url.value, gpu: gpu.value, region: region.value, invite_token: "<INVITE_TOKEN>" }) });
      if (disposed) return;
      list.replaceChildren(...recipes.map(card));
      status.textContent = "Replace the two Hub identity placeholders. Leave <INVITE_TOKEN> as the prompt label.";
    } catch {
      if (!disposed) {
        reset();
        status.textContent = "Cannot render. Check the HTTPS endpoint and labels.";
      }
    } finally {
      if (!disposed) fields.disabled = false;
    }
  });
  api.fetchExt("recipes").then(({ recipes }) => {
    if (disposed) return;
    templates = recipes;
    reset();
    fields.disabled = false;
  }).catch(() => {
    if (!disposed) status.textContent = "Recipes unavailable. Reopen to retry.";
  });
  return () => {
    disposed = true;
    container.replaceChildren();
  };
}
