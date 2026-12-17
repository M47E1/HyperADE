"""Windows release selection for the shell-owned Hub."""

import zipfile

from hyperade_hub_gateway.updater import MANIFEST, UpdateManager as HubUpdateManager
from hyperade_protocol import decode_json


def windows_variant(root):
    """The manifest, bundled runtimes and UI must all identify the same build."""
    for entry in ("hyperade_hub_gateway/__main__.py", "hyperade_ops_dx/launcher.py", "hyperade_ops_dx/updater.py"):
        if not (root / "hub" / entry).is_file():
            raise ValueError("incomplete_windows_package")
    with (root / "manifest.json").open("rb") as source:
        marker = decode_json(source.read(1025), max_bytes=1024)
    if not isinstance(marker, dict) or marker.keys() != {"edition", "commercial"}:
        raise ValueError("invalid_edition_manifest")
    edition, commercial = marker["edition"], marker["commercial"]
    if edition not in ("full", "lite") or type(commercial) is not bool:
        raise ValueError("invalid_edition_manifest")

    full = edition == "full"
    sprites = root / "web-dist/theme/sprites"
    if ((root / "python").exists() != full or (root / "python/python.exe").is_file() != full
            or (root / "coreclr.dll").is_file() != full
            or (sprites.exists() if commercial else not (sprites / "LICENSE.md").is_file())):
        raise ValueError("conflicting_edition_markers")
    return ("Commercial-" if commercial else "") + edition.title()


class UpdateManager(HubUpdateManager):
    def _deployment(self):
        # The Hub uses this variant for both the asset name and the cached offer
        # identity, and rechecks it at prepare time. There is no commercial Setup.
        mode, variant = super()._deployment()
        if variant is None:
            return mode, None
        try:
            build = windows_variant(self.root)
        except (OSError, ValueError):
            return "manual", None
        if mode == "installer" and build != variant:
            return "manual", None
        return mode, build

    def _stage_offer(self, offer, progress):
        receipt = super()._stage_offer(offer, progress)  # Includes SHA-256 verification.
        if receipt["mode"] != "portable":
            return receipt
        stage = self.stage / receipt["stage"]
        archive = stage / receipt["artifact_name"]
        variant = receipt["variant"]
        folder = "HyperADE-win-x64" + ("" if variant == "Lite" else "-" + variant.lower())
        try:
            with zipfile.ZipFile(archive) as bundle:
                app = zipfile.Path(bundle, folder + "/")
                if (bundle.namelist().count(folder + "/manifest.json") != 1
                        or (app / "unins000.exe").exists() or windows_variant(app) != variant):
                    raise ValueError("conflicting_edition_markers")
        except (OSError, ValueError, zipfile.BadZipFile) as exc:
            archive.unlink()
            (stage / MANIFEST).unlink()
            stage.rmdir()
            raise ValueError("update_edition_mismatch") from exc
        return receipt
