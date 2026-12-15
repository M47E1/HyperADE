const messages = {
  nav_tab: "Hello from the Warroom sample extension.",
  topology_node_card: "Node extension status is available in mesh telemetry.",
  topology_header_widget: "Sample extension is active.",
  patch_bay_item: "Hello Warroom sample connection.",
};

export function mount(slot, container, api) {
  const panel = document.createElement("section");
  panel.className = "hello-warroom";
  const title = document.createElement("strong");
  title.textContent = "Hello Warroom";
  const caption = document.createElement("p");
  caption.textContent = messages[typeof slot === "string" ? slot : slot?.kind] ?? messages.nav_tab;
  panel.append(title, caption);
  container.append(panel);
  return () => panel.remove();
}
