"""Extension API v1.2 manifest, telemetry, and path validation."""

import math
import re
from copy import deepcopy
from urllib.parse import parse_qs, urlsplit

from .constants import SLOT_NODE_KINDS
from .validation import encode_json, validate_adapter_id

EXT_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
EXTENSION_TARGETS = ("hub", "node", "both")
CONFIG_FIELD_TYPES = ("url", "string", "number", "boolean", "select", "secret")
MAX_CONFIG_FIELDS = 32
MAX_CONTEXT_REQ_BYTES = 16 << 10
MAX_CONTEXT_TEXT_BYTES = 32 << 10
UI_SLOT_KINDS = ("nav_tab", "topology_node_card", "topology_header_widget", "patch_bay_item",
                 "commander_hero_widget", "fleet_compute_card")
MAX_EXT_TELEMETRY_BYTES = 16 << 10
MAX_EXT_TELEMETRY_DEPTH = 16
_UNSAFE = re.compile(r'[%\\:?#<>|"*\x00-\x1f\x7f-\x9f\ud800-\udfff]')


class ExtensionTelemetryOversized(ValueError):
    """A telemetry snapshot exceeded the encoded JSON byte budget."""


def validate_ext_telemetry(value: object) -> dict:
    """Return a detached JSON object, bounded by wire bytes and container depth."""
    if type(value) is not dict:
        raise ValueError("Expected a telemetry object")
    remaining = MAX_EXT_TELEMETRY_BYTES

    def spend(size):
        nonlocal remaining
        remaining -= size
        if remaining < 0:
            raise ExtensionTelemetryOversized("Telemetry exceeds byte limit")

    def copy_json(item, depth):
        kind = type(item)
        if kind in (dict, list, tuple):
            if depth > MAX_EXT_TELEMETRY_DEPTH:
                raise ValueError("Telemetry nesting is too deep or circular")
            spend(2)  # Braces or brackets.
            if kind is dict:
                result = {}
                for key, child in item.items():
                    if type(key) is not str:
                        raise ValueError("Telemetry object keys must be strings")
                    spend(2 if result else 1)  # Comma (if needed) and colon.
                    copy_json(key, depth + 1)
                    result[key] = copy_json(child, depth + 1)
                return result
            result = []
            for child in item:
                if result:
                    spend(1)  # Comma.
                result.append(copy_json(child, depth + 1))
            return result
        if kind not in (str, int, float, bool, type(None)):
            raise ValueError("Expected a JSON telemetry value")
        # Reject huge scalars before encoding. Charge the actual compact UTF-8
        # bytes for everything else, including escaped characters.
        if (kind is str and len(item) > remaining) or (kind is int and item.bit_length() > remaining * 4):
            raise ExtensionTelemetryOversized("Telemetry exceeds byte limit")
        spend(len(encode_json(item)))
        return item

    return copy_json(value, 1)


def validate_ext_id(value: object) -> str:
    if not isinstance(value, str) or not EXT_ID_PATTERN.fullmatch(value):
        raise ValueError("Invalid extension ID")
    return value


def extension_subpath(value: object) -> str:
    if (not isinstance(value, str) or _UNSAFE.search(value)
            or any(not p or p == "." or ".." in p for p in value.split("/"))):
        raise ValueError("Invalid extension subpath")
    return value


def extension_query(raw_query: str) -> dict:
    if not raw_query:
        return {}
    parsed = parse_qs(raw_query, keep_blank_values=True, strict_parsing=True,
                      errors="strict", max_num_fields=4)
    if any(len(values) != 1 for values in parsed.values()):
        raise ValueError("Duplicate query parameter")
    return {key: values[0] for key, values in parsed.items()}


def _record(value, required, optional=""):
    required = set(required.split())
    if not isinstance(value, dict) or not required <= value.keys() or value.keys() - required - set(optional.split()):
        raise ValueError("Missing or unknown manifest fields")
    return value


def _text(value, limit, *, required=False):
    if not isinstance(value, str) or not int(required) <= len(value) <= limit:
        raise ValueError("Invalid manifest text")
    return value


def _path(value, suffixes, prefix=""):
    path = extension_subpath(value)
    if not path.startswith(prefix) or not path.endswith(suffixes):
        raise ValueError("Invalid manifest asset or backend path")
    return path


def validate_config_value(field, value):
    """Use the same scalar contract for manifest defaults and saved values."""
    kind = field["type"]
    if kind == "boolean":
        valid = type(value) is bool
    elif kind == "number":
        valid = type(value) is int or (type(value) is float and math.isfinite(value))
    elif not isinstance(value, str):
        valid = False
    elif kind == "url":
        url = urlsplit(value)
        valid = (url.scheme in ("http", "https") and url.hostname and url.username is None
                 and url.port != 0 and not re.search(r"[\s\\\x00-\x1f\x7f]", value))
    elif kind == "select":
        valid = any(value == (opt if isinstance(opt, str) else opt["value"]) for opt in field["options"])
    else:
        valid = kind in ("string", "secret")
    if not valid:
        raise ValueError("Invalid extension configuration value")
    return value


