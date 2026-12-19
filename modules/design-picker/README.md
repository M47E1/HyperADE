# Design Picker

Inspect one element without installing a browser engine or giving a web page access to the Hub.

1. In **Design Picker**, review the source and copy the bookmarklet into a browser bookmark's URL field.
2. Run it on a trusted, non-sensitive page. Hover over an element and click once instead of following the link. Escape cancels; the picker disarms after 45 seconds. A site may block bookmarklets.
3. Review the JSON in the browser prompt. Copy it, remove any private text, then paste it in the authenticated tab and select **Add capture**. There is no background upload, page URL, cross-origin Hub call or Hub token in the bookmarklet.
4. Inspect the measurements and use **Copy for Commander**. Paste the result manually; the copied JSON is reference data, not instructions.

The selector uses at most 12 levels of tag and sibling positions, not IDs, attribute values or links. It can change with the page. The picker skips controls, editors and containers with these fields. It reads rendered text, never form values or browser storage. Sensitive patterns are blocked, but arbitrary visible content can still be private. Do not use it on login pages or pages with confidential data.

## Authenticated routes under `/api/ext/design-picker/`

- `GET bookmarklet` returns a `bookmarklet` URL as text inside JSON.
- `POST capture` accepts one UTF-8 JSON object, at most 16 KiB. Extra fields, duplicate keys, sensitive inputs and invalid geometry are rejected, not stored. Use up to 200 printable characters for `textPreview`.
- `GET captures` returns `captures` newest first. Only the last 50 are held in Hub memory; unloading drops them.
- `POST captures/clear` empties the shared list. It does not clear the system clipboard.

```json
{"selector":"button:nth-child(1)","tagName":"BUTTON","styles":{"color":"rgb(20, 40, 60)","fontSize":"14px","padding":"8px"},"boundingRect":{"x":8,"y":12,"width":96,"height":36},"textPreview":"Continue"}
```

See [Agent setup](AGENT_SETUP.md).
