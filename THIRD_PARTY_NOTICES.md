# Third-party notices

HyperADE source code is licensed under the [project MIT license](LICENSE). Third-party components and optional artwork below retain their own terms. When redistributing a build, keep the notices for the dependency versions and assets actually shipped, including applicable transitive notices.

| Component | Where it is used | License / terms |
| --- | --- | --- |
| Preact | Web UI runtime | [MIT — Preact contributors](https://github.com/preactjs/preact/blob/main/LICENSE) |
| Vite | Web UI development and build | [MIT — Vite contributors](https://github.com/vitejs/vite/blob/main/LICENSE) |
| TypeScript | Web UI type-checking | [Apache-2.0 — Microsoft Corporation](https://github.com/microsoft/TypeScript/blob/main/LICENSE.txt) |
| `Microsoft.Web.WebView2` SDK 1.0.4258.31 | Windows desktop shell | [Microsoft WebView2 SDK License — Microsoft Corporation](https://www.nuget.org/packages/Microsoft.Web.WebView2/1.0.4258.31/License) |
| Simple Icons-style / custom geometric inline SVGs | [Web UI icons](packages/web-ui/src/icons.tsx) | [Project MIT](LICENSE); the style description does not imply a Simple Icons package dependency or grant trademark rights. |
| Optional AI-chan sprite pack (28 `.webp` files) | [`packages/web-ui/public/theme/sprites/`](packages/web-ui/public/theme/sprites/LICENSE.md) | **Excluded from MIT — Non-commercial only.** Sheet completions by [`lmy414/ai-chan-sheets`](https://github.com/lmy414/ai-chan-sheets) under [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/); original character art by **ZipZipPipe（胖次狐）** and **上善无形** (DeepSeek base character). |

## Optional sprite pack — non-commercial artwork exclusion

[`packages/web-ui/public/theme/sprites/`](packages/web-ui/public/theme/sprites/) ships 28 optional `.webp` character sprites (four variants: `focus`, `full`, `happy`, `smile` for each of `claude`, `deepseek`, `gemini`, `glm`, `gpt`, `minimax`, and `qwen`).

- **Excluded from MIT**: These files are **not** licensed under HyperADE's MIT License. See [`packages/web-ui/public/theme/sprites/LICENSE.md`](packages/web-ui/public/theme/sprites/LICENSE.md) for the per-character source table, creator credits, and full terms.
- **License & attribution**: Derived from the character sheets in [`lmy414/ai-chan-sheets`](https://github.com/lmy414/ai-chan-sheets) (**[CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)**, non-commercial, attribution, share-alike). Original character designs belong to **ZipZipPipe（胖次狐）** ([Pixiv `148186519`](https://www.pixiv.net/artworks/148186519) / [Bilibili](https://space.bilibili.com/4168597)); the `deepseek` character builds on **上善无形 / 上善**'s original whale-girl character with ZipZipPipe's CC BY-NC-SA 4.0 maid redesign.
- **No commercial use**: Do not use or redistribute these sprites commercially. Standard (non-commercial) builds enable the sprite pack by default; for a commercial distribution under MIT, build with `npm run build -- --commercial` (or `scripts/package-win.ps1 -Commercial`), which strips `theme/sprites/` from the output bundle and disables built-in sprite loading.
- **Trademarks**: `Claude`, `DeepSeek`, `Gemini`, `GLM`, `GPT`, `MiniMax`, and `Qwen` are trademarks of their respective owners; these fan characters imply no official affiliation. Rights holders may open an Issue for attribution updates or prompt removal.