def _config_schema(fields):
    if not isinstance(fields, list) or len(fields) > MAX_CONFIG_FIELDS:
        raise ValueError("Invalid configuration schema")
    seen = set()
    for field in fields:
        _record(field, "key label type", "required default options description")
        key = _text(field["key"], 32, required=True)
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", key) or key in seen:
            raise ValueError("Invalid or duplicate configuration key")
        seen.add(key)
        _text(field["label"], 80, required=True)
        if "description" in field:
            _text(field["description"], 240)
        kind = field["type"]
        if kind not in CONFIG_FIELD_TYPES or type(field.get("required", False)) is not bool:
            raise ValueError("Invalid configuration field")
        if kind == "select":
            options = field.get("options")
            if not isinstance(options, list) or not 1 <= len(options) <= 64:
                raise ValueError("Invalid select options")
            for option in options:
                if not isinstance(option, str):
                    _record(option, "value label")
                    if not all(isinstance(v, str) for v in option.values()):
                        raise ValueError("Invalid select option")
        elif "options" in field:
            raise ValueError("Options require a select field")
        if "default" in field:
            if kind == "secret":
                raise ValueError("Secret defaults are forbidden")
            validate_config_value(field, field["default"])


def validate_extension_manifest(value: object) -> dict:
    manifest = _record(value, "schema id name version target",
                       "backend ui description author permissions_note config_schema context_provider")
    if type(manifest["schema"]) is not int or manifest["schema"] != 1:
        raise ValueError("Unsupported extension schema")
    validate_ext_id(manifest["id"])
    _text(manifest["name"], 80, required=True)
    _text(manifest["version"], 32, required=True)
    if manifest["target"] not in EXTENSION_TARGETS:
        raise ValueError("Invalid extension target")
    result = dict(manifest)
    for key, limit in (("description", 500), ("author", 80), ("permissions_note", 300)):
        if key in manifest:
            _text(manifest[key], limit)
    if "config_schema" in manifest:
        _config_schema(manifest["config_schema"])
        result["config_schema"] = deepcopy(manifest["config_schema"])
    if "context_provider" in manifest:
        provider = _record(manifest["context_provider"], "id label trigger description endpoint")
        validate_ext_id(provider["id"])
        _text(provider["label"], 60, required=True)
        _text(provider["description"], 240)
        if not re.fullmatch(r"@[a-z0-9_-]{1,31}", _text(provider["trigger"], 32)):
            raise ValueError("Invalid context trigger")
        extension_subpath(provider["endpoint"])
        result["context_provider"] = dict(provider)
    if "backend" in manifest:
        _path(manifest["backend"], (".py",))
    if "ui" in manifest:
        ui = _record(manifest["ui"], "entry slots", "style")
        _path(ui["entry"], (".js", ".mjs"), "ui/")
        if "style" in ui:
            _path(ui["style"], (".css",), "ui/")
        slots = ui["slots"]
        if not isinstance(slots, list) or not 1 <= len(slots) <= 16:
            raise ValueError("Invalid extension slots")
        for slot in slots:
            _record(slot, "kind", "id label short_label icon position node_scope order badge_endpoint "
                    "node_kind adapter_scope")
            if slot["kind"] not in UI_SLOT_KINDS:
                raise ValueError("Invalid slot kind")
            if "id" in slot:
                validate_ext_id(slot["id"])
            for key, limit in (("label", 40), ("short_label", 16), ("icon", 32)):
                if key in slot:
                    _text(slot[key], limit)
            if "position" in slot and slot["position"] not in ("before_agents", "after_agents"):
                raise ValueError("Invalid slot position")
            if "node_scope" in slot and slot["node_scope"] not in ("local", "remote", "all"):
                raise ValueError("Invalid slot node scope")
            if "node_kind" in slot and slot["node_kind"] not in SLOT_NODE_KINDS:
                raise ValueError("Invalid slot node kind")
            if "adapter_scope" in slot:
                scope = slot["adapter_scope"]
                if not isinstance(scope, list) or not 1 <= len(scope) <= 16:
                    raise ValueError("Invalid slot adapter scope")
                if len({validate_adapter_id(aid) for aid in scope}) != len(scope):
                    raise ValueError("Duplicate slot adapter ID")
            if "order" in slot and type(slot["order"]) is not int:
                raise ValueError("Invalid slot order")
            if "badge_endpoint" in slot:
                extension_subpath(slot["badge_endpoint"])
        # Missing node_kind means "all"; preserve the shape of v1 manifests.
        result["ui"] = dict(ui, slots=[dict(slot) for slot in slots])
    return result
