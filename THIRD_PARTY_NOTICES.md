# Third-party notices

HyperADE source code is licensed under the [project MIT license](LICENSE). Third-party components and optional artwork below retain their own terms. When redistributing a build, keep the notices for the dependency versions and assets actually shipped, including applicable transitive notices.

Windows Setup installs `THIRD_PARTY_NOTICES.md` and `LICENSE` next to `HyperADEShell.exe` in the application directory. Windows ZIPs include them in the top-level application folder. In macOS/Linux portable archives they sit at the archive root next to `hyperade.py`. These paths apply to both Standard and Commercial builds where available.

| Component | Where it is used | License / terms |
| --- | --- | --- |
| Preact 10.29.8 | Web UI runtime; source repository: [`packages/web-ui/package-lock.json`](packages/web-ui/package-lock.json) | [MIT — Jason Miller](#preact-10298) |
| [`cryptography>=42,<45`](#optional-python-dependency-cryptography) (optional runtime) | Accelerated Ed25519, Mesh AEAD v2 and Web Push | [Apache-2.0 OR BSD-3-Clause](https://github.com/pyca/cryptography/blob/44.0.3/LICENSE) |
| Vite | Web UI development and build | [MIT — Vite contributors](https://github.com/vitejs/vite/blob/main/LICENSE) |
| TypeScript | Web UI type-checking | [Apache-2.0 — Microsoft Corporation](https://github.com/microsoft/TypeScript/blob/main/LICENSE.txt) |
| `Microsoft.Web.WebView2` SDK 1.0.4258.31 | Windows desktop shell | [Microsoft WebView2 SDK License — Microsoft Corporation](https://www.nuget.org/packages/Microsoft.Web.WebView2/1.0.4258.31/License) |
| Simple Icons-style / custom geometric inline SVGs | Web UI icons; source repository: [`packages/web-ui/src/icons.tsx`](packages/web-ui/src/icons.tsx) | [Project MIT](LICENSE); the style description does not imply a Simple Icons package dependency or grant trademark rights. |
| Optional AI-chan sprite pack (28 `.webp` files) | Standard distributions: `web-dist/theme/sprites/LICENSE.md` | **Excluded from MIT — Non-commercial only.** Sheet completions by [`lmy414/ai-chan-sheets`](https://github.com/lmy414/ai-chan-sheets) under [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/); original character art by **ZipZipPipe（胖次狐）** and **上善无形** (DeepSeek base character). |

## Preact 10.29.8

```text
MIT License

Copyright (c) 2015-present Jason Miller

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Optional Python dependency: cryptography

The core keeps `dependencies = []`. Neither the core nor the bundled SSH Node Agent ships `cryptography`. HyperADE installs `cryptography>=42,<45` in a separate private virtual environment only when the user explicitly runs `hyperade crypto enable`. Normal startup and `hyperade crypto status` do not install packages.

Copyright (c) Individual contributors. The project offers a choice of the [Apache License 2.0](https://github.com/pyca/cryptography/blob/44.0.3/LICENSE.APACHE) or the [3-clause BSD license](https://github.com/pyca/cryptography/blob/44.0.3/LICENSE.BSD). If redistributing a wheel, retain the notices for that exact version and any bundled libraries, including OpenSSL where applicable.

## Optional sprite pack — non-commercial artwork exclusion

Standard builds ship 28 optional `.webp` character sprites (four variants: `focus`, `full`, `happy`, `smile` for each of `claude`, `deepseek`, `gemini`, `glm`, `gpt`, `minimax`, and `qwen`).

- **Excluded from MIT**: These files are **not** licensed under HyperADE's MIT License. For per-character sources, credits and terms, see `web-dist/theme/sprites/LICENSE.md` in the Standard application or portable archive root. Source repository path: [`packages/web-ui/public/theme/sprites/LICENSE.md`](packages/web-ui/public/theme/sprites/LICENSE.md).
- **License & attribution**: Derived from the character sheets in [`lmy414/ai-chan-sheets`](https://github.com/lmy414/ai-chan-sheets) (**[CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)**, non-commercial, attribution, share-alike). Original character designs belong to **ZipZipPipe（胖次狐）** ([Pixiv `148186519`](https://www.pixiv.net/artworks/148186519) / [Bilibili](https://space.bilibili.com/4168597)); the `deepseek` character builds on **上善无形 / 上善**'s original whale-girl character with ZipZipPipe's CC BY-NC-SA 4.0 maid redesign.
- **No commercial use**: Do not use or redistribute these sprites commercially. Standard (non-commercial) builds enable the sprite pack by default. Commercial builds omit `web-dist/theme/sprites/` and disable built-in sprite loading. To build from the source repository, use `npm run build -- --commercial` in `packages/web-ui/` or `scripts/package-win.ps1 -Commercial` from the repository root.
- **Trademarks**: `Claude`, `DeepSeek`, `Gemini`, `GLM`, `GPT`, `MiniMax`, and `Qwen` are trademarks of their respective owners; these fan characters imply no official affiliation. Rights holders may open an Issue for attribution updates or prompt removal.
