# Drop v2

Copy this directory as-is. Put it on the Python import path and copy
the browser TypeScript file into your frontend. Python 3.10+, standard library
only; no install step. Every target uses the same engine with its own
node ID and pre-existing absolute receive directory.

## Server integration

Import **DropSessionStore**, **DropError** and **ChunkInput** from
**hyperade_drop**. Construct one store per trusted receive directory, for
example **DropSessionStore(directory, node_id="node-a")**. Mount these POST
operations below the base URL you pass to the TypeScript client:

| Suffix | Request | Store call |
| --- | --- | --- |
| /init | JSON with name and size | init(payload) |
| /chunk | Raw octet-stream body; session and offset headers | chunk(session_id, offset, length, source) |
| /finish | JSON with session_id | finish(session_id) |
| /cancel | JSON with session_id | cancel(session_id) |

A successful finish returns HTTP 201 and a receipt such as
**{"ok":true,"node_id":"node-a","name":"report.txt","size":2,"saved_at":1797292800.25}**.
**saved_at** is a positive Unix timestamp in seconds, not a date string.

Use **protocol.validate_session_id** for finish/cancel bodies. For chunks,
reject duplicate wire headers before passing the raw session, offset,
Content-Length, Content-Type and Transfer-Encoding values (use None for an
absent header) to **protocol.validate_chunk_headers**. Wrap the request stream
and socket in **ChunkInput(stream, socket, length)**; do not buffer a whole
request body. The reader has a 90-second total deadline by default and a
15-second maximum wait per read. Set the returned HTTP status and serialize the receipt as JSON.
Use **DropError.status** and **DropError.message** for errors. Close the
connection if a request body was rejected or a body read failed; unread
bytes must not be parsed as another request on the same connection.

Uploads are sequential within each session. The client uses 8 MiB chunks by
default; the server caps individual chunks at 16 MiB and files at 100 GiB.
A failed partial chunk can be retried from the same confirmed offset as long
as the session remains open. Call **reap()** periodically and
**reap(closing=True)** at shutdown; an active request cleans up when it
unwinds. **recent_files(directory)** returns newest first with a scan-cutoff
flag, not a complete inventory.

Keep authentication, authorization, transport protection, request limits and
disk quotas in the integrating server. Use a dedicated local filesystem
directory writable only by trusted processes. POSIX needs descriptor-relative
operations, file locking and hard links; Windows needs a local drive that
supports the handle operations. Publication never intentionally overwrites a
destination. A lost finish response does not roll back a published file.
Atomic publication is not a power-loss durability guarantee.

## Browser

Use **filesFromDrop(event.dataTransfer)** inside a drop event and
**uploadFileInChunks(file, {baseUrl, signal, onProgress})** for each file.
Chromium directories are walked recursively; receive filenames are flat.
Progress counts server-confirmed bytes. Abort triggers a best-effort cancel on
a separate request; expiry handles sessions whose cancel could not arrive.

From this directory run: **python -B -X utf8 -m unittest discover -s tests -v**.
