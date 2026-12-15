# Third-party notices

HyperADE source is covered by the [project MIT license](LICENSE). The components below retain their own terms. When redistributing a build, keep the notices for the dependency versions and files actually shipped, including applicable transitive notices.

| Component | Where it is used | License / terms |
| --- | --- | --- |
| Preact | Web UI runtime | [MIT — Preact contributors](https://github.com/preactjs/preact/blob/main/LICENSE) |
| Vite | Web UI development and build | [MIT — Vite contributors](https://github.com/vitejs/vite/blob/main/LICENSE) |
| TypeScript | Web UI type-checking | [Apache-2.0 — Microsoft Corporation](https://github.com/microsoft/TypeScript/blob/main/LICENSE.txt) |
| `Microsoft.Web.WebView2` SDK 1.0.4258.31 | Windows desktop shell | [Microsoft WebView2 SDK License — Microsoft Corporation](https://www.nuget.org/packages/Microsoft.Web.WebView2/1.0.4258.31/License) |
| Simple Icons-style / custom geometric inline SVGs | [Web UI icons](packages/web-ui/src/icons.tsx) | [Project MIT](LICENSE); the style description does not imply a Simple Icons package dependency or grant trademark rights. |

## Optional sprite pack — public release blocker

[`packages/web-ui/public/theme/sprites/`](packages/web-ui/public/theme/sprites/) contains 28 `.webp` files: four variants (`focus`, `full`, `happy`, `smile`) for each of `claude_*`, `deepseek_*`, `gemini_*`, `glm_*`, `gpt_*`, `minimax_*`, and `qwen_*`. The UI feature is off by default, but [Vite copies public assets to the build output](https://vite.dev/guide/assets#the-public-directory). Turning the feature off does not exclude these files from distribution.

**[TODO: Maintainer to fill original artist / source URL / open-source license before public release]**

The project MIT license does not establish rights to these sprites. Do not publish or redistribute them in a source or build release until the attribution and redistribution terms are resolved.
