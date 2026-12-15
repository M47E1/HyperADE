# Artifact sandbox

Copy this directory as-is. Put it on the Python import path and copy the
TypeScript helper into your frontend. Python 3.10+, standard library only.
No installation and no dependency on another package.

## Server integration

Import **ArtifactStore** and **ArtifactMissing** from
**hyperade_artifact_sandbox**. Construct the store from trusted absolute
allowed roots, for example **ArtifactStore([reports], node_id="node-a")**.
The default route is **/api/nodes/node-a/artifacts/{kind}/{cap_id}**. A custom
prefix such as **/api/artifacts/** must be configured at both ends.

* **mint(path)** returns the kind, relative URL and capability ID without
  reading the body. **read(kind, cap_id)** returns bytes plus response
  headers, or raises **ArtifactMissing**. Map it to a generic 404 without
  paths or internal details. Emit the returned headers as-is. A proxy should
  validate the raw pairs with **verify_proxy_headers** before they can be
  coalesced, and forward only the expected artifact headers.
* **rewrite_markdown(text)** replaces local link/image destinations with
  capability URLs, or **[local-path]** on denial. **redact_markdown(text)**
  removes local destinations without granting any capability. The scanner
  handles inline destinations and basic reference definitions on one line;
  it intentionally leaves fenced code, link labels, and ordinary prose
  unchanged. It is not a general Markdown or secret sanitizer.
* **project_thread(thread)** handles assistant messages in top-level
  **messages**/**items** or in **turns**, including text blocks and
  **agentMessage** items. User messages are left untouched. Use
  **dynamic_roots** and **extra_roots** only with trusted server-side input.

The store rejects reparse points/symlinks, hardlinks, known private names and
paths outside the grants. File downloads in system temporary directories
are denied; **temp_roots** adds more temporary roots. Keep granted roots
separate from private data. A capability is a bearer URL: keep it out of logs,
serve it only to the intended session, and enforce your own authentication and
request limits. The in-memory cache expires grants without extending their TTL
on reads and drops all grants on process restart. Mint again after file changes.

## Browser

Use **parseArtifactUrl** with the expected node and prefix before rendering.
Render HTML only in a sandboxed iframe with **HTML_SANDBOX** (no
allow-same-origin); do not insert its source into your app DOM or open it as a
top-level page. Use image elements for images and attachment responses for
downloads. The CSP does not provide general network isolation or make
arbitrary active content safe to embed without the iframe sandbox.
**safeDownloadFilename** is for a local filename hint, not for trusting URLs
or relaxing the server policy.

From this directory run: **python -B -X utf8 -m unittest discover -s tests -v**.
The tests create short-lived fixture directories beside the test file; run
from a writable copy outside system temporary roots.
